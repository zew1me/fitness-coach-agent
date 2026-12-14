"""Live-database tests for activity_sources and the shadow writer (issue #533, PRs A and C).

Run with ``bun run db:reset && bun run test:db`` against the local Supabase stack. The
role and grant assertions additionally open a direct, rolled-back Postgres connection and
refuse any non-loopback host (see ``tests/python/local_db.py``).
"""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from typing import Any, LiteralString, cast

import pytest
from postgrest.exceptions import APIError as PostgRESTAPIError
from psycopg import errors as pg_errors

from backend.models.athlete import AthleteProfile
from backend.models.training import Activity
from backend.repos.supabase_repo import DuplicateActivityUploadError, SupabaseRepository
from tests.python.local_db import direct_session

_RUN_DB_TESTS = os.environ.get("RUN_DB_TESTS") == "1"
_SUPABASE_CONFIGURED = bool(
    os.environ.get("SUPABASE_URL") and os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
)

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(
        not (_SUPABASE_CONFIGURED and _RUN_DB_TESTS),
        reason=("SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not set, or RUN_DB_TESTS=1 not provided"),
    ),
]

STARTED_AT = datetime(2026, 7, 4, 9, 30, 15, tzinfo=UTC)


@pytest.fixture()
def repo() -> SupabaseRepository:
    return SupabaseRepository()


@pytest.fixture()
async def athletes(repo: SupabaseRepository) -> AsyncIterator[tuple[str, str]]:
    """Two athletes with UUID-shaped ids so ``auth.uid()::text`` RLS checks can match."""
    owner, other = str(uuid.uuid4()), str(uuid.uuid4())
    for user_id in (owner, other):
        await repo.upsert_athlete_profile(AthleteProfile(user_id=user_id))
    try:
        yield owner, other
    finally:
        (
            await repo._require_client()
            .table("athlete_profiles")
            .delete()
            .in_("user_id", [owner, other])
            .execute()
        )


def _ride(user_id: str, **overrides: Any) -> Activity:
    fields: dict[str, Any] = {
        "user_id": user_id,
        "sport": "cycling",
        "activity_date": date(2026, 7, 4),
        "started_at": STARTED_AT,
        "duration_seconds": 3600,
        "distance_meters": 30_004.0,
        "avg_power_watts": 210,
        "source": "fit_upload",
        "source_file_key": f"uploads/{user_id}/{uuid.uuid4()}.fit",
    }
    fields.update(overrides)
    return Activity(**fields)


async def _sources(repo: SupabaseRepository, activity_id: str) -> list[dict[str, Any]]:
    return (
        await repo._require_client()
        .table("activity_sources")
        .select("*")
        .eq("activity_id", activity_id)
        .execute()
    ).data


def _error_code(error: pytest.ExceptionInfo[PostgRESTAPIError]) -> str | None:
    return error.value.code


# ── Shadow writer ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_upload_hash_is_athlete_scoped_not_archive_key_or_fingerprint(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, other = athletes
    digest = "a" * 64
    archive = f"uploads/{owner}/rides.zip"
    first = await repo.create_activity(_ride(owner, source_file_key=archive), content_hash=digest)
    with pytest.raises(DuplicateActivityUploadError) as duplicate:
        await repo.create_activity(_ride(owner), content_hash=digest)
    assert duplicate.value.activity_id == first.id

    # Same archive and same extracted metrics, but different bytes: keep both.
    sibling = await repo.create_activity(
        _ride(owner, source_file_key=archive), content_hash="b" * 64
    )
    foreign = await repo.create_activity(_ride(other), content_hash=digest)
    assert first.id and sibling.id and foreign.id
    assert len({first.id, sibling.id, foreign.id}) == 3
    [first_source] = await repo.list_live_activity_sources(owner, first.id)
    [sibling_source] = await repo.list_live_activity_sources(owner, sibling.id)
    assert first_source.content_hash == digest
    assert first_source.payload_fingerprint == sibling_source.payload_fingerprint
    assert {activity.id for activity in await repo.list_activities(owner)} == {first.id, sibling.id}


@pytest.mark.asyncio
async def test_concurrent_hash_conflict_rolls_back_losing_activity(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, _ = athletes
    digest = "c" * 64
    # Send both directly to the writer to force the database conflict instead of
    # allowing the repository's preflight lookup to detect an already-committed row.
    results = await asyncio.gather(
        *(repo._create_activity_with_source(_ride(owner), content_hash=digest) for _ in range(2)),
        return_exceptions=True,
    )
    [created] = [result for result in results if isinstance(result, Activity)]
    [conflict] = [result for result in results if isinstance(result, PostgRESTAPIError)]
    assert conflict.code == "23505"
    assert '"activity_sources_content_hash_idx"' in (conflict.message or "")
    assert [activity.id for activity in await repo.list_activities(owner)] == [created.id]
    changes = repo._require_client().table("coach_data_changes").select("id").eq("user_id", owner)
    assert len((await changes.execute()).data) == 1


@pytest.mark.asyncio
async def test_shadow_write_yields_exactly_one_live_source(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, _ = athletes
    source_key = f"uploads/{owner}/ride.fit"

    created = await repo.create_activity(_ride(owner, source_file_key=source_key))

    assert created.id is not None
    sources = await repo.list_live_activity_sources(owner, created.id)
    assert len(sources) == 1
    [source] = sources
    # Deterministic bootstrap identity: the source id is the activity id.
    assert source.id == created.id
    assert source.activity_id == source.origin_activity_id == created.id
    assert (source.provider, source.ingest_format) == ("unknown", "fit")
    assert source.object_key == source_key
    assert source.external_id is None
    assert source.content_hash is None
    assert source.payload_fingerprint is not None
    assert source.retired_at is None
    assert source.recorded_at == STARTED_AT
    assert source.fields["duration_seconds"] == 3600
    assert source.fields["avg_power_watts"] == 210
    assert source.fields["sport"] == "cycling"


@pytest.mark.asyncio
async def test_manual_activity_without_a_start_has_a_null_fingerprint(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, _ = athletes

    created = await repo.create_activity(
        Activity(
            user_id=owner,
            sport="running",
            activity_date=date(2026, 7, 4),
            duration_seconds=1800,
            source="manual",
        )
    )

    assert created.id is not None
    [source] = await repo.list_live_activity_sources(owner, created.id)
    assert (source.provider, source.ingest_format) == ("athlete", "manual")
    assert source.payload_fingerprint is None
    assert source.object_key is None


@pytest.mark.asyncio
async def test_intervals_write_records_external_id_and_duplicate_returns_none(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, _ = athletes
    activity = _ride(owner, source="intervals_sync", source_file_key="intervals:i4242")

    created = await repo.create_intervals_activity(activity)
    duplicate = await repo.create_intervals_activity(activity.model_copy(update={"id": None}))

    assert created is not None and created.id is not None
    assert duplicate is None
    [source] = await repo.list_live_activity_sources(owner, created.id)
    assert (source.provider, source.ingest_format) == ("intervals", "intervals_api")
    assert source.external_id == "i4242"
    assert source.object_key == "intervals:i4242"
    activities = (
        await repo._require_client().table("activities").select("id").eq("user_id", owner).execute()
    ).data
    all_sources = (
        await repo._require_client()
        .table("activity_sources")
        .select("id")
        .eq("user_id", owner)
        .execute()
    ).data
    assert len(activities) == len(all_sources) == 1


@pytest.mark.asyncio
async def test_same_intervals_key_for_a_different_athlete_is_not_a_duplicate(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, other = athletes

    first = await repo.create_intervals_activity(
        _ride(owner, source="intervals_sync", source_file_key="intervals:shared")
    )
    second = await repo.create_intervals_activity(
        _ride(other, source="intervals_sync", source_file_key="intervals:shared")
    )

    assert first is not None and second is not None


@pytest.mark.asyncio
async def test_rpc_rejects_disagreeing_unknown_or_foreign_input_atomically(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, other = athletes
    client = repo._require_client()
    activity_id = str(uuid.uuid4())
    payload = {
        "id": activity_id,
        "user_id": owner,
        "sport": "cycling",
        "activity_date": "2026-07-04",
        "source": "intervals_sync",
        "source_file_key": "intervals:i1",
    }
    bad_calls = [
        {"p_user_id": owner, "p_activity": payload, "p_source": {"external_id": "wrong"}},
        {"p_user_id": owner, "p_activity": payload, "p_source": {"object_key": "x"}},
        {"p_user_id": owner, "p_activity": payload, "p_source": {"content_hash": "a" * 64}},
        *[
            {
                "p_user_id": owner,
                "p_activity": {**payload, "source": "fit_upload"},
                "p_source": {"content_hash": digest},
            }
            for digest in ("abc", "A" * 64, None)
        ],
        {"p_user_id": other, "p_activity": payload, "p_source": {}},
        {
            "p_user_id": owner,
            "p_activity": {k: v for k, v in payload.items() if k != "source"},
            "p_source": {},
        },
        # Keys the insert would silently drop are rejected instead.
        {"p_user_id": owner, "p_activity": {**payload, "future_column": 1}, "p_source": {}},
        {"p_user_id": owner, "p_activity": {**payload, "presentation_state": "x"}, "p_source": {}},
        {"p_user_id": owner, "p_activity": {**payload, "source_count": 2}, "p_source": {}},
        {
            "p_user_id": owner,
            "p_activity": {**payload, "source_file_key": "not-an-intervals-key"},
            "p_source": {},
        },
    ]

    for params in bad_calls:
        with pytest.raises(PostgRESTAPIError) as error:
            await client.rpc("create_activity_with_source", params).execute()
        assert _error_code(error) == "22023"

    # A rejected call leaves neither an activity nor a source behind.
    assert (
        await client.table("activities").select("id").eq("id", activity_id).execute()
    ).data == []
    assert await _sources(repo, activity_id) == []


@pytest.mark.asyncio
async def test_unmapped_legacy_source_raises_instead_of_defaulting(
    repo: SupabaseRepository,
) -> None:
    client = repo._require_client()

    for unmapped in ("file_upload", "unknown_source", ""):
        with pytest.raises(PostgRESTAPIError) as error:
            await client.rpc("activity_legacy_source_mapping", {"p_source": unmapped}).execute()
        assert _error_code(error) == "22023"

    rows = (
        await client.rpc("activity_legacy_source_mapping", {"p_source": "tcx_upload"}).execute()
    ).data
    assert rows == [{"provider": "unknown", "ingest_format": "tcx"}]


# ── Contract: the shadow writer is the only insert path ─────────────────────


@pytest.mark.asyncio
async def test_direct_activity_insert_through_postgrest_is_refused(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, _ = athletes
    with pytest.raises(PostgRESTAPIError) as error:
        await (
            repo._require_client()
            .table("activities")
            .insert({"user_id": owner, "sport": "running", "activity_date": "2026-07-04"})
            .execute()
        )
    assert _error_code(error) == "42501"
    assert (
        await repo._require_client().table("activities").select("id").eq("user_id", owner).execute()
    ).data == []


@pytest.mark.parametrize("role", ["service_role", "authenticated", "anon"])
def test_no_application_role_can_insert_activities_directly(
    role: str, athletes: tuple[str, str]
) -> None:
    owner, _ = athletes
    with (
        direct_session(role=role, jwt_sub=owner if role == "authenticated" else None) as session,
        pytest.raises(pg_errors.InsufficientPrivilege),
    ):
        session.cursor.execute(
            "insert into public.activities (user_id, sport, activity_date)"
            " values (%s, 'running', '2026-07-04')",
            (owner,),
        )


def test_legacy_capture_trigger_and_backfill_state_are_gone() -> None:
    with direct_session() as session:
        cursor = session.cursor
        cursor.execute(
            "select tgname from pg_trigger"
            " where tgrelid = 'public.activities'::regclass and not tgisinternal"
        )
        assert "activities_capture_legacy_source" not in {row[0] for row in cursor.fetchall()}
        cursor.execute(
            "select proname from pg_proc where pronamespace = 'public'::regnamespace"
            " and (proname = 'activities_capture_legacy_source'"
            "      or proname like 'activity\\_sources\\_backfill\\_%')"
        )
        assert cursor.fetchall() == []
        cursor.execute(
            "select to_regclass('public.activity_sources_backfill_progress'),"
            " to_regclass('public.activities_backfill_keyset_idx')"
        )
        assert cursor.fetchone() == (None, None)


# ── Evidence immutability, composite FKs, identity indexes ──────────────────


@pytest.mark.asyncio
async def test_evidence_update_raises_but_lifecycle_update_is_allowed(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, _ = athletes
    created = await repo.create_activity(_ride(owner))
    assert created.id is not None
    table = repo._require_client().table("activity_sources")

    for evidence in (
        {"provider": "garmin"},
        {"ingest_format": "gpx"},
        {"external_id": "x"},
        {"object_key": "other"},
        {"content_hash": "h"},
        {"payload_fingerprint": "f"},
        {"fields": {"duration_seconds": 1}},
        {"raw_extraction": {"a": 1}},
        {"recorded_at": "2020-01-01T00:00:00Z"},
        {"created_at": "2020-01-01T00:00:00Z"},
    ):
        with pytest.raises(PostgRESTAPIError) as error:
            await table.update(evidence).eq("id", created.id).execute()
        assert _error_code(error) == "22023", evidence

    retired = (
        await table.update({"retired_at": "2026-07-05T00:00:00Z"}).eq("id", created.id).execute()
    ).data
    assert retired[0]["retired_at"] is not None
    assert await repo.list_live_activity_sources(owner, created.id) == []


@pytest.mark.asyncio
async def test_cross_user_source_reference_fails_the_composite_foreign_key(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, other = athletes
    created = await repo.create_activity(_ride(owner))
    assert created.id is not None

    with pytest.raises(PostgRESTAPIError) as error:
        (
            await repo._require_client()
            .table("activity_sources")
            .insert(
                {
                    "user_id": other,
                    "activity_id": created.id,
                    "origin_activity_id": created.id,
                    "provider": "garmin",
                    "ingest_format": "fit",
                }
            )
            .execute()
        )

    assert _error_code(error) == "23503"


@pytest.mark.asyncio
async def test_superseded_by_pointer_is_same_user_and_set_null_keeps_the_row(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, other = athletes
    client = repo._require_client()
    older = await repo.create_activity(_ride(owner))
    newer = await repo.create_activity(_ride(owner))
    foreign = await repo.create_activity(_ride(other))
    assert older.id and newer.id and foreign.id

    with pytest.raises(PostgRESTAPIError) as error:
        (
            await client.table("activities")
            .update({"presentation_state": "superseded", "superseded_by_activity_id": foreign.id})
            .eq("id", older.id)
            .execute()
        )
    assert _error_code(error) == "23503"

    (
        await client.table("activities")
        .update({"presentation_state": "superseded", "superseded_by_activity_id": newer.id})
        .eq("id", older.id)
        .execute()
    )
    await client.table("activities").delete().eq("id", newer.id).execute()

    [survivor] = (await client.table("activities").select("*").eq("id", older.id).execute()).data
    assert survivor["superseded_by_activity_id"] is None
    assert survivor["user_id"] == owner
    assert survivor["presentation_state"] == "superseded"

    with pytest.raises(PostgRESTAPIError) as invalid_state:
        (
            await client.table("activities")
            .update({"presentation_state": "bogus"})
            .eq("id", older.id)
            .execute()
        )
    assert _error_code(invalid_state) == "23514"


@pytest.mark.asyncio
async def test_update_activity_does_not_reset_rpc_owned_projection_columns(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, _ = athletes
    created = await repo.create_activity(_ride(owner))
    assert created.id is not None
    (
        await repo._require_client()
        .table("activities")
        .update({"presentation_state": "superseded", "source_count": 3})
        .eq("id", created.id)
        .execute()
    )

    await repo.update_activity(created.model_copy(update={"athlete_notes": "felt good"}))

    reloaded = await repo.get_activity(owner, created.id)
    assert reloaded.athlete_notes == "felt good"
    assert reloaded.presentation_state == "superseded"
    assert reloaded.source_count == 3


@pytest.mark.asyncio
async def test_fingerprint_collisions_do_not_reject(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, _ = athletes

    first = await repo.create_activity(_ride(owner))
    # Same sport, start, duration, and a distance inside the same 10 m bucket.
    second = await repo.create_activity(_ride(owner, distance_meters=30_001.0))

    assert first.id and second.id and first.id != second.id
    [first_source] = await repo.list_live_activity_sources(owner, first.id)
    [second_source] = await repo.list_live_activity_sources(owner, second.id)
    assert first_source.payload_fingerprint is not None
    assert first_source.payload_fingerprint == second_source.payload_fingerprint


@pytest.mark.asyncio
async def test_content_hash_and_known_provider_external_id_collisions_reject(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, other = athletes
    client = repo._require_client()
    first = await repo.create_activity(_ride(owner))
    second = await repo.create_activity(_ride(owner))
    foreign = await repo.create_activity(_ride(other))
    assert first.id and second.id and foreign.id

    def extra_source(activity: Activity, activity_id: str, **fields: Any) -> dict[str, Any]:
        return {
            "id": str(uuid.uuid4()),
            "user_id": activity.user_id,
            "activity_id": activity_id,
            "origin_activity_id": activity_id,
            "ingest_format": "fit",
            "provider": "unknown",
            **fields,
        }

    table = client.table("activity_sources")
    await table.insert(extra_source(first, first.id, content_hash="h1")).execute()
    with pytest.raises(PostgRESTAPIError) as same_hash:
        await table.insert(extra_source(second, second.id, content_hash="h1")).execute()
    assert _error_code(same_hash) == "23505"
    # Byte identity is per athlete, never global.
    await table.insert(extra_source(foreign, foreign.id, content_hash="h1")).execute()

    await table.insert(extra_source(first, first.id, provider="garmin", external_id="g1")).execute()
    with pytest.raises(PostgRESTAPIError) as same_external_id:
        await table.insert(
            extra_source(second, second.id, provider="garmin", external_id="g1")
        ).execute()
    assert _error_code(same_external_id) == "23505"
    # 'unknown' is not a namespace, so identical ids from unknown providers coexist.
    await table.insert(extra_source(first, first.id, external_id="u1")).execute()
    await table.insert(extra_source(second, second.id, external_id="u1")).execute()

    # A retired source no longer holds its identity.
    (
        await table.update({"retired_at": "2026-07-05T00:00:00Z"})
        .eq("activity_id", first.id)
        .eq("content_hash", "h1")
        .execute()
    )
    await table.insert(extra_source(second, second.id, content_hash="h1")).execute()


@pytest.mark.asyncio
async def test_one_live_athlete_override_per_activity(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, _ = athletes
    created = await repo.create_activity(_ride(owner))
    assert created.id is not None
    table = repo._require_client().table("activity_sources")

    def override() -> dict[str, Any]:
        return {
            "user_id": owner,
            "activity_id": created.id,
            "origin_activity_id": created.id,
            "provider": "athlete",
            "ingest_format": "athlete_override",
        }

    await table.insert(override()).execute()
    with pytest.raises(PostgRESTAPIError) as error:
        await table.insert(override()).execute()
    assert _error_code(error) == "23505"


@pytest.mark.asyncio
async def test_deleting_the_athlete_cascades_through_activities_and_sources(
    repo: SupabaseRepository,
) -> None:
    owner = str(uuid.uuid4())
    client = repo._require_client()
    await repo.upsert_athlete_profile(AthleteProfile(user_id=owner))
    older = await repo.create_activity(_ride(owner))
    newer = await repo.create_activity(_ride(owner))
    assert older.id and newer.id
    (
        await client.table("activities")
        .update({"presentation_state": "superseded", "superseded_by_activity_id": newer.id})
        .eq("id", older.id)
        .execute()
    )

    await client.table("athlete_profiles").delete().eq("user_id", owner).execute()

    assert (
        await client.table("activity_sources").select("id").eq("user_id", owner).execute()
    ).data == []
    assert (await client.table("activities").select("id").eq("user_id", owner).execute()).data == []


# ── Reference data, grants, and RLS (direct Postgres, local only) ───────────


@pytest.mark.asyncio
async def test_ingest_formats_are_seeded_with_unique_ranks(repo: SupabaseRepository) -> None:
    rows = (
        await repo._require_client().table("activity_ingest_formats").select("*").execute()
    ).data

    assert {row["ingest_format"]: row["fidelity_rank"] for row in rows} == {
        "athlete_override": 0,
        "fit": 1,
        "tcx": 2,
        "gpx": 3,
        "intervals_api": 4,
        "strava_api": 8,
        "text": 5,
        "screenshot": 6,
        "manual": 7,
    }


@pytest.mark.parametrize("role", ["anon", "authenticated", "service_role"])
def test_ingest_formats_are_read_only_for_every_application_role(role: str) -> None:
    for statement in (
        "insert into public.activity_ingest_formats values ('x', 99)",
        "update public.activity_ingest_formats set fidelity_rank = 99",
        "delete from public.activity_ingest_formats",
    ):
        with (
            direct_session(role=role) as session,
            pytest.raises(pg_errors.InsufficientPrivilege),
        ):
            session.cursor.execute(statement)


def test_ingest_formats_are_selectable_by_signed_in_roles_but_not_anon() -> None:
    for role in ("authenticated", "service_role"):
        with direct_session(role=role) as session:
            session.cursor.execute("select count(*) from public.activity_ingest_formats")
            assert session.cursor.fetchone() == (9,)
    with direct_session(role="anon") as session, pytest.raises(pg_errors.InsufficientPrivilege):
        session.cursor.execute("select 1 from public.activity_ingest_formats")


@pytest.mark.parametrize(
    "call",
    [
        "select public.create_activity_with_source('u', '{}'::jsonb, '{}'::jsonb)",
        "select * from public.activity_legacy_source_mapping('manual')",
        "select public.activity_intervals_external_id('intervals:1')",
        "select public.activity_payload_fingerprint('running', now(), 1, 1.0)",
    ],
)
@pytest.mark.parametrize("role", ["anon", "authenticated"])
def test_shadow_writer_and_helpers_are_not_executable_by_browser_roles(
    role: str, call: str
) -> None:
    with direct_session(role=role) as session, pytest.raises(pg_errors.InsufficientPrivilege):
        # `call` comes from the literal parametrize list above, never from input.
        session.cursor.execute(cast(LiteralString, call))


def test_service_role_can_execute_the_shadow_writer() -> None:
    # Reaching the function body (and its 22023 validation) proves EXECUTE was granted.
    with (
        direct_session(role="service_role") as session,
        pytest.raises(pg_errors.InvalidParameterValue),
    ):
        session.cursor.execute(
            "select public.create_activity_with_source('u', '{}'::jsonb, '{}'::jsonb)"
        )


def test_authenticated_can_read_only_its_own_sources_and_cannot_write_them(
    athletes: tuple[str, str],
) -> None:
    owner, other = athletes
    with direct_session() as session:
        cursor = session.cursor
        for user_id in (owner, other):
            cursor.execute(
                "select public.create_activity_with_source(%s, jsonb_build_object("
                "'id', gen_random_uuid(), 'user_id', %s::text, 'sport', 'running',"
                " 'activity_date', '2026-07-04', 'source', 'manual'), '{}'::jsonb)",
                (user_id, user_id),
            )
        cursor.connection.commit()
    with direct_session(role="authenticated", jwt_sub=owner) as session:
        session.cursor.execute("select user_id from public.activity_sources")
        assert {row[0] for row in session.cursor.fetchall()} == {owner}
    with (
        direct_session(role="authenticated", jwt_sub=owner) as session,
        pytest.raises(pg_errors.InsufficientPrivilege),
    ):
        session.cursor.execute(
            "insert into public.activity_sources"
            " (user_id, activity_id, origin_activity_id, provider, ingest_format)"
            " select user_id, id, id, 'garmin', 'fit' from public.activities limit 1"
        )
    with (
        direct_session(role="authenticated", jwt_sub=owner) as session,
        pytest.raises(pg_errors.InsufficientPrivilege),
    ):
        session.cursor.execute("update public.activity_sources set retired_at = now()")
    with (
        direct_session(role="anon") as session,
        pytest.raises(pg_errors.InsufficientPrivilege),
    ):
        session.cursor.execute("select 1 from public.activity_sources")


def test_load_rebuild_pending_is_not_writable_or_readable_by_browser_roles() -> None:
    with (
        direct_session(role="authenticated") as session,
        pytest.raises(pg_errors.InsufficientPrivilege),
    ):
        session.cursor.execute(
            "insert into public.load_rebuild_pending (user_id, pending_from)"
            " values ('u', '2026-07-01')"
        )
    with direct_session(role="anon") as session, pytest.raises(pg_errors.InsufficientPrivilege):
        session.cursor.execute("select 1 from public.load_rebuild_pending")


@pytest.mark.asyncio
async def test_load_rebuild_pending_treats_null_sport_as_one_key(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, _ = athletes
    table = repo._require_client().table("load_rebuild_pending")
    await table.insert({"user_id": owner, "sport": None, "pending_from": "2026-07-01"}).execute()
    await table.insert(
        {"user_id": owner, "sport": "cycling", "pending_from": "2026-07-01"}
    ).execute()

    with pytest.raises(PostgRESTAPIError) as error:
        await table.insert(
            {"user_id": owner, "sport": None, "pending_from": "2026-07-02"}
        ).execute()

    assert _error_code(error) == "23505"


@pytest.mark.asyncio
async def test_strava_sync_deduplicates_and_cannot_write_after_disconnect(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, other = athletes
    connections = repo._require_client().table("strava_connections")
    response = await connections.insert(
        {
            "user_id": owner,
            "strava_athlete_id": 123,
            "access_token_ciphertext": "test",
            "refresh_token_ciphertext": "test",
            "expires_at": STARTED_AT.isoformat(),
        }
    ).execute()
    connection_id = response.data[0]["id"]
    activity = _ride(owner, source="strava_sync", source_file_key="strava:123:456")
    results = await asyncio.gather(
        *(repo.create_strava_activity(activity, connection_id=connection_id) for _ in range(2))
    )
    [created] = [item for item in results if item is not None]
    assert created.id is not None
    [source] = await repo.list_live_activity_sources(owner, created.id)
    assert (source.provider, source.ingest_format, source.external_id) == (
        "strava",
        "strava_api",
        "123:456",
    )

    async def finish(user: str, connection: str) -> int | None:
        result = (
            await repo._require_client()
            .rpc("finish_strava_disconnect", {"p_user_id": user, "p_connection_id": connection})
            .execute()
        )
        return result.data

    assert await finish(owner, connection_id) is None  # Never purge before revocation.
    await connections.update({"disconnect_pending": True}).eq("id", connection_id).execute()
    with pytest.raises(PostgRESTAPIError) as pending:
        await repo.create_strava_activity(activity, connection_id=connection_id)
    assert pending.value.code == "PT409"
    replacement = {
        "p_user_id": owner,
        "p_strava_athlete_id": 234,
        "p_strava_athlete_name": None,
        "p_scopes": ["activity:read"],
        "p_access_token_ciphertext": "new",
        "p_refresh_token_ciphertext": "new",
        "p_token_type": "Bearer",
        "p_expires_at": STARTED_AT.isoformat(),
        "p_authorization_version": None,
    }
    with pytest.raises(PostgRESTAPIError) as blocked:
        await repo._require_client().rpc("replace_strava_connection", replacement).execute()
    assert blocked.value.code == "PT409"
    await (
        connections.update({"remote_revoked_at": STARTED_AT.isoformat()})
        .eq("id", connection_id)
        .execute()
    )
    assert await finish(other, connection_id) is None
    assert await finish(owner, connection_id) == 1
    with pytest.raises(PostgRESTAPIError) as excinfo:
        await repo.create_strava_activity(activity, connection_id=connection_id)
    assert excinfo.value.code == "PT409"
    assert await repo.list_activities(owner) == []
    assert await repo.list_live_activity_sources(owner, created.id) == []
    later = await repo._require_client().rpc("replace_strava_connection", replacement).execute()
    later_id = later.data["id"]
    saved = await repo.create_strava_activity(
        _ride(owner, source="strava_sync", source_file_key="strava:234:567"),
        connection_id=later_id,
    )
    assert saved is not None
    assert await finish(owner, connection_id) is None
    assert [item.id for item in await repo.list_activities(owner)] == [saved.id]


@pytest.mark.asyncio
async def test_strava_activity_does_not_generate_coach_notice(
    repo: SupabaseRepository, athletes: tuple[str, str]
) -> None:
    owner, _ = athletes
    client = repo._require_client()
    connection = (
        await client.table("strava_connections")
        .insert(
            {
                "user_id": owner,
                "strava_athlete_id": 123,
                "access_token_ciphertext": "test",
                "refresh_token_ciphertext": "test",
                "expires_at": STARTED_AT.isoformat(),
            }
        )
        .execute()
    )
    strava = await repo.create_strava_activity(
        _ride(owner, source="strava_sync", source_file_key="strava:123:456"),
        connection_id=connection.data[0]["id"],
    )
    assert strava is not None
    await repo.create_activity(_ride(owner, source="manual"))
    await repo.create_intervals_activity(
        _ride(owner, source="intervals_sync", source_file_key="intervals:notice")
    )
    notices = (
        await client.table("coach_data_changes").select("source").eq("user_id", owner).execute()
    )
    assert sorted(notice["source"] for notice in notices.data) == ["intervals_sync", "manual"]
