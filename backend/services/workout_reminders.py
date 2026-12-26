"""Morning workout reminders (#665): who is due, what to say, and sending it at most once.

A scheduled run (every 30 minutes) walks opted-in athletes. An athlete is *due* when their
local clock is inside ``[reminder time, reminder time + SEND_WINDOW)``. For each due athlete
the run makes one decision per athlete-local day and records it in the ledger before any
push goes out:

* nothing planned today on the active plan (or only rest)  -> ``nothing_scheduled``
* every planned workout already completed, skipped or matched -> ``already_done``
* otherwise one notification per registered browser          -> ``sent`` / ``failed``

The ledger insert is the idempotency key: retries, duplicate scheduler deliveries and
overlapping runs all lose the insert and skip. Delivery is therefore at most once: if a run
dies after claiming, that day's reminder is dropped rather than risk a duplicate.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from typing import Literal, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from postgrest.exceptions import APIError as PostgRESTAPIError

from backend.models.notifications import (
    MAX_PUSH_SUBSCRIPTIONS_PER_ATHLETE,
    ClaimDayResult,
    NotificationPreferences,
    PushSubscriptionRecord,
    ReminderClaim,
    ReminderOutcome,
)
from backend.models.training import PlanWorkout
from backend.services.web_push import (
    PushMessage,
    PushTarget,
    VapidKeys,
    push_service_host,
    send_web_push,
)

logger = logging.getLogger(__name__)

# Late runs (a delayed scheduler, a cold region) still land in the morning, but a reminder
# never arrives in the afternoon. The push TTL is the time left in this window. With reminder
# times capped at 21:00 (LATEST_REMINDER_TIME) the window never crosses local midnight.
SEND_WINDOW = timedelta(hours=3)
LEDGER_RETENTION_DAYS = 35
MAX_ATHLETES_PER_RUN = 1000
# Stay well inside the function timeout; athletes not reached are still due next run.
RUN_BUDGET_SECONDS = 45.0
REMINDER_TOPIC = "workout-reminder"
# A browser that fails this many sends in a row (roughly one a day) is retired, e.g. one
# subscribed under a rotated VAPID key, which push services answer with 403 forever.
MAX_CONSECUTIVE_PUSH_FAILURES = 5
_MAX_TITLE_CHARS = 80
_MAX_SPORT_CHARS = 40
_PROMPT = "Ready, need a change, or want to move it? Tap to tell your coach."

DayDecision = Literal["sending", "nothing_scheduled", "already_done"]


class ReminderStore(Protocol):
    """The persistence the run needs; ``NotificationsRepository`` implements it."""

    async def count_enabled_preferences(self) -> int: ...

    async def list_enabled_preferences(
        self, limit: int, *, offset: int = 0
    ) -> list[NotificationPreferences]: ...

    async def list_claimed_days(
        self, user_ids: Sequence[str], dates: Sequence[date]
    ) -> set[tuple[str, date]]: ...

    async def list_push_subscriptions(
        self, user_ids: Sequence[str]
    ) -> list[PushSubscriptionRecord]: ...

    async def list_active_plan_workouts_between(
        self, user_ids: Sequence[str], *, start: date, end: date
    ) -> tuple[dict[str, str], list[PlanWorkout]]: ...

    async def claim_day(
        self,
        claim: ReminderClaim,
        *,
        expected_active_plan_id: str | None = None,
        expected_reminder_time: dt_time,
        expected_time_zone: str,
    ) -> ClaimDayResult: ...

    async def finish_day(
        self, user_id: str, local_date: date, outcome: ReminderOutcome, delivered_count: int
    ) -> None: ...

    async def record_push_success(self, subscription_id: str) -> None: ...

    async def record_push_failure(self, subscription: PushSubscriptionRecord) -> None: ...

    async def delete_push_subscription(self, subscription_id: str) -> None: ...

    async def prune_days_before(self, cutoff: date) -> None: ...


@dataclass(frozen=True)
class DueReminder:
    user_id: str
    local_date: date
    window_end: datetime
    reminder_time: dt_time
    time_zone: str


@dataclass
class ReminderRunSummary:
    """Counts only: safe to log and to return to the scheduler."""

    considered: int = 0
    due: int = 0
    sent: int = 0
    failed: int = 0
    nothing_scheduled: int = 0
    already_done: int = 0
    already_claimed: int = 0
    opted_out: int = 0
    no_subscription: int = 0
    expired_subscriptions: int = 0
    retired_subscriptions: int = 0
    window_expired: int = 0
    deferred: int = 0
    errors: int = 0


def due_reminder(preferences: NotificationPreferences, now: datetime) -> DueReminder | None:
    """The athlete-local day to remind about, if ``now`` is inside their send window."""
    if not preferences.workout_reminders_enabled or not preferences.time_zone:
        return None
    try:
        zone = ZoneInfo(preferences.time_zone)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    local_now = now.astimezone(zone)
    send_at = datetime.combine(local_now.date(), preferences.workout_reminder_time, tzinfo=zone)
    send_at_utc = send_at.astimezone(UTC)
    window_end = send_at_utc + SEND_WINDOW
    now_utc = now.astimezone(UTC)
    if not send_at_utc <= now_utc < window_end:
        return None
    return DueReminder(
        user_id=preferences.user_id,
        local_date=local_now.date(),
        window_end=window_end,
        reminder_time=preferences.workout_reminder_time,
        time_zone=preferences.time_zone,
    )


def decide_day(
    workouts: Sequence[PlanWorkout], *, active_plan_id: str | None, local_date: date
) -> tuple[DayDecision, list[PlanWorkout]]:
    """Today's still-open workouts on the active plan, and what that means for the reminder.

    Only the active plan counts: it is the single source of truth for the calendar, so a
    superseded plan's leftover rows must not trigger a reminder. ``completed``, ``skipped``
    and ``modified`` workouts, and any workout already matched to an activity, are done.
    """
    if active_plan_id is None:
        return "nothing_scheduled", []
    planned = [
        workout
        for workout in workouts
        if workout.plan_id == active_plan_id
        and workout.workout_date == local_date
        and workout.workout_type != "rest"
    ]
    if not planned:
        return "nothing_scheduled", []
    open_workouts = [
        workout
        for workout in planned
        if workout.status == "scheduled" and workout.actual_activity_id is None
    ]
    if not open_workouts:
        return "already_done", []
    return "sending", open_workouts


def _clip(text: str, limit: int) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return f"{collapsed[: limit - 1].rstrip()}…"


def _workout_detail(workout: PlanWorkout) -> str:
    """``45 min cycling``; empty without a duration, since a bare sport adds little."""
    if not workout.target_duration_minutes:
        return ""
    detail = f"{workout.target_duration_minutes} min"
    sport = " ".join(workout.sport.replace("_", " ").split())
    if sport and sport.lower() != "general" and sport.lower() not in workout.title.lower():
        detail = f"{detail} {_clip(sport, _MAX_SPORT_CHARS)}"
    return detail


def build_reminder_message(workouts: Sequence[PlanWorkout]) -> dict[str, str]:
    """The notification shown on the device, plus where tapping it lands in the app.

    The link contains no athlete data; the signed-in chat reads its own calendar.
    """
    first = workouts[0]
    workout_title = _clip(first.title, _MAX_TITLE_CHARS) or "Your workout"
    extra = len(workouts) - 1
    title = f"Today: {workout_title}" + (f" + {extra} more" if extra else "")
    detail = _workout_detail(first)
    body = f"{detail}. {_PROMPT}" if detail else _PROMPT
    return {
        "title": title,
        "body": body,
        "url": "/?reminder=1",
        # One slot on the device: today's reminder replaces a stale one instead of stacking.
        "tag": REMINDER_TOPIC,
    }


def _group_by_user[T](rows: Sequence[T], user_of: Callable[[T], str]) -> dict[str, list[T]]:
    grouped: dict[str, list[T]] = defaultdict(list)
    for row in rows:
        grouped[user_of(row)].append(row)
    return grouped


@dataclass(frozen=True)
class _RunContext:
    store: ReminderStore
    keys: VapidKeys
    client: httpx.AsyncClient
    now: datetime
    started_at: float
    clock: Callable[[], float]
    summary: ReminderRunSummary

    def current_now(self) -> datetime:
        """Wall-clock UTC advanced by monotonic elapsed time since the run began."""
        elapsed = max(0.0, self.clock() - self.started_at)
        return self.now + timedelta(seconds=elapsed)


async def _push_to_browsers(
    context: _RunContext,
    reminder: DueReminder,
    subscriptions: Sequence[PushSubscriptionRecord],
    message: PushMessage,
    *,
    send_now: datetime,
) -> int:
    browsers = list(subscriptions[:MAX_PUSH_SUBSCRIPTIONS_PER_ATHLETE])
    # One athlete's browsers are sent to concurrently, so a slow push service costs one
    # request timeout per athlete rather than one per browser.
    results = await asyncio.gather(
        *(
            send_web_push(
                context.client,
                PushTarget(browser.endpoint, browser.p256dh, browser.auth),
                message,
                keys=context.keys,
                now=send_now.timestamp(),
            )
            for browser in browsers
        )
    )
    delivered = 0
    for subscription, result in zip(browsers, results, strict=True):
        # The endpoint is a capability URL and is never logged; its host identifies the
        # push service, which is what an operator needs to diagnose failures.
        logger.info(
            "workout reminder push user_id=%s push_host=%s outcome=%s status=%s",
            reminder.user_id,
            push_service_host(subscription.endpoint),
            result.outcome,
            result.status_code,
        )
        if result.outcome == "delivered":
            delivered += 1
            await context.store.record_push_success(subscription.id)
        elif result.outcome == "expired":
            context.summary.expired_subscriptions += 1
            await context.store.delete_push_subscription(subscription.id)
        elif subscription.failure_count + 1 >= MAX_CONSECUTIVE_PUSH_FAILURES:
            context.summary.retired_subscriptions += 1
            await context.store.delete_push_subscription(subscription.id)
        else:
            await context.store.record_push_failure(subscription)
    return delivered


def _record_skip(summary: ReminderRunSummary, status: str) -> None:
    if status == "already_claimed":
        summary.already_claimed += 1
    elif status == "opted_out":
        summary.opted_out += 1
    elif status == "no_subscription":
        summary.no_subscription += 1
    elif status in {"plan_changed", "schedule_changed"}:
        summary.deferred += 1


async def _remind(
    context: _RunContext,
    reminder: DueReminder,
    decision: tuple[DayDecision, list[PlanWorkout]],
    *,
    expected_active_plan_id: str | None,
) -> None:
    outcome, open_workouts = decision
    if outcome == "sending":
        remaining_before_claim = int((reminder.window_end - context.current_now()).total_seconds())
        if remaining_before_claim <= 0:
            context.summary.window_expired += 1
            return
    claim = ReminderClaim(
        user_id=reminder.user_id,
        local_date=reminder.local_date,
        outcome=outcome,
        plan_workout_ids=[workout.id for workout in open_workouts if workout.id],
    )
    claimed = await context.store.claim_day(
        claim,
        expected_active_plan_id=expected_active_plan_id,
        expected_reminder_time=reminder.reminder_time,
        expected_time_zone=reminder.time_zone,
    )
    if claimed.status != "claimed":
        _record_skip(context.summary, claimed.status)
        return
    if outcome != "sending":
        if outcome == "nothing_scheduled":
            context.summary.nothing_scheduled += 1
        else:
            context.summary.already_done += 1
        return

    send_now = context.current_now()
    ttl_seconds = int((reminder.window_end - send_now).total_seconds())
    if ttl_seconds <= 0:
        logger.info(
            "workout reminder window expired after claim user_id=%s local_date=%s",
            reminder.user_id,
            reminder.local_date.isoformat(),
        )
        context.summary.window_expired += 1
        await context.store.finish_day(reminder.user_id, reminder.local_date, "failed", 0)
        return

    content = build_reminder_message(open_workouts)
    message = PushMessage(
        payload=json.dumps(content).encode(), ttl_seconds=ttl_seconds, topic=REMINDER_TOPIC
    )
    delivered = await _push_to_browsers(
        context, reminder, claimed.subscriptions, message, send_now=send_now
    )
    final: ReminderOutcome = "sent" if delivered else "failed"
    await context.store.finish_day(reminder.user_id, reminder.local_date, final, delivered)
    if delivered:
        context.summary.sent += 1
    else:
        context.summary.failed += 1


async def _due_with_subscriptions(
    store: ReminderStore, due: list[DueReminder], summary: ReminderRunSummary
) -> list[DueReminder]:
    claimed = await store.list_claimed_days(
        [reminder.user_id for reminder in due], [reminder.local_date for reminder in due]
    )
    unclaimed = [r for r in due if (r.user_id, r.local_date) not in claimed]
    summary.already_claimed += len(due) - len(unclaimed)
    if not unclaimed:
        return []
    subscribed_users = {
        subscription.user_id
        for subscription in await store.list_push_subscriptions([r.user_id for r in unclaimed])
    }
    # Without a registered browser there is nothing to send, and nothing is claimed: the
    # athlete stays due, so registering later in the window still gets today's reminder.
    reachable = [r for r in unclaimed if r.user_id in subscribed_users]
    summary.no_subscription += len(unclaimed) - len(reachable)
    return reachable


async def run_workout_reminders(
    store: ReminderStore,
    *,
    keys: VapidKeys,
    client: httpx.AsyncClient,
    now: datetime,
    clock: Callable[[], float] = time.monotonic,
) -> ReminderRunSummary:
    """One scheduled pass over opted-in athletes; safe to run concurrently or repeatedly."""
    started_at = clock()
    deadline = started_at + RUN_BUDGET_SECONDS
    summary = ReminderRunSummary()
    enabled_count = await store.count_enabled_preferences()
    pages = max(1, (enabled_count + MAX_ATHLETES_PER_RUN - 1) // MAX_ATHLETES_PER_RUN)
    utc_now = now.astimezone(UTC)
    # Add the day as well as the half-hour slot: otherwise a page count dividing 48
    # could make the same local-time window select the same pages every day.
    slot = utc_now.date().toordinal() + utc_now.hour * 2 + utc_now.minute // 30
    offset = (slot % pages) * MAX_ATHLETES_PER_RUN
    preferences = await store.list_enabled_preferences(MAX_ATHLETES_PER_RUN, offset=offset)
    summary.considered = len(preferences)
    if pages > 1:
        logger.warning("workout reminders hit the per-run athlete cap of %d", MAX_ATHLETES_PER_RUN)
    due = [reminder for p in preferences if (reminder := due_reminder(p, now)) is not None]
    summary.due = len(due)
    reachable = await _due_with_subscriptions(store, due, summary) if due else []
    if reachable:
        user_ids = [reminder.user_id for reminder in reachable]
        dates = [reminder.local_date for reminder in reachable]
        active_plans, snapshot_workouts = await store.list_active_plan_workouts_between(
            user_ids, start=min(dates), end=max(dates)
        )
        workouts = _group_by_user(snapshot_workouts, lambda workout: workout.user_id)
        context = _RunContext(
            store=store,
            keys=keys,
            client=client,
            now=now,
            started_at=started_at,
            clock=clock,
            summary=summary,
        )
        for reminder in reachable:
            if clock() > deadline:
                summary.deferred += 1
                continue
            active_plan_id = active_plans.get(reminder.user_id)
            decision = decide_day(
                workouts.get(reminder.user_id, []),
                active_plan_id=active_plan_id,
                local_date=reminder.local_date,
            )
            try:
                await _remind(
                    context,
                    reminder,
                    decision,
                    expected_active_plan_id=active_plan_id,
                )
            except (httpx.HTTPError, PostgRESTAPIError) as exc:
                # One athlete's storage hiccup must not stop everyone else's reminder.
                summary.errors += 1
                logger.warning(
                    "workout reminder failed user_id=%s error_type=%s",
                    reminder.user_id,
                    type(exc).__name__,
                )
    await store.prune_days_before(now.date() - timedelta(days=LEDGER_RETENTION_DAYS))
    return summary
