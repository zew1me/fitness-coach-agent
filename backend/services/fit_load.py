"""Scoring for single-session FIT recordings; no threshold guesses or activity writes."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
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


async def score_uploaded_fit(
    repo: SupabaseRepository, activity: Activity, now: datetime
) -> Activity:
    """Score when evidence is available; an optional context-read failure must not lose a file."""
    if not (duration := activity.duration_seconds) or duration < 0:
        return with_fit_load(activity, reason="missing_duration")
    if (activity.raw_extraction or {}).get("fit_session_count") != 1:
        return with_fit_load(activity, reason="unsupported_fit_session_count")
    if (started_at := activity.started_at) is None:
        return with_fit_load(activity, reason="unusable_activity_date")
    # FIT timestamps can be naive UTC; activity_date separately uses the device's
    # local offset, so an already-completed ride can be dated tomorrow in UTC.
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=UTC)
    if started_at > now:
        return with_fit_load(activity, reason="unusable_activity_date")

    try:
        load = await _score_with_athlete_context(repo, activity, duration)
    except (httpx.HTTPError, PostgRESTAPIError, RepositoryNotConfiguredError):
        # The measurement row is still valuable; only the optional load context degrades.
        logger.exception("FIT load context read failed user_id=%s", activity.user_id)
        return with_fit_load(activity, reason="load_context_unavailable")
    return with_fit_load(activity, load)


async def rescore_corrected_fit(
    repo: SupabaseRepository, activity: Activity, now: datetime
) -> None:
    """Re-score with historical thresholds without discarding an athlete's summary edits."""
    scored = await score_uploaded_fit(
        repo, activity.model_copy(update={"tss": None, "intensity_factor": None}), now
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
    for key in ("primary_load", "method", "unscored_reason", "tss_power", "tss_pace", "tss_hr"):
        load.pop(key, None)
    load.update(scoring_load)
    summary["power"].pop("intensity_factor", None)
    if scored.intensity_factor is not None:
        summary["power"]["intensity_factor"] = scored.intensity_factor
    for key in ("estimated_tss_power", "estimated_tss_power_confidence"):
        summary["estimates"].pop(key, None)


async def _score_with_athlete_context(
    repo: SupabaseRepository, activity: Activity, duration: int
) -> FitLoad | None:
    if (activity.sport == "cycling" and activity.normalized_power_watts) or _has_running_pace(
        activity
    ):
        threshold = await repo.get_sport_threshold_on_or_before(
            activity.user_id, activity.sport, activity.activity_date
        )
        if load := score_fit_with_threshold(activity, duration, threshold):
            return load
    if activity.avg_hr_bpm:
        try:
            profile = await repo.get_athlete_profile(activity.user_id)
        except RecordNotFoundError:
            return None
        return score_fit_with_hr(activity, duration, profile)
    return None


@dataclass(frozen=True)
class FitLoad:
    method: str
    score: float
    thresholds_used: dict[str, Any]
    intensity_factor: float | None = None


def _has_running_pace(activity: Activity) -> bool:
    correction = (activity.raw_extraction or {}).get("text_declared_sport")
    return (
        activity.sport == "running"
        and bool(activity.avg_pace_sec_per_km)
        and (correction is None or supports_running_pace(correction))
        and supports_running_pace(activity.declared_sport or activity.sport)
    )


def score_fit_with_threshold(
    activity: Activity, duration: int, threshold: SportThreshold | None
) -> FitLoad | None:
    if threshold is None:
        return None

    inputs: dict[str, Any] = {
        "effective_from": threshold.effective_from.isoformat(),
        "sport_threshold_id": threshold.id,
    }
    if (
        activity.sport == "cycling"
        and (power := activity.normalized_power_watts)
        and (ftp := threshold.lt2_power_watts)
        and ftp > 0
    ):
        return FitLoad(
            "tss_power",
            cycling_tss(duration, power, ftp),
            {**inputs, "ftp_w": ftp},
            intensity_factor=power / ftp,
        )
    if (
        _has_running_pace(activity)
        and (pace := activity.avg_pace_sec_per_km)
        and (threshold_pace := threshold.lt2_pace_sec_per_km)
        and threshold_pace > 0
    ):
        return FitLoad(
            "tss_pace",
            running_tss(duration, pace, threshold_pace),
            {**inputs, "lt2_pace_s_per_km": threshold_pace},
        )
    return None


def score_fit_with_hr(activity: Activity, duration: int, profile: AthleteProfile) -> FitLoad | None:
    avg, resting, maximum = activity.avg_hr_bpm, profile.resting_hr_bpm, profile.max_hr_bpm
    if avg is None or resting is None or maximum is None or not 0 < resting < avg <= maximum:
        return None
    if profile.max_hr_measured_at and profile.max_hr_measured_at > activity.activity_date:
        return None
    sex = profile.biological_sex or "not_specified"
    return FitLoad(
        "tss_hr",
        hr_tss(duration, avg, resting, maximum, sex),
        {"hr_resting_bpm": resting, "hr_max_bpm": maximum, "biological_sex": sex},
    )


def with_fit_load(
    activity: Activity, load: FitLoad | None = None, *, reason: str = "missing_load_inputs"
) -> Activity:
    if load is not None:
        activity.tss = round(load.score, 1)
        if load.intensity_factor is not None:
            activity.intensity_factor = round(load.intensity_factor, 2)
    summary = build_activity_summary_from_fields(activity)
    if load is None:
        summary["load"]["unscored_reason"] = reason
    else:
        summary["load"]["method"] = load.method
        summary["load"][load.method] = activity.tss
        summary["thresholds_used"] = load.thresholds_used
    raw = activity.raw_extraction or {}
    if np_source := raw.get("normalized_power_source"):
        summary["power"]["normalized_power_source"] = np_source
    activity.activity_summary = summary
    return activity
