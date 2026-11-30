from decimal import ROUND_HALF_UP, Decimal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    Assignment,
    AuditEvent,
    Decision,
    Notification,
    Photo,
    Plan,
    Report,
    Review,
    ReviewTarget,
    Task,
    Transfer,
    User,
)


def audit(db: Session, actor: User, action: str, object_id: str, **data):
    db.add(AuditEvent(group_id=actor.group_id, actor_id=actor.id, action=action,
                      object_id=object_id, data=data))


def notify(db: Session, user_id: str, report_id: str, kind: str):
    key = f"{kind}:{report_id}"
    if db.scalar(select(Notification).where(
        Notification.user_id == user_id, Notification.event_key == key
    )) is None:
        db.add(Notification(user_id=user_id, report_id=report_id, kind=kind, event_key=key))


def get_report(db: Session, report_id: str, user: User, lock: bool = False) -> Report:
    query = select(Report).where(Report.id == report_id, Report.group_id == user.group_id)
    if lock:
        query = query.with_for_update()
    report = db.scalar(query)
    if report is None or (report.status != "published" and report.author_id != user.id):
        raise HTTPException(404, "Report not found.")
    return report


def get_plan(db: Session, plan_id: str, user: User) -> Plan:
    plan = db.get(Plan, plan_id)
    if plan is None or plan.group_id != user.group_id:
        raise HTTPException(404, "Plan not found.")
    if user.role != "admin" and db.get(Assignment, (plan_id, user.id)) is None:
        raise HTTPException(404, "Plan not found.")
    return plan


def plan_json(db: Session, plan: Plan, user: User) -> dict:
    completed = set(db.scalars(select(Report.task_id).where(
        Report.author_id == user.id, Report.status == "published"
    )))
    tasks = db.scalars(select(Task).where(Task.plan_id == plan.id).order_by(
        Task.month, Task.due_date, Task.id
    )).all()
    return {
        "id": plan.id, "title": plan.title, "direction": plan.direction, "goal": plan.goal,
        "start_date": plan.start_date, "end_date": plan.end_date,
        "assigned_user_ids": list(db.scalars(select(Assignment.user_id).where(
            Assignment.plan_id == plan.id
        ))),
        "tasks": [{"id": t.id, "title": t.title, "description": t.description,
                   "month": t.month, "due_date": t.due_date, "completed": t.id in completed}
                  for t in tasks],
    }


def report_json(db: Session, report: Report, viewer: User) -> dict:
    author = db.get(User, report.author_id)
    task = db.get(Task, report.task_id)
    plan = db.get(Plan, task.plan_id)
    reviews = list(db.scalars(select(Review).where(Review.report_id == report.id)))
    review_data = [{"reviewer_id": r.reviewer_id, "name": db.get(User, r.reviewer_id).name,
                    "amount_minor": r.amount_minor, "comment": r.comment} for r in reviews]
    voters = {r.reviewer_id for r in reviews}
    targets = list(db.scalars(select(ReviewTarget.user_id).where(
        ReviewTarget.report_id == report.id
    )))
    expected = sum(db.get(User, target).status == "active" or target in voters for target in targets)
    average = None
    if reviews:
        average = int((Decimal(sum(r.amount_minor for r in reviews)) / len(reviews)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        ))
    decision = db.get(Decision, report.id)
    transfer = db.get(Transfer, report.id) if decision else None
    payment_status = "awaiting_decision"
    if decision:
        payment_status = "no_payment" if decision.amount_minor == 0 else "approved"
    if transfer:
        payment_status = "received" if transfer.received_at else (
            "disputed" if transfer.disputed else "sent"
        )
    return {
        "id": report.id, "author_id": report.author_id, "author_name": author.name,
        "task_id": task.id, "task_title": task.title, "direction": plan.direction,
        "learning_date": report.learning_date, "text": report.text, "minutes": report.minutes,
        "status": report.status, "published_at": report.published_at,
        "photos": [{"id": p.id, "url": f"/photos/{p.id}"} for p in db.scalars(
            select(Photo).where(Photo.report_id == report.id)
        )],
        "reviews": review_data, "average_minor": average, "expected_reviews": expected,
        "my_review": next((r for r in review_data if r["reviewer_id"] == viewer.id), None),
        "can_review": viewer.id in targets and viewer.id != report.author_id
        and decision is None and report.status == "published",
        "decision": None if decision is None else {
            "amount_minor": decision.amount_minor, "reason": decision.reason,
            "approved_by": decision.approved_by, "self_approved": decision.self_approved,
            "created_at": decision.created_at,
        },
        "payment_status": payment_status,
        "transfer": None if transfer is None else {
            "amount_minor": transfer.amount_minor, "sent_at": transfer.sent_at,
            "received_at": transfer.received_at, "disputed": transfer.disputed,
        },
    }
