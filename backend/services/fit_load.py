"""Scoring for single-session FIT recordings; no threshold guesses or activity writes."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
from postgrest.exceptions import APIError as PostgRESTAPIError

from backend.engine.sport import supports_running_pace
from backend.engine.tss import cycling_tss, hr_tss, running_tss
from backend.models.athlete import AthleteProfile, SportThreshold
from backend.models.training import Activity
from backend.repos.supabase_repo import (
    RecordNotFoundError,
    RepositoryNotConfiguredError,
    SupabaseRepository,
    TrainingLoadUnavailableError,
    build_activity_summary_from_fields,
)

logger = logging.getLogger(__name__)

# The easternmost local calendar date can lead the UTC date by this much.
_MAX_UTC_OFFSET = timedelta(hours=14)


async def score_uploaded_fit(
    repo: SupabaseRepository,
    activity: Activity,
    now: datetime,
    *,
    allow_hr_fallback_on_threshold_error: bool = True,
) -> Activity:
    """Score when evidence is available; an optional context-read failure must not lose a file."""
    if not (duration := activity.duration_seconds) or duration < 0:
        return _with_fit_load(activity, "missing_duration")
    if (activity.raw_extraction or {}).get("fit_session_count") != 1:
        return _with_fit_load(activity, "unsupported_fit_session_count")
    if not _has_usable_recording_date(activity, now):
        return _with_fit_load(activity, "unusable_activity_date")

    try:
        load = await _score_with_athlete_context(
            repo,
            activity,
            duration,
            allow_hr_fallback_on_threshold_error=allow_hr_fallback_on_threshold_error,
        )
    except (httpx.HTTPError, PostgRESTAPIError, RepositoryNotConfiguredError):
        # The measurement row is still valuable; only the optional load context degrades.
        logger.exception("FIT load context read failed user_id=%s", activity.user_id)
        return _with_fit_load(activity, "load_context_unavailable")
    return _with_fit_load(activity, load)


def _has_usable_recording_date(activity: Activity, now: datetime) -> bool:
    if (started_at := activity.started_at) is None:
        # Without a device start the parsed date is only the upload day, so require the
        # athlete's own date before using it to pick thresholds or place load.
        source = (activity.raw_extraction or {}).get("activity_date_source")
        return (
            source == "athlete_correction"
            and activity.activity_date <= (now + _MAX_UTC_OFFSET).date()
        )
    # FIT timestamps can be naive UTC; activity_date separately uses the device's
    # local offset, so an already-completed ride can be dated tomorrow in UTC.
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=UTC)
    return started_at <= now


async def rescore_corrected_fit(
    repo: SupabaseRepository, activity: Activity, now: datetime
) -> None:
    """Re-score with historical thresholds without discarding an athlete's summary edits."""
    scored = await score_uploaded_fit(
        repo,
        activity.model_copy(update={"tss": None, "intensity_factor": None}),
        now,
        allow_hr_fallback_on_threshold_error=False,
    )
    scoring_load = scored.activity_summary["load"]
    if scoring_load.get("unscored_reason") == "load_context_unavailable":
        # Unlike a new import, an edit must not erase a score because context is temporarily down.
        raise TrainingLoadUnavailableError(
            "Unable to rescore the corrected FIT activity. Retry the correction."
        )
    activity.tss = scored.tss
    activity.intensity_factor = scored.intensity_factor
    summary = activity.activity_summary
    summary["thresholds_used"] = scored.activity_summary["thresholds_used"]
    load = summary["load"]
    for key in (
        "primary_load",
        "method",
        "inputs",
        "unscored_reason",
        "tss_power",
        "tss_pace",
        "tss_hr",
    ):
        load.pop(key, None)
    load.update(scoring_load)
    summary["power"].pop("intensity_factor", None)
    if scored.intensity_factor is not None:
        summary["power"]["intensity_factor"] = scored.intensity_factor
    for key in ("estimated_tss_power", "estimated_tss_power_confidence"):
        summary["estimates"].pop(key, None)


async def _score_with_athlete_context(
    repo: SupabaseRepository,
    activity: Activity,
    duration: int,
    *,
    allow_hr_fallback_on_threshold_error: bool = True,
) -> FitLoad | str:
    power = activity.sport == "cycling" and (activity.normalized_power_watts or 0) > 0
    pace = has_running_pace(activity)
    load, threshold_unavailable = await _try_threshold_load(repo, activity, duration, power or pace)
    if load is not None:
        return load
    if threshold_unavailable and not allow_hr_fallback_on_threshold_error:
        return "load_context_unavailable"
    if (activity.avg_hr_bpm or 0) > 0:
        hr_load = await _score_with_hr_context(repo, activity, duration)
        if isinstance(hr_load, FitLoad) or not threshold_unavailable:
            return hr_load
    if threshold_unavailable:
        return "load_context_unavailable"
    return missing_sensor_or_threshold_reason(activity)


async def _try_threshold_load(
    repo: SupabaseRepository, activity: Activity, duration: int, eligible: bool
) -> tuple[FitLoad | None, bool]:
    if not eligible:
        return None, False
    try:
        threshold = await repo.get_sport_threshold_on_or_before(
            activity.user_id, activity.sport, activity.activity_date
        )
    except (httpx.HTTPError, PostgRESTAPIError, RepositoryNotConfiguredError):
        logger.exception("FIT threshold context read failed user_id=%s", activity.user_id)
        return None, True
    return _score_fit_with_threshold(activity, duration, threshold), False


async def _score_with_hr_context(
    repo: SupabaseRepository, activity: Activity, duration: int
) -> FitLoad | str:
    try:
        profile = await repo.get_athlete_profile(activity.user_id)
    except RecordNotFoundError:
        return "missing_athlete_profile"
    return _score_fit_with_hr(activity, duration, profile)


@dataclass(frozen=True)
class FitLoad:
    method: str
    score: float
    inputs: dict[str, int]
    thresholds_used: dict[str, Any]
    intensity_factor: float | None = None


_MIN_FIT_RUNNING_PACE_SEC_KM = 60
_MAX_FIT_RUNNING_PACE_SEC_KM = 3600


def derive_fit_running_pace(
    duration_seconds: int | None, distance_meters: float | None
) -> int | None:
    if (
        not duration_seconds
        or duration_seconds <= 0
        or distance_meters is None
        or distance_meters < 1
    ):
        return None
    pace = duration_seconds * 1000 / distance_meters
    # Reject corrupt/trivial distances rather than treating them as running efforts.
    if _MIN_FIT_RUNNING_PACE_SEC_KM <= pace <= _MAX_FIT_RUNNING_PACE_SEC_KM:
        return round(pace)
    return None


def supports_running_pace_activity(activity: Activity) -> bool:
    correction = (activity.raw_extraction or {}).get("text_declared_sport")
    return (
        activity.sport == "running"
        and (correction is None or supports_running_pace(correction))
        and supports_running_pace(activity.declared_sport or activity.sport)
    )


def has_running_pace(activity: Activity) -> bool:
    return supports_running_pace_activity(activity) and (activity.avg_pace_sec_per_km or 0) > 0


def hr_load_unscored_reason(
    avg_hr: int | None, profile: AthleteProfile, activity_date: date | None
) -> str | None:
    resting, maximum = profile.resting_hr_bpm, profile.max_hr_bpm
    if resting is None or maximum is None or not 0 < resting < maximum:
        return "missing_or_invalid_profile_hr_bounds"
    if avg_hr is None or not resting < avg_hr <= maximum:
        return "activity_hr_outside_profile_bounds"
    if (
        activity_date is not None
        and profile.max_hr_measured_at is not None
        and profile.max_hr_measured_at > activity_date
    ):
        return "max_hr_measured_after_activity"
    return None


def missing_sensor_or_threshold_reason(activity: Activity) -> str:
    if activity.sport == "cycling" and (activity.normalized_power_watts or 0) > 0:
        return "missing_cycling_ftp"
    if has_running_pace(activity):
        return "missing_running_threshold_pace"
    return "missing_usable_sensor_data"


def fit_eligibility_unscored_reason(
    activity: Activity, *, now: datetime | None = None
) -> str | None:
    if not (duration := activity.duration_seconds) or duration < 0:
        return "missing_duration"
    session_count = (activity.raw_extraction or {}).get("fit_session_count")
    if session_count is not None and session_count != 1:
        return "unsupported_fit_session_count"
    if now is not None and (started_at := activity.started_at) is not None:
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=UTC)
        if started_at > now:
            return "unusable_activity_date"
    return None


def fit_unscored_reason(
    activity: Activity, profile: AthleteProfile, *, now: datetime | None = None
) -> str:
    if reason := fit_eligibility_unscored_reason(activity, now=now):
        return reason
    if (activity.avg_hr_bpm or 0) > 0 and (
        reason := hr_load_unscored_reason(activity.avg_hr_bpm, profile, activity.activity_date)
    ):
        return reason
    return missing_sensor_or_threshold_reason(activity)


def _score_fit_with_threshold(
    activity: Activity, duration: int, threshold: SportThreshold | None
) -> FitLoad | None:
    if threshold is None:
        return None

    threshold_version: dict[str, Any] = {
        "effective_from": threshold.effective_from.isoformat(),
        "sport_threshold_id": threshold.id,
    }
    if (
        activity.sport == "cycling"
        and (power := activity.normalized_power_watts)
        and power > 0
        and (ftp := threshold.lt2_power_watts)
        and ftp > 0
    ):
        return FitLoad(
            "tss_power",
            cycling_tss(duration, power, ftp),
            {"normalized_power_watts": power},
            {**threshold_version, "ftp_w": ftp},
            intensity_factor=power / ftp,
        )
    if (
        has_running_pace(activity)
        and (pace := activity.avg_pace_sec_per_km)
        and (threshold_pace := threshold.lt2_pace_sec_per_km)
        and threshold_pace > 0
    ):
        return FitLoad(
            "tss_pace",
            running_tss(duration, pace, threshold_pace),
            {"avg_pace_sec_per_km": pace},
            {**threshold_version, "lt2_pace_s_per_km": threshold_pace},
        )
    return None


def _score_fit_with_hr(activity: Activity, duration: int, profile: AthleteProfile) -> FitLoad | str:
    if reason := hr_load_unscored_reason(activity.avg_hr_bpm, profile, activity.activity_date):
        return reason
    avg, resting, maximum = activity.avg_hr_bpm, profile.resting_hr_bpm, profile.max_hr_bpm
    assert avg is not None and resting is not None and maximum is not None
    sex = profile.biological_sex or "not_specified"
    return FitLoad(
        "tss_hr",
        hr_tss(duration, avg, resting, maximum, sex),
        {"avg_hr_bpm": avg},
        {"hr_resting_bpm": resting, "hr_max_bpm": maximum, "biological_sex": sex},
    )


def _with_fit_load(activity: Activity, load: FitLoad | str) -> Activity:
    activity.tss = round(load.score, 1) if isinstance(load, FitLoad) else None
    intensity = load.intensity_factor if isinstance(load, FitLoad) else None
    activity.intensity_factor = round(intensity, 2) if intensity is not None else None
    summary = build_activity_summary_from_fields(activity)
    if isinstance(load, str):
        summary["load"]["unscored_reason"] = load
    else:
        summary["load"]["method"] = load.method
        summary["load"]["inputs"] = {"duration_seconds": activity.duration_seconds, **load.inputs}
        summary["load"][load.method] = activity.tss
        summary["thresholds_used"] = load.thresholds_used
    raw = activity.raw_extraction or {}
    if np_source := raw.get("normalized_power_source"):
        summary["power"]["normalized_power_source"] = np_source
    activity.activity_summary = summary
    return activity
