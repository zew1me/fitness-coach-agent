"""Workout reminder preferences and Web Push subscription shapes (#665)."""

from datetime import date, time
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator

DEFAULT_REMINDER_TIME = time(7, 0)
# The send window is three hours and belongs to one local day, so a later time would have a
# window that runs past midnight into the next day's decision and never fire. Mirrored by a
# check constraint in the migration and `max` on the settings input.
LATEST_REMINDER_TIME = time(21, 0)
MAX_TIME_ZONE_LENGTH = 64
# Browsers per athlete (phone, laptop, work machine...). Registering another drops the least
# recently registered, which also bounds how long one athlete's sends can take.
MAX_PUSH_SUBSCRIPTIONS_PER_ATHLETE = 10

ReminderOutcome = Literal["sending", "sent", "failed", "nothing_scheduled", "already_done"]
ClaimDayStatus = Literal[
    "claimed",
    "already_claimed",
    "opted_out",
    "schedule_changed",
    "no_subscription",
    "plan_changed",
]


def validate_time_zone(value: str) -> str:
    """Accept an IANA zone name the backend can actually resolve, e.g. ``Europe/Berlin``."""
    stripped = value.strip()
    if not stripped or len(stripped) > MAX_TIME_ZONE_LENGTH:
        raise ValueError("time_zone must be an IANA time zone name.")
    try:
        ZoneInfo(stripped)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("time_zone must be an IANA time zone name.") from exc
    return stripped


def validate_reminder_time(value: time) -> time:
    """Minute precision only, and wall-clock (no offset): the zone lives in ``time_zone``."""
    if value.tzinfo is not None:
        raise ValueError("workout_reminder_time must not carry a UTC offset.")
    minute = value.replace(second=0, microsecond=0)
    if minute > LATEST_REMINDER_TIME:
        raise ValueError("workout_reminder_time must be 21:00 or earlier.")
    return minute


class NotificationPreferences(BaseModel):
    """One athlete's reminder settings; an absent row means these defaults."""

    user_id: str
    workout_reminders_enabled: bool = False
    workout_reminder_time: time = DEFAULT_REMINDER_TIME
    time_zone: str | None = None


class PushSubscriptionRecord(BaseModel):
    id: str
    user_id: str
    endpoint: str
    p256dh: str
    auth: str
    failure_count: int = 0


class ReminderClaim(BaseModel):
    """A ledger row: the once-per-day decision for one athlete-local date."""

    user_id: str
    local_date: date
    outcome: ReminderOutcome
    plan_workout_ids: list[str] = Field(default_factory=list)

    @field_validator("plan_workout_ids")
    @classmethod
    def bounded_ids(cls, value: list[str]) -> list[str]:
        # A day holds a handful of workouts; the cap keeps the ledger row small.
        return value[:20]


class ClaimDayResult(BaseModel):
    """Outcome of atomically claiming a reminder day, plus the live subscriptions to send to."""

    status: ClaimDayStatus
    subscriptions: list[PushSubscriptionRecord] = Field(default_factory=list)
