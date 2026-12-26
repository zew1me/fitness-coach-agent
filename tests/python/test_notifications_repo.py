"""NotificationsRepository's PostgREST contract (#665), checked at the HTTP level.

A real Supabase client talks to an ``httpx.MockTransport``, so these tests see the exact
method, URL, ``Prefer`` header and body PostgREST would receive.
"""

import json
from collections.abc import Callable
from datetime import date, time
from typing import Any
from uuid import UUID

import httpx
import pytest

from backend.models.notifications import MAX_PUSH_SUBSCRIPTIONS_PER_ATHLETE, ReminderClaim
from backend.repos.notifications_repo import NotificationsRepository
from supabase import AsyncClient as SupabaseAsyncClient

Handler = Callable[[httpx.Request], httpx.Response]


def _repo(handler: Handler) -> NotificationsRepository:
    client = SupabaseAsyncClient("http://supabase.test", "service-role-key-" + "x" * 24)
    session = client.postgrest.session
    client.postgrest.session = httpx.AsyncClient(
        base_url=session.base_url,
        headers=session.headers,
        transport=httpx.MockTransport(handler),
    )
    return NotificationsRepository(client=client)


def _json(request: httpx.Request) -> Any:
    return json.loads(request.content) if request.content else None


async def test_registering_drops_the_least_recently_registered_beyond_the_cap() -> None:
    requests: list[httpx.Request] = []
    ids = [f"sub-{index}" for index in range(MAX_PUSH_SUBSCRIPTIONS_PER_ATHLETE + 2)]

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": value} for value in ids])
        return httpx.Response(201 if request.method == "POST" else 204)

    await _repo(handler).upsert_push_subscription(
        "athlete-1", "https://fcm.googleapis.com/fcm/send/x", "B" * 87, "a" * 22
    )

    upsert, listing, delete = requests
    assert upsert.method == "POST"
    assert upsert.url.params["on_conflict"] == "endpoint"
    assert "resolution=merge-duplicates" in upsert.headers["prefer"]
    upsert_body = _json(upsert)
    assert UUID(upsert_body["id"])
    assert upsert_body["user_id"] == "athlete-1"
    assert upsert_body["failure_count"] == 0
    assert upsert_body["last_success_at"] is None
    assert upsert_body["last_failure_at"] is None
    assert isinstance(upsert_body["registered_at"], str)
    assert listing.url.params["user_id"] == "eq.athlete-1"
    assert listing.url.params["order"] == "registered_at.desc,id.desc"
    assert delete.method == "DELETE"
    assert delete.url.params["user_id"] == "eq.athlete-1"
    assert delete.url.params["id"] == f"in.({','.join(ids[MAX_PUSH_SUBSCRIPTIONS_PER_ATHLETE:])})"


async def test_reregistering_same_endpoint_rotates_subscription_id() -> None:
    upserts: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            upserts.append(_json(request))
            return httpx.Response(201)
        return httpx.Response(200, json=[{"id": "sub-1"}])

    repo = _repo(handler)
    endpoint = "https://fcm.googleapis.com/fcm/send/shared-device"
    await repo.upsert_push_subscription("athlete-1", endpoint, "B" * 87, "a" * 22)
    await repo.upsert_push_subscription("athlete-2", endpoint, "B" * 87, "a" * 22)

    assert len(upserts) == 2
    assert upserts[0]["id"] != upserts[1]["id"]
    assert upserts[1]["user_id"] == "athlete-2"
    assert upserts[1]["failure_count"] == 0
    assert upserts[1]["last_failure_at"] is None


async def test_registering_within_the_cap_deletes_nothing() -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": "sub-1"}])
        return httpx.Response(201)

    await _repo(handler).upsert_push_subscription(
        "athlete-1", "https://fcm.googleapis.com/fcm/send/x", "B" * 87, "a" * 22
    )

    assert methods == ["POST", "GET"]


async def test_ensuring_a_profile_never_overwrites_an_existing_one() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(201)

    await _repo(handler).ensure_athlete_profile("athlete-1")

    (request,) = requests
    assert request.url.path == "/rest/v1/athlete_profiles"
    assert request.url.params["on_conflict"] == "user_id"
    assert "resolution=ignore-duplicates" in request.headers["prefer"]
    assert _json(request) == {"user_id": "athlete-1"}


@pytest.mark.parametrize(
    ("payload", "expected_status", "expected_sub_count"),
    [
        (
            {
                "status": "claimed",
                "subscriptions": [
                    {
                        "id": "sub-1",
                        "user_id": "athlete-1",
                        "endpoint": "https://fcm.googleapis.com/fcm/send/a",
                        "p256dh": "B" * 87,
                        "auth": "a" * 22,
                        "failure_count": 0,
                    }
                ],
            },
            "claimed",
            1,
        ),
        ({"status": "already_claimed"}, "already_claimed", 0),
        ({"status": "opted_out"}, "opted_out", 0),
        ({"status": "schedule_changed"}, "schedule_changed", 0),
        ({"status": "no_subscription"}, "no_subscription", 0),
        ({"status": "plan_changed"}, "plan_changed", 0),
    ],
)
async def test_claiming_a_day_uses_the_atomic_claim_rpc(
    payload: dict[str, Any], expected_status: str, expected_sub_count: int
) -> None:
    """The claim RPC enforces consent, schedule, ownership, plan freshness and idempotency."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=payload)

    result = await _repo(handler).claim_day(
        ReminderClaim(
            user_id="athlete-1",
            local_date=date(2026, 12, 21),
            outcome="sending",
            plan_workout_ids=["0b7f0c2e-0000-4000-8000-000000000001"],
        ),
        expected_active_plan_id="plan-1",
        expected_reminder_time=time(7, 0),
        expected_time_zone="America/New_York",
    )

    assert result.status == expected_status
    assert len(result.subscriptions) == expected_sub_count
    (request,) = requests
    assert request.method == "POST"
    assert request.url.path.endswith("/rpc/claim_workout_reminder_day")
    assert _json(request) == {
        "p_user_id": "athlete-1",
        "p_local_date": "2026-12-21",
        "p_outcome": "sending",
        "p_plan_workout_ids": ["0b7f0c2e-0000-4000-8000-000000000001"],
        "p_max_subscriptions": MAX_PUSH_SUBSCRIPTIONS_PER_ATHLETE,
        "p_expected_active_plan_id": "plan-1",
        "p_expected_reminder_time": "07:00:00",
        "p_expected_time_zone": "America/New_York",
    }


async def test_preferences_merge_only_the_given_columns() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            201,
            json=[
                {
                    "user_id": "athlete-1",
                    "workout_reminders_enabled": False,
                    "workout_reminder_time": "06:30:00",
                    "time_zone": "UTC",
                    "created_at": "2026-12-21T00:00:00+00:00",
                }
            ],
        )

    saved = await _repo(handler).upsert_preferences(
        "athlete-1", {"workout_reminder_time": "06:30:00"}
    )

    (request,) = requests
    assert request.url.params["on_conflict"] == "user_id"
    assert "resolution=merge-duplicates" in request.headers["prefer"]
    assert _json(request) == {"workout_reminder_time": "06:30:00", "user_id": "athlete-1"}
    assert saved.workout_reminder_time == time(6, 30)


async def test_reminder_enable_uses_atomic_rpc_and_omits_unselected_zone() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "status": "enabled",
                "preferences": {
                    "user_id": "athlete-1",
                    "workout_reminders_enabled": True,
                    "workout_reminder_time": "07:00:00",
                    "time_zone": "Europe/Paris",
                },
            },
        )

    status, saved = await _repo(handler).enable_reminders(
        "athlete-1", {"workout_reminders_enabled": True}
    )
    (request,) = requests
    assert request.url.path.endswith("/rpc/enable_workout_reminders")
    assert _json(request) == {
        "p_user_id": "athlete-1",
        "p_time_zone": None,
        "p_reminder_time": None,
    }
    assert status == "enabled"
    assert saved is not None and saved.time_zone == "Europe/Paris"


async def test_missing_preferences_read_as_the_defaults() -> None:
    prefs = await _repo(lambda _request: httpx.Response(200, json=[])).get_preferences("a-1")
    assert prefs.workout_reminders_enabled is False
    assert prefs.workout_reminder_time == time(7, 0)
    assert prefs.time_zone is None


async def test_the_scheduler_reads_only_opted_in_athletes_with_a_zone() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=[])

    await _repo(handler).list_enabled_preferences(500)

    params = requests[0].url.params
    assert params["workout_reminders_enabled"] == "eq.true"
    assert params["time_zone"] == "not.is.null"
    assert params["limit"] == "500"
    assert params["offset"] == "0"


async def test_count_and_offset_enabled_preferences() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-range": "*/2001"})
        return httpx.Response(200, json=[])

    repo = _repo(handler)
    assert await repo.count_enabled_preferences() == 2001
    await repo.list_enabled_preferences(1000, offset=1000)
    assert requests[0].method == "HEAD"
    assert requests[0].url.params["workout_reminders_enabled"] == "eq.true"
    assert requests[0].url.params["time_zone"] == "not.is.null"
    assert requests[1].url.params["offset"] == "1000"
    assert requests[1].url.params["limit"] == "1000"


async def test_workout_window_uses_one_snapshot_per_chunk() -> None:
    requests: list[httpx.Request] = []

    def row(index: int) -> dict[str, Any]:
        return {
            "id": f"w-{index}",
            "plan_id": "plan-1",
            "user_id": "athlete-1",
            "workout_date": "2026-12-21",
            "day_of_week": 0,
            "week_number": 1,
            "sport": "running",
            "title": "Run",
            "workout_type": "tempo",
            "status": "scheduled",
        }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "active_plans": {"athlete-1": "plan-1"},
                "workouts": [row(index) for index in range(1001)],
            },
        )

    active_plans, workouts = await _repo(handler).list_active_plan_workouts_between(
        ["athlete-1"], start=date(2026, 12, 20), end=date(2026, 12, 22)
    )
    assert active_plans == {"athlete-1": "plan-1"}
    assert len(workouts) == 1001
    assert len(requests) == 1
    assert requests[0].url.path.endswith("/rpc/reminder_active_plan_workout_snapshot")
    assert _json(requests[0]) == {
        "p_user_ids": ["athlete-1"],
        "p_start": "2026-12-20",
        "p_end": "2026-12-22",
    }
