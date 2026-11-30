import asyncio
import hashlib
import io
import ipaddress
import logging
import time
import warnings
from collections import defaultdict, deque
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image, ImageOps, UnidentifiedImageError
from redis import RedisError
from sqlalchemy import and_, delete, select, text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from . import schemas as s
from .auth import active_user, admin_user, identity, issue_session, user_json
from .auth import router as auth_router
from .cache import Cache
from .config import Settings
from .db import commit, get_db, make_engine
from .models import (
    Assignment,
    AuditEvent,
    Decision,
    Device,
    Notification,
    Photo,
    Plan,
    Report,
    Review,
    ReviewTarget,
    Task,
    Transfer,
    User,
    now,
    uid,
)
from .notifications import worker
from .seed import bootstrap
from .services import audit, get_plan, get_report, notify, plan_json, report_json

logger = logging.getLogger(__name__)
Image.MAX_IMAGE_PIXELS = 20_000_000


def auth_address(request, networks):
    peer = request.client.host if request.client else "unknown"
    try:
        address = ipaddress.ip_address(peer)
        if any(address in ipaddress.ip_network(network) for network in networks):
            forwarded = request.headers.get("cf-connecting-ip")
            if forwarded:
                return str(ipaddress.ip_address(forwarded))
    except ValueError:
        pass
    return peer


def create_app(settings: Settings | None = None, engine=None) -> FastAPI:
    settings = settings or Settings()
    engine = engine or make_engine(settings.database_url)
    cache = Cache(settings)

    @asynccontextmanager
    async def lifespan(app):
        settings.upload_dir.mkdir(parents=True, exist_ok=True)
        if settings.app_env == "production":
            cache.ready()
        bootstrap(engine, settings)
        push_task = None
        app.state.fcm_ready = False
        if settings.fcm_enabled:
            try:
                import firebase_admin
                try:
                    firebase_app = firebase_admin.get_app()
                except ValueError:
                    firebase_app = firebase_admin.initialize_app()
                firebase_app.credential.get_credential()
                if not firebase_app.project_id:
                    raise ValueError("Firebase project ID is missing")
                app.state.fcm_ready = True
                push_task = asyncio.create_task(worker(engine))
            except Exception:
                logger.warning("FCM credentials are not configured; notifications remain queued")
        yield
        if push_task:
            push_task.cancel()
            with suppress(asyncio.CancelledError):
                await push_task
        cache.close()

    app = FastAPI(title="Find Offer Fast", version=settings.version, lifespan=lifespan)
    app.state.settings, app.state.engine, app.state.fcm_ready = settings, engine, False
    app.state.cache = cache
    auth_requests = defaultdict(deque)

    @app.middleware("http")
    async def request_limits(request, call_next):
        length = request.headers.get("content-length", "0")
        if not length.isdigit() or int(length) > 11 * 1024 * 1024:
            return JSONResponse({"detail": "The file is too large."}, status_code=413)
        if request.url.path.startswith("/auth/"):
            # Cloudflare overwrites this header. Trust it only on the private cluster path.
            key = auth_address(request, settings.trusted_proxy_cidrs)
            if cache.client:
                try:
                    allowed = await run_in_threadpool(cache.allow_auth, key)
                except RedisError:
                    return JSONResponse({"detail": "Please try again later."}, status_code=503)
            else:
                stamp = time.monotonic()
                # Local development only. Production always uses the distributed Redis limit.
                for address in list(auth_requests):
                    if not auth_requests[address] or auth_requests[address][-1] < stamp - 60:
                        del auth_requests[address]
                queue = auth_requests[key]
                while queue and queue[0] < stamp - 60:
                    queue.popleft()
                allowed = len(queue) < 30
                if allowed:
                    queue.append(stamp)
            if not allowed:
                return JSONResponse({"detail": "Please try again in a minute."}, status_code=429)
        response = await call_next(request)
        if (request.method in {"POST", "PUT", "PATCH", "DELETE"}
                and response.status_code < 400 and not request.url.path.startswith("/auth/")):
            await run_in_threadpool(cache.invalidate)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    app.include_router(auth_router)

    @app.get("/health/live")
    def live():
        return {"status": "ok", "version": settings.version}

    @app.get("/health/ready")
    @app.get("/health")
    def health(db: Session = Depends(get_db)):
        try:
            db.execute(text("SELECT 1"))
            redis_ready = cache.ready() if cache.client else False
            if cache.client and not redis_ready:
                raise RuntimeError("Redis unavailable")
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return {"status": "ok", "version": settings.version, "database": "postgresql",
                "redis": redis_ready, "google_configured": bool(settings.google_client_id),
                "fcm_ready": app.state.fcm_ready}

    @app.get("/config")
    def config():
        return {"google_client_id": settings.google_client_id, "demo_mode": settings.demo_mode}

    if settings.demo_mode:
        @app.post("/auth/demo")
        def demo_login(body: s.DemoLogin, db: Session = Depends(get_db)):
            email = "admin@demo.invalid" if body.persona == "admin" else "anya@demo.invalid"
            user = db.scalar(select(User).where(User.email == email))
            return issue_session(db, user, 1)

    @app.get("/me")
    def me(user: User = Depends(identity)):
        return user_json(user)

    def apply_reminder(db, target, body, actor):
        target.reminder_time, target.timezone = body.reminder_time, body.timezone
        target.weekdays = body.weekdays
        target.settings_revision += 1
        target.settings_updated_by = actor.id
        audit(db, actor, "reminder_updated", target.id, reminder_time=body.reminder_time,
              timezone=body.timezone, weekdays=body.weekdays)
        commit(db)
        return user_json(target)

    @app.put("/me/reminder")
    def reminder(body: s.ReminderInput, user: User = Depends(active_user), db: Session = Depends(get_db)):
        target = db.scalar(select(User).where(User.id == user.id).with_for_update())
        return apply_reminder(db, target, body, user)

    @app.get("/members")
    def members(user: User = Depends(admin_user), db: Session = Depends(get_db)):
        query = select(User).where(User.group_id == user.group_id)
        if settings.demo_mode:
            query = query.where(User.email != settings.admin_email)
        return [user_json(member) for member in db.scalars(query.order_by(User.created_at))]

    @app.patch("/members/{user_id}")
    def member_status(user_id: UUID, body: s.MemberUpdate, user: User = Depends(admin_user),
                      db: Session = Depends(get_db)):
        target = db.scalar(select(User).where(User.id == str(user_id)).with_for_update())
        if target is None or target.group_id != user.group_id:
            raise HTTPException(404, "Member not found.")
        if target.role == "admin":
            raise HTTPException(409, "You cannot disable an administrator.")
        target.status = body.status
        audit(db, user, "membership_updated", target.id, status=body.status)
        commit(db)
        return user_json(target)

    @app.put("/members/{user_id}/reminder")
    def member_reminder(user_id: UUID, body: s.ReminderInput, user: User = Depends(admin_user),
                        db: Session = Depends(get_db)):
        target = db.scalar(select(User).where(User.id == str(user_id)).with_for_update())
        if target is None or target.group_id != user.group_id:
            raise HTTPException(404, "Member not found.")
        return apply_reminder(db, target, body, user)

    @app.get("/plans")
    def plans(user: User = Depends(active_user), db: Session = Depends(get_db)):
        query = select(Plan).where(Plan.group_id == user.group_id)
        if user.role != "admin":
            query = query.join(Assignment).where(Assignment.user_id == user.id)
        return cache.read_through(f"plans:{user.group_id}:{user.id}:{user.role}", lambda: [
            plan_json(db, plan, user) for plan in db.scalars(query.order_by(Plan.created_at))
        ])

    @app.post("/plans", status_code=201)
    def create_plan(body: s.PlanInput, user: User = Depends(admin_user), db: Session = Depends(get_db)):
        try:
            end = body.start_date.replace(year=body.start_date.year + 1) - timedelta(days=1)
        except ValueError:
            end = body.start_date.replace(year=body.start_date.year + 1, day=28)
        plan = Plan(group_id=user.group_id, title=body.title, direction=body.direction,
                    goal=body.goal, start_date=str(body.start_date), end_date=str(end), created_by=user.id)
        db.add(plan)
        db.flush()
        db.add(Assignment(plan_id=plan.id, user_id=user.id))
        audit(db, user, "plan_created", plan.id)
        commit(db)
        return plan_json(db, plan, user)

    @app.post("/plans/{plan_id}/tasks", status_code=201)
    def create_task(plan_id: UUID, body: s.TaskInput, user: User = Depends(admin_user),
                    db: Session = Depends(get_db)):
        plan = get_plan(db, str(plan_id), user)
        if body.due_date and not plan.start_date <= str(body.due_date) <= plan.end_date:
            raise HTTPException(422, "The task due date is outside the plan.")
        task = Task(plan_id=plan.id, title=body.title, description=body.description,
                    month=body.month, due_date=str(body.due_date) if body.due_date else None)
        db.add(task)
        db.flush()
        audit(db, user, "task_created", task.id)
        commit(db)
        return plan_json(db, plan, user)

    @app.put("/plans/{plan_id}/assignments")
    def assignments(plan_id: UUID, body: s.AssignmentInput, user: User = Depends(admin_user),
                    db: Session = Depends(get_db)):
        plan = get_plan(db, str(plan_id), user)
        db.scalar(select(Plan).where(Plan.id == plan.id).with_for_update())
        ids = {str(value) for value in body.user_ids}
        active = set(db.scalars(select(User.id).where(
            User.id.in_(ids), User.group_id == user.group_id, User.status == "active"
        )))
        if ids != active:
            raise HTTPException(422, "Only active group members can be assigned.")
        db.execute(delete(Assignment).where(Assignment.plan_id == plan.id))
        for member_id in ids:
            db.add(Assignment(plan_id=plan.id, user_id=member_id))
        audit(db, user, "assignments_updated", plan.id, user_ids=sorted(ids))
        commit(db)
        return plan_json(db, plan, user)

    @app.get("/review-queue")
    def review_queue(limit: int = Query(200, ge=1, le=200), offset: int = Query(0, ge=0),
                     user: User = Depends(active_user), db: Session = Depends(get_db)):
        query = select(Report).join(ReviewTarget).outerjoin(Review, and_(
            Review.report_id == Report.id, Review.reviewer_id == user.id
        )).outerjoin(Decision, Decision.report_id == Report.id).where(
            Report.group_id == user.group_id, Report.status == "published",
            ReviewTarget.user_id == user.id, Review.report_id.is_(None), Decision.report_id.is_(None),
        ).order_by(Report.published_at, Report.id).limit(limit).offset(offset)
        return cache.read_through(f"queue:{user.group_id}:{user.id}:{limit}:{offset}", lambda: [
            report_json(db, report, user) for report in db.scalars(query)
        ])

    @app.get("/reports")
    def reports(mine: bool = False, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                user: User = Depends(active_user), db: Session = Depends(get_db)):
        query = select(Report).where(Report.group_id == user.group_id, Report.status == "published")
        if mine:
            query = query.where(Report.author_id == user.id)
        return cache.read_through(
            f"reports:{user.group_id}:{user.id}:{mine}:{limit}:{offset}",
            lambda: [report_json(db, report, user) for report in db.scalars(
                query.order_by(Report.published_at.desc()).limit(limit).offset(offset)
            )],
        )

    @app.get("/reports/{report_id}")
    def read_report(report_id: UUID, user: User = Depends(active_user), db: Session = Depends(get_db)):
        return report_json(db, get_report(db, str(report_id), user), user)

    @app.post("/reports")
    def draft(body: s.ReportInput, user: User = Depends(active_user), db: Session = Depends(get_db)):
        db.scalar(select(User).where(User.id == user.id).with_for_update())
        task = db.get(Task, str(body.task_id))
        if task is None:
            raise HTTPException(404, "Task not found.")
        plan = get_plan(db, task.plan_id, user)
        if db.get(Assignment, (plan.id, user.id)) is None:
            raise HTTPException(403, "This plan is not assigned to you.")
        today = datetime.now(ZoneInfo(user.timezone)).date()
        if not plan.start_date <= str(body.learning_date) <= min(str(today), plan.end_date):
            raise HTTPException(422, "Choose a learning date within the plan and no later than today.")
        existing = db.scalar(select(Report).where(
            Report.author_id == user.id, Report.operation_id == str(body.operation_id)
        ))
        if existing:
            if existing.task_id != str(body.task_id) or existing.learning_date != str(body.learning_date):
                raise HTTPException(409, "This publication key has already been used.")
            if existing.status == "published" and existing.text != body.text:
                raise HTTPException(409, "Published reports cannot be edited.")
            if existing.status == "draft":
                existing.text, existing.minutes = body.text, body.minutes
                commit(db)
            return report_json(db, existing, user)
        report = Report(group_id=user.group_id, author_id=user.id, operation_id=str(body.operation_id),
                        task_id=str(body.task_id), learning_date=str(body.learning_date),
                        text=body.text, minutes=body.minutes)
        db.add(report)
        commit(db)
        return report_json(db, report, user)

    @app.post("/reports/{report_id}/photos")
    def upload_photo(report_id: UUID, file: UploadFile = File(...),
                     user: User = Depends(active_user), db: Session = Depends(get_db)):
        report = get_report(db, str(report_id), user, lock=True)
        if report.author_id != user.id or report.status != "draft":
            raise HTTPException(403, "You can only add photos to your own draft.")
        data = file.file.read(10 * 1024 * 1024 + 1)
        if len(data) > 10 * 1024 * 1024:
            raise HTTPException(413, "Photos must be no larger than 10 MB.")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                image = Image.open(io.BytesIO(data))
                if image.format not in {"JPEG", "PNG", "WEBP"} or image.width * image.height > 20_000_000:
                    raise ValueError("Invalid image")
                image = ImageOps.exif_transpose(image).convert("RGB")
                image.thumbnail((2000, 2000))
                result = io.BytesIO()
                image.save(result, format="JPEG", quality=85)
                data = result.getvalue()
        except (ValueError, OSError, UnidentifiedImageError, Image.DecompressionBombError,
                Image.DecompressionBombWarning) as exc:
            raise HTTPException(422, "Use a JPEG, PNG or WebP image of up to 20 megapixels.") from exc
        digest = hashlib.sha256(data).hexdigest()
        duplicate = db.scalar(select(Photo).where(Photo.report_id == report.id, Photo.digest == digest))
        if duplicate:
            return {"id": duplicate.id, "url": f"/photos/{duplicate.id}"}
        if len(list(db.scalars(select(Photo.id).where(Photo.report_id == report.id)))) >= 5:
            raise HTTPException(422, "Up to 5 photos are allowed.")
        photo = Photo(id=uid(), report_id=report.id, digest=digest, filename=f"{uid()}.jpg")
        path = settings.upload_dir / photo.filename
        path.write_bytes(data)
        db.add(photo)
        try:
            commit(db)
        except Exception:
            path.unlink(missing_ok=True)
            raise
        return {"id": photo.id, "url": f"/photos/{photo.id}"}

    @app.get("/photos/{photo_id}")
    def read_photo(photo_id: UUID, user: User = Depends(active_user), db: Session = Depends(get_db)):
        photo = db.get(Photo, str(photo_id))
        if photo is None:
            raise HTTPException(404, "Photo not found.")
        get_report(db, photo.report_id, user)
        path = settings.upload_dir / photo.filename
        if not path.is_file():
            raise HTTPException(404, "Photo not found.")
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})

    @app.post("/reports/{report_id}/publish")
    def publish(report_id: UUID, user: User = Depends(active_user), db: Session = Depends(get_db)):
        # Lock author first: concurrent reports for the same direction/day must serialize.
        db.scalar(select(User).where(User.id == user.id).with_for_update())
        report = get_report(db, str(report_id), user, lock=True)
        if report.author_id != user.id:
            raise HTTPException(403, "You can only publish your own report.")
        if report.status == "published":
            return report_json(db, report, user)
        task = db.get(Task, report.task_id)
        plan = get_plan(db, task.plan_id, user)
        if db.get(Assignment, (plan.id, user.id)) is None:
            raise HTTPException(403, "This plan is no longer assigned to you.")
        duplicate = db.scalar(select(Report.id).join(Task).join(Plan).where(
            Report.author_id == user.id, Report.learning_date == report.learning_date,
            Report.status == "published", Plan.direction == plan.direction,
        ).limit(1))
        if duplicate:
            raise HTTPException(409, "A report for this learning track has already been published for this day.")
        report.status, report.published_at = "published", now()
        for target in db.scalars(select(User).where(
            User.group_id == user.group_id, User.status == "active", User.id != user.id,
            User.google_sub.is_not(None) if not settings.demo_mode else User.email != settings.admin_email,
        )):
            db.add(ReviewTarget(report_id=report.id, user_id=target.id))
            notify(db, target.id, report.id, "new_report")
        audit(db, user, "report_published", report.id)
        commit(db)
        return report_json(db, report, user)

    @app.put("/reports/{report_id}/review")
    def review(report_id: UUID, body: s.ReviewInput, user: User = Depends(active_user),
               db: Session = Depends(get_db)):
        report = get_report(db, str(report_id), user, lock=True)
        if report.author_id == user.id:
            raise HTTPException(403, "You cannot review your own report.")
        if report.status != "published" or db.get(Decision, report.id):
            raise HTTPException(409, "Reviews are closed.")
        if db.get(ReviewTarget, (report.id, user.id)) is None:
            raise HTTPException(403, "You were not a group member when this report was published.")
        entry = db.get(Review, (report.id, user.id))
        if entry is None:
            entry = Review(report_id=report.id, reviewer_id=user.id, amount_minor=body.amount_minor)
            db.add(entry)
        entry.amount_minor, entry.comment, entry.updated_at = body.amount_minor, body.comment, now()
        audit(db, user, "review_updated", report.id, amount_minor=body.amount_minor)
        commit(db)
        return report_json(db, report, user)

    @app.post("/reports/{report_id}/decision")
    def decide(report_id: UUID, body: s.DecisionInput, user: User = Depends(admin_user),
               db: Session = Depends(get_db)):
        report = get_report(db, str(report_id), user, lock=True)
        if report.status != "published":
            raise HTTPException(409, "This report has not been published yet.")
        existing = db.get(Decision, report.id)
        if existing:
            if existing.amount_minor != body.amount_minor or existing.reason != body.reason:
                raise HTTPException(409, "The payout has already been approved.")
            return report_json(db, report, user)
        snapshot = [{"user_id": r.reviewer_id, "amount_minor": r.amount_minor, "comment": r.comment}
                    for r in db.scalars(select(Review).where(Review.report_id == report.id))]
        db.add(Decision(report_id=report.id, approved_by=user.id, amount_minor=body.amount_minor,
                        reason=body.reason, review_snapshot=snapshot, self_approved=report.author_id == user.id))
        audit(db, user, "payout_approved", report.id, amount_minor=body.amount_minor,
              self_approved=report.author_id == user.id)
        notify(db, report.author_id, report.id, "payout_approved")
        commit(db)
        return report_json(db, report, user)

    @app.post("/reports/{report_id}/transfer")
    def mark_transfer(report_id: UUID, body: s.TransferInput, user: User = Depends(admin_user),
                      db: Session = Depends(get_db)):
        report = get_report(db, str(report_id), user, lock=True)
        decision = db.get(Decision, report.id)
        if decision is None or decision.amount_minor == 0:
            raise HTTPException(409, "There is no amount to transfer.")
        if body.sent_at > now() + 300:
            raise HTTPException(422, "The transfer date cannot be in the future.")
        if db.get(Transfer, report.id) is None:
            db.add(Transfer(report_id=report.id, amount_minor=decision.amount_minor,
                            sent_by=user.id, sent_at=body.sent_at))
            audit(db, user, "transfer_marked", report.id, amount_minor=decision.amount_minor)
            notify(db, report.author_id, report.id, "transfer_sent")
            commit(db)
        return report_json(db, report, user)

    @app.post("/reports/{report_id}/receipt")
    def receipt(report_id: UUID, body: s.ReceiptInput, user: User = Depends(active_user),
                db: Session = Depends(get_db)):
        report = get_report(db, str(report_id), user, lock=True)
        transfer = db.get(Transfer, report.id)
        if report.author_id != user.id:
            raise HTTPException(403, "Only the recipient can confirm receipt.")
        if transfer is None:
            raise HTTPException(409, "The sender has not recorded the transfer yet.")
        if transfer.received_at:
            if not body.received:
                raise HTTPException(409, "Receipt has already been confirmed.")
            return report_json(db, report, user)
        transfer.received_at = now() if body.received else None
        transfer.disputed = not body.received
        audit(db, user, "receipt_confirmed" if body.received else "transfer_disputed", report.id)
        commit(db)
        return report_json(db, report, user)

    @app.get("/reports/{report_id}/history")
    def history(report_id: UUID, user: User = Depends(active_user), db: Session = Depends(get_db)):
        report = get_report(db, str(report_id), user)
        return [{"action": event.action, "actor": db.get(User, event.actor_id).name,
                 "created_at": event.created_at, "data": event.data}
                for event in db.scalars(select(AuditEvent).where(
                    AuditEvent.object_id == report.id, AuditEvent.group_id == user.group_id
                ).order_by(AuditEvent.created_at))]

    @app.put("/devices")
    def register_device(body: s.DeviceInput, user: User = Depends(active_user), db: Session = Depends(get_db)):
        db.execute(delete(Device).where(Device.token == body.token,
                                       Device.installation_id != str(body.installation_id)))
        device = db.get(Device, str(body.installation_id))
        if device is None:
            db.add(Device(installation_id=str(body.installation_id), user_id=user.id, token=body.token))
        else:
            device.user_id, device.token = user.id, body.token
        commit(db)
        return {"ok": True}

    @app.get("/notifications")
    def notifications(after: int = Query(0, ge=0), user: User = Depends(active_user),
                      db: Session = Depends(get_db)):
        return [{"id": item.id, "report_id": item.report_id, "kind": item.kind,
                 "created_at": item.created_at} for item in db.scalars(select(Notification).where(
                     Notification.user_id == user.id, Notification.created_at >= after
                 ).order_by(Notification.created_at).limit(200))]

    return app


app = create_app()
