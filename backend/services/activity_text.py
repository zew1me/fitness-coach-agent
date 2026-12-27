"""Extract and merge compact activity summaries from chat text."""

from __future__ import annotations

import copy
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, TypedDict

import httpx
from httpx_retries import Retry, aretry_request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.config import settings
from backend.engine.sport import (
    CANONICAL_SPORTS,
    canonical_sport,
    correction_discipline_key,
    normalize_sport,
)
from backend.engine.tss import compute_tss
from backend.models.athlete import AthleteProfile, SportThreshold
from backend.models.training import Activity
from backend.services.fit_load import (
    derive_fit_running_pace,
    fit_eligibility_unscored_reason,
    fit_unscored_reason,
    has_running_pace,
    hr_load_unscored_reason,
    supports_running_pace_activity,
)

logger = logging.getLogger(__name__)

SUMMARY_SCHEMA_VERSION = 1
SUMMARY_SCHEMA_NAME = "activity_summary_v1"
RESPONSES_API_URL = "https://api.openai.com/v1/responses"
_ACTIVITY_TEXT_MAX_RETRIES = 2
_MAX_RETRY_DELAY_SECONDS = 8.0
_RATE_LIMIT_STATUS = 429
_SERVER_ERROR_STATUS = 500
DATE_UPDATE_MIN_CONFIDENCE = 0.9

# Transport failures worth another attempt: they fail fast, so retrying costs little
# and matches how a 503 response is already treated. httpx.TimeoutException is
# deliberately excluded — it only surfaces after the full request timeout, so retrying
# it would multiply worst-case latency inside a single serverless request.
_RETRYABLE_TRANSPORT_ERRORS = (
    httpx.ConnectError,
    httpx.ReadError,
    httpx.RemoteProtocolError,
    httpx.WriteError,
)


class _ObservedRetry(Retry):
    async def asleep(self, response: httpx.Response | Exception) -> None:
        # Sentry's logging integration records these as logs, not noisy error issues.
        if isinstance(response, httpx.Response):
            logger.warning(
                "OpenAI activity text extraction transient failure; status=%s attempt=%s",
                response.status_code,
                self.attempts_made,
            )
        else:
            logger.warning(
                "OpenAI activity text extraction transport failure; error=%s attempt=%s",
                type(response).__name__,
                self.attempts_made,
            )
        await super().asleep(response)


_ACTIVITY_TEXT_RETRY = _ObservedRetry(
    total=_ACTIVITY_TEXT_MAX_RETRIES,
    allowed_methods={"POST"},
    status_forcelist={_RATE_LIMIT_STATUS, *range(_SERVER_ERROR_STATUS, 600)},
    retry_on_exceptions=_RETRYABLE_TRANSPORT_ERRORS,
    # httpx-retries increments before sleeping and calculates factor * 2**attempts,
    # so 0.25 preserves the existing 0.5s, 1s backoff sequence.
    backoff_factor=0.25,
    backoff_jitter=0,
    max_backoff_wait=_MAX_RETRY_DELAY_SECONDS,
    # Two provider-directed sleeps of up to eight seconds preserve the existing bound.
    total_timeout=_ACTIVITY_TEXT_MAX_RETRIES * _MAX_RETRY_DELAY_SECONDS,
)

Extractor = Callable[[str], Awaitable["ActivityTextExtraction"]]


class ActivityTextExtractionUnavailableError(RuntimeError):
    """Raised when OpenAI-backed activity text extraction cannot run."""


ActivityTextExtractionUnavailable = ActivityTextExtractionUnavailableError


class AdditionalImportantData(BaseModel):
    key: str
    value: str
    confidence: float = Field(ge=0, le=1)


class ExtractedFoodItem(BaseModel):
    name: str
    quantity: float | None = None
    serving_hint: str | None = None
    brand_hint: str | None = None
    timing_hint: str | None = None
    confidence: float = Field(ge=0, le=1)


class NutritionEstimate(BaseModel):
    item_name: str
    carbs_g: float | None = None
    carbs_g_confidence: float | None = Field(default=None, ge=0, le=1)
    calories_kcal: float | None = None
    calories_kcal_confidence: float | None = Field(default=None, ge=0, le=1)
    source_title: str | None = None
    source_url: str | None = None


class ActivityTextExtraction(BaseModel):
    sport: str | None = Field(
        default=None,
        description=(
            "The actual discipline described, such as running, inline skating, "
            "cross-country skiing or strength training. Do not fold it into a training bucket."
        ),
    )
    sport_confidence: float | None = Field(default=None, ge=0, le=1)
    sub_sport: str | None = None
    sub_sport_confidence: float | None = Field(default=None, ge=0, le=1)
    activity_date: str | None = None
    activity_date_confidence: float | None = Field(default=None, ge=0, le=1)
    elapsed_duration_seconds: int | None = None
    elapsed_duration_seconds_confidence: float | None = Field(default=None, ge=0, le=1)
    moving_duration_seconds: int | None = None
    moving_duration_seconds_confidence: float | None = Field(default=None, ge=0, le=1)
    avg_hr_bpm: int | None = None
    avg_hr_bpm_confidence: float | None = Field(default=None, ge=0, le=1)
    max_hr_bpm: int | None = None
    max_hr_bpm_confidence: float | None = Field(default=None, ge=0, le=1)
    avg_power_watts: int | None = None
    avg_power_watts_confidence: float | None = Field(default=None, ge=0, le=1)
    normalized_power_watts: int | None = None
    normalized_power_watts_confidence: float | None = Field(default=None, ge=0, le=1)
    best_power_watts: int | None = None
    best_power_watts_confidence: float | None = Field(default=None, ge=0, le=1)
    best_power_window_seconds: int | None = None
    best_power_window_seconds_confidence: float | None = Field(default=None, ge=0, le=1)
    athlete_notes: str | None = None
    athlete_notes_confidence: float | None = Field(default=None, ge=0, le=1)
    rpe: int | None = Field(default=None, ge=1, le=10)
    rpe_confidence: float | None = Field(default=None, ge=0, le=1)
    gut_comfort_1_10: int | None = Field(default=None, ge=1, le=10)
    gut_comfort_1_10_confidence: float | None = Field(default=None, ge=0, le=1)
    overdid_it_flag: bool | None = None
    overdid_it_flag_confidence: float | None = Field(default=None, ge=0, le=1)
    food_items: list[ExtractedFoodItem] = Field(default_factory=list)
    nutrition_estimates: list[NutritionEstimate] = Field(default_factory=list)
    additional_important_data: list[AdditionalImportantData] = Field(default_factory=list)

    @property
    def sport_bucket(self) -> str | None:
        # Keep the model's discipline as evidence; only the activity uses the bucket.
        return normalize_sport(self.sport)


@dataclass
class ActivityTextBuildResult:
    activity: Activity | None
    missing: list[str]
    raw_extraction: dict[str, Any]


RefusedDateEditReason = Literal["refused_authoritative", "refused_implausible", "refused_invalid"]
DateEditVerdict = Literal["applied"] | RefusedDateEditReason


class RejectedActivityUpdate(TypedDict):
    field: str
    value: str
    reason: RefusedDateEditReason


@dataclass
class ActivityTextUpdateResult:
    activity: Activity
    rejected_updates: list[RejectedActivityUpdate]


class ActivityCorrection(BaseModel):
    """Explicit correction; missing and null fields both leave the row unchanged."""

    model_config = ConfigDict(extra="forbid")

    sport: str | None = None
    activity_date: date | None = None
    rpe: int | None = Field(default=None, ge=1, le=10, strict=True)
    athlete_notes: str | None = None
    fatigue_notes: str | None = None
    fueling_notes: str | None = None

    @field_validator("sport")
    @classmethod
    def _known_sport(cls, value: str | None) -> str | None:
        if value is not None and canonical_sport(value) is None:
            raise ValueError(
                f"Unknown sport. Allowed categories: {', '.join(sorted(CANONICAL_SPORTS))}."
            )
        return value


class ActivityDateCorrectionError(ValueError):
    """A structured date correction would contradict recording evidence."""


def _extraction_request_body(text: str, schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": settings.openai_activity_text_model,
        "input": [
            {
                "role": "system",
                "content": [
                    {
                        "type": "input_text",
                        "text": _activity_text_extraction_instructions(),
                    }
                ],
            },
            {
                "role": "user",
                "content": [{"type": "input_text", "text": text}],
            },
        ],
        "tools": [{"type": "web_search"}],
        "text": {
            "format": {
                "type": "json_schema",
                "name": "activity_text_extraction",
                "strict": False,
                "schema": schema,
            }
        },
    }


async def _post_with_retries(
    client: httpx.AsyncClient, text: str, schema: dict[str, Any]
) -> dict[str, Any]:
    """POST the extraction request, retrying transient failures a bounded number of times."""
    response = await aretry_request(
        client,
        "POST",
        RESPONSES_API_URL,
        retry=_ACTIVITY_TEXT_RETRY,
        headers={
            "Authorization": f"Bearer {settings.openai_api_key}",
            "Content-Type": "application/json",
        },
        json=_extraction_request_body(text, schema),
    )
    retry_state = response.extensions.get("retry")
    retries = retry_state.attempts_made if isinstance(retry_state, Retry) else 0
    if retries:
        # Sentry's default HTTPX integration spans every attempt. This warning also makes
        # recovered retries visible in Sentry logs without creating a noisy error issue.
        logger.warning(
            "OpenAI activity text extraction request used retries; status=%s retries=%s",
            response.status_code,
            retries,
        )
    response.raise_for_status()
    payload: dict[str, Any] = response.json()
    return payload


async def extract_activity_text(text: str) -> ActivityTextExtraction:
    """Use OpenAI structured outputs and web search to extract activity text."""
    if not settings.openai_api_key:
        raise ActivityTextExtractionUnavailable("OpenAI activity text extraction unavailable.")

    schema = ActivityTextExtraction.model_json_schema()
    try:
        async with httpx.AsyncClient(
            timeout=settings.openai_activity_text_timeout_seconds
        ) as client:
            payload = await _post_with_retries(client, text, schema)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("OpenAI activity text extraction failed", exc_info=True)
        raise ActivityTextExtractionUnavailable(
            "OpenAI activity text extraction unavailable."
        ) from exc

    output_text = _extract_response_output_text(payload)
    if output_text is None:
        logger.warning(
            "OpenAI response contained no extractable output_text; output=%r",
            payload.get("output"),
        )
        raise ActivityTextExtractionUnavailable("OpenAI activity text extraction unavailable.")

    try:
        return ActivityTextExtraction.model_validate_json(output_text)
    except ValueError as exc:
        logger.warning("OpenAI activity text extraction returned invalid JSON", exc_info=True)
        raise ActivityTextExtractionUnavailable(
            "OpenAI activity text extraction unavailable."
        ) from exc


def _activity_text_extraction_instructions() -> str:
    return (
        "Extract an endurance activity summary from the user's text. Use web_search to enrich "
        "food and drink items with nutrition data when the text mentions nutrition. Return only "
        "the requested JSON schema. Use null for fields that are absent. Include confidence "
        "scores for every extracted or estimated field. For food, extract food_items first, then "
        "estimate carbs_g and calories_kcal with source_title/source_url where web evidence is "
        "available. Generic food like '2 gels' should produce lower-confidence nutrition "
        "estimates, not a gels_count field. Put other meaningful observations into "
        "additional_important_data as key/value/confidence entries."
    )


def _extract_response_output_text(payload: dict[str, Any]) -> str | None:
    if isinstance(payload.get("output_text"), str):
        return payload["output_text"]
    for item in payload.get("output", []):
        if item.get("type") != "message":
            continue
        for content in item.get("content", []):
            if content.get("type") == "output_text":
                return content.get("text")
    return None


def _threshold_for_sport(
    thresholds: list[SportThreshold],
    sport: str | None,
    *,
    effective_on_or_before: date | None = None,
) -> SportThreshold | None:
    candidates = [threshold for threshold in thresholds if threshold.sport == sport]
    if effective_on_or_before is not None:
        candidates = [t for t in candidates if t.effective_from <= effective_on_or_before]
        return max(candidates, key=lambda t: t.effective_from, default=None)
    return candidates[0] if candidates else None


def _set_if_not_none(target: dict[str, Any], key: str, value: Any) -> None:
    if value is not None:
        target[key] = value


def _max_hr_valid_for_date(profile: AthleteProfile, activity_date: date | None) -> bool:
    return (
        activity_date is None
        or profile.max_hr_measured_at is None
        or profile.max_hr_measured_at <= activity_date
    )


def _thresholds_used(
    profile: AthleteProfile,
    threshold: SportThreshold | None,
    *,
    activity_date: date | None = None,
) -> dict[str, int | float]:
    values: dict[str, int | float] = {}
    if threshold is not None:
        _set_if_not_none(values, "lt1_power_w", threshold.lt1_power_watts)
        _set_if_not_none(values, "lt1_hr_bpm", threshold.lt1_hr_bpm)
        _set_if_not_none(values, "lt1_pace_s_per_km", threshold.lt1_pace_sec_per_km)
        _set_if_not_none(values, "lt2_pace_s_per_km", threshold.lt2_pace_sec_per_km)
        _set_if_not_none(values, "ftp_w", threshold.lt2_power_watts)
        _set_if_not_none(values, "lt2_power_w", threshold.lt2_power_watts)
        _set_if_not_none(values, "lt2_hr_bpm", threshold.lt2_hr_bpm)
        _set_if_not_none(values, "lthr_bpm", threshold.lt2_hr_bpm)
    if _max_hr_valid_for_date(profile, activity_date):
        _set_if_not_none(values, "hr_max_bpm", profile.max_hr_bpm)
    _set_if_not_none(values, "hr_resting_bpm", profile.resting_hr_bpm)
    _set_if_not_none(values, "body_mass_kg", profile.weight_kg)
    return values


def _empty_summary(source: str) -> dict[str, Any]:
    return {
        "schema": SUMMARY_SCHEMA_NAME,
        "session": {},
        "thresholds_used": {},
        "heart_rate": {},
        "power": {},
        "pace": {},
        "cadence": {},
        "load": {},
        "durability": {},
        "terrain": {},
        "environment": {},
        "fueling": {},
        "readiness": {},
        "subjective": {},
        "food_items": [],
        "additional_important_data": [],
        "estimates": {},
        "data_quality": {
            "source": source,
            "has_power": False,
            "has_hr": False,
            "has_gps": False,
            "has_rr_intervals": False,
            "estimated_from_text": source == "text_extract",
        },
    }


def _add_session_summary(summary: dict[str, Any], extraction: ActivityTextExtraction) -> None:
    session = summary["session"]
    estimates = summary["estimates"]
    if (sport := extraction.sport_bucket) is not None:
        session["sport"] = sport
        estimates["estimated_sport"] = sport
        estimates["estimated_sport_confidence"] = extraction.sport_confidence
    if extraction.sub_sport is not None:
        session["sub_sport"] = extraction.sub_sport
        estimates["estimated_sub_sport_confidence"] = extraction.sub_sport_confidence
    if extraction.activity_date is not None:
        session["date_start"] = extraction.activity_date
        estimates["estimated_activity_date_confidence"] = extraction.activity_date_confidence
    if extraction.elapsed_duration_seconds is not None:
        session["duration_elapsed_s"] = extraction.elapsed_duration_seconds
        estimates["estimated_duration_elapsed_s_confidence"] = (
            extraction.elapsed_duration_seconds_confidence
        )
    if extraction.moving_duration_seconds is not None:
        session["duration_moving_s"] = extraction.moving_duration_seconds
        estimates["estimated_duration_moving_s"] = extraction.moving_duration_seconds
        estimates["estimated_duration_moving_s_confidence"] = (
            extraction.moving_duration_seconds_confidence
        )


def _add_stream_summary(summary: dict[str, Any], extraction: ActivityTextExtraction) -> None:
    estimates = summary["estimates"]
    if extraction.avg_hr_bpm is not None:
        summary["heart_rate"]["avg_bpm"] = extraction.avg_hr_bpm
        estimates["estimated_avg_hr_bpm_confidence"] = extraction.avg_hr_bpm_confidence
        summary["data_quality"]["has_hr"] = True
    if extraction.max_hr_bpm is not None:
        summary["heart_rate"]["max_bpm"] = extraction.max_hr_bpm
        estimates["estimated_max_hr_bpm_confidence"] = extraction.max_hr_bpm_confidence
        summary["data_quality"]["has_hr"] = True

    if extraction.avg_power_watts is not None:
        summary["power"]["avg_w"] = extraction.avg_power_watts
        estimates["estimated_avg_power_watts_confidence"] = extraction.avg_power_watts_confidence
        summary["data_quality"]["has_power"] = True
    if extraction.normalized_power_watts is not None:
        summary["power"]["normalized_w"] = extraction.normalized_power_watts
        estimates["estimated_normalized_power_watts_confidence"] = (
            extraction.normalized_power_watts_confidence
        )
        summary["data_quality"]["has_power"] = True
    if extraction.best_power_watts is not None and extraction.best_power_window_seconds is not None:
        summary["power"]["bests_w"] = {
            f"{extraction.best_power_window_seconds}s": extraction.best_power_watts
        }
        estimates["estimated_power_best_confidence"] = extraction.best_power_watts_confidence


def _add_context_summary(summary: dict[str, Any], extraction: ActivityTextExtraction) -> None:
    summary["food_items"] = [
        item.model_dump(mode="json", exclude_none=True) for item in extraction.food_items
    ]
    summary["additional_important_data"] = [
        item.model_dump(mode="json", exclude_none=True)
        for item in extraction.additional_important_data
    ]
    _add_nutrition_summary(summary, extraction)

    if extraction.gut_comfort_1_10 is not None:
        summary["fueling"]["gut_comfort_1_10"] = extraction.gut_comfort_1_10
        summary["estimates"]["estimated_gut_comfort_1_10_confidence"] = (
            extraction.gut_comfort_1_10_confidence
        )
    if extraction.rpe is not None:
        summary["subjective"]["rpe_1_10"] = extraction.rpe
        summary["estimates"]["estimated_rpe_confidence"] = extraction.rpe_confidence
    if extraction.overdid_it_flag is not None:
        summary["subjective"]["overdid_it_flag"] = extraction.overdid_it_flag
        summary["estimates"]["estimated_overdid_it_flag_confidence"] = (
            extraction.overdid_it_flag_confidence
        )
    if extraction.athlete_notes is not None:
        summary["subjective"]["athlete_notes"] = extraction.athlete_notes
        summary["estimates"]["estimated_athlete_notes_confidence"] = (
            extraction.athlete_notes_confidence
        )


def _add_nutrition_summary(summary: dict[str, Any], extraction: ActivityTextExtraction) -> None:
    carbs = sum(item.carbs_g or 0 for item in extraction.nutrition_estimates)
    calories = sum(item.calories_kcal or 0 for item in extraction.nutrition_estimates)
    if carbs > 0:
        summary["fueling"]["carbs_g"] = round(carbs, 1)
        summary["fueling"]["carbs_g_confidence"] = _weighted_confidence(
            [(item.carbs_g, item.carbs_g_confidence) for item in extraction.nutrition_estimates]
        )
    if calories > 0:
        summary["fueling"]["calories_kcal"] = round(calories, 1)
        summary["fueling"]["calories_kcal_confidence"] = _weighted_confidence(
            [
                (item.calories_kcal, item.calories_kcal_confidence)
                for item in extraction.nutrition_estimates
            ]
        )
    if extraction.nutrition_estimates:
        summary["fueling"]["nutrition_estimates"] = [
            item.model_dump(mode="json", exclude_none=True)
            for item in extraction.nutrition_estimates
        ]


def _merge_nutrition_summary(summary: dict[str, Any], extraction: ActivityTextExtraction) -> None:
    """Like _add_nutrition_summary but accumulates totals (update path)."""
    carbs = sum(item.carbs_g or 0 for item in extraction.nutrition_estimates)
    calories = sum(item.calories_kcal or 0 for item in extraction.nutrition_estimates)
    existing_estimates: list[dict[str, Any]] = (
        summary.get("fueling", {}).get("nutrition_estimates") or []
    )
    merged_carbs_pairs = [
        (e.get("carbs_g"), e.get("carbs_g_confidence")) for e in existing_estimates
    ] + [(item.carbs_g, item.carbs_g_confidence) for item in extraction.nutrition_estimates]
    merged_cal_pairs = [
        (e.get("calories_kcal"), e.get("calories_kcal_confidence")) for e in existing_estimates
    ] + [
        (item.calories_kcal, item.calories_kcal_confidence)
        for item in extraction.nutrition_estimates
    ]
    if carbs > 0:
        existing_carbs = summary.get("fueling", {}).get("carbs_g") or 0
        summary["fueling"]["carbs_g"] = round(existing_carbs + carbs, 1)
        summary["fueling"]["carbs_g_confidence"] = _weighted_confidence(merged_carbs_pairs)
    if calories > 0:
        existing_calories = summary.get("fueling", {}).get("calories_kcal") or 0
        summary["fueling"]["calories_kcal"] = round(existing_calories + calories, 1)
        summary["fueling"]["calories_kcal_confidence"] = _weighted_confidence(merged_cal_pairs)
    if extraction.nutrition_estimates:
        summary["fueling"]["nutrition_estimates"] = existing_estimates + [
            item.model_dump(mode="json", exclude_none=True)
            for item in extraction.nutrition_estimates
        ]


def _merge_context_summary(summary: dict[str, Any], extraction: ActivityTextExtraction) -> None:
    """Like _add_context_summary but extends lists instead of replacing them (update path)."""
    if extraction.food_items:
        existing = summary.get("food_items") or []
        summary["food_items"] = existing + [
            item.model_dump(mode="json", exclude_none=True) for item in extraction.food_items
        ]
    if extraction.additional_important_data:
        existing = summary.get("additional_important_data") or []
        summary["additional_important_data"] = existing + [
            item.model_dump(mode="json", exclude_none=True)
            for item in extraction.additional_important_data
        ]
    _merge_nutrition_summary(summary, extraction)
    if extraction.gut_comfort_1_10 is not None:
        summary["fueling"]["gut_comfort_1_10"] = extraction.gut_comfort_1_10
        summary["estimates"]["estimated_gut_comfort_1_10_confidence"] = (
            extraction.gut_comfort_1_10_confidence
        )
    if extraction.overdid_it_flag is not None:
        summary["subjective"]["overdid_it_flag"] = extraction.overdid_it_flag
        summary["estimates"]["estimated_overdid_it_flag_confidence"] = (
            extraction.overdid_it_flag_confidence
        )
    if extraction.athlete_notes is not None:
        summary["subjective"]["athlete_notes"] = extraction.athlete_notes
        summary["estimates"]["estimated_athlete_notes_confidence"] = (
            extraction.athlete_notes_confidence
        )


def _weighted_confidence(values: list[tuple[float | None, float | None]]) -> float | None:
    weighted_values = [
        (value, confidence)
        for value, confidence in values
        if value is not None and confidence is not None
    ]
    total = sum(value for value, _confidence in weighted_values)
    if total <= 0:
        return None
    return round(sum(value * confidence for value, confidence in weighted_values) / total, 2)


def _try_parse_iso_date(value: str | None) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        logger.warning("activity_date could not be parsed as ISO date: %r", value)
        return None


def _build_summary(
    extraction: ActivityTextExtraction,
    *,
    source: str,
    profile: AthleteProfile,
    threshold: SportThreshold | None,
    activity_date: date | None = None,
) -> dict[str, Any]:
    summary = _empty_summary(source)
    _add_session_summary(summary, extraction)
    _add_stream_summary(summary, extraction)
    _add_context_summary(summary, extraction)
    summary["thresholds_used"] = _thresholds_used(profile, threshold, activity_date=activity_date)
    return summary


def _tss_measurements(activity: Activity) -> tuple[int | None, int | None, int | None]:
    return activity.duration_seconds, activity.normalized_power_watts, activity.avg_hr_bpm


def _refresh_secondary_load_metrics(activity: Activity, summary: dict[str, Any]) -> None:
    duration_seconds = activity.duration_seconds
    if duration_seconds is None or duration_seconds <= 0:
        return
    if activity.avg_power_watts is not None:
        work_kj = round(activity.avg_power_watts * duration_seconds / 1000, 1)
        summary["load"]["work_kj"] = work_kj
        summary["power"]["work_kj"] = work_kj
    if activity.rpe is not None:
        summary["load"]["session_rpe_load"] = round((duration_seconds / 60) * activity.rpe, 1)


def _add_load_metrics(activity: Activity, summary: dict[str, Any], profile: AthleteProfile) -> None:
    duration_seconds, normalized_power, avg_hr = _tss_measurements(activity)
    if duration_seconds is None or duration_seconds <= 0:
        return

    thresholds = summary["thresholds_used"]
    ftp = thresholds.get("ftp_w")
    power_allowed = activity.source != "fit_upload" or activity.sport == "cycling"
    if (
        activity.tss is None
        and power_allowed
        and normalized_power is not None
        and normalized_power > 0
        and isinstance(ftp, int | float)
        and ftp > 0
    ):
        intensity_factor = round(normalized_power / ftp, 2)
        tss = round(
            compute_tss(
                duration_seconds,
                sport=activity.sport,
                normalized_power=normalized_power,
                ftp=int(ftp),
            ),
            1,
        )
        activity.intensity_factor = intensity_factor
        activity.tss = tss
        summary["power"]["intensity_factor"] = intensity_factor
        summary["load"]["primary_load"] = tss
        summary["load"]["tss_power"] = tss
        summary["estimates"]["estimated_tss_power"] = tss
        summary["estimates"]["estimated_tss_power_confidence"] = 0.82

    threshold_pace = thresholds.get("lt2_pace_s_per_km")
    if (
        activity.tss is None
        and has_running_pace(activity)
        and (avg_pace := activity.avg_pace_sec_per_km) is not None
        and isinstance(threshold_pace, int | float)
        and threshold_pace > 0
    ):
        tss_pace = round(
            compute_tss(
                duration_seconds,
                sport=activity.sport,
                avg_pace_sec_km=avg_pace,
                threshold_pace_sec_km=int(threshold_pace),
            ),
            1,
        )
        activity.tss = tss_pace
        summary["load"]["primary_load"] = tss_pace
        summary["load"]["tss_pace"] = tss_pace

    _refresh_secondary_load_metrics(activity, summary)

    if (
        activity.tss is None
        and avg_hr
        and hr_load_unscored_reason(avg_hr, profile, activity.activity_date) is None
    ):
        tss_hr = round(
            compute_tss(
                duration_seconds,
                sport=activity.sport,
                avg_hr=avg_hr,
                resting_hr=profile.resting_hr_bpm,
                max_hr=profile.max_hr_bpm,
                biological_sex=profile.biological_sex or "not_specified",
            ),
            1,
        )
        activity.tss = tss_hr
        summary["load"]["primary_load"] = tss_hr
        summary["load"]["tss_hr"] = tss_hr


async def build_activity_from_text(
    text: str,
    *,
    user_id: str,
    profile: AthleteProfile,
    thresholds: list[SportThreshold],
    extractor: Extractor | None = None,
) -> ActivityTextBuildResult:
    extraction = await (extractor or extract_activity_text)(text)
    useful_activity_signal = (
        extraction.moving_duration_seconds
        or extraction.elapsed_duration_seconds
        or extraction.avg_hr_bpm
        or extraction.avg_power_watts
        or extraction.rpe
    )
    activity_date = _try_parse_iso_date(extraction.activity_date)
    sport = extraction.sport_bucket
    missing = [
        name
        for name, value in (
            ("sport", sport),
            ("activity_date", activity_date),
            ("duration or metric", useful_activity_signal),
        )
        if value is None
    ]
    raw_extraction = {
        "input_text": text,
        "openai_extraction": extraction.model_dump(mode="json", exclude_none=True),
    }
    if sport is not None:
        raw_extraction["declared_sport"] = extraction.sport
    if missing:
        return ActivityTextBuildResult(
            activity=None,
            missing=missing,
            raw_extraction=raw_extraction,
        )
    assert activity_date is not None

    threshold = _threshold_for_sport(thresholds, sport)
    summary = _build_summary(
        extraction,
        source="text_extract",
        profile=profile,
        threshold=threshold,
        activity_date=activity_date,
    )
    duration_seconds = extraction.moving_duration_seconds or extraction.elapsed_duration_seconds
    activity = Activity(
        user_id=user_id,
        sport=sport or "general",
        activity_date=activity_date,
        duration_seconds=duration_seconds,
        avg_hr_bpm=extraction.avg_hr_bpm,
        max_hr_bpm=extraction.max_hr_bpm,
        avg_power_watts=extraction.avg_power_watts,
        normalized_power_watts=extraction.normalized_power_watts,
        rpe=extraction.rpe,
        athlete_notes=extraction.athlete_notes,
        fueling_notes=_fueling_notes(extraction),
        source="text_extract",
        raw_extraction=raw_extraction,
        summary_schema_version=SUMMARY_SCHEMA_VERSION,
        activity_summary=summary,
    )
    _add_load_metrics(activity, summary, profile)
    return ActivityTextBuildResult(activity=activity, missing=[], raw_extraction=raw_extraction)


def _plausible_local_dates(started_at: datetime | None) -> set[date] | None:
    if started_at is None:
        return None
    earliest = (started_at - timedelta(hours=12)).date()
    latest = (started_at + timedelta(hours=14)).date()
    return {
        earliest + timedelta(days=day_offset) for day_offset in range((latest - earliest).days + 1)
    }


def _date_edit_verdict(existing: Activity, new_date: date) -> DateEditVerdict:
    raw_extraction = existing.raw_extraction or {}
    if raw_extraction.get("activity_date_source") == "fit_local_timestamp":
        return "refused_authoritative"
    plausible_dates = _plausible_local_dates(existing.started_at)
    if plausible_dates is not None and new_date not in plausible_dates:
        return "refused_implausible"
    return "applied"


def _activity_summary_for_update(existing: Activity) -> dict[str, Any]:
    if existing.activity_summary:
        summary = copy.deepcopy(existing.activity_summary)
    else:
        from backend.repos.supabase_repo import build_activity_summary_from_fields

        summary = build_activity_summary_from_fields(existing)
    summary.setdefault("schema", SUMMARY_SCHEMA_NAME)
    for key in (
        "session",
        "thresholds_used",
        "heart_rate",
        "power",
        "pace",
        "cadence",
        "load",
        "durability",
        "terrain",
        "environment",
        "fueling",
        "readiness",
        "subjective",
        "food_items",
        "additional_important_data",
        "estimates",
        "data_quality",
    ):
        summary.setdefault(key, [] if key in {"food_items", "additional_important_data"} else {})
    summary["data_quality"].setdefault("source", existing.source)
    return summary


def _apply_text_update_session_fields(
    updated: Activity,
    summary: dict[str, Any],
    extraction: ActivityTextExtraction,
) -> None:
    if extraction.moving_duration_seconds is not None:
        updated.duration_seconds = extraction.moving_duration_seconds
        summary["session"]["duration_moving_s"] = extraction.moving_duration_seconds
        summary["estimates"]["estimated_duration_moving_s"] = extraction.moving_duration_seconds
        summary["estimates"]["estimated_duration_moving_s_confidence"] = (
            extraction.moving_duration_seconds_confidence
        )
    if extraction.elapsed_duration_seconds is not None:
        if extraction.moving_duration_seconds is None:
            updated.duration_seconds = extraction.elapsed_duration_seconds
        summary["session"]["duration_elapsed_s"] = extraction.elapsed_duration_seconds
        summary["estimates"]["estimated_duration_elapsed_s"] = extraction.elapsed_duration_seconds
        summary["estimates"]["estimated_duration_elapsed_s_confidence"] = (
            extraction.elapsed_duration_seconds_confidence
        )


def _apply_text_update_stream_fields(
    updated: Activity,
    summary: dict[str, Any],
    extraction: ActivityTextExtraction,
) -> None:
    if extraction.avg_hr_bpm is not None:
        updated.avg_hr_bpm = extraction.avg_hr_bpm
        summary["heart_rate"]["avg_bpm"] = extraction.avg_hr_bpm
        summary["estimates"]["estimated_avg_hr_bpm_confidence"] = extraction.avg_hr_bpm_confidence
        summary["data_quality"]["has_hr"] = True
    if extraction.max_hr_bpm is not None:
        updated.max_hr_bpm = extraction.max_hr_bpm
        summary["heart_rate"]["max_bpm"] = extraction.max_hr_bpm
        summary["estimates"]["estimated_max_hr_bpm_confidence"] = extraction.max_hr_bpm_confidence
        summary["data_quality"]["has_hr"] = True
    if extraction.avg_power_watts is not None:
        updated.avg_power_watts = extraction.avg_power_watts
        summary["power"]["avg_w"] = extraction.avg_power_watts
        summary["estimates"]["estimated_avg_power_watts_confidence"] = (
            extraction.avg_power_watts_confidence
        )
        summary["data_quality"]["has_power"] = True
    if extraction.normalized_power_watts is not None:
        updated.normalized_power_watts = extraction.normalized_power_watts
        summary["power"]["normalized_w"] = extraction.normalized_power_watts
        summary["estimates"]["estimated_normalized_power_watts_confidence"] = (
            extraction.normalized_power_watts_confidence
        )
        summary["data_quality"]["has_power"] = True


def _apply_activity_date_update(
    updated: Activity,
    summary: dict[str, Any],
    extraction: ActivityTextExtraction,
) -> RejectedActivityUpdate | None:
    if (
        extraction.activity_date is None
        or extraction.activity_date_confidence is None
        or extraction.activity_date_confidence < DATE_UPDATE_MIN_CONFIDENCE
    ):
        return None
    new_date = _try_parse_iso_date(extraction.activity_date)
    if new_date is None:
        logger.info(
            "activity date update refused activity_id=%s old_date=%s new_date=%s reason=%s",
            updated.id,
            updated.activity_date,
            extraction.activity_date,
            "refused_invalid",
        )
        return {
            "field": "activity_date",
            "value": extraction.activity_date,
            "reason": "refused_invalid",
        }
    if new_date == updated.activity_date:
        return None

    verdict = _date_edit_verdict(updated, new_date)
    if verdict != "applied":
        logger.info(
            "activity date update refused activity_id=%s old_date=%s new_date=%s reason=%s",
            updated.id,
            updated.activity_date,
            new_date,
            verdict,
        )
        return {
            "field": "activity_date",
            "value": new_date.isoformat(),
            "reason": verdict,
        }

    _set_corrected_activity_date(updated, summary, new_date)
    summary["estimates"]["estimated_activity_date_confidence"] = extraction.activity_date_confidence
    return None


def _set_corrected_activity_date(
    updated: Activity, summary: dict[str, Any], new_date: date
) -> None:
    prior_date = updated.activity_date
    updated.activity_date = new_date
    summary["session"]["date_start"] = new_date.isoformat()
    raw_extraction = updated.raw_extraction or {}
    raw_extraction["activity_date_source"] = "athlete_correction"
    raw_extraction["prior_activity_date"] = prior_date.isoformat()
    updated.raw_extraction = raw_extraction
    logger.info(
        "activity date update applied activity_id=%s old_date=%s new_date=%s",
        updated.id,
        prior_date,
        new_date,
    )


def _apply_text_update_fields(
    updated: Activity, summary: dict[str, Any], extraction: ActivityTextExtraction
) -> list[RejectedActivityUpdate]:
    rejected_updates: list[RejectedActivityUpdate] = []
    rejected_date = _apply_activity_date_update(updated, summary, extraction)
    if rejected_date is not None:
        rejected_updates.append(rejected_date)
    if (sport := extraction.sport_bucket) is not None:
        updated.sport = sport
        summary["session"]["sport"] = sport
        summary["estimates"]["estimated_sport"] = sport
        summary["estimates"]["estimated_sport_confidence"] = extraction.sport_confidence
    _apply_text_update_session_fields(updated, summary, extraction)
    _apply_text_update_stream_fields(updated, summary, extraction)
    if extraction.rpe is not None:
        updated.rpe = extraction.rpe
        summary["subjective"]["rpe_1_10"] = extraction.rpe
        summary["estimates"]["estimated_rpe_confidence"] = extraction.rpe_confidence
    fueling_notes = _fueling_notes(extraction)
    if fueling_notes is not None:
        updated.fueling_notes = fueling_notes
    if extraction.athlete_notes is not None:
        updated.athlete_notes = extraction.athlete_notes
    _merge_context_summary(summary, extraction)
    return rejected_updates


def has_image_tss(activity: Activity) -> bool:
    raw = activity.raw_extraction or {}
    if activity.tss is None or raw.get("tss_source") != "image":
        return False
    image_row = raw.get("image_row")
    if not isinstance(image_row, dict) or image_row.get("tss") != activity.tss:
        return False

    # Both legacy correction routes could leave the image marker after rescoring.
    # They recorded the estimate's method-specific load, even if the number matched.
    load = activity.activity_summary.get("load", {})
    return isinstance(load, dict) and load.get("tss_hr") is None and load.get("tss_power") is None


def _clear_derived_load_metrics(activity: Activity, summary: dict[str, Any]) -> None:
    activity.tss = None
    activity.intensity_factor = None
    if activity.raw_extraction is not None:
        # The marker describes the current score, not the original image_row evidence.
        activity.raw_extraction.pop("tss_source", None)
    for key in (
        "primary_load",
        "session_rpe_load",
        "method",
        "inputs",
        "unscored_reason",
        "tss_hr",
        "tss_power",
        "tss_pace",
        "work_kj",
    ):
        summary["load"].pop(key, None)
    for key in ("intensity_factor", "work_kj"):
        summary["power"].pop(key, None)
    summary["estimates"].pop("estimated_tss_power", None)
    summary["estimates"].pop("estimated_tss_power_confidence", None)


def _effective_discipline(activity: Activity) -> str:
    declared = (activity.raw_extraction or {}).get("text_declared_sport")
    raw_sport = (
        declared
        if isinstance(declared, str) and declared.strip()
        else activity.declared_sport or activity.sport
    )
    return correction_discipline_key(raw_sport)


def fit_load_inputs_unchanged(existing: Activity, updated: Activity) -> bool:
    return (
        existing.source == "fit_upload"
        and _tss_measurements(updated) == _tss_measurements(existing)
        and updated.avg_pace_sec_per_km == existing.avg_pace_sec_per_km
        and updated.sport == existing.sport
        and updated.activity_date == existing.activity_date
        and _effective_discipline(updated) == _effective_discipline(existing)
    )


def _sync_fit_running_pace(existing: Activity, updated: Activity, summary: dict[str, Any]) -> None:
    """Derive or invalidate FIT running pace from the final discipline, duration, and distance."""
    if existing.source != "fit_upload":
        return
    duration_changed = updated.duration_seconds != existing.duration_seconds
    discipline_changed = updated.sport != existing.sport or _effective_discipline(
        updated
    ) != _effective_discipline(existing)
    if not duration_changed and not discipline_changed:
        return
    if supports_running_pace_activity(updated):
        if updated.distance_meters is not None and updated.distance_meters >= 1:
            pace = derive_fit_running_pace(updated.duration_seconds, updated.distance_meters)
        elif duration_changed:
            pace = None
        else:
            return
    elif duration_changed:
        # Duration changed while non-running; any previously derived running pace is now stale.
        pace = None
    else:
        # A pure sport/discipline change without a duration edit keeps the file's derived pace.
        return
    updated.avg_pace_sec_per_km = pace
    if pace is None:
        summary["pace"].pop("avg_sec_per_km", None)
    else:
        summary["pace"]["avg_sec_per_km"] = pace


async def merge_activity_text_update(
    existing: Activity,
    text: str,
    *,
    profile: AthleteProfile,
    thresholds: list[SportThreshold],
    extractor: Extractor | None = None,
) -> ActivityTextUpdateResult:
    extraction = await (extractor or extract_activity_text)(text)
    updated = existing.model_copy(deep=True)
    summary = _activity_summary_for_update(existing)
    rejected_updates = _apply_text_update_fields(updated, summary, extraction)

    raw_extraction = copy.deepcopy(updated.raw_extraction) if updated.raw_extraction else {}
    if extraction.sport_bucket is not None:
        # Keep the most recent text classification separate from any device declaration.
        raw_extraction["text_declared_sport"] = extraction.sport
    text_updates = raw_extraction.setdefault("text_updates", [])
    if isinstance(text_updates, list):
        text_updates.append(
            {
                "input_text": text,
                "openai_extraction": extraction.model_dump(mode="json", exclude_none=True),
                "source": "text_extract",
            }
        )
    updated.raw_extraction = raw_extraction
    _sync_fit_running_pace(existing, updated, summary)
    updated.summary_schema_version = SUMMARY_SCHEMA_VERSION
    updated.activity_summary = summary

    if fit_load_inputs_unchanged(existing, updated):
        # A notes-only edit must not replace a historical FIT score (or refusal)
        # with a generic estimate based on today's profile and thresholds.
        _refresh_secondary_load_metrics(updated, summary)
    elif has_image_tss(existing) and _tss_measurements(updated) == _tss_measurements(existing):
        # Reclassifying the sport does not replace a screenshot score. Still refresh work and RPE.
        summary["load"]["primary_load"] = updated.tss
        _add_load_metrics(updated, summary, profile)
    else:
        recompute_activity_load(updated, profile, thresholds)
    return ActivityTextUpdateResult(activity=updated, rejected_updates=rejected_updates)


def recompute_activity_load(
    activity: Activity, profile: AthleteProfile, thresholds: list[SportThreshold]
) -> None:
    summary = activity.activity_summary
    _clear_derived_load_metrics(activity, summary)
    threshold = _threshold_for_sport(
        thresholds,
        activity.sport,
        effective_on_or_before=activity.activity_date if activity.source == "fit_upload" else None,
    )
    summary["thresholds_used"] = _thresholds_used(
        profile, threshold, activity_date=activity.activity_date
    )
    now = datetime.now(UTC)
    if activity.source == "fit_upload" and (
        reason := fit_eligibility_unscored_reason(activity, now=now)
    ):
        _refresh_secondary_load_metrics(activity, summary)
        summary["thresholds_used"] = {}
        summary["load"]["unscored_reason"] = reason
        return
    _add_load_metrics(activity, summary, profile)
    if activity.source == "fit_upload" and activity.tss is None:
        summary["thresholds_used"] = {}
        summary["load"]["unscored_reason"] = fit_unscored_reason(activity, profile, now=now)


def _apply_correction_metadata(
    updated: Activity, fields: dict[str, Any], sport: str | None
) -> None:
    summary = updated.activity_summary
    estimates = summary["estimates"]
    if "activity_date" in fields:
        _set_corrected_activity_date(updated, summary, fields["activity_date"])
        estimates.pop("estimated_activity_date_confidence", None)
    if "sport" in fields:
        raw = updated.raw_extraction or {}
        # Keep the athlete's chat correction separate from immutable device evidence.
        raw["text_declared_sport"] = sport
        updated.raw_extraction = raw
        summary["session"]["sport"] = updated.sport
        estimates.pop("estimated_sport", None)
        estimates.pop("estimated_sport_confidence", None)
    if "rpe" in fields:
        summary["subjective"]["rpe_1_10"] = updated.rpe
        estimates.pop("estimated_rpe_confidence", None)
        if updated.duration_seconds and updated.rpe is not None:
            summary["load"]["session_rpe_load"] = round(
                updated.duration_seconds * updated.rpe / 60, 1
            )
    if "athlete_notes" in fields:
        summary["subjective"]["athlete_notes"] = updated.athlete_notes
        estimates.pop("estimated_athlete_notes_confidence", None)
    if "fatigue_notes" in fields:
        summary["subjective"]["fatigue_notes"] = updated.fatigue_notes
    if "fueling_notes" in fields:
        summary["fueling"]["notes"] = updated.fueling_notes


def apply_activity_correction(
    existing: Activity, correction: ActivityCorrection
) -> tuple[Activity, list[str]]:
    proposed = correction.model_dump(exclude_none=True, exclude={"activity_id", "sport"})
    fields = {key: value for key, value in proposed.items() if getattr(existing, key) != value}
    if (sport := correction.sport) is not None:
        bucket = canonical_sport(sport)
        if bucket != existing.sport or correction_discipline_key(sport) != _effective_discipline(
            existing
        ):
            fields["sport"] = bucket
    if not fields:
        return existing, []
    if "activity_date" in fields:
        verdict = _date_edit_verdict(existing, fields["activity_date"])
        if verdict != "applied":
            raise ActivityDateCorrectionError(verdict)
    updated = existing.model_copy(deep=True)
    # Apply the date separately so its previous value can be recorded in the evidence.
    for field, value in fields.items():
        if field != "activity_date":
            setattr(updated, field, value)
    updated.activity_summary = _activity_summary_for_update(existing)
    updated.summary_schema_version = SUMMARY_SCHEMA_VERSION
    _apply_correction_metadata(updated, fields, correction.sport)
    _sync_fit_running_pace(existing, updated, updated.activity_summary)
    return updated, sorted(fields)


def _fueling_notes(extraction: ActivityTextExtraction) -> str | None:
    carbs = sum(item.carbs_g or 0 for item in extraction.nutrition_estimates)
    calories = sum(item.calories_kcal or 0 for item in extraction.nutrition_estimates)
    if carbs > 0 and calories > 0:
        return f"estimated {round(carbs):g} g carbs, {round(calories):g} kcal"
    if carbs > 0:
        return f"estimated {round(carbs):g} g carbs"
    if calories > 0:
        return f"estimated {round(calories):g} kcal"
    return None
