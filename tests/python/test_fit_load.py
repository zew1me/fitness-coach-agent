from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

import api.index as api_index
from backend.engine.gpx_parser import ParsedActivity
from backend.engine.tss import normalized_power_from_records
from backend.models.athlete import AthleteProfile, SportThreshold
from backend.models.training import Activity, PlanWorkout, TrainingPlan
from backend.repos.supabase_repo import (
    RecordNotFoundError,
    SupabaseRepository,
    TrainingLoadUnavailableError,
)
from backend.services.fit_load import rescore_corrected_fit, score_uploaded_fit

_START = datetime(2026, 7, 12, 10, tzinfo=UTC)
_NOW = _START + timedelta(hours=2)


def _records(samples: list[int], step: int = 1) -> list[tuple[datetime, int]]:
    return [(_START + timedelta(seconds=i * step), watt) for i, watt in enumerate(samples)]


def test_normalized_power_uses_rolling_averages_and_keeps_recorded_zero() -> None:
    samples = [0] * 40 + [240] * 40
    windows = [sum(samples[i : i + 30]) / 30 for i in range(51)]
    assert normalized_power_from_records(_records(samples), 80) == round(
        (sum(window**4 for window in windows) / len(windows)) ** 0.25
    )


def test_normalized_power_does_not_bridge_pauses_or_invent_smart_recording_samples() -> None:
    first = _records([100] * 30)
    second = [(timestamp + timedelta(minutes=10), 300) for timestamp, _ in first]
    assert normalized_power_from_records(first + second, 60) == round(
        ((100**4 + 300**4) / 2) ** 0.25
    )
    assert normalized_power_from_records(first + second, 90) is None
    assert normalized_power_from_records(_records([240] * 60, step=3), 180) is None
    assert normalized_power_from_records(first + first, 60) is None


def _activity(**fields) -> Activity:
    return Activity.model_validate(
        {
            "user_id": "athlete",
            "sport": "cycling",
            "activity_date": _START.date(),
            "started_at": _START,
            "duration_seconds": 3600,
            "avg_hr_bpm": 150,
            "source": "fit_upload",
            "raw_extraction": {"fit_session_count": 1},
            **fields,
        }
    )


@pytest.mark.parametrize("scenario", ["active_plan", "superseded_plan", "file_sets", "db_error"])
async def test_upload_persists_advisory_strength_evidence(monkeypatch, scenario: str) -> None:
    repo = AsyncMock(spec=SupabaseRepository)
    day = _START.date()
    repo.get_active_plan.return_value = TrainingPlan(
        id="active",
        user_id="athlete",
        title="Plan",
        plan_type="weekly",
        start_date=day,
        end_date=day + timedelta(days=6),
    )
    repo.list_plan_workouts_between.return_value = [
        PlanWorkout(
            plan_id="superseded" if scenario == "superseded_plan" else "active",
            user_id="athlete",
            workout_date=day,
            day_of_week=day.weekday(),
            week_number=1,
            sport="cycling",
            workout_type="strength",
            title="Gym",
        )
    ]
    if scenario == "db_error":
        repo.get_active_plan.side_effect = httpx.ConnectError("plan unavailable")
    repo.create_activity.side_effect = lambda activity, **_: activity
    raw: dict[str, object] = {
        "fit_session_count": 1,
        "declared_sport": "training",
        "sub_sport": "generic",
        "sport_source": "unknown",
        "sport_confidence": "low",
    }
    if scenario == "file_sets":
        raw["sport_candidates"] = [{"sport": "strength", "reason": "sets"}]
    activity = _activity(sport="general", avg_hr_bpm=None, raw_extraction=raw)
    monkeypatch.setattr(api_index, "repo", repo)

    result = await api_index._persist_extracted_activity(
        "athlete", activity, calling_endpoint="process_uploaded_file"
    )

    saved = repo.create_activity.await_args.args[0]
    assert saved.sport == "general"
    assert saved.raw_extraction["sport_confidence"] == "low"
    reasons = {"active_plan": "planned_strength", "file_sets": "sets"}
    if reason := reasons.get(scenario):
        assert saved.raw_extraction["sport_candidates"] == [{"sport": "strength", "reason": reason}]
    else:
        assert "sport_candidates" not in saved.raw_extraction
    assert "needs_confirmation" not in result
    repo.match_plan_workout_to_activity.assert_not_awaited()
    if scenario == "file_sets":
        # Only post-save matching reads the plan; FIT sport evidence comes from the sets.
        repo.get_active_plan.assert_awaited_once_with("athlete")


@pytest.mark.parametrize(
    ("sport", "method"),
    [("cycling", "tss_power"), ("running", "tss_pace"), ("hiking", "tss_hr")],
)
async def test_scoring_picks_only_sport_appropriate_inputs(sport: str, method: str) -> None:
    repo = AsyncMock(spec=SupabaseRepository)
    repo.get_sport_threshold_on_or_before.return_value = SportThreshold(
        id="threshold-history",
        user_id="athlete",
        sport=sport,
        effective_from=date(2026, 7, 1),
        lt2_power_watts=250,
        lt2_pace_sec_per_km=300,
    )
    repo.get_athlete_profile.return_value = AthleteProfile(
        user_id="athlete", resting_hr_bpm=50, max_hr_bpm=190
    )
    activity = await score_uploaded_fit(
        repo,
        _activity(sport=sport, normalized_power_watts=200, avg_pace_sec_per_km=375),
        _NOW,
    )

    assert activity.tss is not None and activity.tss > 0
    assert activity.activity_summary["load"]["method"] == method
    assert activity.activity_summary["load"][method] == activity.tss
    input_fields = {
        "tss_power": {"normalized_power_watts": 200},
        "tss_pace": {"avg_pace_sec_per_km": 375},
        "tss_hr": {"avg_hr_bpm": 150},
    }
    assert activity.activity_summary["load"]["inputs"] == {
        "duration_seconds": 3600,
        **input_fields[method],
    }
    if method == "tss_hr":
        repo.get_sport_threshold_on_or_before.assert_not_awaited()
        assert activity.activity_summary["thresholds_used"] == {
            "hr_resting_bpm": 50,
            "hr_max_bpm": 190,
            "biological_sex": "not_specified",
        }
    else:
        repo.get_sport_threshold_on_or_before.assert_awaited_once_with(
            "athlete", sport, _START.date()
        )
        repo.get_athlete_profile.assert_not_awaited()
        assert activity.tss == 64
        assert (
            activity.activity_summary["thresholds_used"]["sport_threshold_id"]
            == "threshold-history"
        )


@pytest.mark.parametrize(
    ("discipline", "pace", "method"),
    [
        ("running", 360, "tss_pace"),
        ("inline_skating", None, "tss_hr"),
        ("cross_country_skiing", None, "tss_hr"),
    ],
)
async def test_running_bucket_does_not_turn_non_running_pace_into_tss(
    monkeypatch: pytest.MonkeyPatch, discipline: str, pace: int | None, method: str
) -> None:
    parsed = ParsedActivity(
        sport="running",
        declared_sport=discipline,
        activity_date=_START.date(),
        started_at=_START,
        duration_seconds=3600,
        distance_meters=10_000,
        avg_hr_bpm=150,
        fit_session_count=1,
    )
    monkeypatch.setattr(api_index, "_parse_uploaded_activity_file", lambda *_: parsed)
    activity = api_index._build_uploaded_activity_or_course(
        user_id="athlete",
        filename="workout.fit",
        content_type="application/vnd.garmin.fit",
        object_key="users/athlete/workout.fit",
        public_url=None,
        file_bytes=b"fit",
    )
    assert isinstance(activity, Activity)
    assert activity.sport == "running"
    assert activity.avg_pace_sec_per_km == pace

    repo = AsyncMock(spec=SupabaseRepository)
    repo.get_sport_threshold_on_or_before.return_value = SportThreshold(
        user_id="athlete", sport="running", effective_from=_START.date(), lt2_pace_sec_per_km=300
    )
    repo.get_athlete_profile.return_value = AthleteProfile(
        user_id="athlete", resting_hr_bpm=50, max_hr_bpm=190
    )
    scored = await score_uploaded_fit(repo, activity, _NOW)
    assert scored.activity_summary["load"]["method"] == method
    if pace is None:
        repo.get_sport_threshold_on_or_before.assert_not_awaited()


async def test_scoring_falls_back_to_hr_when_no_effective_ftp() -> None:
    repo = AsyncMock(spec=SupabaseRepository)
    repo.get_sport_threshold_on_or_before.return_value = None
    repo.get_athlete_profile.return_value = AthleteProfile(
        user_id="athlete", resting_hr_bpm=50, max_hr_bpm=190
    )
    scored = await score_uploaded_fit(repo, _activity(normalized_power_watts=200), _NOW)
    assert scored.activity_summary["load"]["method"] == "tss_hr"
    assert scored.intensity_factor is None


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (RecordNotFoundError("no profile"), "missing_athlete_profile"),
        (httpx.ReadTimeout("profile timed out"), "load_context_unavailable"),
    ],
)
async def test_scoring_persists_null_not_zero_without_usable_context(
    error: Exception, reason: str
) -> None:
    repo = AsyncMock(spec=SupabaseRepository)
    repo.get_athlete_profile.side_effect = error
    scored = await score_uploaded_fit(repo, _activity(), _NOW)
    assert scored.tss is None
    assert scored.activity_summary["load"] == {"unscored_reason": reason}


@pytest.mark.parametrize(
    ("profile_fields", "reason"),
    [
        ({"resting_hr_bpm": None}, "missing_or_invalid_profile_hr_bounds"),
        ({"resting_hr_bpm": 195}, "missing_or_invalid_profile_hr_bounds"),
        ({"max_hr_bpm": 145}, "activity_hr_outside_profile_bounds"),
        (
            {"max_hr_measured_at": _START.date() + timedelta(days=1)},
            "max_hr_measured_after_activity",
        ),
    ],
)
async def test_scoring_does_not_invent_usable_hr_bounds(profile_fields, reason: str) -> None:
    repo = AsyncMock(spec=SupabaseRepository)
    repo.get_athlete_profile.return_value = AthleteProfile.model_validate(
        {"user_id": "athlete", "resting_hr_bpm": 50, "max_hr_bpm": 190, **profile_fields}
    )

    scored = await score_uploaded_fit(repo, _activity(), _NOW)

    assert scored.tss is None
    assert scored.intensity_factor is None
    assert scored.activity_summary["load"] == {"unscored_reason": reason}
    assert scored.activity_summary["thresholds_used"] == {}


@pytest.mark.parametrize(
    ("sport", "reason"),
    [
        ("cycling", "missing_cycling_ftp"),
        ("running", "missing_running_threshold_pace"),
        ("walking", "missing_usable_sensor_data"),
    ],
)
async def test_scoring_distinguishes_missing_thresholds_and_sensors(
    sport: str, reason: str
) -> None:
    repo = AsyncMock(spec=SupabaseRepository)
    repo.get_sport_threshold_on_or_before.return_value = None
    activity = _activity(
        sport=sport, normalized_power_watts=200, avg_pace_sec_per_km=375, avg_hr_bpm=None
    )

    scored = await score_uploaded_fit(repo, activity, _NOW)

    assert scored.tss is None
    assert scored.activity_summary["load"] == {"unscored_reason": reason}
    repo.get_athlete_profile.assert_not_awaited()


async def test_rescore_clears_stale_fit_load_provenance_but_keeps_unrelated_load() -> None:
    repo = AsyncMock(spec=SupabaseRepository)
    repo.get_sport_threshold_on_or_before.return_value = SportThreshold(
        user_id="athlete", sport="cycling", effective_from=_START.date(), lt2_power_watts=250
    )
    activity = await score_uploaded_fit(
        repo, _activity(normalized_power_watts=200, avg_hr_bpm=None), _NOW
    )
    activity.activity_summary["load"]["session_rpe_load"] = 50
    activity.sport = "hiking"

    await rescore_corrected_fit(repo, activity, _NOW)

    assert activity.tss is None
    assert activity.intensity_factor is None
    assert activity.activity_summary["thresholds_used"] == {}
    assert activity.activity_summary["load"] == {
        "session_rpe_load": 50,
        "unscored_reason": "missing_usable_sensor_data",
    }


async def test_scoring_uses_recording_instant_but_keeps_athlete_local_threshold_date() -> None:
    repo = AsyncMock(spec=SupabaseRepository)
    local_day = _START.date() + timedelta(days=1)
    repo.get_sport_threshold_on_or_before.return_value = SportThreshold(
        user_id="athlete", sport="cycling", effective_from=local_day, lt2_power_watts=250
    )
    scored = await score_uploaded_fit(
        repo,
        _activity(
            activity_date=local_day,
            started_at=_START.replace(tzinfo=None),
            normalized_power_watts=200,
        ),
        _NOW,
    )
    assert scored.tss == 64
    repo.get_sport_threshold_on_or_before.assert_awaited_once_with("athlete", "cycling", local_day)


async def test_scoring_does_not_count_a_recording_actually_in_the_future() -> None:
    repo = AsyncMock(spec=SupabaseRepository)
    activity = _activity(started_at=_NOW + timedelta(minutes=1))
    scored = await score_uploaded_fit(repo, activity, _NOW)
    assert scored.tss is None
    assert scored.activity_summary["load"]["unscored_reason"] == "unusable_activity_date"
    repo.get_athlete_profile.assert_not_awaited()


@pytest.mark.parametrize(
    ("source", "days_ahead"),
    [("utc_fallback", 0), ("athlete_correction", 2)],
)
async def test_scoring_without_device_start_rejects_placeholder_and_future_dates(
    source: str, days_ahead: int
) -> None:
    repo = AsyncMock(spec=SupabaseRepository)
    activity = _activity(
        started_at=None,
        activity_date=_NOW.date() + timedelta(days=days_ahead),
        raw_extraction={"fit_session_count": 1, "activity_date_source": source},
    )
    scored = await score_uploaded_fit(repo, activity, _NOW)
    assert scored.tss is None
    assert scored.activity_summary["load"]["unscored_reason"] == "unusable_activity_date"
    repo.get_athlete_profile.assert_not_awaited()


@pytest.mark.parametrize("hr", [150, None, 40])
async def test_threshold_failure_uses_hr_or_reports_unavailable(hr: int | None) -> None:
    repo = AsyncMock(spec=SupabaseRepository)
    repo.get_sport_threshold_on_or_before.side_effect = httpx.ReadTimeout("unavailable")
    repo.get_athlete_profile.return_value = AthleteProfile(
        user_id="athlete", resting_hr_bpm=50, max_hr_bpm=190
    )
    scored = await score_uploaded_fit(
        repo, _activity(normalized_power_watts=200, avg_hr_bpm=hr), _NOW
    )
    if hr == 150:
        assert scored.tss is not None
        assert scored.activity_summary["load"]["method"] == "tss_hr"
    else:
        assert scored.tss is None
        assert scored.activity_summary["load"]["unscored_reason"] == "load_context_unavailable"


@pytest.mark.parametrize(
    ("sport", "extra_fields", "method", "thresholds_used"),
    [
        ("cycling", {"normalized_power_watts": 200}, "tss_power", {"ftp_w": 250}),
        ("running", {"avg_pace_sec_per_km": 300}, "tss_pace", {"lt2_pace_s_per_km": 300}),
    ],
)
async def test_rescore_fails_closed_instead_of_downgrading_to_hr_on_threshold_error(
    sport: str,
    extra_fields: dict[str, int],
    method: str,
    thresholds_used: dict[str, int],
) -> None:
    repo = AsyncMock(spec=SupabaseRepository)
    repo.get_sport_threshold_on_or_before.side_effect = httpx.ReadTimeout("unavailable")
    repo.get_athlete_profile.return_value = AthleteProfile(
        user_id="athlete", resting_hr_bpm=50, max_hr_bpm=190
    )
    existing = _activity(
        sport=sport,
        tss=64.0,
        intensity_factor=0.8 if sport == "cycling" else None,
        activity_summary={
            "load": {"primary_load": 64.0, "method": method},
            "power": {"intensity_factor": 0.8} if sport == "cycling" else {},
            "thresholds_used": dict(thresholds_used),
        },
        **extra_fields,
    )

    with pytest.raises(TrainingLoadUnavailableError):
        await rescore_corrected_fit(repo, existing, _NOW)

    assert existing.tss == 64.0
    assert existing.activity_summary["load"]["method"] == method
    assert existing.activity_summary["thresholds_used"] == thresholds_used
    repo.get_athlete_profile.assert_not_awaited()
