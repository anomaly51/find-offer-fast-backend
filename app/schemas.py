from datetime import date
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class GoogleLogin(Input):
    id_token: str = Field(min_length=1, max_length=8192)
    nonce: str = Field(min_length=20, max_length=200)


class DemoLogin(Input):
    persona: Literal["admin", "vanya", "ira", "oleg", "max"] = "admin"


class ReminderInput(Input):
    reminder_time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    timezone: str = "Europe/Kyiv"
    weekdays: list[int] = Field(min_length=0, max_length=7)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("Unknown timezone") from exc
        return value

    @field_validator("weekdays")
    @classmethod
    def valid_days(cls, value):
        if len(set(value)) != len(value) or any(day not in range(7) for day in value):
            raise ValueError("Weekdays must be unique values from 0 to 6")
        return sorted(value)


class MemberUpdate(Input):
    status: Literal["active", "disabled"]


class ReportInput(Input):
    operation_id: UUID
    text: str = Field(min_length=1, max_length=10000)
    minutes: int | None = Field(default=None, ge=1, le=1440)
    # A missed study day this report is written for, late; today when absent.
    day: date | None = None


class PlanInput(Input):
    title: str = Field(min_length=1, max_length=120)
    goal: str = Field(default="", max_length=300)
    start_date: date
    # How to fill a plan that is still empty: the ready DevOps road, or someone else's plan.
    template: Literal["devops", "frontend", "qa", "python"] | None = None
    copy_from: UUID | None = None


class StageInput(Input):
    title: str = Field(min_length=1, max_length=120)


class StageEdit(Input):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    move: Literal[-1, 1] | None = None


class TopicInput(Input):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=5000)
    task: str = Field(default="", max_length=5000)
    links: list[str] = Field(default_factory=list, max_length=10)
    days: int = Field(default=1, ge=1, le=60)


class TopicEdit(Input):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    body: str | None = Field(default=None, max_length=5000)
    task: str | None = Field(default=None, max_length=5000)
    links: list[str] | None = Field(default=None, max_length=10)
    days: int | None = Field(default=None, ge=1, le=60)
    skipped: bool | None = None
    move: Literal[-1, 1] | None = None
    stage_id: UUID | None = None


class PauseInput(Input):
    day: date
    days: int = Field(ge=1, le=120)
    reason: str = Field(default="", max_length=200)


class ExcuseInput(Input):
    day: date
    reason: str = Field(min_length=1, max_length=300)


class ExcuseDecision(Input):
    approve: bool


class PayoutInput(Input):
    user_id: UUID
    # The days being paid for: a whole month's worth, a week, or the ones picked by hand.
    days: list[date] = Field(min_length=1, max_length=366)


class ReportEdit(Input):
    text: str = Field(min_length=1, max_length=10000)
    minutes: int | None = Field(default=None, ge=1, le=1440)


class ReviewInput(Input):
    # The range depends on the report: hryvnias for friends, points 0..10 for the admin.
    value: int = Field(ge=0, le=100000, strict=True)
    comment: str = Field(default="", max_length=1000)


class MessageInput(Input):
    operation_id: UUID
    text: str = Field(min_length=1, max_length=2000)


class DecisionInput(Input):
    amount: int = Field(ge=0, le=100000, strict=True)
    comment: str = Field(default="", max_length=1000)


class AssistantMessage(Input):
    role: Literal["user", "assistant"]
    text: str = Field(min_length=1, max_length=6000)


class AssistantRequest(Input):
    messages: list[AssistantMessage] = Field(min_length=1, max_length=24)
    # Where the person is in the app, in a few words: the open screen, the report in front of them.
    context: dict[str, str] = Field(default_factory=dict, max_length=8)
