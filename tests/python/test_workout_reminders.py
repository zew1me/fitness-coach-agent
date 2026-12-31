"""Workout reminder eligibility, content and once-per-day sending (#665)."""

import asyncio
import json
import os
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, time, timedelta

import http_ece
import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from postgrest.exceptions import APIError as PostgRESTAPIError

from backend.models.notifications import (
    LATEST_REMINDER_TIME,
    ClaimDayResult,
    NotificationPreferences,
    PushSubscriptionRecord,
    ReminderClaim,
    ReminderOutcome,
)
from backend.models.training import PlanWorkout
from backend.services import workout_reminders
from backend.services.web_push import MAX_PAYLOAD_BYTES, VapidKeys, b64url_decode, b64url_encode
from backend.services.workout_reminders import (
    build_reminder_message,
    decide_day,
    due_reminder,
    run_workout_reminders,
)

TODAY = date(2026, 12, 21)
# 07:10 in New York (UTC-5 in December) on TODAY.
NOW = datetime(2026, 12, 21, 12, 10, tzinfo=UTC)


def _prefs(
    user_id: str = "athlete-1",
    *,
    enabled: bool = True,
    at: time = time(7, 0),
    zone: str | None = "America/New_York",
) -> NotificationPreferences:
    return NotificationPreferences(
        user_id=user_id,
        workout_reminders_enabled=enabled,
        workout_reminder_time=at,
        time_zone=zone,
    )


def _workout(
    workout_id: str = "w-1",
    *,
    user_id: str = "athlete-1",
    plan_id: str = "plan-1",
    on: date = TODAY,
    status: str = "scheduled",
    workout_type: str = "tempo",
    title: str = "Tempo run",
    sport: str = "running",
    minutes: int | None = 45,
    activity_id: str | None = None,
) -> PlanWorkout:
    return PlanWorkout(
        id=workout_id,
        plan_id=plan_id,
        user_id=user_id,
        workout_date=on,
        day_of_week=on.weekday(),
        week_number=1,
        sport=sport,
        title=title,
        workout_type=workout_type,
        target_duration_minutes=minutes,
        status=status,
        actual_activity_id=activity_id,
    )


# ── Eligibility: when is an athlete due? ─────────────────────


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 12, 21, 11, 59, tzinfo=UTC), None),  # 06:59 local: too early
        (datetime(2026, 12, 21, 12, 0, tzinfo=UTC), TODAY),  # 07:00 local: window opens
        (datetime(2026, 12, 21, 14, 59, tzinfo=UTC), TODAY),  # 09:59 local: still morning
        (datetime(2026, 12, 21, 15, 0, tzinfo=UTC), None),  # 10:00 local: window closed
    ],
)
def test_due_only_inside_the_local_morning_window(now: datetime, expected: date | None) -> None:
    reminder = due_reminder(_prefs(), now)
    assert (reminder.local_date if reminder else None) == expected


def test_the_same_instant_is_a_different_local_morning_per_time_zone() -> None:
    # 22:30 UTC on Dec 21 is 07:30 on Dec 22 in Tokyo and 17:30 on Dec 21 in New York.
    instant = datetime(2026, 12, 21, 22, 30, tzinfo=UTC)
    tokyo = due_reminder(_prefs(zone="Asia/Tokyo"), instant)
    assert tokyo is not None
    assert tokyo.local_date == date(2026, 12, 22)
    assert due_reminder(_prefs(zone="America/New_York"), instant) is None


def test_the_latest_allowed_time_fires_on_the_same_local_day() -> None:
    late = _prefs(at=LATEST_REMINDER_TIME)
    # 23:40 New York on Dec 21 is 04:40 UTC on Dec 22.
    reminder = due_reminder(late, datetime(2026, 12, 22, 4, 40, tzinfo=UTC))
    assert reminder is not None
    assert reminder.local_date == TODAY
    assert reminder.window_end == datetime(2026, 12, 22, 5, 0, tzinfo=UTC)


def test_window_end_bounds_the_push_ttl() -> None:
    reminder = due_reminder(_prefs(), NOW)
    assert reminder is not None
    assert reminder.window_end == datetime(2026, 12, 21, 15, 0, tzinfo=UTC)


def test_follows_daylight_saving_time() -> None:
    # 07:00 New York is 11:00 UTC in July (UTC-4).
    summer = datetime(2026, 7, 14, 11, 5, tzinfo=UTC)
    reminder = due_reminder(_prefs(), summer)
    assert reminder is not None
    assert reminder.local_date == date(2026, 7, 14)


def test_send_window_stays_three_elapsed_hours_across_dst_transitions() -> None:
    early = _prefs(zone="America/New_York", at=time(0, 30))

    # Fall-back night (2026-11-01): 00:30 EDT is 04:30 UTC; three elapsed hours ends at 07:30 UTC.
    fall_inside = due_reminder(early, datetime(2026, 11, 1, 7, 29, tzinfo=UTC))
    assert fall_inside is not None
    assert fall_inside.local_date == date(2026, 11, 1)
    assert fall_inside.window_end == datetime(2026, 11, 1, 7, 30, tzinfo=UTC)
    assert due_reminder(early, datetime(2026, 11, 1, 7, 30, tzinfo=UTC)) is None

    # Spring-forward night (2026-03-08): 00:30 EST is 05:30 UTC; 3 elapsed hours ends at 08:30 UTC.
    spring_inside = due_reminder(early, datetime(2026, 3, 8, 8, 29, tzinfo=UTC))
    assert spring_inside is not None
    assert spring_inside.local_date == date(2026, 3, 8)
    assert spring_inside.window_end == datetime(2026, 3, 8, 8, 30, tzinfo=UTC)
    assert due_reminder(early, datetime(2026, 3, 8, 8, 30, tzinfo=UTC)) is None


@pytest.mark.parametrize(
    "prefs",
    [_prefs(enabled=False), _prefs(zone=None), _prefs(zone="Mars/Olympus_Mons")],
    ids=["opted-out", "no-time-zone", "unknown-time-zone"],
)
def test_never_due_when_opted_out_or_zone_unknown(prefs: NotificationPreferences) -> None:
    assert due_reminder(prefs, NOW) is None


# ── Eligibility: is there anything to remind about? ──────────


def test_open_workout_on_the_active_plan_is_remindable() -> None:
    decision, open_workouts = decide_day([_workout()], active_plan_id="plan-1", local_date=TODAY)
    assert decision == "sending"
    assert [w.id for w in open_workouts] == ["w-1"]


@pytest.mark.parametrize(
    "workouts",
    [
        [],
        [_workout(workout_type="rest", title="Rest day")],
        [_workout(on=date(2026, 12, 22))],
        [_workout(plan_id="superseded-plan")],
    ],
    ids=["none", "rest-only", "tomorrow", "superseded-plan"],
)
def test_nothing_scheduled(workouts: list[PlanWorkout]) -> None:
    decision, open_workouts = decide_day(workouts, active_plan_id="plan-1", local_date=TODAY)
    assert decision == "nothing_scheduled"
    assert open_workouts == []


def test_no_active_plan_means_nothing_scheduled() -> None:
    assert decide_day([_workout()], active_plan_id=None, local_date=TODAY)[0] == (
        "nothing_scheduled"
    )


@pytest.mark.parametrize(
    "workout",
    [
        _workout(status="completed"),
        _workout(status="skipped"),
        _workout(status="modified"),
        _workout(activity_id="activity-9"),
    ],
    ids=["completed", "skipped", "modified", "matched-activity"],
)
def test_already_done(workout: PlanWorkout) -> None:
    assert decide_day([workout], active_plan_id="plan-1", local_date=TODAY) == (
        "already_done",
        [],
    )


def test_only_the_open_workouts_of_a_double_day_are_reminded() -> None:
    workouts = [
        _workout("am", status="completed"),
        _workout("pm", title="Strength", sport="strength"),
    ]
    decision, open_workouts = decide_day(workouts, active_plan_id="plan-1", local_date=TODAY)
    assert decision == "sending"
    assert [w.id for w in open_workouts] == ["pm"]


# ── Content ──────────────────────────────────────────────────


def test_message_names_the_workout_and_links_to_the_chat() -> None:
    message = build_reminder_message([_workout(title="Sweet spot 3x12", sport="cycling")])
    assert message["title"] == "Today: Sweet spot 3x12"
    assert message["body"] == (
        "45 min cycling. Ready, need a change, or want to move it? Tap to tell your coach."
    )
    assert message["tag"] == "workout-reminder"
    assert message["url"] == "/?reminder=1"


def test_message_counts_extra_workouts_and_skips_a_redundant_sport() -> None:
    message = build_reminder_message(
        [_workout(title="Easy run", minutes=None), _workout("w-2", title="Strength")]
    )
    assert message["title"] == "Today: Easy run + 1 more"
    assert message["body"].startswith("Ready, need a change")
    assert message["url"] == "/?reminder=1"


def test_long_titles_are_clipped() -> None:
    message = build_reminder_message([_workout(title="Intervals " * 30)])
    assert len(message["title"]) <= len("Today: ") + 80
    assert message["title"].endswith("…")


def test_long_sports_are_clipped_to_keep_payload_bounded() -> None:
    message = build_reminder_message([_workout(title="Threshold", sport="ultra_trail_" * 400)])
    prefix = message["body"].split(". ", maxsplit=1)[0]
    assert prefix.startswith("45 min ")
    assert prefix.endswith("…")
    assert len(prefix) <= len("45 min ") + 40
    assert len(json.dumps(message).encode()) <= MAX_PAYLOAD_BYTES


# ── Sending: once per day, per athlete ───────────────────────


def _key_pair() -> tuple[ec.EllipticCurvePrivateKey, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    public = b64url_encode(
        key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    )
    return key, public


def _vapid() -> VapidKeys:
    key, public = _key_pair()
    return VapidKeys.from_config(
        public_key=public,
        private_key=b64url_encode(key.private_numbers().private_value.to_bytes(32, "big")),
        subject="mailto:coach@example.test",
    )


class Browser:
    """One athlete browser: its subscription row and the key that decrypts its pushes."""

    def __init__(self, user_id: str, name: str) -> None:
        self.key, public = _key_pair()
        self.record = PushSubscriptionRecord(
            id=f"sub-{name}",
            user_id=user_id,
            endpoint=f"https://fcm.googleapis.com/fcm/send/{name}",
            p256dh=public,
            auth=b64url_encode(os.urandom(16)),
        )

    def decrypt(self, body: bytes) -> dict[str, str]:
        plaintext = http_ece.decrypt(
            body,
            private_key=self.key,
            auth_secret=b64url_decode(self.record.auth),
            version="aes128gcm",
        )
        return json.loads(plaintext)


class FakeStore:
    """In-memory ReminderStore. ``claim_day`` is atomic like the ledger's primary key."""

    def __init__(
        self,
        preferences: list[NotificationPreferences],
        browsers: list[Browser],
        workouts: list[PlanWorkout],
        active_plans: dict[str, str] | None = None,
    ) -> None:
        self.preferences = preferences
        self.subscriptions = {b.record.id: b.record for b in browsers}
        self.workouts = workouts
        self.active_plans = active_plans if active_plans is not None else {}
        self.ledger: dict[tuple[str, date], tuple[ReminderOutcome, int, list[str]]] = {}
        self.failures: list[str] = []
        self.successes: list[str] = []
        self.pruned_before: date | None = None
        self.fail_claim_for: set[str] = set()

    async def count_enabled_preferences(self) -> int:
        return sum(
            p.workout_reminders_enabled and p.time_zone is not None for p in self.preferences
        )

    async def list_enabled_preferences(
        self, limit: int, *, offset: int = 0
    ) -> list[NotificationPreferences]:
        enabled = sorted(
            (p for p in self.preferences if p.workout_reminders_enabled and p.time_zone),
            key=lambda p: p.user_id,
        )
        return enabled[offset : offset + limit]

    async def list_claimed_days(
        self, user_ids: Sequence[str], dates: Sequence[date]
    ) -> set[tuple[str, date]]:
        return {key for key in self.ledger if key[0] in user_ids and key[1] in dates}

    async def list_push_subscriptions(
        self, user_ids: Sequence[str]
    ) -> list[PushSubscriptionRecord]:
        return [s for s in self.subscriptions.values() if s.user_id in user_ids]

    async def list_active_plan_workouts_between(
        self, user_ids: Sequence[str], *, start: date, end: date
    ) -> tuple[dict[str, str], list[PlanWorkout]]:
        active = {u: p for u, p in self.active_plans.items() if u in user_ids}
        workouts = [
            w
            for w in self.workouts
            if w.user_id in active
            and w.plan_id == active[w.user_id]
            and start <= w.workout_date <= end
        ]
        return active, workouts

    def _plan_matches(self, claim: ReminderClaim, expected_active_plan_id: str | None) -> bool:
        current_active_plan_id = self.active_plans.get(claim.user_id)
        if current_active_plan_id != expected_active_plan_id:
            return False
        current_decision, current_open = decide_day(
            [w for w in self.workouts if w.user_id == claim.user_id],
            active_plan_id=current_active_plan_id,
            local_date=claim.local_date,
        )
        current_ids = sorted(w.id for w in current_open if w.id)
        return current_decision == claim.outcome and (
            claim.outcome != "sending" or current_ids == sorted(claim.plan_workout_ids)
        )

    async def claim_day(
        self,
        claim: ReminderClaim,
        *,
        expected_active_plan_id: str | None = None,
        expected_reminder_time: time,
        expected_time_zone: str,
    ) -> ClaimDayResult:
        await asyncio.sleep(0)  # let a concurrent run interleave, as two requests would
        if claim.user_id in self.fail_claim_for:
            raise PostgRESTAPIError({"message": "boom", "code": "57014"})
        prefs = next((p for p in self.preferences if p.user_id == claim.user_id), None)
        if prefs is None or not prefs.workout_reminders_enabled:
            return ClaimDayResult(status="opted_out")
        if (
            prefs.workout_reminder_time != expected_reminder_time
            or prefs.time_zone != expected_time_zone
        ):
            return ClaimDayResult(status="schedule_changed")
        owned = [s for s in self.subscriptions.values() if s.user_id == claim.user_id]
        if not owned:
            return ClaimDayResult(status="no_subscription")
        if not self._plan_matches(claim, expected_active_plan_id):
            return ClaimDayResult(status="plan_changed")
        key = (claim.user_id, claim.local_date)
        if key in self.ledger:
            return ClaimDayResult(status="already_claimed")
        self.ledger[key] = (claim.outcome, 0, claim.plan_workout_ids)
        return ClaimDayResult(status="claimed", subscriptions=owned)

    async def finish_day(
        self, user_id: str, local_date: date, outcome: ReminderOutcome, delivered_count: int
    ) -> None:
        _, _, ids = self.ledger[(user_id, local_date)]
        self.ledger[(user_id, local_date)] = (outcome, delivered_count, ids)

    async def record_push_success(self, subscription_id: str) -> None:
        self.successes.append(subscription_id)

    async def record_push_failure(self, subscription: PushSubscriptionRecord) -> None:
        self.failures.append(subscription.id)

    async def delete_push_subscription(self, subscription_id: str) -> None:
        del self.subscriptions[subscription_id]

    async def prune_days_before(self, cutoff: date) -> None:
        self.pruned_before = cutoff


class PushService:
    """Records each push and answers with a per-endpoint status (201 by default)."""

    def __init__(self, statuses: dict[str, int] | None = None) -> None:
        self.statuses = statuses or {}
        self.requests: list[httpx.Request] = []

    def client(self) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(self.statuses.get(str(request.url), 201))

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    def bodies_for(self, browser: Browser) -> list[bytes]:
        return [r.content for r in self.requests if str(r.url) == browser.record.endpoint]


async def _run(
    store: FakeStore,
    push: PushService,
    *,
    now: datetime = NOW,
    clock: Callable[[], float] | None = None,
) -> workout_reminders.ReminderRunSummary:
    async with push.client() as client:
        if clock is None:
            return await run_workout_reminders(store, keys=_vapid(), client=client, now=now)
        return await run_workout_reminders(
            store, keys=_vapid(), client=client, now=now, clock=clock
        )


async def test_sends_one_reminder_per_browser_and_records_the_day() -> None:
    phone, laptop = Browser("athlete-1", "phone"), Browser("athlete-1", "laptop")
    store = FakeStore([_prefs()], [phone, laptop], [_workout()], {"athlete-1": "plan-1"})
    push = PushService()

    summary = await _run(store, push, clock=lambda: 0.0)

    assert summary.sent == 1
    assert len(push.requests) == 2
    assert phone.decrypt(push.bodies_for(phone)[0])["title"] == "Today: Tempo run"
    assert laptop.decrypt(push.bodies_for(laptop)[0])["url"] == "/?reminder=1"
    assert store.ledger[("athlete-1", TODAY)] == ("sent", 2, ["w-1"])
    assert store.pruned_before == date(2026, 11, 16)
    # TTL = time left in the morning window (07:10 -> 10:00 local).
    assert push.requests[0].headers["TTL"] == str(2 * 3600 + 50 * 60)


async def test_a_later_run_the_same_day_sends_nothing() -> None:
    phone = Browser("athlete-1", "phone")
    store = FakeStore([_prefs()], [phone], [_workout()], {"athlete-1": "plan-1"})
    push = PushService()

    await _run(store, push)
    second = await _run(store, push, now=datetime(2026, 12, 21, 12, 40, tzinfo=UTC))

    assert len(push.requests) == 1
    assert second.already_claimed == 1
    assert second.sent == 0


async def test_overlapping_runs_send_exactly_once() -> None:
    phone = Browser("athlete-1", "phone")
    store = FakeStore([_prefs()], [phone], [_workout()], {"athlete-1": "plan-1"})
    push = PushService()

    async with push.client() as client:
        first, second = await asyncio.gather(
            run_workout_reminders(store, keys=_vapid(), client=client, now=NOW),
            run_workout_reminders(store, keys=_vapid(), client=client, now=NOW),
        )

    assert len(push.requests) == 1
    assert first.sent + second.sent == 1
    assert first.already_claimed + second.already_claimed == 1


async def test_next_local_day_is_a_new_decision() -> None:
    phone = Browser("athlete-1", "phone")
    tomorrow = date(2026, 12, 22)
    store = FakeStore(
        [_prefs()],
        [phone],
        [_workout(), _workout("w-2", on=tomorrow, title="Long ride", sport="cycling")],
        {"athlete-1": "plan-1"},
    )
    push = PushService()

    await _run(store, push)
    await _run(store, push, now=datetime(2026, 12, 22, 12, 10, tzinfo=UTC))

    titles = [phone.decrypt(body)["title"] for body in push.bodies_for(phone)]
    assert titles == ["Today: Tempo run", "Today: Long ride"]


@pytest.mark.parametrize(
    ("workouts", "outcome"),
    [([], "nothing_scheduled"), ([_workout(status="completed")], "already_done")],
    ids=["nothing-scheduled", "already-done"],
)
async def test_no_push_when_nothing_is_open_and_the_day_is_decided(
    workouts: list[PlanWorkout], outcome: ReminderOutcome
) -> None:
    phone = Browser("athlete-1", "phone")
    store = FakeStore([_prefs()], [phone], workouts, {"athlete-1": "plan-1"})
    push = PushService()

    await _run(store, push)
    # Adding a workout later that morning does not produce a reminder: the coach chat that
    # added it is already the athlete's attention.
    store.workouts.append(_workout("late"))
    await _run(store, push, now=datetime(2026, 12, 21, 13, 0, tzinfo=UTC))

    assert push.requests == []
    assert store.ledger[("athlete-1", TODAY)][0] == outcome


async def test_opted_out_athletes_are_never_considered() -> None:
    phone = Browser("athlete-1", "phone")
    store = FakeStore([_prefs(enabled=False)], [phone], [_workout()], {"athlete-1": "plan-1"})
    push = PushService()

    summary = await _run(store, push)

    assert summary.considered == 0
    assert push.requests == []
    assert store.ledger == {}


async def test_no_browser_means_no_claim_so_a_later_registration_still_counts() -> None:
    store = FakeStore([_prefs()], [], [_workout()], {"athlete-1": "plan-1"})
    push = PushService()

    summary = await _run(store, push)
    assert summary.no_subscription == 1
    assert store.ledger == {}

    phone = Browser("athlete-1", "phone")
    store.subscriptions[phone.record.id] = phone.record
    await _run(store, push, now=datetime(2026, 12, 21, 12, 40, tzinfo=UTC))
    assert len(push.bodies_for(phone)) == 1


async def test_each_athlete_gets_only_their_own_workout_on_their_own_browsers() -> None:
    ana, ben = Browser("ana", "ana-phone"), Browser("ben", "ben-phone")
    store = FakeStore(
        [_prefs("ana"), _prefs("ben", zone="Europe/London", at=time(12, 0))],
        [ana, ben],
        [
            _workout("ana-1", user_id="ana", plan_id="plan-ana", title="Hill repeats"),
            _workout("ben-1", user_id="ben", plan_id="plan-ben", title="Swim drills"),
        ],
        {"ana": "plan-ana", "ben": "plan-ben"},
    )
    push = PushService()

    await _run(store, push)

    assert [ana.decrypt(b)["title"] for b in push.bodies_for(ana)] == ["Today: Hill repeats"]
    assert [ben.decrypt(b)["title"] for b in push.bodies_for(ben)] == ["Today: Swim drills"]


async def test_expired_subscription_is_deleted_and_a_working_one_still_delivers() -> None:
    old, current = Browser("athlete-1", "old"), Browser("athlete-1", "current")
    store = FakeStore([_prefs()], [old, current], [_workout()], {"athlete-1": "plan-1"})
    push = PushService({old.record.endpoint: 410})

    summary = await _run(store, push)

    assert summary.expired_subscriptions == 1
    assert old.record.id not in store.subscriptions
    assert store.successes == [current.record.id]
    assert store.ledger[("athlete-1", TODAY)][:2] == ("sent", 1)


async def test_at_most_the_capped_number_of_browsers_are_sent_to() -> None:
    browsers = [Browser("athlete-1", f"device-{index}") for index in range(12)]
    store = FakeStore([_prefs()], browsers, [_workout()], {"athlete-1": "plan-1"})
    push = PushService()

    await _run(store, push)

    assert len(push.requests) == workout_reminders.MAX_PUSH_SUBSCRIPTIONS_PER_ATHLETE


async def test_failed_push_is_recorded_and_not_retried() -> None:
    phone = Browser("athlete-1", "phone")
    store = FakeStore([_prefs()], [phone], [_workout()], {"athlete-1": "plan-1"})
    push = PushService({phone.record.endpoint: 503})

    summary = await _run(store, push)
    await _run(store, push, now=datetime(2026, 12, 21, 12, 40, tzinfo=UTC))

    assert summary.failed == 1
    assert store.failures == [phone.record.id]
    assert store.ledger[("athlete-1", TODAY)][:2] == ("failed", 0)
    assert len(push.requests) == 1


async def test_a_browser_that_keeps_failing_is_retired() -> None:
    flaky = Browser("athlete-1", "flaky")
    flaky.record = flaky.record.model_copy(
        update={"failure_count": workout_reminders.MAX_CONSECUTIVE_PUSH_FAILURES - 1}
    )
    store = FakeStore([_prefs()], [flaky], [_workout()], {"athlete-1": "plan-1"})

    summary = await _run(store, PushService({flaky.record.endpoint: 403}))

    assert summary.retired_subscriptions == 1
    assert store.subscriptions == {}
    assert store.failures == []


async def test_one_athletes_storage_error_does_not_block_the_rest() -> None:
    ana, ben = Browser("ana", "ana-phone"), Browser("ben", "ben-phone")
    store = FakeStore(
        [_prefs("ana"), _prefs("ben")],
        [ana, ben],
        [_workout("a", user_id="ana"), _workout("b", user_id="ben")],
        {"ana": "plan-1", "ben": "plan-1"},
    )
    store.fail_claim_for = {"ana"}
    push = PushService()

    summary = await _run(store, push)

    assert summary.errors == 1
    assert summary.sent == 1
    assert push.bodies_for(ana) == []
    assert len(push.bodies_for(ben)) == 1


async def test_reaching_the_athlete_cap_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(workout_reminders, "MAX_ATHLETES_PER_RUN", 2)
    store = FakeStore([_prefs("ana"), _prefs("ben"), _prefs("cy")], [], [], {})

    with caplog.at_level("WARNING", logger=workout_reminders.__name__):
        summary = await _run(store, PushService())

    assert 1 <= summary.considered <= 2
    assert "per-run athlete cap of 2" in caplog.text


async def test_capacity_rotation_reaches_athlete_beyond_first_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(workout_reminders, "MAX_ATHLETES_PER_RUN", 2)
    phone = Browser("cy", "phone")
    store = FakeStore(
        [_prefs("ana", zone="UTC"), _prefs("ben", zone="UTC"), _prefs("cy")],
        [phone],
        [_workout(user_id="cy")],
        {"cy": "plan-1"},
    )
    push = PushService()
    await _run(store, push, now=NOW)
    await _run(store, push, now=NOW + timedelta(minutes=30))
    assert len(push.bodies_for(phone)) == 1
    assert store.ledger[("cy", TODAY)][0] == "sent"


def test_rotation_changes_for_the_same_slot_on_successive_days() -> None:
    # Even when there are 48 pages, a 24-hour period cannot pin a local-time
    # window to the same pages forever.
    today_slot = NOW.date().toordinal() + NOW.hour * 2 + NOW.minute // 30
    tomorrow = NOW + timedelta(days=1)
    tomorrow_slot = tomorrow.date().toordinal() + tomorrow.hour * 2 + tomorrow.minute // 30
    assert today_slot % 48 != tomorrow_slot % 48


async def test_athletes_left_when_the_time_budget_runs_out_are_deferred_unclaimed() -> None:
    ana, ben = Browser("ana", "ana-phone"), Browser("ben", "ben-phone")
    store = FakeStore(
        [_prefs("ana"), _prefs("ben")],
        [ana, ben],
        [_workout("a", user_id="ana"), _workout("b", user_id="ben")],
        {"ana": "plan-1", "ben": "plan-1"},
    )
    push = PushService()
    clock_now = 0.0

    def clock() -> float:
        return 1_000.0 if push.requests else clock_now

    summary = await _run(store, push, clock=clock)

    assert summary.sent == 1
    assert summary.deferred == 1
    assert ("ben", TODAY) not in store.ledger


async def test_ttl_uses_dispatch_time_and_expired_windows_are_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ana, ben = Browser("ana", "ana-phone"), Browser("ben", "ben-phone")
    store = FakeStore(
        [_prefs("ana"), _prefs("ben")],
        [ana, ben],
        [_workout("a", user_id="ana"), _workout("b", user_id="ben")],
        {"ana": "plan-1", "ben": "plan-1"},
    )
    push = PushService()
    elapsed = 0.0

    original_claim = store.claim_day

    async def slow_claim(
        claim: ReminderClaim,
        *,
        expected_active_plan_id: str | None = None,
        expected_reminder_time: time,
        expected_time_zone: str,
    ) -> ClaimDayResult:
        nonlocal elapsed
        elapsed += 5.0
        return await original_claim(
            claim,
            expected_active_plan_id=expected_active_plan_id,
            expected_reminder_time=expected_reminder_time,
            expected_time_zone=expected_time_zone,
        )

    monkeypatch.setattr(store, "claim_day", slow_claim)

    def clock() -> float:
        # Once ana's push completes, advance past ben's remaining window (still inside run budget).
        return 25.0 if push.requests else elapsed

    # 09:59:40 local (14:59:40 UTC): 20 seconds left before the 15:00:00 UTC window closes.
    near_close = datetime(2026, 12, 21, 14, 59, 40, tzinfo=UTC)
    summary = await _run(store, push, now=near_close, clock=clock)

    assert summary.sent == 1
    assert summary.window_expired == 1
    assert len(push.requests) == 1
    assert push.requests[0].headers["TTL"] == "15"
    assert ("ben", TODAY) not in store.ledger


async def test_window_expiring_during_claim_skips_send_and_closes_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    phone = Browser("athlete-1", "phone")
    store = FakeStore([_prefs()], [phone], [_workout()], {"athlete-1": "plan-1"})
    push = PushService()
    elapsed = 0.0
    original_claim = store.claim_day

    async def slow_claim(
        claim: ReminderClaim,
        *,
        expected_active_plan_id: str | None = None,
        expected_reminder_time: time,
        expected_time_zone: str,
    ) -> ClaimDayResult:
        nonlocal elapsed
        result = await original_claim(
            claim,
            expected_active_plan_id=expected_active_plan_id,
            expected_reminder_time=expected_reminder_time,
            expected_time_zone=expected_time_zone,
        )
        elapsed = 15.0
        return result

    monkeypatch.setattr(store, "claim_day", slow_claim)

    near_close = datetime(2026, 12, 21, 14, 59, 50, tzinfo=UTC)
    summary = await _run(store, push, now=near_close, clock=lambda: elapsed)

    assert summary.sent == 0
    assert summary.window_expired == 1
    assert push.requests == []
    assert store.ledger[("athlete-1", TODAY)][:2] == ("failed", 0)


async def test_mid_run_opt_out_cancels_dispatch_without_claiming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ana, ben = Browser("ana", "ana-phone"), Browser("ben", "ben-phone")
    store = FakeStore(
        [_prefs("ana"), _prefs("ben")],
        [ana, ben],
        [_workout("a", user_id="ana"), _workout("b", user_id="ben")],
        {"ana": "plan-1", "ben": "plan-1"},
    )
    push = PushService()
    original_claim = store.claim_day

    async def claim_with_ben_opt_out(
        claim: ReminderClaim,
        *,
        expected_active_plan_id: str | None = None,
        expected_reminder_time: time,
        expected_time_zone: str,
    ) -> ClaimDayResult:
        result = await original_claim(
            claim,
            expected_active_plan_id=expected_active_plan_id,
            expected_reminder_time=expected_reminder_time,
            expected_time_zone=expected_time_zone,
        )
        if claim.user_id == "ana":
            # Ben opts out while ana's reminder is in flight.
            store.preferences = [_prefs("ana"), _prefs("ben", enabled=False)]
        return result

    monkeypatch.setattr(store, "claim_day", claim_with_ben_opt_out)

    summary = await _run(store, push)

    assert summary.sent == 1
    assert summary.opted_out == 1
    assert len(push.bodies_for(ana)) == 1
    assert push.bodies_for(ben) == []
    assert ("ben", TODAY) not in store.ledger


async def test_mid_run_shared_browser_takeover_skips_transferred_device(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ana = Browser("ana", "ana-phone")
    shared = Browser("ben", "shared-laptop")
    ben_phone = Browser("ben", "ben-phone")
    store = FakeStore(
        [_prefs("ana"), _prefs("ben")],
        [ana, shared, ben_phone],
        [_workout("a", user_id="ana"), _workout("b", user_id="ben", title="Ben secret")],
        {"ana": "plan-1", "ben": "plan-1"},
    )
    push = PushService()
    original_claim = store.claim_day

    async def claim_with_takeover(
        claim: ReminderClaim,
        *,
        expected_active_plan_id: str | None = None,
        expected_reminder_time: time,
        expected_time_zone: str,
    ) -> ClaimDayResult:
        result = await original_claim(
            claim,
            expected_active_plan_id=expected_active_plan_id,
            expected_reminder_time=expected_reminder_time,
            expected_time_zone=expected_time_zone,
        )
        if claim.user_id == "ana":
            # Another athlete takes over the shared browser (same endpoint & receiver keys).
            del store.subscriptions[shared.record.id]
            transferred = shared.record.model_copy(update={"id": "new-id", "user_id": "cy"})
            store.subscriptions[transferred.id] = transferred
        return result

    monkeypatch.setattr(store, "claim_day", claim_with_takeover)

    summary = await _run(store, push)

    assert summary.sent == 2
    assert push.bodies_for(shared) == []
    assert len(push.bodies_for(ben_phone)) == 1


async def test_mid_run_plan_replacement_defers_instead_of_claiming_nothing_scheduled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ana, ben = Browser("ana", "ana-phone"), Browser("ben", "ben-phone")
    store = FakeStore(
        [_prefs("ana"), _prefs("ben")],
        [ana, ben],
        [_workout("a", user_id="ana")],
        {"ana": "plan-1", "ben": "plan-old"},
    )
    push = PushService()
    original_claim = store.claim_day

    async def claim_with_plan_replacement(
        claim: ReminderClaim,
        *,
        expected_active_plan_id: str | None = None,
        expected_reminder_time: time,
        expected_time_zone: str,
    ) -> ClaimDayResult:
        result = await original_claim(
            claim,
            expected_active_plan_id=expected_active_plan_id,
            expected_reminder_time=expected_reminder_time,
            expected_time_zone=expected_time_zone,
        )
        if claim.user_id == "ana":
            store.active_plans["ben"] = "plan-new"
            store.workouts.append(
                _workout("b-new", plan_id="plan-new", user_id="ben", title="New tempo")
            )
        return result

    monkeypatch.setattr(store, "claim_day", claim_with_plan_replacement)

    first = await _run(store, push)
    assert first.sent == 1
    assert first.deferred == 1
    assert first.nothing_scheduled == 0
    assert ("ben", TODAY) not in store.ledger

    # Next run picks up ben's replacement workout and reminds as expected.
    monkeypatch.setattr(store, "claim_day", original_claim)
    second = await _run(store, push, now=NOW + timedelta(minutes=30))
    assert second.sent == 1
    assert len(push.bodies_for(ben)) == 1
    assert ben.decrypt(push.bodies_for(ben)[0])["title"] == "Today: New tempo"


async def test_mid_run_schedule_edit_defers_without_claiming_old_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ana, ben = Browser("ana", "ana-phone"), Browser("ben", "ben-phone")
    store = FakeStore(
        [_prefs("ana"), _prefs("ben", at=time(7, 0))],
        [ana, ben],
        [_workout("a", user_id="ana"), _workout("b", user_id="ben", title="Tempo")],
        {"ana": "plan-1", "ben": "plan-1"},
    )
    push = PushService()
    original_claim = store.claim_day

    async def claim_with_schedule_edit(
        claim: ReminderClaim,
        *,
        expected_active_plan_id: str | None = None,
        expected_reminder_time: time,
        expected_time_zone: str,
    ) -> ClaimDayResult:
        result = await original_claim(
            claim,
            expected_active_plan_id=expected_active_plan_id,
            expected_reminder_time=expected_reminder_time,
            expected_time_zone=expected_time_zone,
        )
        if claim.user_id == "ana":
            # Ben moves his reminder from 07:00 to 09:00 before ben's claim runs.
            store.preferences = [_prefs("ana"), _prefs("ben", at=time(9, 0))]
        return result

    monkeypatch.setattr(store, "claim_day", claim_with_schedule_edit)

    first = await _run(store, push, now=NOW)
    assert first.sent == 1
    assert first.deferred == 1
    assert push.bodies_for(ben) == []
    assert ("ben", TODAY) not in store.ledger

    # At 09:10 local (14:10 UTC), ben receives the reminder at the newly chosen time.
    monkeypatch.setattr(store, "claim_day", original_claim)
    second = await _run(store, push, now=datetime(2026, 12, 21, 14, 10, tzinfo=UTC))
    assert second.sent == 1
    assert len(push.bodies_for(ben)) == 1


async def test_mid_run_workout_resolution_defers_sending_without_claiming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ana, ben = Browser("ana", "ana-phone"), Browser("ben", "ben-phone")
    ben_workout = _workout("b", user_id="ben", title="Morning tempo")
    store = FakeStore(
        [_prefs("ana"), _prefs("ben")],
        [ana, ben],
        [_workout("a", user_id="ana"), ben_workout],
        {"ana": "plan-1", "ben": "plan-1"},
    )
    push = PushService()
    original_claim = store.claim_day

    async def claim_with_ben_completed(
        claim: ReminderClaim,
        *,
        expected_active_plan_id: str | None = None,
        expected_reminder_time: time,
        expected_time_zone: str,
    ) -> ClaimDayResult:
        result = await original_claim(
            claim,
            expected_active_plan_id=expected_active_plan_id,
            expected_reminder_time=expected_reminder_time,
            expected_time_zone=expected_time_zone,
        )
        if claim.user_id == "ana":
            # Ben finishes today's workout before ben's sending claim runs.
            store.workouts = [
                _workout("a", user_id="ana"),
                ben_workout.model_copy(update={"status": "completed"}),
            ]
        return result

    monkeypatch.setattr(store, "claim_day", claim_with_ben_completed)

    first = await _run(store, push)
    assert first.sent == 1
    assert first.deferred == 1
    assert push.bodies_for(ben) == []
    assert ("ben", TODAY) not in store.ledger

    # Next run observes ben's completed workout and closes the day as already_done without sending.
    monkeypatch.setattr(store, "claim_day", original_claim)
    second = await _run(store, push, now=NOW + timedelta(minutes=30))
    assert second.sent == 0
    assert second.already_done == 1
    assert push.bodies_for(ben) == []
    assert store.ledger[("ben", TODAY)][:2] == ("already_done", 0)


def test_reminder_claim_preserves_all_workouts_for_validation() -> None:
    ids = [f"workout-{i}" for i in range(25)]
    claim = ReminderClaim(
        user_id="athlete-1", local_date=TODAY, outcome="sending", plan_workout_ids=ids
    )
    assert claim.plan_workout_ids == ids
