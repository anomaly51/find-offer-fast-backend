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
    persona: Literal["admin", "student"] = "admin"


class ReminderInput(Input):
    reminder_time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    timezone: str = "Europe/Kyiv"
    weekdays: list[int] = Field(min_length=0, max_length=7)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value):
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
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


class PlanInput(Input):
    title: str = Field(min_length=1, max_length=120)
    direction: str = Field(min_length=1, max_length=80)
    goal: str = Field(default="", max_length=3000)
    start_date: date


class TaskInput(Input):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=5000)
    month: int = Field(ge=1, le=12)
    due_date: date | None = None


class AssignmentInput(Input):
    user_ids: list[UUID] = Field(max_length=200)


class ReportInput(Input):
    operation_id: UUID
    task_id: UUID
    learning_date: date
    text: str = Field(min_length=1, max_length=10000)
    minutes: int | None = Field(default=None, ge=1, le=1440)


class ReviewInput(Input):
    amount_minor: int = Field(ge=0, le=50000, multiple_of=100, strict=True)
    comment: str = Field(default="", max_length=1000)


class DecisionInput(Input):
    amount_minor: int = Field(ge=0, le=50000, multiple_of=100, strict=True)
    reason: str = Field(default="", max_length=1000)


class TransferInput(Input):
    sent_at: int = Field(gt=0)


class ReceiptInput(Input):
    received: bool


class DeviceInput(Input):
    installation_id: UUID
    token: str = Field(min_length=10, max_length=4096)
