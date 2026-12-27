"""Integration tests requiring a live Supabase connection.

Run with:
    bun run db:start          # start local Supabase (once)
    bun run test:db           # uv run pytest -m db tests/python/

These tests are excluded from the default gate (uv run pytest) via
addopts = "-m 'not db'" in pyproject.toml.  They are not run in CI
and must be run manually against a local or preview Supabase project.

Red/green context for migration 20260624055541
--------------------------------------
Before applying 20260624055541_specialization_pct_nullable.sql:
  bun run db:reset            # replay migrations 0001-0004
  bun run test:db             # test_specialization_pct_* RED -> APIError NOT NULL
After applying 20260624055541:
  bun run db:reset            # replay all migrations
  bun run test:db             # all db tests GREEN
"""

import asyncio
import os
import threading
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, cast
from urllib.parse import urlsplit

import psycopg
import pytest
from httpx import ASGITransport, AsyncClient
from postgrest.exceptions import APIError as PostgRESTAPIError
from psycopg.errors import LockNotAvailable
from psycopg.types.json import Jsonb

import api.index as api_index
from backend.engine.training_load import compute_next_load
from backend.models.athlete import (
    AthleteProfile,
    RecoveryLog,
    SportThreshold,
    ThresholdRecalibrationCandidate,
)
from backend.models.auth import UserContext
from backend.models.intervals import IntervalsConnectionCreate
from backend.models.training import Activity, Goal, PlanWorkout, TrainingPlan
from backend.repos.intervals_repo import IntervalsRepository
from backend.repos.supabase_repo import (
    ImageActivitySnapshot,
    RecordNotFoundError,
    SupabaseRepository,
)
from backend.services.intervals import IntervalsOAuthService, TokenCipher
from backend.services.load_rebuild import rebuild_load
from tests.python.local_db import local_db_url
from tests.python.test_fit_laps_sets import _build_interval_ride_fit, _build_zip_bytes

_SUPABASE_CONFIGURED = bool(
    os.environ.get("SUPABASE_URL") and os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
)
# Explicit opt-in prevents accidental live writes when credentials happen to be present
# in the environment (e.g. via .env.local / direnv pointing at a hosted project).
# Set via: RUN_DB_TESTS=1 uv run pytest -m db   (or bun run test:db which sets it).
_RUN_DB_TESTS = os.environ.get("RUN_DB_TESTS") == "1"
_RUN_OAI_TESTS = os.environ.get("RUN_OAI_TESTS") == "1"
_OPENAI_CONFIGURED = bool(os.environ.get("OPENAI_API_KEY"))

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(
        not (_SUPABASE_CONFIGURED and _RUN_DB_TESTS),
        reason=("SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not set, or RUN_DB_TESTS=1 not provided"),
    ),
]


async def _create_activities(repo: SupabaseRepository, rows: list[dict[str, Any]]) -> None:
    """Seed activities through the shadow writer, the only insert path since #533 PR C.

    Batched so a thousand-row history does not open a thousand concurrent requests.
    """
    activities = [Activity.model_validate(row) for row in rows]
    for start in range(0, len(activities), 50):
        await asyncio.gather(
            *(repo.create_activity(activity) for activity in activities[start : start + 50])
        )


@pytest.fixture()
def repo() -> SupabaseRepository:
    return SupabaseRepository()


@pytest.fixture()
async def intervals_repo() -> AsyncIterator[IntervalsRepository]:
    repository = IntervalsRepository()
    try:
        yield repository
    finally:
        await repository.aclose()


@pytest.fixture()
def unique_user() -> str:
    return f"test-{uuid.uuid4()}"


@pytest.mark.asyncio
async def test_upsert_profile_with_null_specialization_pct(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """A multi-sport athlete profile with specialization_pct=None must persist without error.

    This is the canonical regression test for issue #254.  Before migration 20260624055541 this
    raises APIError because the column was NOT NULL.  After 20260624055541 it stores NULL.
    """
    profile = AthleteProfile(
        user_id=unique_user,
        primary_sports=["cycling", "running"],
        coaching_state="onboarding",
        specialization_pct=None,
    )

    saved = await repo.upsert_athlete_profile(profile)

    assert saved.user_id == unique_user
    assert saved.specialization_pct is None
    assert saved.primary_sports == ["cycling", "running"]


@pytest.mark.asyncio
async def test_update_profile_fields_with_null_specialization_pct_preserves_existing(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """Sending specialization_pct=None in a partial update must leave the existing value alone.

    The repo filter drops None values so Postgres is never asked to NULL the column.
    This test proves the filter holds end-to-end: first store a known value, then send
    a partial update with specialization_pct=None, then read back — old value must be
    intact.
    """
    await repo.upsert_athlete_profile(
        AthleteProfile(
            user_id=unique_user,
            specialization_pct=70,
            coaching_state="onboarding",
        )
    )

    await repo.update_athlete_profile_fields(
        unique_user,
        {
            "primary_sports": ["duathlon"],
            "specialization_pct": None,
        },
    )

    refreshed = await repo.get_athlete_profile(unique_user)
    assert refreshed.specialization_pct == 70, (
        "specialization_pct=None in a partial update must be filtered out, "
        "not overwrite the stored value"
    )
    assert refreshed.primary_sports == ["duathlon"]


@pytest.mark.asyncio
async def test_update_profile_fields_can_set_specialization_pct_to_value(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """A non-None specialization_pct value must be written through to the DB."""
    await repo.upsert_athlete_profile(
        AthleteProfile(user_id=unique_user, coaching_state="onboarding")
    )

    updated = await repo.update_athlete_profile_fields(unique_user, {"specialization_pct": 65})

    assert updated.specialization_pct == 65
    refreshed = await repo.get_athlete_profile(unique_user)
    assert refreshed.specialization_pct == 65


@pytest.mark.asyncio
async def test_new_profile_row_has_null_specialization_pct_not_default_80(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """A brand-new profile row must store NULL for specialization_pct, not the old DEFAULT 80.

    This tests the DROP DEFAULT path of migration 20260624055541.  Before that
    migration, omitting the field from the INSERT would fall back to DEFAULT 80.
    After it, the field stores NULL.
    The canonical failure for issue #254 came from the column having no DEFAULT on a
    drifted DB — this test verifies we converge on NULL everywhere.
    """
    await repo.update_athlete_profile_fields(unique_user, {"coaching_state": "onboarding"})

    profile = await repo.get_athlete_profile(unique_user)
    assert profile.specialization_pct is None, (
        "New rows must have NULL specialization_pct, not the old DEFAULT 80"
    )


@pytest.mark.asyncio
async def test_upsert_recovery_log_preserves_metric_and_source_on_partial_second_write(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """A partial recovery log upsert must preserve the stored metric and source.

    Regression for issue #427: a second write that only adds notes must not clear the
    original Garmin metric or source when it conflicts on (user_id, log_date).
    """
    await repo.upsert_athlete_profile(AthleteProfile(user_id=unique_user, coaching_state="active"))
    log_date = date(2026, 7, 3)

    first = await repo.upsert_recovery_log(
        RecoveryLog(
            user_id=unique_user,
            log_date=log_date,
            hrv_ms=48.0,
            source="garmin_api",
        )
    )
    second = await repo.upsert_recovery_log(
        RecoveryLog(user_id=unique_user, log_date=log_date, notes="slept badly")
    )
    refetched = (await repo.list_recovery_logs(unique_user, since=log_date, limit=1))[0]

    assert first.hrv_ms == 48.0
    assert first.source == "garmin_api"
    assert second.hrv_ms == 48.0
    assert second.source == "garmin_api"
    assert second.notes == "slept badly"
    assert refetched.hrv_ms == 48.0
    assert refetched.source == "garmin_api"
    assert refetched.notes == "slept badly"


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["garmin_sidecar", "intervals_sync", "whoop", "eight_sleep"])
async def test_upsert_recovery_log_accepts_new_provenance_sources(
    repo: SupabaseRepository, unique_user: str, source: str
) -> None:
    """recovery_logs_source_check admits any snake_case provenance slug (#428)."""
    await repo.upsert_athlete_profile(AthleteProfile(user_id=unique_user, coaching_state="active"))
    log_date = date(2026, 7, 4)

    saved = await repo.upsert_recovery_log(
        RecoveryLog(user_id=unique_user, log_date=log_date, hrv_ms=50.0, source=source)
    )

    assert saved.source == source


@pytest.mark.asyncio
async def test_get_load_snapshot_on_or_before_uses_live_postgrest_filters(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """The seed lookup must honor date bounds and SQL NULL sport semantics end-to-end."""
    await repo.upsert_athlete_profile(
        AthleteProfile(user_id=unique_user, primary_sports=["cycling"], coaching_state="active")
    )
    client = repo._require_client()
    (
        await client.table("daily_load_snapshots")
        .insert(
            [
                {
                    "user_id": unique_user,
                    "snapshot_date": "2026-07-01",
                    "sport": None,
                    "ctl": 10.0,
                    "atl": 15.0,
                    "tsb": -5.0,
                },
                {
                    "user_id": unique_user,
                    "snapshot_date": "2026-07-03",
                    "sport": None,
                    "ctl": 12.0,
                    "atl": 18.0,
                    "tsb": -6.0,
                },
                {
                    "user_id": unique_user,
                    "snapshot_date": "2026-07-04",
                    "sport": "cycling",
                    "ctl": 40.0,
                    "atl": 45.0,
                    "tsb": -5.0,
                },
                {
                    "user_id": unique_user,
                    "snapshot_date": "2026-07-05",
                    "sport": None,
                    "ctl": 14.0,
                    "atl": 20.0,
                    "tsb": -6.0,
                },
            ]
        )
        .execute()
    )

    exact = await repo.get_load_snapshot_on_or_before(unique_user, date(2026, 7, 3))
    earlier = await repo.get_load_snapshot_on_or_before(unique_user, date(2026, 7, 2))
    missing = await repo.get_load_snapshot_on_or_before(unique_user, date(2026, 6, 30))
    aggregate = await repo.get_load_snapshot_on_or_before(unique_user, date(2026, 7, 4))
    cycling = await repo.get_load_snapshot_on_or_before(
        unique_user, date(2026, 7, 4), sport="cycling"
    )

    assert exact is not None and exact.snapshot_date == date(2026, 7, 3)
    assert earlier is not None and earlier.snapshot_date == date(2026, 7, 1)
    assert missing is None
    assert aggregate is not None and aggregate.snapshot_date == date(2026, 7, 3)
    assert aggregate.sport is None
    assert cycling is not None and cycling.snapshot_date == date(2026, 7, 4)
    assert cycling.sport == "cycling"


@pytest.mark.asyncio
async def test_update_goal_course_profile_notes_merges_without_losing_sibling_keys(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """Concurrent notes writes retain the latest value and every existing profile key."""
    await repo.upsert_athlete_profile(
        AthleteProfile(user_id=unique_user, coaching_state="onboarding")
    )
    goal = await repo.create_goal(
        Goal(
            user_id=unique_user,
            goal_type="event",
            title="Hill climb race",
            course_profile={"aid_stations": 3, "terrain": "trail"},
        )
    )
    assert goal.id is not None

    await asyncio.gather(
        repo.update_goal_course_profile_notes(goal.id, unique_user, "First note."),
        repo.update_goal_course_profile_notes(goal.id, unique_user, "Second note."),
    )

    updated = await repo.get_goal(goal.id, unique_user)
    assert updated.course_profile is not None
    assert updated.course_profile["aid_stations"] == 3
    assert updated.course_profile["terrain"] == "trail"
    assert updated.course_profile["notes"] in {"First note.", "Second note."}


@pytest.mark.asyncio
async def test_user_chat_message_snapshot_counts_live_rows_with_the_same_request(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """Live PostgREST returns the exact user-message count with the rows (#687).

    The count must cover rows past the limit, so a truncated read is detectable, and must
    exclude the athlete's assistant rows, which the provenance lookup never matches.
    """
    thread = await repo.get_or_create_chat_thread(unique_user, include_messages=False)
    for role, text in (
        ("user", "first"),
        ("assistant", "reply"),
        ("user", "second"),
        ("user", "third"),
    ):
        await repo.create_chat_message(
            thread_id=thread.id,
            user_id=unique_user,
            role=role,
            parts=[{"type": "text", "text": text}],
        )

    truncated, truncated_total = await repo.list_user_chat_message_snapshot(thread.id, limit=2)
    full, full_total = await repo.list_user_chat_message_snapshot(thread.id, limit=10)

    assert (len(truncated), truncated_total) == (2, 3)
    assert full_total == 3
    assert [message.parts[0]["text"] for message in full] == ["first", "second", "third"]


@pytest.mark.asyncio
async def test_chat_history_search_isolates_athletes_and_applies_live_filters(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """Live PostgREST search enforces athlete isolation, role/date filters, and read-only reads."""
    from backend.models.chat import ChatHistorySearchRequest
    from backend.services.chat import ChatService

    other_user = f"test-other-{uuid.uuid4()}"
    brand_new_user = f"test-empty-{uuid.uuid4()}"
    service = ChatService(repo=repo, r2_service=cast(Any, object()))

    owner_thread = await repo.get_or_create_chat_thread(unique_user, include_messages=False)
    other_thread = await repo.get_or_create_chat_thread(other_user, include_messages=False)
    saved_user_msg = await repo.create_chat_message(
        thread_id=owner_thread.id,
        user_id=unique_user,
        role="user",
        parts=[{"type": "text", "text": "Swapped Tuesday intervals for Z2 due to travel."}],
    )
    await repo.create_chat_message(
        thread_id=owner_thread.id,
        user_id=unique_user,
        role="assistant",
        parts=[{"type": "text", "text": "Good call keeping Tuesday Z2 easy during travel."}],
    )
    await repo.create_chat_message(
        thread_id=other_thread.id,
        user_id=other_user,
        role="user",
        parts=[{"type": "text", "text": "Other athlete travel swap secret."}],
    )

    saved_date_utc = saved_user_msg.created_at.astimezone(UTC).date()
    result = await service.search_messages(
        unique_user,
        ChatHistorySearchRequest(
            query="travel",
            role="user",
            after=saved_date_utc,
            before=saved_date_utc,
            limit=5,
        ),
    )
    assert [match.message_id for match in result.matches] == [saved_user_msg.id]
    assert all(match.thread_id == owner_thread.id for match in result.matches)

    cross_thread = await service.search_messages(
        unique_user,
        ChatHistorySearchRequest(query="secret", thread_id=uuid.UUID(other_thread.id)),
    )
    assert cross_thread.matches == []

    # Searching an athlete with no thread must stay read-only and create nothing.
    empty = await service.search_messages(
        brand_new_user, ChatHistorySearchRequest(query="anything")
    )
    assert empty.matches == []
    assert await repo.get_chat_thread(brand_new_user) is None


@pytest.mark.asyncio
async def test_create_training_plan_atomic_rpc_returns_persisted_plan(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """`create_training_plan` must round-trip the atomic RPC against a real DB.

    Regression for the `KeyError: 0` 500 in `/api/engine/generate-plan-structure`
    (Sentry PYTHON-FASTAPI-T). `create_training_plan_atomic` is declared
    `returns public.training_plans` (a single composite row), so PostgREST returns
    the row as a JSON object, not an array. The repo previously indexed it as a list
    (`rows[0]`), which raises `KeyError: 0` on the dict. Unit tests missed this because
    their fake RPC client returned a list — only a live PostgREST call exercises the
    real object shape. The RPC also `for update`s athlete_profiles, so a profile row
    must exist first or it raises P0002 (`Athlete profile not found`) instead.
    """
    await repo.upsert_athlete_profile(
        AthleteProfile(user_id=unique_user, primary_sports=["running"], coaching_state="active")
    )
    plan = TrainingPlan(
        user_id=unique_user,
        title="Half-marathon build",
        plan_type="full_cycle",
        start_date=date(2026, 7, 14),
        end_date=date(2026, 8, 29),
        phases=[{"name": "base", "start_week": 1, "end_week": 4}],
        generation_context={"training_model": "performance"},
        weekly_tss_target=380.0,
        weekly_hours_target=8.0,
    )

    created = await repo.create_training_plan(plan)

    assert created.id is not None
    assert created.user_id == unique_user
    assert created.status == "active"
    assert created.title == "Half-marathon build"


@pytest.mark.asyncio
async def test_recalibration_candidate_decision_claim_and_threshold_write_are_atomic(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """Concurrent accepts produce one decision and one active threshold."""
    await repo.upsert_athlete_profile(
        AthleteProfile(user_id=unique_user, primary_sports=["running"], coaching_state="active")
    )
    candidate = await repo.create_recalibration_candidate(
        ThresholdRecalibrationCandidate(
            user_id=unique_user,
            sport="running",
            confidence="high",
            evidence_activity_id="activity-1",
            explanation="Faster 5K.",
            candidate_threshold=SportThreshold(
                user_id=unique_user,
                sport="running",
                lt2_pace_sec_per_km=250,
                source="file",
            ),
        )
    )
    threshold = candidate.candidate_threshold.model_copy(update={"id": None})
    barrier = threading.Barrier(2)

    def decide() -> object:
        local_repo = SupabaseRepository()
        barrier.wait(timeout=5)
        return asyncio.run(
            local_repo.decide_recalibration_candidate(
                user_id=unique_user,
                candidate_id=candidate.id or "",
                status="accepted",
                threshold=threshold,
            )
        )

    outcomes = await asyncio.gather(
        asyncio.to_thread(decide),
        asyncio.to_thread(decide),
        return_exceptions=True,
    )

    assert sum(not isinstance(outcome, BaseException) for outcome in outcomes) == 1
    assert sum(isinstance(outcome, RecordNotFoundError) for outcome in outcomes) == 1
    active_thresholds = await repo.get_active_thresholds(unique_user)
    assert len(active_thresholds) == 1
    assert active_thresholds[0].lt2_pace_sec_per_km == 250
    history_response = (
        await repo._require_client()
        .table("sport_thresholds")
        .select("id")
        .eq("user_id", unique_user)
        .eq("sport", "running")
        .execute()
    )
    assert len(history_response.data or []) == 1


@pytest.mark.asyncio
async def test_replace_intervals_connection_serializes_concurrent_replaces(
    repo: SupabaseRepository, unique_user: str, intervals_repo: IntervalsRepository
) -> None:
    """Concurrent replaces both succeed and leave exactly one active connection.

    Before migration 20260719000000 the repo revoked and inserted in two
    independent PostgREST calls, so two interleaved replaces raced the partial
    unique index (intervals_connections_user_active_idx) and the loser failed
    with a unique violation. The atomic RPC serializes per user via an advisory
    lock: the later committer revokes the earlier row and becomes active.
    """
    await repo.upsert_athlete_profile(
        AthleteProfile(user_id=unique_user, primary_sports=["cycling"], coaching_state="active")
    )
    barrier = asyncio.Barrier(2)

    async def replace(athlete_id: str) -> object:
        await asyncio.wait_for(barrier.wait(), timeout=5)
        return await intervals_repo.replace_connection(
            IntervalsConnectionCreate(
                user_id=unique_user,
                intervals_athlete_id=athlete_id,
                intervals_athlete_name="Nigel",
                scopes=["ACTIVITY:READ"],
                access_token_ciphertext=f"ciphertext-{athlete_id}",
                token_type="Bearer",
            )
        )

    outcomes = await asyncio.gather(
        replace("i111"),
        replace("i222"),
        return_exceptions=True,
    )

    assert not any(isinstance(outcome, BaseException) for outcome in outcomes), outcomes
    rows_response = (
        await repo._require_client()
        .table("intervals_connections")
        .select("id, revoked_at")
        .eq("user_id", unique_user)
        .execute()
    )
    rows = rows_response.data or []
    assert len(rows) == 2
    assert sum(1 for row in rows if row["revoked_at"] is None) == 1
    active = await intervals_repo.get_active_connection(unique_user)
    assert active is not None


@pytest.mark.asyncio
async def test_async_intervals_connection_lifecycle(
    repo: SupabaseRepository,
    unique_user: str,
    intervals_repo: IntervalsRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read, decrypt, and revoke a connection through the service and real async client."""
    monkeypatch.setattr(api_index.settings, "intervals_token_encryption_secret", "db-test-key")
    monkeypatch.setattr(api_index.settings, "intervals_dev_api_key", "")
    monkeypatch.setattr(api_index.settings, "intervals_dev_athlete_id", "")
    await repo.upsert_athlete_profile(
        AthleteProfile(user_id=unique_user, primary_sports=["cycling"], coaching_state="active")
    )
    service = IntervalsOAuthService(repository=intervals_repo)
    assert not (await service.get_status(unique_user)).connected
    saved = await intervals_repo.replace_connection(
        IntervalsConnectionCreate(
            user_id=unique_user,
            intervals_athlete_id="i123",
            access_token_ciphertext=TokenCipher("db-test-key").encrypt("db-upstream-token"),
            scopes=["ACTIVITY:READ"],
        )
    )
    status = await service.get_status(unique_user)
    assert status.connected
    assert status.intervals_athlete_id == saved.intervals_athlete_id
    assert (await service.resolve_auth(unique_user)).auth_header == {
        "Authorization": "Bearer db-upstream-token"
    }
    assert not (await service.disconnect(unique_user)).connected
    assert await intervals_repo.get_active_connection(unique_user) is None
    assert not await intervals_repo.revoke_active_connection(unique_user)


@pytest.mark.asyncio
async def test_replace_intervals_connection_rpc_rejects_empty_required_fields(
    repo: SupabaseRepository, unique_user: str, intervals_repo: IntervalsRepository
) -> None:
    """The migration's own guard clauses reject blank required inputs.

    `IntervalsConnectionCreate` does not itself forbid empty strings, so the
    RPC's `nullif(..., '') is null` checks are the only thing stopping a
    caller from replacing a connection with a useless `user_id` or
    `intervals_athlete_id`. Calls the RPC directly (bypassing the repo, which
    only ever forwards a validated model) to exercise the guard itself.
    """
    client = repo._require_client()

    with pytest.raises(PostgRESTAPIError, match="user_id is required"):
        (
            await client.rpc(
                "replace_intervals_connection",
                {
                    "p_user_id": "",
                    "p_intervals_athlete_id": "i111",
                    "p_intervals_athlete_name": "Nigel",
                    "p_scopes": ["ACTIVITY:READ"],
                    "p_access_token_ciphertext": "ciphertext",
                    "p_token_type": "Bearer",
                },
            ).execute()
        )

    with pytest.raises(PostgRESTAPIError, match="intervals_athlete_id is required"):
        (
            await client.rpc(
                "replace_intervals_connection",
                {
                    "p_user_id": unique_user,
                    "p_intervals_athlete_id": "",
                    "p_intervals_athlete_name": "Nigel",
                    "p_scopes": ["ACTIVITY:READ"],
                    "p_access_token_ciphertext": "ciphertext",
                    "p_token_type": "Bearer",
                },
            ).execute()
        )

    with pytest.raises(PostgRESTAPIError, match="access_token_ciphertext is required"):
        (
            await client.rpc(
                "replace_intervals_connection",
                {
                    "p_user_id": unique_user,
                    "p_intervals_athlete_id": "i111",
                    "p_intervals_athlete_name": "Nigel",
                    "p_scopes": ["ACTIVITY:READ"],
                    "p_access_token_ciphertext": "",
                    "p_token_type": "Bearer",
                },
            ).execute()
        )

    active = await intervals_repo.get_active_connection(unique_user)
    assert active is None, "a rejected replacement must not leave a partial row behind"


@pytest.mark.asyncio
async def test_replace_intervals_connection_rpc_defaults_missing_scopes_and_token_type(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """`p_scopes IS NULL` and blank `p_token_type` must fall back to `{}` / `Bearer`.

    The repo always forwards `IntervalsConnectionCreate`'s Python-side defaults, so
    only a direct RPC call (as a raw PostgREST client would send) exercises the
    migration's own `coalesce()` fallbacks.
    """
    await repo.upsert_athlete_profile(
        AthleteProfile(user_id=unique_user, primary_sports=["cycling"], coaching_state="active")
    )
    client = repo._require_client()

    response = await client.rpc(
        "replace_intervals_connection",
        {
            "p_user_id": unique_user,
            "p_intervals_athlete_id": "i333",
            "p_intervals_athlete_name": None,
            "p_scopes": None,
            "p_access_token_ciphertext": "ciphertext-i333",
            "p_token_type": "",
        },
    ).execute()

    row = response.data
    assert row["scopes"] == []
    assert row["token_type"] == "Bearer"


@pytest.mark.asyncio
async def test_create_training_plan_supersedes_prior_active_plan(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """A second `create_training_plan` must flip the prior active plan to superseded.

    Exercises the atomic supersede-then-insert path of `create_training_plan_atomic`
    end-to-end against a live DB, guarding the single-active-plan invariant.
    """
    await repo.upsert_athlete_profile(
        AthleteProfile(user_id=unique_user, primary_sports=["running"], coaching_state="active")
    )
    first = await repo.create_training_plan(
        TrainingPlan(
            user_id=unique_user,
            title="First",
            plan_type="weekly",
            start_date=date(2026, 7, 14),
            end_date=date(2026, 8, 14),
        )
    )
    second = await repo.create_training_plan(
        TrainingPlan(
            user_id=unique_user,
            title="Second",
            plan_type="weekly",
            start_date=date(2026, 7, 21),
            end_date=date(2026, 8, 21),
        )
    )

    active = await repo.get_active_plan(unique_user)
    assert active is not None
    assert active.id == second.id
    assert active.id != first.id


@pytest.mark.skipif(
    not (_RUN_OAI_TESTS and _OPENAI_CONFIGURED),
    reason="RUN_OAI_TESTS=1 and OPENAI_API_KEY are required for the activity text DB test.",
)
@pytest.mark.asyncio
async def test_save_activity_from_text_endpoint_persists_real_activity_summary(
    monkeypatch: pytest.MonkeyPatch,
    repo: SupabaseRepository,
    unique_user: str,
) -> None:
    await repo.upsert_athlete_profile(
        AthleteProfile(
            user_id=unique_user,
            coaching_state="active",
            max_hr_bpm=195,
            resting_hr_bpm=52,
        )
    )
    await repo.upsert_sport_threshold(
        SportThreshold(
            user_id=unique_user,
            sport="cycling",
            lt1_power_watts=180,
            lt2_power_watts=250,
            lt1_hr_bpm=145,
            lt2_hr_bpm=174,
        )
    )

    previous_override = api_index.app.dependency_overrides.get(
        api_index.require_user_context,
        None,
    )
    had_previous_override = api_index.require_user_context in api_index.app.dependency_overrides
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id=unique_user,
        scopes=["activities:write"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", repo)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/save-activity-from-text",
                json={
                    "text": (
                        "Volunteer Park crit, Sat 13 Jun 2026 — 45 min race start at "
                        "~12:56-13:00. Report: in race ~19 minutes then blew up; avg HR "
                        "183 bpm, max 193 bpm; avg power 198 W, NP 243 W; I ate one "
                        "Maurten Gel 100 and drank some Skratch; short high-power surges "
                        "up to ~450 W for 8-15s."
                    )
                },
            )
    finally:
        if had_previous_override:
            api_index.app.dependency_overrides[api_index.require_user_context] = cast(
                Callable[..., Any],
                previous_override,
            )
        else:
            api_index.app.dependency_overrides.pop(api_index.require_user_context, None)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "saved"
    saved_activity = await repo.get_activity(unique_user, body["activity"]["id"])
    assert saved_activity.source == "text_extract"
    assert saved_activity.activity_summary["schema"] == "activity_summary_v1"
    assert saved_activity.activity_summary["fueling"]["carbs_g"] > 0
    assert saved_activity.activity_summary["fueling"]["calories_kcal"] > 0
    assert saved_activity.activity_summary["food_items"]
    assert saved_activity.activity_summary["thresholds_used"]["ftp_w"] == 250


@pytest.mark.asyncio
async def test_daily_activity_tss_pages_and_isolates_live_rows(repo: SupabaseRepository) -> None:
    """Exercise real UUID ordering, date filters, and pagination beyond the API row limit."""
    owner = f"test-load-{uuid.uuid4()}"
    other = f"test-load-{uuid.uuid4()}"
    day = date(2026, 7, 3)
    previous = date(2026, 7, 2)
    client = repo._require_client()
    try:
        for user_id in (owner, other):
            await repo.upsert_athlete_profile(AthleteProfile(user_id=user_id))
        rows: list[dict[str, Any]] = [
            {
                "user_id": owner,
                "sport": "cycling",
                "activity_date": day.isoformat(),
                "tss": 1.0,
            }
            for _ in range(1101)
        ]
        rows.extend(
            [
                {"user_id": owner, "sport": "cycling", "activity_date": "2026-07-02", "tss": 84},
                {"user_id": owner, "sport": "running", "activity_date": "2026-07-03", "tss": 42},
                {"user_id": owner, "sport": "cycling", "activity_date": "2026-07-03", "tss": None},
                {"user_id": owner, "sport": "cycling", "activity_date": "2026-07-01", "tss": 999},
                {"user_id": owner, "sport": "cycling", "activity_date": "2026-07-04", "tss": 999},
                {"user_id": other, "sport": "cycling", "activity_date": "2026-07-03", "tss": 999},
            ]
        )
        await _create_activities(repo, rows)

        aggregate = await repo.get_daily_activity_tss(owner, since=previous, through=day)
        cycling = await repo.get_daily_activity_tss(
            owner, since=previous, through=day, sport="cycling"
        )
        assert aggregate == {previous: 84.0, day: 1143.0}
        assert cycling == {previous: 84.0, day: 1101.0}
        assert await repo.get_daily_activity_tss(other, since=day, through=day) == {day: 999.0}
    finally:
        await client.table("athlete_profiles").delete().in_("user_id", [owner, other]).execute()


@pytest.mark.asyncio
async def test_load_snapshot_upserts_replace_aggregate_and_preserve_sports(
    repo: SupabaseRepository,
) -> None:
    """NULL aggregate keys must conflict just like concrete sport keys."""
    owner = f"test-snapshot-{uuid.uuid4()}"
    other = f"test-snapshot-{uuid.uuid4()}"
    day = date(2026, 7, 3)
    client = repo._require_client()
    try:
        for user_id in (owner, other):
            await repo.upsert_athlete_profile(AthleteProfile(user_id=user_id))
        await repo.upsert_load_snapshots(other, [{"snapshot_date": day, "daily_tss": 21.0}])
        for sport in (None, "cycling", "running"):
            await repo.upsert_load_snapshots(
                owner, [{"snapshot_date": day, "daily_tss": 42.0}], sport=sport
            )
            await repo.upsert_load_snapshots(
                owner, [{"snapshot_date": day, "daily_tss": 84.0}], sport=sport
            )
        rows = (
            await client.table("daily_load_snapshots")
            .select("sport,daily_tss")
            .eq("user_id", owner)
            .execute()
        ).data
        assert len(rows) == 3
        assert {row["sport"]: row["daily_tss"] for row in rows} == {
            None: 84.0,
            "cycling": 84.0,
            "running": 84.0,
        }
        other_snapshot = await repo.get_latest_load(other)
        assert other_snapshot is not None and other_snapshot.daily_tss == 21.0
    finally:
        await client.table("athlete_profiles").delete().in_("user_id", [owner, other]).execute()


@pytest.mark.asyncio
@pytest.mark.parametrize("sport", [None, "cycling"])
async def test_large_history_rebuild_is_idempotent_through_live_database(
    repo: SupabaseRepository, monkeypatch, sport: str | None
) -> None:
    owner = f"test-rebuild-{uuid.uuid4()}"
    today = date.today()
    since = today - timedelta(days=2)
    seed_date = since - timedelta(days=1)
    client = repo._require_client()

    def context() -> UserContext:
        return UserContext(user_id=owner, scopes=["plans:write"], client_id="test", grant_id="test")

    try:
        await repo.upsert_athlete_profile(AthleteProfile(user_id=owner))
        await repo.upsert_load_snapshots(
            owner, [{"snapshot_date": seed_date, "ctl": 12.0, "atl": 18.0}], sport=sport
        )
        await _create_activities(
            repo,
            [
                {
                    "user_id": owner,
                    "sport": "cycling",
                    "activity_date": today.isoformat(),
                    "tss": 1,
                }
                for _ in range(1101)
            ]
            + [
                {
                    "user_id": owner,
                    "sport": "cycling",
                    "activity_date": since.isoformat(),
                    "tss": 84,
                }
            ],
        )
        monkeypatch.setattr(api_index, "repo", repo)
        api_index.app.dependency_overrides[api_index.require_user_context] = context
        async with AsyncClient(
            transport=ASGITransport(app=api_index.app), base_url="http://testserver"
        ) as http:
            first = await http.post(
                "/api/engine/recompute-load", json={"since": since.isoformat(), "sport": sport}
            )
            second = await http.post(
                "/api/engine/recompute-load", json={"since": since.isoformat(), "sport": sport}
            )
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json()
        assert second.json()["seed_date"] == seed_date.isoformat()
        assert second.json()["snapshots_written"] == 3
        rows = (
            await client.table("daily_load_snapshots")
            .select("snapshot_date,sport,daily_tss,ctl,atl,tsb")
            .eq("user_id", owner)
            .order("snapshot_date")
            .execute()
        ).data
        assert len(rows) == 4  # One seed plus three days, even after two aggregate rebuilds.
        ctl, atl = 12.0, 18.0
        for row, tss in zip(rows[1:], [84.0, 0.0, 1101.0], strict=True):
            ctl, atl, tsb = compute_next_load(ctl, atl, tss)
            assert row["sport"] == sport
            assert row["daily_tss"] == tss
            assert (row["ctl"], row["atl"], row["tsb"]) == (
                round(ctl, 1),
                round(atl, 1),
                round(tsb, 1),
            )
        current = await repo.get_latest_load(owner, sport=sport)
        assert current is not None
        assert current.snapshot_date == today
        assert current.ctl == second.json()["latest_ctl"] == round(ctl, 1)
    finally:
        await client.table("athlete_profiles").delete().eq("user_id", owner).execute()


@pytest.mark.parametrize("zip_upload", [False, True])
async def test_power_fit_upload_writes_tss_and_snapshots(
    repo: SupabaseRepository, unique_user: str, monkeypatch, zip_upload: bool
) -> None:
    today = date.today()
    ride_day = today - timedelta(days=1)
    fit = _build_interval_ride_fit(datetime.combine(ride_day, time(12), UTC))
    filename = "bundle.zip" if zip_upload else "ride.fit"
    key = f"users/{unique_user}/{filename}"
    content_type = "application/zip" if zip_upload else "application/vnd.garmin.fit"
    endpoint = "process-uploaded-zip" if zip_upload else "process-uploaded-file"

    async def download(*, user_id: str, object_key: str) -> bytes:
        assert (user_id, object_key) == (unique_user, key)
        return _build_zip_bytes({"ride.fit": fit}) if zip_upload else fit

    monkeypatch.setattr(api_index.r2_service, "download_file_bytes", download)
    monkeypatch.setattr(api_index, "repo", repo)
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id=unique_user, scopes=["activities:write"], client_id="test", grant_id="test"
    )

    try:
        async with AsyncClient(
            transport=ASGITransport(app=api_index.app), base_url="http://testserver"
        ) as client:
            ftp_response = await client.post(
                "/api/engine/record-cycling-ftp",
                json={"ftp_watts": 250, "effective_from": ride_day.isoformat()},
            )
            assert ftp_response.status_code == 200, ftp_response.text
            latest_ftp = await client.post(
                "/api/engine/record-cycling-ftp",
                json={"ftp_watts": 300, "effective_from": today.isoformat()},
            )
            assert latest_ftp.status_code == 200, latest_ftp.text
            payload = {"filename": filename, "object_key": key, "content_type": content_type}
            response = await client.post(f"/api/engine/{endpoint}", json=payload)
            assert response.status_code == 200, response.text
            result = response.json()
            assert result["load_rebuild"] == "updated"
            activity = result["processed"][0]["activity"] if zip_upload else result["activity"]
            assert activity["normalized_power_watts"] == 240
            assert activity["intensity_factor"] == 0.96
            assert activity["activity_summary"]["thresholds_used"]["ftp_w"] == 250
            assert activity["tss"] == 59.9

            # Use the table, not get_latest_load, so a read can't hide a missing upload rebuild.
            rows = (
                await repo._require_client()
                .table("daily_load_snapshots")
                .select("*")
                .eq("user_id", unique_user)
                .eq("snapshot_date", ride_day.isoformat())
                .execute()
            ).data
            assert {(row["sport"], row["daily_tss"]) for row in rows} == {
                (None, 59.9),
                ("cycling", 59.9),
            }
            assert all(row["ctl"] > 0 for row in rows)
            replay = await client.post(f"/api/engine/{endpoint}", json=payload)
            if zip_upload:
                assert replay.json()["processed"][0]["activity_id"] == activity["id"]
            else:
                assert replay.status_code == 409
                assert replay.json()["detail"]["activity_id"] == activity["id"]
    finally:
        await (
            repo._require_client()
            .table("athlete_profiles")
            .delete()
            .eq("user_id", unique_user)
            .execute()
        )


async def test_image_workouts_save_once_with_screenshot_provenance(
    repo: SupabaseRepository, unique_user: str, monkeypatch
) -> None:
    """Rows read from one image share its key, record screenshot evidence and save once."""
    day = date.today() - timedelta(days=2)
    image_key = f"users/{unique_user}/chat-attachment/training-log.png"
    await repo.upsert_athlete_profile(
        AthleteProfile(user_id=unique_user, max_hr_bpm=190, resting_hr_bpm=50)
    )
    blank = dict.fromkeys(
        (
            "title",
            "distance_meters",
            "elevation_gain_meters",
            "avg_hr_bpm",
            "max_hr_bpm",
            "avg_power_watts",
            "tss",
            "confirmed_distinct",
        )
    )
    payload = {
        "image_url": image_key,
        "source_app": "Garmin Connect",
        "activities": [
            {
                **blank,
                "activity_date": day.isoformat(),
                "sport": "Run",
                "duration_seconds": 1800,
                "avg_hr_bpm": 150,
            },
            {**blank, "activity_date": day.isoformat(), "sport": "Walk", "duration_seconds": 2400},
        ],
    }
    monkeypatch.setattr(api_index, "repo", repo)
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id=unique_user, scopes=["metrics:write"], client_id="test", grant_id="test"
    )

    try:
        async with AsyncClient(
            transport=ASGITransport(app=api_index.app), base_url="http://testserver"
        ) as client:
            response = await client.post("/api/engine/save-activities-from-image", json=payload)
            assert response.status_code == 200, response.text
            body = response.json()
            assert (body["saved_count"], body["load_rebuild"]) == (2, "updated")
            for result in body["results"]:
                assert result["activity"]["source"] == "screenshot_extract"
                [source] = await repo.list_live_activity_sources(
                    unique_user, result["activity"]["id"]
                )
                assert (source.provider, source.ingest_format, source.object_key) == (
                    "unknown",
                    "screenshot",
                    image_key,
                )
                assert source.raw_extraction is not None
                assert source.raw_extraction["entered_from"] == "image"

            corrected = await repo.get_activity(unique_user, body["results"][0]["activity"]["id"])
            corrected.activity_date = day - timedelta(days=1)
            await repo.update_activity(corrected)

            replay = await client.post("/api/engine/save-activities-from-image", json=payload)
            assert replay.status_code == 200, replay.text
            assert (replay.json()["saved_count"], replay.json()["duplicate_count"]) == (0, 2)
            assert len(await repo.list_activities(unique_user)) == 2
    finally:
        await (
            repo._require_client()
            .table("athlete_profiles")
            .delete()
            .eq("user_id", unique_user)
            .execute()
        )


@pytest.mark.parametrize("confirmed", [False, True])
async def test_image_candidate_snapshot_includes_keyless_row_after_date_correction(
    repo: SupabaseRepository, unique_user: str, confirmed: bool
) -> None:
    day = date.today() - timedelta(days=2)
    try:
        await repo.upsert_athlete_profile(AthleteProfile(user_id=unique_user))
        saved = await repo.create_activity(
            Activity(
                user_id=unique_user,
                activity_date=day - timedelta(days=1),
                sport="running",
                duration_seconds=1800,
                source="screenshot_extract",
                raw_extraction={
                    "image_row": {"activity_date": day.isoformat(), "sport": "Run"},
                    "athlete_confirmed_distinct": confirmed,
                },
            )
        )
        snapshot = await repo.save_image_activity_batch(
            unique_user,
            window=(day, day),
            image_key=f"users/{unique_user}/chat-attachment/log.png",
        )
        assert isinstance(snapshot, ImageActivitySnapshot)
        assert [activity.id for activity in snapshot.candidates] == [saved.id]
    finally:
        await (
            repo._require_client()
            .table("athlete_profiles")
            .delete()
            .eq("user_id", unique_user)
            .execute()
        )


@pytest.mark.parametrize("with_image_key", [False, True])
async def test_concurrent_equal_image_rows_save_each_distinct_workout_once(
    repo: SupabaseRepository, unique_user: str, monkeypatch, with_image_key: bool
) -> None:
    day = date.today() - timedelta(days=2)
    image_key = f"users/{unique_user}/chat-attachment/log.png" if with_image_key else None
    await repo.upsert_athlete_profile(AthleteProfile(user_id=unique_user))
    monkeypatch.setattr(api_index, "repo", repo)
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id=unique_user, scopes=["metrics:write"], client_id="test", grant_id="test"
    )
    row = {"activity_date": day.isoformat(), "sport": "Run", "duration_seconds": 1800}
    payload = {"image_url": image_key, "activities": [row, row]}
    save_batch = repo.save_image_activity_batch
    both_planned = asyncio.Barrier(2)
    snapshots: list[str] = []

    async def synchronize_writes(*args, **kwargs):
        if (snapshot := kwargs.get("expected_snapshot")) is not None:
            snapshots.append(snapshot)
            if len(snapshots) <= 2:
                # Both requests must plan to insert before either reaches the live RPC.
                await asyncio.wait_for(both_planned.wait(), timeout=10)
        return await save_batch(*args, **kwargs)

    monkeypatch.setattr(repo, "save_image_activity_batch", synchronize_writes)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=api_index.app), base_url="http://testserver"
        ) as client:
            responses = await asyncio.gather(
                *(
                    client.post("/api/engine/save-activities-from-image", json=payload)
                    for _ in range(2)
                )
            )
        assert len(snapshots) == 2 and snapshots[0] == snapshots[1]
        assert all(response.status_code == 200 for response in responses), [
            response.text for response in responses
        ]
        first, second = sorted((r.json() for r in responses), key=lambda r: r["saved_count"])
        assert (first["saved_count"], first["duplicate_count"]) == (0, 2)
        assert (second["saved_count"], second["duplicate_count"]) == (2, 0)
        ids = {r["activity"]["id"] for r in second["results"]}
        assert ids == {r["existing_activity"]["id"] for r in first["results"]}
        assert len(ids) == 2
        assert {activity.id for activity in await repo.list_activities(unique_user)} == ids
        for activity_id in ids:
            [source] = await repo.list_live_activity_sources(unique_user, activity_id)
            assert (source.ingest_format, source.object_key) == ("screenshot", image_key)
    finally:
        await (
            repo._require_client()
            .table("athlete_profiles")
            .delete()
            .eq("user_id", unique_user)
            .execute()
        )


async def test_same_day_tss_edit_invalidates_in_flight_load_write(
    repo: SupabaseRepository, unique_user: str
) -> None:
    today = date.today()
    client = repo._require_client()
    try:
        await repo.upsert_athlete_profile(AthleteProfile(user_id=unique_user))
        saved = await repo.create_activity(
            Activity(user_id=unique_user, sport="cycling", activity_date=today, tss=50)
        )
        work = await repo.request_load_rebuild(unique_user, None, today)
        await client.table("activities").update({"tss": 80}).eq("id", saved.id).execute()
        stale = await rebuild_load(repo, unique_user, work, today, automatic=True)
        assert not stale.published
        rows = (
            await client.table("daily_load_snapshots")
            .select("id")
            .eq("user_id", unique_user)
            .execute()
        ).data
        assert rows == []

        current = await repo.get_latest_load(unique_user)
        assert current is not None and current.daily_tss == 80
        cycling = await repo.get_latest_load(unique_user, sport="cycling")
        assert cycling is not None and cycling.daily_tss == 80
    finally:
        await client.table("athlete_profiles").delete().eq("user_id", unique_user).execute()


async def _seed_two_workouts_and_activity(
    repo: SupabaseRepository, user_id: str
) -> tuple[str, str, str]:
    """Seed two scheduled workouts and one activity; return (w1_id, w2_id, activity_id)."""
    await repo.upsert_athlete_profile(
        AthleteProfile(user_id=user_id, primary_sports=["cycling"], coaching_state="active")
    )
    plan = await repo.create_training_plan(
        TrainingPlan(
            user_id=user_id,
            title="Link test",
            plan_type="weekly",
            start_date=date(2026, 10, 5),
            end_date=date(2026, 10, 11),
        )
    )
    w1, w2 = await repo.create_plan_workouts(
        [
            PlanWorkout(
                plan_id=plan.id or "",
                user_id=user_id,
                workout_date=date(2026, 10, 10),
                day_of_week=5,
                week_number=1,
                sport="cycling",
                title="Endurance 1",
                workout_type="endurance",
            ),
            PlanWorkout(
                plan_id=plan.id or "",
                user_id=user_id,
                workout_date=date(2026, 10, 11),
                day_of_week=6,
                week_number=1,
                sport="cycling",
                title="Endurance 2",
                workout_type="endurance",
            ),
        ]
    )
    activity = await repo.create_activity(
        Activity(user_id=user_id, sport="cycling", activity_date=date(2026, 10, 10))
    )
    return w1.id or "", w2.id or "", activity.id or ""


@pytest.fixture()
async def local_plan_match_rows(
    repo: SupabaseRepository, unique_user: str
) -> AsyncIterator[tuple[str, str, str]]:
    if urlsplit(os.environ["SUPABASE_URL"]).hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise pytest.skip.Exception(
            "Needs PostgREST and a direct connection to the same local Supabase stack"
        )
    try:
        yield await _seed_two_workouts_and_activity(repo, unique_user)
    finally:
        await (
            repo._require_client()
            .table("athlete_profiles")
            .delete()
            .eq("user_id", unique_user)
            .execute()
        )


def _replacement_plan(user_id: str, start_date: date) -> TrainingPlan:
    return TrainingPlan(
        user_id=user_id,
        title="Replacement training plan",
        plan_type="weekly",
        start_date=start_date,
        end_date=start_date + timedelta(days=6),
    )


@pytest.mark.parametrize("guard_revision", [False, True], ids=["ordinary", "guarded"])
async def test_automatic_match_rejects_a_plan_being_replaced(
    repo: SupabaseRepository,
    unique_user: str,
    local_plan_match_rows: tuple[str, str, str],
    guard_revision: bool,
) -> None:
    workout_id, deleted_workout_id, activity_id = local_plan_match_rows
    candidate = await repo.get_plan_workout(unique_user, workout_id)
    activity = await repo.get_activity(unique_user, activity_id)
    assert activity.updated_at is not None
    replacement = _replacement_plan(unique_user, candidate.workout_date + timedelta(days=1))

    async def assert_match_refused() -> None:
        with pytest.raises(PostgRESTAPIError, match="Training plan") as exc:
            await asyncio.wait_for(
                repo.match_plan_workout_to_activity(
                    user_id=unique_user,
                    workout_id=workout_id,
                    activity_id=activity_id,
                    completion_source="auto_matched",
                    expected_activity_updated_at=activity.updated_at if guard_revision else None,
                ),
                timeout=5,
            )
        assert exc.value.code == "40001"

    async with await psycopg.AsyncConnection.connect(local_db_url()) as planner:
        await planner.execute(
            "select public.create_training_plan_atomic(%s)",
            (Jsonb(replacement.model_dump(mode="json")),),
        )
        # A concurrent reader still sees the old plan as active until the replacement commits.
        observed = await repo.get_active_plan(unique_user)
        assert observed is not None and observed.id == candidate.plan_id
        await assert_match_refused()

    # Even after cleanup, this earlier workout stays scheduled on the superseded plan.
    assert (
        await repo.delete_future_scheduled_workouts(
            unique_user, candidate.plan_id, replacement.start_date
        )
        == 1
    )
    with pytest.raises(RecordNotFoundError):
        await repo.get_plan_workout(unique_user, deleted_workout_id)
    await assert_match_refused()
    assert await repo.get_plan_workout(unique_user, workout_id) == candidate
    assert await repo.get_activity(unique_user, activity_id) == activity

    # Only automatic matching is blocked: the athlete can still resolve the historical workout.
    resolved = await repo.resolve_plan_workout_atomic(
        user_id=unique_user,
        workout_id=workout_id,
        outcome="completed",
        activity_id=activity_id,
        source="athlete",
    )
    assert (resolved.actual_activity_id, resolved.completion_source) == (
        activity_id,
        "athlete_confirmed",
    )
    assert (await repo.get_activity(unique_user, activity_id)).planned_workout_id == workout_id


async def test_match_that_locks_the_active_plan_first_survives_replacement_and_cleanup(
    repo: SupabaseRepository, unique_user: str, local_plan_match_rows: tuple[str, str, str]
) -> None:
    workout_id, _, activity_id = local_plan_match_rows
    workout = await repo.get_plan_workout(unique_user, workout_id)
    replacement = _replacement_plan(unique_user, workout.workout_date)

    async with await psycopg.AsyncConnection.connect(local_db_url()) as matcher:
        await matcher.execute(
            "select public.match_plan_workout_to_activity(%s, %s, %s)",
            (unique_user, workout_id, activity_id),
        )
        async with await psycopg.AsyncConnection.connect(local_db_url()) as planner:
            # Replacement cannot supersede the plan while the just-matched link is uncommitted.
            await planner.execute("set local lock_timeout = '500ms'")
            with pytest.raises(LockNotAvailable):
                await planner.execute(
                    "select public.create_training_plan_atomic(%s)",
                    (Jsonb(replacement.model_dump(mode="json")),),
                )
            await planner.rollback()

    # The match commits first. Replacement now succeeds and cleanup preserves the linked pair.
    new_plan = await repo.create_training_plan(replacement)
    assert new_plan.id != workout.plan_id
    assert (
        await repo.delete_future_scheduled_workouts(
            unique_user, workout.plan_id, new_plan.start_date
        )
        == 1
    )
    matched = await repo.get_plan_workout(unique_user, workout_id)
    assert (matched.status, matched.actual_activity_id, matched.completion_source) == (
        "completed",
        activity_id,
        "auto_matched",
    )
    assert (await repo.get_activity(unique_user, activity_id)).planned_workout_id == workout_id


async def test_compliance_summary_reloads_when_plan_is_superseded_before_match_commit(
    repo: SupabaseRepository,
    unique_user: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = datetime.now(UTC).date()
    workout_day = today - timedelta(days=2)
    await repo.upsert_athlete_profile(
        AthleteProfile(user_id=unique_user, primary_sports=["cycling"], coaching_state="active")
    )
    try:
        old_plan = await repo.create_training_plan(
            TrainingPlan(
                user_id=unique_user,
                title="Original plan",
                plan_type="weekly",
                start_date=today - timedelta(days=7),
                end_date=today + timedelta(days=7),
            )
        )
        (old_workout,) = await repo.create_plan_workouts(
            [
                PlanWorkout(
                    plan_id=old_plan.id or "",
                    user_id=unique_user,
                    workout_date=workout_day,
                    day_of_week=workout_day.weekday(),
                    week_number=1,
                    sport="cycling",
                    title="Old endurance ride",
                    workout_type="endurance",
                )
            ]
        )
        activity = await repo.create_activity(
            Activity(user_id=unique_user, sport="cycling", activity_date=workout_day)
        )

        replacement_start = today - timedelta(days=3)
        replacement_workout_id: str | None = None
        original_match = repo.match_plan_workout_to_activity

        async def supersede_before_first_match(**kwargs: Any) -> PlanWorkout:
            nonlocal replacement_workout_id
            if replacement_workout_id is None and kwargs["workout_id"] == old_workout.id:
                new_plan = await repo.create_training_plan(
                    TrainingPlan(
                        user_id=unique_user,
                        title="Replacement plan",
                        plan_type="weekly",
                        start_date=replacement_start,
                        end_date=today + timedelta(days=7),
                    )
                )
                (new_workout,) = await repo.create_plan_workouts(
                    [
                        PlanWorkout(
                            plan_id=new_plan.id or "",
                            user_id=unique_user,
                            workout_date=workout_day,
                            day_of_week=workout_day.weekday(),
                            week_number=1,
                            sport="cycling",
                            title="New endurance ride",
                            workout_type="endurance",
                        )
                    ]
                )
                replacement_workout_id = new_workout.id
            return await original_match(**kwargs)

        monkeypatch.setattr(repo, "match_plan_workout_to_activity", supersede_before_first_match)
        monkeypatch.setattr(api_index, "repo", repo)
        previous_override = api_index.app.dependency_overrides.get(api_index.require_user_context)
        had_override = api_index.require_user_context in api_index.app.dependency_overrides
        api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
            user_id=unique_user,
            scopes=["plans:write"],
            client_id="db-test",
            grant_id="grant-1",
        )
        try:
            async with AsyncClient(
                transport=ASGITransport(app=api_index.app), base_url="http://testserver"
            ) as client:
                response = await client.post("/api/engine/get-compliance-summary", json={})
        finally:
            if had_override:
                api_index.app.dependency_overrides[api_index.require_user_context] = cast(
                    Callable[..., Any], previous_override
                )
            else:
                api_index.app.dependency_overrides.pop(api_index.require_user_context, None)

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        assert body["window"]["start"] == replacement_start.isoformat()
        assert body["totals"]["completed"] == 1
        assert body["totals"]["unconfirmed"] == 0
        assert body["unconfirmed_sessions"] == []
        assert replacement_workout_id is not None
        assert (await repo.get_plan_workout(unique_user, old_workout.id or "")).status == (
            "scheduled"
        )
        assert (
            await repo.get_plan_workout(unique_user, replacement_workout_id)
        ).actual_activity_id == activity.id
        assert (await repo.get_activity(unique_user, activity.id or "")).planned_workout_id == (
            replacement_workout_id
        )
    finally:
        await (
            repo._require_client()
            .table("athlete_profiles")
            .delete()
            .eq("user_id", unique_user)
            .execute()
        )


@pytest.mark.asyncio
async def test_resolve_refuses_activity_already_linked_to_another_workout(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """Issue #467: a second claim on a linked activity raises 22023 and writes nothing."""
    w1, w2, activity_id = await _seed_two_workouts_and_activity(repo, unique_user)
    await repo.match_plan_workout_to_activity(
        user_id=unique_user,
        workout_id=w1,
        activity_id=activity_id,
        completion_source="auto_matched",
    )

    with pytest.raises(PostgRESTAPIError) as resolve_exc:
        await repo.resolve_plan_workout_atomic(
            user_id=unique_user,
            workout_id=w2,
            outcome="completed",
            activity_id=activity_id,
            source="coach",
        )
    assert resolve_exc.value.code == "22023"
    with pytest.raises(PostgRESTAPIError) as match_exc:
        await repo.match_plan_workout_to_activity(
            user_id=unique_user,
            workout_id=w2,
            activity_id=activity_id,
            completion_source="coach_confirmed",
        )
    assert match_exc.value.code == "22023"

    first = await repo.get_plan_workout(unique_user, w1)
    second = await repo.get_plan_workout(unique_user, w2)
    activity = await repo.get_activity(unique_user, activity_id)
    assert (first.status, first.actual_activity_id) == ("completed", activity_id)
    assert (second.status, second.actual_activity_id) == ("scheduled", None)
    assert activity.planned_workout_id == w1

    # The original pair is still consistent, so the intended unlink path works.
    unlinked = await repo.unlink_plan_workout_from_activity(
        user_id=unique_user,
        workout_id=w1,
        activity_id=activity_id,
        expected_activity_updated_at=activity.updated_at,
    )
    assert unlinked.planned_workout_id is None


@pytest.mark.asyncio
async def test_guarded_unlink_rejects_stale_correction(
    repo: SupabaseRepository, unique_user: str
) -> None:
    w1, _w2, activity_id = await _seed_two_workouts_and_activity(repo, unique_user)
    await repo.match_plan_workout_to_activity(
        user_id=unique_user,
        workout_id=w1,
        activity_id=activity_id,
        completion_source="coach_confirmed",
    )
    old = await repo.get_activity(unique_user, activity_id)
    current = await repo.update_activity(old.model_copy(update={"athlete_notes": "newer"}))
    assert old.updated_at is not None and current.updated_at != old.updated_at
    with pytest.raises(PostgRESTAPIError) as exc:
        await repo.unlink_plan_workout_from_activity(
            user_id=unique_user,
            workout_id=w1,
            activity_id=activity_id,
            expected_activity_updated_at=old.updated_at,
        )
    assert exc.value.code == "40001"
    workout = await repo.get_plan_workout(unique_user, w1)
    assert (workout.actual_activity_id, workout.completion_source) == (
        activity_id,
        "coach_confirmed",
    )
    assert (await repo.get_activity(unique_user, activity_id)).planned_workout_id == w1
    unlinked = await repo.unlink_plan_workout_from_activity(
        user_id=unique_user,
        workout_id=w1,
        activity_id=activity_id,
        expected_activity_updated_at=current.updated_at,
    )
    assert unlinked.planned_workout_id is None


@pytest.mark.asyncio
async def test_guarded_rematch_checks_activity_revision_in_database(
    repo: SupabaseRepository, unique_user: str
) -> None:
    w1, _w2, activity_id = await _seed_two_workouts_and_activity(repo, unique_user)
    old = await repo.get_activity(unique_user, activity_id)
    current = await repo.update_activity(old.model_copy(update={"athlete_notes": "New revision"}))
    assert old.updated_at is not None and current.updated_at != old.updated_at

    with pytest.raises(PostgRESTAPIError) as exc:
        await repo.match_plan_workout_to_activity(
            user_id=unique_user,
            workout_id=w1,
            activity_id=activity_id,
            completion_source="auto_matched",
            expected_activity_updated_at=old.updated_at,
        )
    assert exc.value.code == "40001"
    assert (await repo.get_activity(unique_user, activity_id)).planned_workout_id is None

    workout = await repo.match_plan_workout_to_activity(
        user_id=unique_user,
        workout_id=w1,
        activity_id=activity_id,
        completion_source="auto_matched",
        expected_activity_updated_at=current.updated_at,
    )
    assert (workout.status, workout.actual_activity_id, workout.completion_source) == (
        "completed",
        activity_id,
        "auto_matched",
    )
    assert (await repo.get_activity(unique_user, activity_id)).planned_workout_id == w1


@pytest.mark.asyncio
async def test_guarded_rematch_preserves_workout_claimed_after_scoring(
    repo: SupabaseRepository, unique_user: str
) -> None:
    w1, w2, first_id = await _seed_two_workouts_and_activity(repo, unique_user)
    second = await repo.create_activity(
        Activity(user_id=unique_user, sport="cycling", activity_date=date(2026, 10, 10))
    )
    await repo.match_plan_workout_to_activity(
        user_id=unique_user,
        workout_id=w1,
        activity_id=first_id,
        completion_source="coach_confirmed",
    )
    with pytest.raises(PostgRESTAPIError) as exc:
        await repo.match_plan_workout_to_activity(
            user_id=unique_user,
            workout_id=w1,
            activity_id=second.id or "",
            completion_source="auto_matched",
            expected_activity_updated_at=second.updated_at,
        )
    assert exc.value.code == "40001"
    workout = await repo.get_plan_workout(unique_user, w1)
    assert (workout.actual_activity_id, workout.completion_source) == (first_id, "coach_confirmed")
    assert (await repo.get_activity(unique_user, first_id)).planned_workout_id == w1
    assert (await repo.get_activity(unique_user, second.id or "")).planned_workout_id is None
    result = await repo.match_plan_workout_to_activity(
        user_id=unique_user,
        workout_id=w2,
        activity_id=second.id or "",
        completion_source="auto_matched",
        expected_activity_updated_at=second.updated_at,
    )
    assert result.actual_activity_id == second.id


@pytest.mark.parametrize(
    ("outcome", "status_at_write"),
    [
        pytest.param("completed", "completed", id="confirmed"),
        pytest.param("skipped", "skipped", id="skipped"),
        pytest.param("completed", "scheduled", id="scheduled-with-link"),
    ],
)
@pytest.mark.asyncio
async def test_guarded_rematch_preserves_a_workout_that_became_ineligible(
    repo: SupabaseRepository, unique_user: str, outcome: str, status_at_write: str
) -> None:
    w1, _w2, activity_id = await _seed_two_workouts_and_activity(repo, unique_user)
    candidate = await repo.get_plan_workout(unique_user, w1)
    revision = (await repo.get_activity(unique_user, activity_id)).updated_at
    assert (candidate.status, candidate.actual_activity_id) == ("scheduled", None)
    assert revision is not None

    other_id = None
    if outcome == "completed":
        other = await repo.create_activity(
            Activity(user_id=unique_user, sport="cycling", activity_date=candidate.workout_date)
        )
        assert other.id is not None
        other_id = other.id
    await repo.resolve_plan_workout_atomic(
        user_id=unique_user, workout_id=w1, outcome=outcome, activity_id=other_id, source="athlete"
    )
    if status_at_write != outcome:
        # Isolate the link gate: a scheduled row must still be rejected if it already has a link.
        await (
            repo._require_client()
            .table("plan_workouts")
            .update({"status": status_at_write})
            .eq("user_id", unique_user)
            .eq("id", w1)
            .execute()
        )

    with pytest.raises(PostgRESTAPIError) as exc:
        await repo.match_plan_workout_to_activity(
            user_id=unique_user,
            workout_id=w1,
            activity_id=activity_id,
            completion_source="auto_matched",
            expected_activity_updated_at=revision,
        )
    assert exc.value.code == "40001"
    workout = await repo.get_plan_workout(unique_user, w1)
    assert (workout.status, workout.actual_activity_id, workout.completion_source) == (
        status_at_write,
        other_id,
        "athlete_confirmed",
    )
    assert (await repo.get_activity(unique_user, activity_id)).planned_workout_id is None
    if other_id is not None:
        assert (await repo.get_activity(unique_user, other_id)).planned_workout_id == w1


@pytest.mark.asyncio
async def test_skip_does_not_clear_a_reverse_link_that_moved_on(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """Issue #467: skipping a workout must not clear an activity link it no longer owns."""
    w1, w2, activity_id = await _seed_two_workouts_and_activity(repo, unique_user)
    await repo.match_plan_workout_to_activity(
        user_id=unique_user,
        workout_id=w2,
        activity_id=activity_id,
        completion_source="auto_matched",
    )

    # Skipping W1 while naming the activity W2 owns must leave W2's link intact.
    await repo.resolve_plan_workout_atomic(
        user_id=unique_user,
        workout_id=w1,
        outcome="skipped",
        activity_id=activity_id,
        source="coach",
    )

    activity = await repo.get_activity(unique_user, activity_id)
    second = await repo.get_plan_workout(unique_user, w2)
    assert activity.planned_workout_id == w2
    assert second.actual_activity_id == activity_id


@pytest.mark.asyncio
async def test_reassigning_a_workout_moves_the_reverse_link(
    repo: SupabaseRepository, unique_user: str
) -> None:
    """Reassigning a workout to another activity still clears the old reverse link."""
    w1, _w2, first_activity = await _seed_two_workouts_and_activity(repo, unique_user)
    other = await repo.create_activity(
        Activity(user_id=unique_user, sport="cycling", activity_date=date(2026, 10, 10))
    )
    await repo.match_plan_workout_to_activity(
        user_id=unique_user,
        workout_id=w1,
        activity_id=first_activity,
        completion_source="auto_matched",
    )

    updated = await repo.resolve_plan_workout_atomic(
        user_id=unique_user,
        workout_id=w1,
        outcome="completed",
        activity_id=other.id,
        source="athlete",
    )

    assert updated.actual_activity_id == other.id
    assert (await repo.get_activity(unique_user, first_activity)).planned_workout_id is None
    assert (await repo.get_activity(unique_user, other.id or "")).planned_workout_id == w1
