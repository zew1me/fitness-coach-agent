"""Tests for Strava activity mapping, pagination, and rate-limit handling."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import cast

import httpx
import pytest

from backend.models.strava import StravaConnectionRecord
from backend.services.strava import (
    StravaAuthContext,
    StravaOAuthService,
    StravaRateLimitError,
    StravaSyncError,
    map_strava_activity,
)

_ATHLETE_ID = 135168


def _summary(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": 998877,
        "sport_type": "Ride",
        "type": "Workout",  # deprecated field; must lose to sport_type
        "start_date": "2026-07-20T14:00:00Z",
        "start_date_local": "2026-07-20T16:00:00Z",
        "moving_time": 3600,
        "elapsed_time": 3900,
        "distance": 40000.0,
        "total_elevation_gain": 350.0,
        "average_heartrate": 145.0,
        "max_heartrate": 172.0,
        "average_watts": 210.0,
        "weighted_average_watts": 235.0,
        "average_cadence": 88.0,
        "name": "Morning gravel",
        "map": {"polyline": "secret-gps-data"},
        "start_latlng": [51.5, -0.1],
    }
    base.update(overrides)
    return base


def test_mapping_prefers_sport_type_and_maps_metrics() -> None:
    activity = map_strava_activity("coach-user-1", _ATHLETE_ID, _summary())

    assert activity is not None
    assert activity.sport == "cycling"  # from sport_type "Ride", not type "Workout"
    assert activity.activity_date.isoformat() == "2026-07-20"
    assert activity.started_at is not None
    assert activity.duration_seconds == 3600  # moving_time preferred
    assert activity.distance_meters == 40000.0
    assert activity.avg_hr_bpm == 145
    assert activity.avg_power_watts == 210
    assert activity.normalized_power_watts == 235  # weighted_average_watts → NP
    assert activity.source == "strava_sync"
    assert activity.source_file_key == "strava:135168:998877"


def test_mapping_leaves_training_load_for_athlete_context_enrichment() -> None:
    activity = map_strava_activity("coach-user-1", _ATHLETE_ID, _summary())
    assert activity is not None
    assert activity.tss is None
    assert activity.intensity_factor is None
    assert activity.zone_distribution is None


def test_mapping_provenance_excludes_gps_and_map() -> None:
    activity = map_strava_activity("coach-user-1", _ATHLETE_ID, _summary())
    assert activity is not None
    assert activity.raw_extraction is not None
    provenance = activity.raw_extraction["strava_summary"]
    assert "map" not in provenance
    assert "start_latlng" not in provenance
    assert provenance["weighted_average_watts"] == 235.0


def test_mapping_falls_back_to_deprecated_type_when_sport_type_absent() -> None:
    item = _summary()
    del item["sport_type"]
    item["type"] = "Run"
    activity = map_strava_activity("coach-user-1", _ATHLETE_ID, item)
    assert activity is not None
    assert activity.sport == "running"


def test_mapping_skips_only_me_summaries() -> None:
    item = _summary(visibility="only_me")
    assert map_strava_activity("coach-user-1", _ATHLETE_ID, item) is None


def test_mapping_skips_records_without_id_or_date() -> None:
    assert map_strava_activity("coach-user-1", _ATHLETE_ID, {"sport_type": "Ride"}) is None
    no_date = _summary()
    del no_date["start_date"]
    del no_date["start_date_local"]
    assert map_strava_activity("coach-user-1", _ATHLETE_ID, no_date) is None


@pytest.mark.parametrize("value", ["abc", "\uff11\uff12\uff13", "1.2", -42, True])
def test_mapping_skips_ids_that_cannot_form_a_source_key(value: object) -> None:
    assert map_strava_activity("coach-user-1", _ATHLETE_ID, _summary(id=value)) is None


def test_mapping_accepts_ascii_decimal_id_strings() -> None:
    activity = map_strava_activity("coach-user-1", _ATHLETE_ID, _summary(id=" 998877 "))
    assert activity is not None
    assert activity.source_file_key == "strava:135168:998877"


@pytest.mark.parametrize("moving_time", ["NaN", float("nan"), "Infinity", float("-inf")])
def test_mapping_falls_back_to_elapsed_time_for_nonfinite_moving_time(moving_time: object) -> None:
    activity = map_strava_activity(
        "coach-user-1", _ATHLETE_ID, _summary(moving_time=moving_time, distance=float("inf"))
    )
    assert activity is not None
    assert activity.duration_seconds == 3900
    assert activity.distance_meters is None
    assert activity.raw_extraction is not None
    assert "distance" not in activity.raw_extraction["strava_summary"]


def _auth() -> StravaAuthContext:
    now = datetime.now(UTC)
    record = StravaConnectionRecord(
        id="conn-1",
        user_id="coach-user-1",
        strava_athlete_id=_ATHLETE_ID,
        access_token_ciphertext="ct",
        refresh_token_ciphertext="ct",
        expires_at=now + timedelta(hours=5),
        connected_at=now,
        updated_at=now,
    )
    return StravaAuthContext(connection=record, access_token="access-1")


def _service_with(handler: Callable[[httpx.Request], httpx.Response]) -> StravaOAuthService:
    transport = httpx.MockTransport(handler)
    return StravaOAuthService(
        repository=object(),  # type: ignore[arg-type]  # fetch never touches the repo
        http_client_factory=lambda: httpx.AsyncClient(transport=transport),
    )


@pytest.mark.asyncio
async def test_fetch_reads_one_bounded_page() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v3/athlete/activities"
        calls.append(dict(request.url.params))
        return httpx.Response(200, json=[{"id": index} for index in range(20)])

    now = datetime.now(UTC)
    items = await _service_with(handler).fetch_activity_page(
        _auth(), after=now - timedelta(days=7), before=now, page=3
    )
    assert len(items) == 20
    assert len(calls) == 1
    assert calls[0]["page"] == "3"
    assert calls[0]["per_page"] == "20"


@pytest.mark.asyncio
async def test_fetch_raises_rate_limit_with_retry_guidance() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"message": "Rate Limit Exceeded"})

    service = _service_with(handler)
    now = datetime.now(UTC)
    with pytest.raises(StravaRateLimitError) as excinfo:
        await service.fetch_activity_page(
            _auth(), after=now - timedelta(days=7), before=now, page=1
        )
    assert excinfo.value.retry_after_seconds is not None
    assert excinfo.value.retry_after_seconds > 0


@pytest.mark.asyncio
async def test_fetch_rejects_non_list_payload() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": "object"})

    service = _service_with(handler)
    now = datetime.now(UTC)
    with pytest.raises(StravaSyncError):
        await service.fetch_activity_page(
            _auth(), after=now - timedelta(days=7), before=now, page=1
        )


@pytest.mark.asyncio
async def test_fetch_skips_non_dict_items_without_aborting() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"id": 1}, "garbage", {"id": 2}])

    service = _service_with(handler)
    now = datetime.now(UTC)
    items = await service.fetch_activity_page(
        _auth(), after=now - timedelta(days=7), before=now, page=1
    )
    assert items == [{"id": 1}, None, {"id": 2}]


@pytest.mark.asyncio
async def test_sync_resumes_at_timed_out_item_and_anchors_query(monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api import index as api
    from backend.models.auth import UserContext

    user = UserContext(user_id="athlete", scopes=[], client_id="client", grant_id="grant")
    items = [_summary(id=1), _summary(id=2), _summary(id=4, visibility="only_me"), _summary(id=3)]
    upstream = AsyncMock(return_value=items)
    record_sync = AsyncMock()
    seen = []

    async def save(activity, *, connection_id):
        assert connection_id == _auth().connection.id
        key = activity.source_file_key
        seen.append(key)
        if len(seen) == 2:
            raise TimeoutError
        if len(seen) == 3:  # Earlier write committed but its response timed out.
            return None
        return activity

    monkeypatch.setattr(
        api,
        "strava_service",
        SimpleNamespace(
            resolve_auth=AsyncMock(return_value=_auth()),
            fetch_activity_page=upstream,
            record_sync=record_sync,
        ),
    )
    monkeypatch.setattr(api, "repo", SimpleNamespace(create_strava_activity=save))
    first = await api.strava_sync(api.StravaSyncRequest(days=7), user)
    assert first["synced"] == 1
    cursor = api.StravaSyncCursor.model_validate(first["next_cursor"])
    assert cursor.offset == 1
    assert cursor.connection_id == _auth().connection.id
    record_sync.assert_not_awaited()
    second = await api.strava_sync(api.StravaSyncRequest(cursor=cursor), user)
    assert second["synced"] == second["skipped_duplicates"] == second["skipped_invalid"] == 1
    assert second["next_cursor"] is None
    assert upstream.await_args_list[0] == upstream.await_args_list[1]
    assert seen == [f"strava:{_ATHLETE_ID}:{index}" for index in (1, 2, 2, 3)]
    record_sync.assert_awaited_once_with(_auth().connection.id)


@pytest.mark.asyncio
async def test_sync_returns_next_page_without_fetching_it(monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api import index as api
    from backend.models.auth import UserContext

    user = UserContext(user_id="athlete", scopes=[], client_id="client", grant_id="grant")
    upstream = AsyncMock(return_value=[None] * 20)
    record_sync = AsyncMock()
    monkeypatch.setattr(
        api,
        "strava_service",
        SimpleNamespace(
            resolve_auth=AsyncMock(return_value=_auth()),
            fetch_activity_page=upstream,
            record_sync=record_sync,
        ),
    )
    result = await api.strava_sync(api.StravaSyncRequest(), user)
    cursor = api.StravaSyncCursor.model_validate(result["next_cursor"])
    assert (cursor.page, cursor.offset) == (2, 0)
    assert result["skipped_invalid"] == 20
    upstream.assert_awaited_once()
    record_sync.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [True, False])
async def test_sync_rejects_expired_or_replaced_cursor_before_fetch(monkeypatch, expired) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from api import index as api
    from backend.models.auth import UserContext

    user = UserContext(user_id="athlete", scopes=[], client_id="client", grant_id="grant")
    upstream = AsyncMock()
    monkeypatch.setattr(
        api,
        "strava_service",
        SimpleNamespace(
            resolve_auth=AsyncMock(return_value=_auth()),
            fetch_activity_page=upstream,
        ),
    )
    cursor = api.StravaSyncCursor(
        connection_id=_auth().connection.id if expired else "previous-connection",
        before=int((datetime.now(UTC) - timedelta(days=2 if expired else 0)).timestamp()),
        days=14,
        page=2,
    )
    with pytest.raises(HTTPException) as error:
        await api.strava_sync(api.StravaSyncRequest(cursor=cursor), user)
    assert error.value.status_code == 410
    upstream.assert_not_awaited()


@pytest.mark.asyncio
async def test_completed_sync_result_survives_database_timestamp_failure(monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from postgrest.exceptions import APIError

    from api import index as api
    from backend.models.auth import UserContext

    user = UserContext(user_id="athlete", scopes=[], client_id="client", grant_id="grant")
    stamp = AsyncMock(side_effect=APIError({"code": "XX000", "message": "timestamp failed"}))
    monkeypatch.setattr(
        api,
        "strava_service",
        SimpleNamespace(
            resolve_auth=AsyncMock(return_value=_auth()),
            fetch_activity_page=AsyncMock(return_value=[_summary()]),
            record_sync=stamp,
        ),
    )

    async def save(activity, _connection_id):
        return activity

    monkeypatch.setattr(api, "_save_strava_activity", save)
    result = await api.strava_sync(api.StravaSyncRequest(), user)
    assert result["synced"] == 1
    assert result["next_cursor"] is None
    stamp.assert_awaited_once_with(_auth().connection.id)


@pytest.mark.asyncio
async def test_sync_bounds_fit_detail_in_multi_activity_response(monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api import index as api
    from backend.models.auth import UserContext

    user = UserContext(user_id="athlete", scopes=[], client_id="client", grant_id="grant")
    monkeypatch.setattr(api, "_MAX_ACTIVITIES_WITH_FIT_STRUCTURE", 1)
    monkeypatch.setattr(
        api,
        "strava_service",
        SimpleNamespace(
            resolve_auth=AsyncMock(return_value=_auth()),
            fetch_activity_page=AsyncMock(return_value=[_summary(id=1), _summary(id=2)]),
            record_sync=AsyncMock(),
        ),
    )

    async def save(activity, _connection_id):
        # Strava does not emit FIT detail today; simulate a future enriched row.
        return activity.model_copy(update={"raw_extraction": {"laps": [{"duration_seconds": 12}]}})

    monkeypatch.setattr(api, "_save_strava_activity", save)
    result = await api.strava_sync(api.StravaSyncRequest(), user)
    activities = result["activities"]
    assert isinstance(activities, list)
    first, second = cast(list[dict[str, dict[str, object]]], activities)
    assert "laps" in first["raw_extraction"]
    assert "laps" not in second["raw_extraction"]
