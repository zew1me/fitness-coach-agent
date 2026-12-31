"""Exercise real FIT decoding and the shared persistence boundary, without uploading fixtures."""

import os
import struct
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

import api.index as api_index
from backend.engine.gpx_parser import ParsedActivity, parse_fit
from backend.engine.sport import supports_running_pace
from backend.engine.tss import hr_tss
from backend.models.athlete import AthleteProfile, SportThreshold
from backend.models.auth import UserContext
from backend.repos.supabase_repo import RecordNotFoundError, SupabaseRepository
from tests.python.test_fit_laps_sets import (
    _ENUM,
    _UINT8,
    _UINT16,
    _UINT32,
    _build_course_fit,
    _build_zip_bytes,
    _fit_def,
    _fit_ts,
    _wrap_fit,
)

_USER = "fit-load-athlete"
_START = datetime(2025, 7, 12, 10, tzinfo=UTC)
_SPORT_IDS = {"running": 1, "cycling": 2, "walking": 11, "hiking": 17, "rowing": 15}
_Upload = Callable[..., Coroutine[Any, Any, dict[str, Any]]]


def _sensor_fit(sport: str, *, record_power: int | None = None) -> bytes:
    """A minute of 1 Hz samples, with no device NP, TSS, or session HR average."""
    start_ts = _fit_ts(_START)
    payload = bytearray(_fit_def(0, 0, [(0, 1, _ENUM)]))
    payload.extend(struct.pack("<BB", 0, 4))  # file_id.type = activity
    payload.extend(_fit_def(1, 20, [(253, 4, _UINT32), (3, 1, _UINT8), (7, 2, _UINT16)]))
    for second in range(61):
        payload.extend(
            struct.pack(
                "<BIBH",
                1,
                start_ts + second,
                150,
                record_power if record_power is not None else 65535,
            )
        )
    payload.extend(
        _fit_def(
            2,
            18,
            [(2, 4, _UINT32), (5, 1, _ENUM), (7, 4, _UINT32), (8, 4, _UINT32), (9, 4, _UINT32)],
        )
    )
    payload.extend(struct.pack("<BIBIII", 2, start_ts, _SPORT_IDS[sport], 60_000, 60_000, 15_000))
    return _wrap_fit(bytes(payload))


@pytest.fixture
def fit_upload(monkeypatch: pytest.MonkeyPatch) -> tuple[AsyncMock, _Upload]:
    repo = AsyncMock(spec=SupabaseRepository)
    repo.get_athlete_profile.return_value = AthleteProfile(
        user_id=_USER, resting_hr_bpm=50, max_hr_bpm=190
    )
    repo.get_sport_threshold_on_or_before.return_value = None
    repo.get_active_thresholds.return_value = []
    repo.get_active_plan.return_value = None
    repo.create_activity.side_effect = lambda activity, **_: activity
    repo.refresh_training_load.return_value = True
    monkeypatch.setattr(api_index, "repo", repo)
    monkeypatch.setitem(
        api_index.app.dependency_overrides,
        api_index.require_user_context,
        lambda: UserContext(
            user_id=_USER, scopes=["activities:write"], client_id="test", grant_id="test"
        ),
    )

    async def upload(fit: bytes, *, zipped: bool = False) -> dict[str, Any]:
        filename = "bundle.zip" if zipped else "workout.fit"
        key = f"users/{_USER}/{filename}"
        content_type = "application/zip" if zipped else "application/vnd.garmin.fit"
        data = _build_zip_bytes({"workout.fit": fit}) if zipped else fit
        download = AsyncMock(return_value=data)
        monkeypatch.setattr(api_index.r2_service, "download_file_bytes", download)
        endpoint = "process-uploaded-zip" if zipped else "process-uploaded-file"
        async with AsyncClient(
            transport=ASGITransport(app=api_index.app), base_url="http://testserver"
        ) as client:
            response = await client.post(
                f"/api/engine/{endpoint}",
                json={"filename": filename, "object_key": key, "content_type": content_type},
            )
        assert response.status_code == 200, response.text
        download.assert_awaited_once_with(user_id=_USER, object_key=key)
        result = response.json()
        return result["processed"][0] if zipped else result

    return repo, upload


@pytest.mark.parametrize("sport", ["cycling", "running"])
async def test_single_and_zip_persist_identical_power_or_pace_load(fit_upload, sport: str) -> None:
    repo, upload = fit_upload
    threshold = SportThreshold(
        id="threshold-at-recording",
        user_id=_USER,
        sport=sport,
        lt2_power_watts=250,
        lt2_pace_sec_per_km=300,
        effective_from=_START.date(),
    )
    repo.get_sport_threshold_on_or_before.return_value = threshold
    fit = _sensor_fit(sport, record_power=200)  # Running watts must not select the FTP branch.

    direct = await upload(fit)
    archived = await upload(fit, zipped=True)

    power = sport == "cycling"
    expected_tss, expected_if = (1.1, 0.8) if power else (0.9, None)
    expected_method = "tss_power" if power else "tss_pace"
    expected_inputs = {"normalized_power_watts": 200} if power else {"avg_pace_sec_per_km": 400}
    expected_threshold = {"ftp_w": 250} if power else {"lt2_pace_s_per_km": 300}
    for result, save in zip([direct, archived], repo.create_activity.await_args_list, strict=True):
        recorded = save.args[0]
        assert result["activity"] == recorded.model_dump(mode="json")
        assert recorded.tss == expected_tss
        assert recorded.intensity_factor == expected_if
        assert recorded.normalized_power_watts == (200 if power else None)
        assert recorded.activity_summary["load"] == {
            "primary_load": expected_tss,
            "method": expected_method,
            expected_method: expected_tss,
            "inputs": {"duration_seconds": 60, **expected_inputs},
        }
        assert recorded.activity_summary["thresholds_used"] == {
            "sport_threshold_id": "threshold-at-recording",
            "effective_from": _START.date().isoformat(),
            **expected_threshold,
        }
    assert direct["activity"]["activity_summary"] == archived["activity"]["activity_summary"]
    assert direct["activity"]["activity_summary"]["power"].get("normalized_power_source") == (
        "fit_1hz_records" if power else None
    )
    repo.get_athlete_profile.assert_not_awaited()
    assert [call.args for call in repo.get_sport_threshold_on_or_before.await_args_list] == [
        (_USER, sport, _START.date()),
        (_USER, sport, _START.date()),
    ]


@pytest.mark.parametrize("sport", _SPORT_IDS)
async def test_record_only_hr_load_is_saved_when_power_or_pace_cannot_score(
    fit_upload, sport: str
) -> None:
    repo, upload = fit_upload
    result = await upload(_sensor_fit(sport))

    repo.create_activity.assert_awaited_once()
    recorded = repo.create_activity.await_args.args[0]
    assert result["activity"]["activity_summary"] == recorded.activity_summary
    assert recorded.sport == sport
    assert recorded.avg_hr_bpm == 150
    assert recorded.raw_extraction["avg_hr_source"] == "fit_1hz_records"
    assert recorded.intensity_factor is None
    assert recorded.tss == round(hr_tss(60, 150, 50, 190), 1)
    assert recorded.tss > 0
    assert recorded.activity_summary["load"]["method"] == "tss_hr"
    assert recorded.activity_summary["load"]["inputs"] == {
        "duration_seconds": 60,
        "avg_hr_bpm": 150,
    }
    assert recorded.activity_summary["thresholds_used"] == {
        "hr_resting_bpm": 50,
        "hr_max_bpm": 190,
        "biological_sex": "not_specified",
    }


async def test_fit_upload_persists_missing_context_as_null_with_reason(fit_upload) -> None:
    repo, upload = fit_upload
    repo.get_athlete_profile.side_effect = RecordNotFoundError("missing profile")

    result = await upload(_sensor_fit("cycling", record_power=200), zipped=True)

    recorded = repo.create_activity.await_args.args[0]
    assert result["activity"]["activity_summary"] == recorded.activity_summary
    assert recorded.tss is None
    assert recorded.intensity_factor is None
    assert recorded.normalized_power_watts == 200
    assert recorded.activity_summary["load"] == {"unscored_reason": "missing_athlete_profile"}
    assert recorded.activity_summary["thresholds_used"] == {}
    repo.refresh_training_load.assert_not_awaited()


@pytest.mark.parametrize("zipped", [False, True])
async def test_fit_course_never_reaches_recorded_load_or_persistence(
    fit_upload, zipped: bool
) -> None:
    repo, upload = fit_upload

    result = await upload(_build_course_fit(), zipped=zipped)

    assert result["kind"] == "course"
    assert "activity" not in result
    repo.get_sport_threshold_on_or_before.assert_not_awaited()
    repo.create_activity.assert_not_awaited()
    repo.refresh_training_load.assert_not_awaited()


_REAL_CASES = {"record_power_ride", "hr_only_ride", "running", "hiking", "walking"}


def _real_case(parsed: ParsedActivity) -> str | None:
    if parsed.fit_session_count != 1 or not parsed.duration_seconds or parsed.started_at is None:
        return None
    if parsed.sport == "cycling" and parsed.normalized_power_source == "fit_1hz_records":
        return "record_power_ride"
    if not parsed.avg_hr_bpm or not 50 < parsed.avg_hr_bpm <= 190:
        return None
    if parsed.sport == "cycling" and not (parsed.normalized_power_watts or parsed.avg_power_watts):
        return "hr_only_ride"
    if (
        parsed.sport == "running"
        and supports_running_pace(parsed.declared_sport or parsed.sport)
        and api_index._fit_running_pace(parsed) is not None
    ):
        return "running"
    return parsed.sport if parsed.sport in {"hiking", "walking"} else None


@pytest.fixture(scope="module")
def real_fits() -> dict[str, Path]:
    directory = os.environ.get("FIT_LOAD_REAL_FIXTURE_DIR")
    assert directory is not None
    # Select on exercise/evidence, never on an athlete's filename or recorded measurements.
    fixtures: dict[str, Path] = {}
    for path in sorted(Path(directory).glob("*.fit")):
        parsed = parse_fit(path)
        if isinstance(parsed, ParsedActivity) and (case := _real_case(parsed)):
            fixtures.setdefault(case, path)
        if fixtures.keys() == _REAL_CASES:
            return fixtures
    missing = sorted(_REAL_CASES - fixtures.keys())
    raise AssertionError(f"FIT collection is missing representative cases: {missing}")


@pytest.mark.skipif(
    not os.environ.get("FIT_LOAD_REAL_FIXTURE_DIR"),
    reason="Set FIT_LOAD_REAL_FIXTURE_DIR to a local representative Garmin FIT collection",
)
@pytest.mark.parametrize(
    ("case", "method"),
    [
        ("record_power_ride", "tss_power"),
        ("hr_only_ride", "tss_hr"),
        ("running", "tss_pace"),
        ("running", "tss_hr"),
        ("hiking", "tss_hr"),
        ("walking", "tss_hr"),
    ],
)
async def test_representative_garmin_recording_saves_load(
    real_fits, fit_upload, case, method
) -> None:
    repo, upload = fit_upload
    if method != "tss_hr":
        repo.get_sport_threshold_on_or_before.return_value = SportThreshold(
            user_id=_USER,
            sport="cycling" if case == "record_power_ride" else "running",
            lt2_power_watts=250 if method == "tss_power" else None,
            lt2_pace_sec_per_km=300 if method == "tss_pace" else None,
            effective_from=_START.date(),
        )

    result = await upload(real_fits[case].read_bytes(), zipped=case == "record_power_ride")

    recorded = repo.create_activity.await_args.args[0]
    assert result["activity"]["activity_summary"] == recorded.activity_summary
    assert recorded.tss is not None and recorded.tss > 0
    assert recorded.activity_summary["load"]["method"] == method
    if method == "tss_power":
        assert recorded.normalized_power_watts > 0
        assert recorded.intensity_factor > 0
        assert recorded.activity_summary["power"]["normalized_power_source"] == "fit_1hz_records"
