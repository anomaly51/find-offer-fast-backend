import time
import uuid

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def uid() -> str:
    return str(uuid.uuid4())


def now() -> int:
    return int(time.time())


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    google_sub: Mapped[str | None] = mapped_column(String(255), unique=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    group_id: Mapped[int] = mapped_column(default=1, index=True)
    role: Mapped[str] = mapped_column(String(20), default="member")
    status: Mapped[str] = mapped_column(String(20), default="pending")
    reminder_time: Mapped[str] = mapped_column(String(5), default="20:00")
    timezone: Mapped[str] = mapped_column(String(80), default="Europe/Kyiv")
    weekdays: Mapped[list] = mapped_column(JSON, default=lambda: [0, 1, 2, 3, 4])
    settings_revision: Mapped[int] = mapped_column(default=1)
    settings_updated_by: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[int] = mapped_column(BigInteger, default=now)


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    expires_at: Mapped[int] = mapped_column(BigInteger)


class AuthChallenge(Base):
    __tablename__ = "auth_challenges"
    nonce_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[int] = mapped_column(BigInteger)


class Report(Base):
    __tablename__ = "reports"
    __table_args__ = (UniqueConstraint("author_id", "operation_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    group_id: Mapped[int] = mapped_column(default=1, index=True)
    author_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    operation_id: Mapped[str] = mapped_column(String(36))
    learning_date: Mapped[str] = mapped_column(String(10), index=True)
    text: Mapped[str] = mapped_column(Text)
    minutes: Mapped[int | None] = mapped_column(Integer)
    # "money": friends are paid 0..daily_max per day; "score": the admin gets 0..10 points.
    scale: Mapped[str] = mapped_column(String(10), default="money", server_default="money")
    status: Mapped[str] = mapped_column(String(20), default="draft")
    created_at: Mapped[int] = mapped_column(BigInteger, default=now)
    published_at: Mapped[int | None] = mapped_column(BigInteger)
    # Set when the author changes a report the group has already seen.
    edited_at: Mapped[int | None] = mapped_column(BigInteger)
    # Written after its day was over, for a study day that had been missed.
    late: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # The plan topic the day was about, as the plan stood when the report was sent.
    topic_id: Mapped[str | None] = mapped_column(String(36))
    topic_title: Mapped[str | None] = mapped_column(String(200))


class Attachment(Base):
    __tablename__ = "attachments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    report_id: Mapped[str] = mapped_column(ForeignKey("reports.id"), index=True)
    kind: Mapped[str] = mapped_column(String(10))  # image | file
    name: Mapped[str] = mapped_column(String(200))
    content_type: Mapped[str] = mapped_column(String(120))
    size: Mapped[int] = mapped_column(Integer)
    digest: Mapped[str] = mapped_column(String(64))
    filename: Mapped[str] = mapped_column(String(80))
    thumb: Mapped[str | None] = mapped_column(String(80))
    position: Mapped[int] = mapped_column(Integer, default=0)  # order the author attached them
    created_at: Mapped[int] = mapped_column(BigInteger, default=now)


class ReviewTarget(Base):
    __tablename__ = "review_targets"
    report_id: Mapped[str] = mapped_column(ForeignKey("reports.id"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)


class Review(Base):
    __tablename__ = "reviews"
    report_id: Mapped[str] = mapped_column(ForeignKey("reports.id"), primary_key=True)
    reviewer_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    # Hryvnias for "money" reports, points 0..10 for "score" reports.
    value: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    comment: Mapped[str] = mapped_column(String(1000), default="")
    updated_at: Mapped[int] = mapped_column(BigInteger, default=now)


class ReportMessage(Base):
    """A line in the chat under a report. The whole group reads and writes it.
    kind: "text" is a plain message; "rating" is what was said together with a rating
    (new_value is that rating); "change" records a changed rating; "decision" the final sum."""
    __tablename__ = "report_messages"
    __table_args__ = (UniqueConstraint("author_id", "operation_id"),
                      UniqueConstraint("report_id", "seq"))
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    report_id: Mapped[str] = mapped_column(ForeignKey("reports.id"), index=True)
    author_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    operation_id: Mapped[str] = mapped_column(String(36), default=uid)
    seq: Mapped[int] = mapped_column(Integer)  # order inside the chat, from 1
    kind: Mapped[str] = mapped_column(String(10), default="text")
    text: Mapped[str] = mapped_column(String(2000), default="")
    old_value: Mapped[int | None] = mapped_column(Integer)
    new_value: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[int] = mapped_column(BigInteger, default=now)


class ChatRead(Base):
    """How far a person has read the chat under a report."""
    __tablename__ = "chat_reads"
    report_id: Mapped[str] = mapped_column(ForeignKey("reports.id"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)


class Decision(Base):
    __tablename__ = "decisions"
    report_id: Mapped[str] = mapped_column(ForeignKey("reports.id"), primary_key=True)
    approved_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    amount: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # hryvnias
    reason: Mapped[str] = mapped_column(String(1000), default="")
    review_snapshot: Mapped[list] = mapped_column(JSON)
    self_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[int] = mapped_column(BigInteger, default=now)
    # How much of the amount the admin has already handed over, and when.
    paid: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    paid_at: Mapped[int | None] = mapped_column(BigInteger)


class Payout(Base):
    """A record of money handed over: for which days, how much. The days' decisions hold the state."""
    __tablename__ = "payouts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    group_id: Mapped[int] = mapped_column(default=1, index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    month: Mapped[str | None] = mapped_column(String(7))  # unused since payouts go by days
    days: Mapped[list | None] = mapped_column(JSON)
    # decision id -> the sum this payout covered; what is taken back when the payout is undone
    parts: Mapped[dict | None] = mapped_column(JSON)
    amount: Mapped[int] = mapped_column(Integer)
    paid_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[int] = mapped_column(BigInteger, default=now)


class Excuse(Base):
    """A missed study day its owner asks not to count; the admin says yes or no."""
    __tablename__ = "excuses"
    __table_args__ = (UniqueConstraint("user_id", "day"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    group_id: Mapped[int] = mapped_column(default=1, index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    day: Mapped[str] = mapped_column(String(10))
    reason: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(10), default="pending")  # approved, rejected
    decided_by: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[int] = mapped_column(BigInteger, default=now)


class Plan(Base):
    """One person's road to the job: stages of topics. Dates are worked out, never stored."""
    __tablename__ = "study_plans"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    group_id: Mapped[int] = mapped_column(default=1, index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), unique=True)
    title: Mapped[str] = mapped_column(String(120))
    goal: Mapped[str] = mapped_column(String(300), default="")
    start_date: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[int] = mapped_column(BigInteger, default=now)


class PlanStage(Base):
    __tablename__ = "plan_stages"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    plan_id: Mapped[str] = mapped_column(ForeignKey("study_plans.id"), index=True)
    title: Mapped[str] = mapped_column(String(120))
    position: Mapped[int] = mapped_column(Integer, default=0)


class PlanTopic(Base):
    __tablename__ = "plan_topics"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    plan_id: Mapped[str] = mapped_column(ForeignKey("study_plans.id"), index=True)
    stage_id: Mapped[str] = mapped_column(ForeignKey("plan_stages.id"), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text, default="")   # what to learn
    task: Mapped[str] = mapped_column(Text, default="")   # what to do to prove it
    links: Mapped[list] = mapped_column(JSON, default=list)
    days: Mapped[int] = mapped_column(Integer, default=1)  # study days the topic takes
    skipped: Mapped[bool] = mapped_column(Boolean, default=False)


class PlanPause(Base):
    """Study days the admin takes out of a plan ahead of time: a holiday, an exam week."""
    __tablename__ = "plan_pauses"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    plan_id: Mapped[str] = mapped_column(ForeignKey("study_plans.id"), index=True)
    day: Mapped[str] = mapped_column(String(10))
    days: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(200), default="")


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    group_id: Mapped[int] = mapped_column(default=1, index=True)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(60))
    object_id: Mapped[str] = mapped_column(String(36))
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[int] = mapped_column(BigInteger, default=now)


class Device(Base):
    __tablename__ = "devices"
    installation_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    token: Mapped[str] = mapped_column(String(4096), unique=True)


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (UniqueConstraint("user_id", "event_key"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    event_key: Mapped[str] = mapped_column(String(120))
    report_id: Mapped[str] = mapped_column(ForeignKey("reports.id"))
    kind: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[int] = mapped_column(BigInteger, default=now)
    sent: Mapped[bool] = mapped_column(Boolean, default=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt: Mapped[int] = mapped_column(BigInteger, default=0)
