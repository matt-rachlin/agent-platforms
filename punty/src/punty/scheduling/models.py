from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScheduleStatus(StrEnum):
    SCHEDULED = "scheduled"
    PAUSED = "paused"
    COMPLETED = "completed"
    ARCHIVED = "archived"


class OnceSchedule(_StrictModel):
    kind: Literal["once"] = "once"
    run_at: str = Field(min_length=1, max_length=64)


class IntervalSchedule(_StrictModel):
    kind: Literal["interval"] = "interval"
    every: int = Field(ge=1, le=527_040)
    unit: Literal["minutes", "hours", "days"]
    start_at: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def bounded_interval(self) -> IntervalSchedule:
        seconds_per_unit = {"minutes": 60, "hours": 3_600, "days": 86_400}
        if self.every * seconds_per_unit[self.unit] > 366 * 86_400:
            raise ValueError("interval duration cannot exceed 366 days")
        return self


class DailySchedule(_StrictModel):
    kind: Literal["daily"] = "daily"
    local_time: str = Field(min_length=4, max_length=8)
    timezone: str = Field(min_length=1, max_length=128)

    @field_validator("local_time")
    @classmethod
    def valid_local_time(cls, value: str) -> str:
        from datetime import time

        try:
            parsed = time.fromisoformat(value)
        except ValueError as error:
            raise ValueError("local_time must be HH:MM or HH:MM:SS") from error
        if parsed.tzinfo is not None or parsed.microsecond:
            raise ValueError("local_time must be an unzoned wall-clock time without fractions")
        return parsed.isoformat(timespec="seconds" if parsed.second else "minutes")

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as error:
            raise ValueError(f"unknown IANA timezone: {value}") from error
        return value


ScheduleTiming = Annotated[
    OnceSchedule | IntervalSchedule | DailySchedule,
    Field(discriminator="kind"),
]

InteractionMode = Literal["discuss", "plan", "execute", "review"]


class ScheduleCreate(_StrictModel):
    title: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1, max_length=100_000)
    mode: InteractionMode = "execute"
    agent_definition_id: str = Field(min_length=1, max_length=200)
    model_profile: str = Field(default="logical/reasoning-large", min_length=1, max_length=200)
    model_selection: str | None = Field(default=None, min_length=1, max_length=300)
    budget_usd: float = Field(default=5.0, ge=0.0, le=100_000.0)
    enabled: bool = True
    schedule: ScheduleTiming


class ScheduleUpdate(_StrictModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    prompt: str | None = Field(default=None, min_length=1, max_length=100_000)
    mode: InteractionMode | None = None
    agent_definition_id: str | None = Field(default=None, min_length=1, max_length=200)
    model_profile: str | None = Field(default=None, min_length=1, max_length=200)
    # Explicit null removes a pinned route and returns the schedule to profile routing.
    model_selection: str | None = Field(default=None, min_length=1, max_length=300)
    budget_usd: float | None = Field(default=None, ge=0.0, le=100_000.0)
    enabled: bool | None = None
    schedule: ScheduleTiming | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_null_for_non_nullable_updates(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        nullable = {"model_selection"}
        invalid = sorted(key for key, item in value.items() if item is None and key not in nullable)
        if invalid:
            raise ValueError(f"update fields cannot be null: {', '.join(invalid)}")
        return value


class ScheduleView(_StrictModel):
    id: str
    workspace_id: str
    title: str
    prompt: str
    mode: InteractionMode
    agent_definition_id: str
    model_profile: str
    model_selection: str | None
    budget_usd: float
    enabled: bool
    status: ScheduleStatus
    schedule: ScheduleTiming
    next_run_at: str | None
    last_run_at: str | None
    last_run_id: str | None
    last_error: str | None
    version: int
    created_at: str
    updated_at: str
    archived_at: str | None


class ScheduleClaim(_StrictModel):
    schedule: ScheduleView
    occurrence_id: str
    claim_token: str
    scheduled_for: str


class PendingScheduleDispatch(_StrictModel):
    occurrence_id: str
    schedule: ScheduleView
    run_id: str
