import asyncio
import hashlib
import io
import ipaddress
import logging
import mimetypes
import re
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager, suppress
from datetime import date
from pathlib import PurePath
from typing import Literal
from uuid import UUID

from fastapi import (
    Depends,
    FastAPI,
    File,
    HTTPException,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image, ImageOps
from redis import RedisError
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from . import schemas as s
from .auth import active_user, admin_user, identity, issue_session, session_user
from .auth import router as auth_router
from .cache import Cache
from .config import Settings
from .db import commit, get_db, make_engine
from .models import (
    Attachment,
    Decision,
    Report,
    ReportMessage,
    Review,
    ReviewTarget,
    User,
    now,
    uid,
)
from .realtime import Hub
from .seed import bootstrap
from .services import (
    RATING_KINDS,
    Group,
    add_message,
    archive_json,
    attachment_json,
    audit,
    current_date,
    decisions_json,
    feed_json,
    get_report,
    last_seq,
    mark_read,
    profile_json,
    rating_json,
    report_cards,
    report_detail,
    review_queue_query,
    scale_of,
    title_of,
    unread_chats,
)

logger = logging.getLogger(__name__)
# Phone cameras produce up to 50 MP; anything larger is stored as a plain file.
Image.MAX_IMAGE_PIXELS = 60_000_000
SAFE_TYPE = re.compile(r"^[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*$")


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


def clean_name(raw: str | None) -> str:
    """A display name for an uploaded file: no folders, no control characters."""
    name = PurePath((raw or "").replace("\\", "/")).name
    name = "".join(char for char in name if char.isprintable()).strip(" .")
    return name[:200] or "file"


def as_picture(content: bytes):
    """Returns (jpeg, thumbnail) when the upload is a picture, otherwise None."""
    try:
        with Image.open(io.BytesIO(content)) as image:
            if image.format not in {"JPEG", "MPO", "PNG", "WEBP"}:
                return None
            image.draft("RGB", (2560, 2560))  # decode big JPEGs at a reduced size
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((2560, 2560))
            full = io.BytesIO()
            image.save(full, "JPEG", quality=88, optimize=True)  # re-encoding drops EXIF/GPS
            image.thumbnail((480, 480))
            small = io.BytesIO()
            image.save(small, "JPEG", quality=80, optimize=True)
            return full.getvalue(), small.getvalue()
    except Exception:
        return None


def create_app(settings: Settings | None = None, engine=None) -> FastAPI:
    settings = settings or Settings()
    engine = engine or make_engine(settings.database_url)
    cache = Cache(settings)
    hub = Hub(cache, settings.redis_url)
    upload_limit = settings.max_upload_mb * 1024 * 1024

    @asynccontextmanager
    async def lifespan(app):
        settings.upload_dir.mkdir(parents=True, exist_ok=True)
        if settings.app_env == "production":
            cache.ready()
        bootstrap(engine, settings)
        hub.loop = asyncio.get_running_loop()
        listener = asyncio.create_task(hub.listen()) if cache.client else None
        yield
        if listener:
            listener.cancel()
            with suppress(asyncio.CancelledError):
                await listener
        cache.close()

    app = FastAPI(title="Find Offer Fast", version=settings.version, lifespan=lifespan)
    app.state.settings, app.state.engine = settings, engine
    app.state.cache, app.state.hub = cache, hub
    auth_requests = defaultdict(deque)

    @app.middleware("http")
    async def request_limits(request, call_next):
        length = request.headers.get("content-length", "0")
        if not length.isdigit() or int(length) > upload_limit + 1024 * 1024:
            return JSONResponse({"detail": "Файл слишком большой."}, status_code=413)
        if request.url.path.startswith("/auth/"):
            # Cloudflare overwrites this header. Trust it only on the private cluster path.
            key = auth_address(request, settings.trusted_proxy_cidrs)
            if cache.client:
                try:
                    allowed = await run_in_threadpool(cache.allow_auth, key)
                except RedisError:
                    return JSONResponse({"detail": "Попробуй чуть позже."}, status_code=503)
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
                return JSONResponse({"detail": "Слишком часто. Попробуй через минуту."},
                                    status_code=429)
        response = await call_next(request)
        if (request.method in {"POST", "PUT", "PATCH", "DELETE"}
                and response.status_code < 400 and not request.url.path.startswith("/auth/")):
            await run_in_threadpool(cache.invalidate)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    app.include_router(auth_router)

    def emit(*messages):
        """Tell open apps what changed. Called after commit; cached reads are dropped first
        so a phone that refreshes on the event never gets the previous numbers."""
        cache.invalidate()
        for to, event in messages:
            hub.publish(to, event)

    def group_of(db: Session, user: User) -> Group:
        return Group(db, user.group_id, settings)

    # ---- service ---------------------------------------------------------------------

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
                "redis": redis_ready, "google_configured": bool(settings.google_client_id)}

    @app.get("/config")
    def config():
        return {"google_client_id": settings.google_client_id, "demo_mode": settings.demo_mode,
                "daily_max": settings.daily_max, "amount_step": settings.amount_step}

    if settings.demo_mode:
        @app.post("/auth/demo")
        def demo_login(body: s.DemoLogin, db: Session = Depends(get_db)):
            user = db.scalar(select(User).where(User.email == f"{body.persona}@demo.invalid"))
            return issue_session(db, user, settings)

    # ---- people ----------------------------------------------------------------------

    @app.get("/me")
    def me(user: User = Depends(identity), db: Session = Depends(get_db)):
        return group_of(db, user).full(user)

    @app.put("/me/reminder")
    def reminder(body: s.ReminderInput, user: User = Depends(active_user),
                 db: Session = Depends(get_db)):
        target = db.scalar(select(User).where(User.id == user.id).with_for_update())
        target.reminder_time, target.timezone = body.reminder_time, body.timezone
        target.weekdays = body.weekdays
        target.settings_revision += 1
        target.settings_updated_by = user.id
        audit(db, user, "reminder_updated", target.id, reminder_time=body.reminder_time,
              timezone=body.timezone, weekdays=body.weekdays)
        commit(db)
        return group_of(db, target).full(target)

    @app.get("/members")
    def members(user: User = Depends(admin_user), db: Session = Depends(get_db)):
        group = group_of(db, user)
        people = list(group.users.values())
        return {
            "pending": [group.full(p) for p in people if p.status == "pending"],
            "members": [group.full(p) for p in sorted(
                (p for p in people if p.status != "pending"),
                key=lambda p: (p.role != "admin", p.created_at, p.id))],
        }

    @app.patch("/members/{user_id}")
    def member_status(user_id: UUID, body: s.MemberUpdate, user: User = Depends(admin_user),
                      db: Session = Depends(get_db)):
        target = db.scalar(select(User).where(User.id == str(user_id)).with_for_update())
        if target is None or target.group_id != user.group_id:
            raise HTTPException(404, "Участник не найден.")
        if target.role == "admin":
            raise HTTPException(409, "Администратора выключить нельзя.")
        target.status = body.status
        audit(db, user, "membership_updated", target.id, status=body.status)
        commit(db)
        group = group_of(db, user)
        emit(([target.id], {"type": "access", "status": body.status}),
             ([p for p in group.active_ids() if p != target.id], {"type": "refresh"}))
        return group.full(target)

    @app.get("/users/{user_id}/profile")
    def profile(user_id: UUID, user: User = Depends(active_user), db: Session = Depends(get_db)):
        group = group_of(db, user)
        target = group.users.get(str(user_id))
        if target is None or target.status == "pending":
            raise HTTPException(404, "Участник не найден.")
        return profile_json(db, group, user, target)

    # ---- reading ---------------------------------------------------------------------

    @app.get("/feed")
    def feed(user: User = Depends(active_user), db: Session = Depends(get_db)):
        return feed_json(db, group_of(db, user), user)

    @app.get("/review-queue")
    def review_queue(user: User = Depends(active_user), db: Session = Depends(get_db)):
        reports = list(db.scalars(review_queue_query(user).limit(50)))
        return report_cards(db, group_of(db, user), reports, user, detail=True)

    @app.get("/rating")
    def rating(period: Literal["week", "month", "all"] = "month",
               user: User = Depends(active_user), db: Session = Depends(get_db)):
        key = f"rating:{user.id}:{period}:{current_date(settings)}"
        return cache.read_through(key, lambda: rating_json(db, group_of(db, user), user, period))

    @app.get("/decisions")
    def decisions(user: User = Depends(admin_user), db: Session = Depends(get_db)):
        return decisions_json(db, group_of(db, user), user)

    @app.get("/reports")
    def older_reports(scope: Literal["mine", "group"] = "mine", before: date | None = None,
                      user: User = Depends(active_user), db: Session = Depends(get_db)):
        """What the feed no longer shows, two weeks at a time; `next` is the next `before`."""
        return archive_json(db, group_of(db, user), user, scope, before)

    @app.get("/reports/{report_id}")
    def read_report(report_id: UUID, user: User = Depends(active_user),
                    db: Session = Depends(get_db)):
        return report_detail(db, group_of(db, user), get_report(db, str(report_id), user), user)

    # ---- writing a report ------------------------------------------------------------

    def remove_files(items):
        for item in items:
            for name in (item.filename, item.thumb):
                if name:
                    (settings.upload_dir / name).unlink(missing_ok=True)

    def published_on(db: Session, author_id: str, day: str, except_id: str = ""):
        return db.scalar(select(Report.id).where(
            Report.author_id == author_id, Report.learning_date == day,
            Report.status == "published", Report.id != except_id))

    @app.post("/reports")
    def draft(body: s.ReportInput, user: User = Depends(active_user),
              db: Session = Depends(get_db)):
        """Creates or updates today's draft. A retry with the same operation_id is safe."""
        # Serialize one person's writes; two phones cannot create two reports for a day.
        db.execute(select(User.id).where(User.id == user.id).with_for_update())
        today = current_date(settings).isoformat()
        operation_id = str(body.operation_id)
        report = db.scalar(select(Report).where(
            Report.author_id == user.id, Report.operation_id == operation_id))
        stale = []
        if report is not None and report.status == "published":
            return report_detail(db, group_of(db, user), report, user)
        if report is None:
            if published_on(db, user.id, today):
                raise HTTPException(409, "Отчёт за сегодня уже отправлен.")
            report = db.scalar(select(Report).where(
                Report.author_id == user.id, Report.status == "draft").with_for_update())
            if report is None:
                report = Report(group_id=user.group_id, author_id=user.id, text=body.text,
                                operation_id=operation_id, learning_date=today)
                db.add(report)
            else:
                # A new attempt starts clean: files from an abandoned draft do not leak in.
                stale = list(db.scalars(select(Attachment).where(
                    Attachment.report_id == report.id)))
                for item in stale:
                    db.delete(item)
                report.operation_id = operation_id
        report.text, report.minutes, report.learning_date = body.text, body.minutes, today
        commit(db)
        remove_files(stale)
        return report_detail(db, group_of(db, user), report, user)

    def own_editable(db: Session, report_id: UUID, user: User) -> Report:
        """The author's draft, or a sent report whose result is not final yet."""
        report = get_report(db, str(report_id), user, lock=True)
        if report.author_id != user.id:
            raise HTTPException(403, "Это не твой отчёт.")
        if report.status != "draft":
            card = report_detail(db, group_of(db, user), report, user)
            if not card["can_edit"]:
                raise HTTPException(409, "Итог уже подведён — отчёт больше нельзя менять.")
        return report

    def edited(db: Session, report: Report, user: User):
        """Marks a sent report as changed and, after the commit, tells the group to look again."""
        if report.status != "published":
            return lambda: None
        report.edited_at = now()
        audit(db, user, "report_edited", report.id)
        readers = group_of(db, user).active_ids()
        return lambda: emit((readers, {"type": "refresh"}))

    @app.patch("/reports/{report_id}")
    def edit_report(report_id: UUID, body: s.ReportEdit, user: User = Depends(active_user),
                    db: Session = Depends(get_db)):
        report = own_editable(db, report_id, user)
        if report.status != "published":
            raise HTTPException(409, "Отчёт ещё не отправлен.")
        tell = lambda: None  # noqa: E731
        if (report.text, report.minutes) != (body.text, body.minutes):
            report.text, report.minutes = body.text, body.minutes
            tell = edited(db, report, user)
        commit(db)
        tell()
        return report_detail(db, group_of(db, user), report, user)

    @app.post("/reports/{report_id}/attachments")
    def upload(report_id: UUID, file: UploadFile = File(...), user: User = Depends(active_user),
               db: Session = Depends(get_db)):
        report = own_editable(db, report_id, user)
        content = file.file.read(upload_limit + 1)
        if len(content) > upload_limit:
            raise HTTPException(413, f"Файл больше {settings.max_upload_mb} МБ.")
        if not content:
            raise HTTPException(422, "Файл пустой.")
        digest = hashlib.sha256(content).hexdigest()
        existing = list(db.scalars(select(Attachment).where(Attachment.report_id == report.id)))
        for item in existing:
            if item.digest == digest:  # the same file sent twice after a network retry
                return attachment_json(item)
        if len(existing) >= settings.max_attachments:
            raise HTTPException(409, f"Не больше {settings.max_attachments} вложений.")
        name, key = clean_name(file.filename), uid()
        position = max((item.position for item in existing), default=-1) + 1
        picture = as_picture(content)
        if picture:
            full, small = picture
            filename, thumb = f"{key}.jpg", f"{key}.thumb.jpg"
            (settings.upload_dir / filename).write_bytes(full)
            (settings.upload_dir / thumb).write_bytes(small)
            item = Attachment(id=key, report_id=report.id, kind="image", size=len(full),
                              name=str(PurePath(name).with_suffix(".jpg")),
                              content_type="image/jpeg", digest=digest, filename=filename,
                              thumb=thumb, position=position)
        else:
            declared = (file.content_type or "").split(";")[0].strip().lower()
            guessed = mimetypes.guess_type(name)[0]
            content_type = guessed or (declared if SAFE_TYPE.match(declared) else "")
            filename = f"{key}.bin"
            (settings.upload_dir / filename).write_bytes(content)
            item = Attachment(id=key, report_id=report.id, kind="file", size=len(content),
                              name=name, content_type=content_type or "application/octet-stream",
                              digest=digest, filename=filename, position=position)
        db.add(item)
        tell = edited(db, report, user)
        try:
            commit(db)
        except HTTPException:
            remove_files([item])
            raise
        tell()
        return attachment_json(item)

    @app.delete("/attachments/{attachment_id}", status_code=204)
    def delete_attachment(attachment_id: UUID, user: User = Depends(active_user),
                          db: Session = Depends(get_db)):
        item = db.get(Attachment, str(attachment_id))
        if item is None:
            return Response(status_code=204)
        report = own_editable(db, UUID(item.report_id), user)
        db.delete(item)
        tell = edited(db, report, user)
        commit(db)
        remove_files([item])
        tell()
        return Response(status_code=204)

    @app.get("/attachments/{attachment_id}")
    def read_attachment(attachment_id: UUID, thumb: bool = False,
                        user: User = Depends(active_user), db: Session = Depends(get_db)):
        item = db.get(Attachment, str(attachment_id))
        if item is None:
            raise HTTPException(404, "Файл не найден.")
        get_report(db, item.report_id, user)  # drafts are visible to their author only
        path = settings.upload_dir / (item.thumb if thumb and item.thumb else item.filename)
        if not path.is_file():
            raise HTTPException(404, "Файл не найден.")
        picture = item.kind == "image"
        return FileResponse(
            path, media_type="image/jpeg" if picture else item.content_type, filename=item.name,
            content_disposition_type="inline" if picture else "attachment")

    @app.post("/reports/{report_id}/publish")
    def publish(report_id: UUID, user: User = Depends(active_user),
                db: Session = Depends(get_db)):
        db.execute(select(User.id).where(User.id == user.id).with_for_update())
        report = get_report(db, str(report_id), user, lock=True)
        if report.author_id != user.id:
            raise HTTPException(403, "Это не твой отчёт.")
        group = group_of(db, user)
        if report.status == "published":
            return report_detail(db, group, report, user)
        today = current_date(settings).isoformat()
        if published_on(db, user.id, today, except_id=report.id):
            raise HTTPException(409, "Отчёт за сегодня уже отправлен.")
        report.status, report.published_at, report.learning_date = "published", now(), today
        report.scale = scale_of(user)
        reviewers = [member for member in group.active_ids() if member != user.id]
        for member in reviewers:
            db.add(ReviewTarget(report_id=report.id, user_id=member))
        audit(db, user, "report_published", report.id, reviewers=reviewers)
        commit(db)
        emit((reviewers, {"type": "new_report", "report_id": report.id,
                          "author_name": group.brief(user.id)["short_name"]}),
             ([user.id], {"type": "refresh"}))
        return report_detail(db, group, report, user)

    # ---- rating a report -------------------------------------------------------------

    def check_amount(value: int):
        if value > settings.daily_max or value % settings.amount_step:
            raise HTTPException(
                422, f"Сумма — от 0 до {settings.daily_max} ₴ с шагом {settings.amount_step}.")

    @app.put("/reports/{report_id}/review")
    def review(report_id: UUID, body: s.ReviewInput, user: User = Depends(active_user),
               db: Session = Depends(get_db)):
        report = get_report(db, str(report_id), user, lock=True)
        if report.status != "published":
            raise HTTPException(409, "Отчёт ещё не отправлен.")
        if report.author_id == user.id:
            raise HTTPException(403, "Свой отчёт оценивать нельзя.")
        if db.get(ReviewTarget, (report.id, user.id)) is None:
            raise HTTPException(403, "Этот отчёт отправили до того, как ты вошёл в группу.")
        if db.get(Decision, report.id):
            raise HTTPException(409, "Оценки закрыты: решение уже принято.")
        if report.scale == "money":
            check_amount(body.value)
        elif body.value > 10:
            raise HTTPException(422, "Оценка — от 0 до 10.")
        item = db.get(Review, (report.id, user.id))
        line = None
        if item is None:
            item = Review(report_id=report.id, reviewer_id=user.id, value=body.value,
                          comment=body.comment)
            db.add(item)
            # What is said with a rating goes into the report's chat, for everyone to answer.
            if body.comment:
                line = add_message(db, report.id, user, kind="rating", body=body.comment,
                                   new=body.value)
        else:
            note = body.comment if body.comment != item.comment else ""
            if body.value != item.value:
                line = add_message(db, report.id, user, kind="change", body=note,
                                   old=item.value, new=body.value)
            elif note:
                line = add_message(db, report.id, user, kind="rating", body=note,
                                   new=body.value)
            item.value = body.value
            if body.comment:  # changing the number alone does not erase what was said
                item.comment = body.comment
        item.updated_at = now()
        audit(db, user, "review_saved", report.id, value=body.value)
        commit(db)
        group = group_of(db, user)
        events = [(group.active_ids(), {"type": "review", "report_id": report.id})]
        if line is not None:
            events.append(message_event(db, group, report, line))
        emit(*events)
        return report_detail(db, group, report, user)

    # ---- the chat under a report -----------------------------------------------------

    def message_event(db: Session, group: Group, report: Report, line: ReportMessage):
        """For everyone who may read the line: enough to show a banner without asking again."""
        readers = group.active_ids()
        if line.kind in RATING_KINDS:
            # Whoever still has to rate does not learn other people's numbers from a banner.
            rated = set(db.scalars(select(Review.reviewer_id).where(
                Review.report_id == report.id)))
            asked = set(db.scalars(select(ReviewTarget.user_id).where(
                ReviewTarget.report_id == report.id)))
            readers = [member for member in readers
                       if member == report.author_id or member in rated
                       or member not in asked or group.users[member].role == "admin"]
        return (readers, {
            "type": "message", "report_id": report.id, "message_id": line.id, "seq": line.seq,
            "kind": line.kind, "text": line.text, "old_value": line.old_value,
            "new_value": line.new_value, "from": group.brief(line.author_id),
            "scale": report.scale, "title": title_of(report.text),
            "report_author": group.brief(report.author_id)})

    def published_report(db: Session, report_id: UUID, user: User, lock: bool = False):
        report = get_report(db, str(report_id), user, lock=lock)
        if report.status != "published":
            raise HTTPException(409, "Отчёт ещё не отправлен.")
        return report

    @app.get("/chats")
    def chats(user: User = Depends(active_user), db: Session = Depends(get_db)):
        return unread_chats(db, group_of(db, user), user)

    @app.post("/reports/{report_id}/messages")
    def write_message(report_id: UUID, body: s.MessageInput,
                      user: User = Depends(active_user), db: Session = Depends(get_db)):
        report = published_report(db, report_id, user, lock=True)
        group = group_of(db, user)
        sent = db.scalar(select(ReportMessage.id).where(
            ReportMessage.author_id == user.id,
            ReportMessage.operation_id == str(body.operation_id)))
        if sent is None:  # a retry with the same operation_id writes nothing twice
            line = add_message(db, report.id, user, body=body.text,
                               operation_id=str(body.operation_id))
            commit(db)
            emit(message_event(db, group, report, line))
        return report_detail(db, group, report, user)

    @app.post("/reports/{report_id}/read", status_code=204)
    def read_mark(report_id: UUID, user: User = Depends(active_user),
                  db: Session = Depends(get_db)):
        report = published_report(db, report_id, user)
        if mark_read(db, report.id, user.id, last_seq(db, report.id)):
            commit(db)
            hub.publish([user.id], {"type": "refresh"})  # the person's other screens catch up
        return Response(status_code=204)

    @app.post("/reports/{report_id}/decision")
    def decide(report_id: UUID, body: s.DecisionInput, user: User = Depends(admin_user),
               db: Session = Depends(get_db)):
        report = get_report(db, str(report_id), user, lock=True)
        if report.status != "published":
            raise HTTPException(409, "Отчёт ещё не отправлен.")
        if report.scale != "money":
            raise HTTPException(409, "За этот отчёт деньги не платятся — только баллы.")
        check_amount(body.amount)
        group = group_of(db, user)
        existing = db.get(Decision, report.id)
        if existing is not None and existing.amount == body.amount:
            return report_detail(db, group, report, user)  # a repeated tap is harmless
        if existing is None:
            reviews = list(db.scalars(select(Review).where(Review.report_id == report.id)))
            snapshot = [{"reviewer_id": item.reviewer_id, "value": item.value,
                         "comment": item.comment} for item in reviews]
            db.add(Decision(report_id=report.id, approved_by=user.id, amount=body.amount,
                            reason=body.comment, review_snapshot=snapshot))
            # The final sum is part of the report's chat too: it can be discussed there.
            line = add_message(db, report.id, user, kind="decision", body=body.comment,
                               new=body.amount)
            audit(db, user, "decision_made", report.id, amount=body.amount)
        else:
            # The admin thought again: the chat keeps both sums, the report shows the new one.
            line = add_message(db, report.id, user, kind="decision", body=body.comment,
                               old=existing.amount, new=body.amount)
            audit(db, user, "decision_changed", report.id, amount=body.amount,
                  was=existing.amount)
            existing.amount, existing.approved_by = body.amount, user.id
            if body.comment:  # changing the sum alone does not erase what was said
                existing.reason = body.comment
        commit(db)
        emit(([report.author_id], {"type": "decision", "report_id": report.id,
                                   "amount": body.amount}),
             ([member for member in group.active_ids() if member != report.author_id],
              {"type": "refresh"}),
             message_event(db, group, report, line))
        return report_detail(db, group, report, user)

    # ---- live events -----------------------------------------------------------------

    def socket_identity(token: str):
        with Session(engine) as db:
            user = session_user(db, token, settings.session_days * 86400)
            if user is None or user.status == "disabled":
                return None
            return user.id

    @app.websocket("/ws")
    async def events(websocket: WebSocket):
        scheme, _, token = websocket.headers.get("authorization", "").partition(" ")
        user_id = None
        if scheme.lower() == "bearer" and token:
            user_id = await run_in_threadpool(socket_identity, token.strip())
        if user_id is None:
            await websocket.close(code=4401)
            return
        await websocket.accept()
        queue = hub.join(user_id)

        async def pump():
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=25)
                except TimeoutError:
                    # Quiet moment: keep proxies from closing the socket, and drop people
                    # who signed out or were switched off.
                    if await run_in_threadpool(socket_identity, token.strip()) is None:
                        await websocket.close(code=4401)
                        return
                    event = {"type": "ping"}
                await websocket.send_json(event)

        sender = asyncio.create_task(pump())
        try:
            while not sender.done():
                await websocket.receive_text()  # clients only listen; this notices a hang-up
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            sender.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await sender
            hub.leave(user_id, queue)

    return app


app = create_app()
