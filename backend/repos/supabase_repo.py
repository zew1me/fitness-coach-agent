import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from typing import Any, TypeVar
from uuid import UUID, uuid4

import httpx
from postgrest import CountMethod
from postgrest.exceptions import APIError as PostgRESTAPIError

from backend.config import settings
from backend.engine.load_progression import MIN_DENSITY_SAMPLE_SECONDS
from backend.models.athlete import (
    AthleteProfile,
    RecalibrationCandidateStatus,
    RecoveryLog,
    ScheduleAvailability,
    ScheduleOverride,
    SportThreshold,
    ThresholdRecalibrationCandidate,
)
from backend.models.chat import (
    ChatMessage,
    ChatModelState,
    ChatModelStateReplaceRequest,
    ChatThread,
    ChatTurnLeaseStatus,
    MessageAttachment,
    MessagePart,
)
from backend.models.training import (
    Activity,
    ActivityLoadInput,
    ActivitySource,
    DailyLoadSnapshot,
    Goal,
    PendingLoadRebuild,
    PlanLoadPrescription,
    PlanWorkout,
    TrainingPlan,
)
from backend.services.load_rebuild import rebuild_load
from supabase import AsyncClient as SupabaseAsyncClient


@dataclass(frozen=True)
class ImageActivitySnapshot:
    token: str
    candidates: list[Activity]


class RepositoryNotConfiguredError(RuntimeError):
    """Raised when database-backed operations are requested without Supabase config."""


class DuplicateActivityUploadError(Exception):
    """An athlete has already imported these exact activity bytes."""

    def __init__(self, activity_id: str) -> None:
        super().__init__("This activity file was already imported.")
        self.activity_id = activity_id


class RecordNotFoundError(LookupError):
    """Raised when a requested record is absent in persistence."""


class ActivityUpdateConflictError(RuntimeError):
    """An activity changed after a correction loaded it."""


class TrainingLoadUnavailableError(RuntimeError):
    """Current load could not be refreshed; distinct from no snapshot history."""


logger = logging.getLogger(__name__)
_AUTO_LOAD_BUDGET_SECONDS = 4
_AUTO_LOAD_SERIES_LIMIT = 4

_DROP_FIELD = object()
SUMMARY_SCHEMA_VERSION = 1
SUMMARY_SCHEMA_NAME = "activity_summary_v1"

# After a deploy/migration, PostgREST briefly serves a stale schema cache and rejects
# requests with PGRST205 ("Could not find the table ... in the schema cache") even
# though the table exists. The window is usually sub-second, so a short retry rides it
# out instead of surfacing a 503 that degrades the chat turn (Sentry PYTHON-FASTAPI-6).
_SCHEMA_CACHE_ERROR_CODE = "PGRST205"
_SCHEMA_CACHE_RETRY_ATTEMPTS = 3
_SCHEMA_CACHE_RETRY_BACKOFF_SECONDS = 0.5

_T = TypeVar("_T")


async def _with_schema_cache_retry(operation: Callable[[], Awaitable[_T]]) -> _T:
    """Run ``operation`` retrying only transient PostgREST schema-cache misses.

    PostgREST rejects with PGRST205 *before* touching any rows, so re-running a
    state-changing operation (e.g. the lease acquire) on this error is safe. Any
    other error propagates immediately so real failures are not masked and the
    caller's request timeout is not burned on doomed retries.
    """
    backoff = _SCHEMA_CACHE_RETRY_BACKOFF_SECONDS
    for attempt in range(_SCHEMA_CACHE_RETRY_ATTEMPTS):
        try:
            return await operation()
        except PostgRESTAPIError as exc:
            if getattr(exc, "code", None) != _SCHEMA_CACHE_ERROR_CODE:
                raise
            if attempt == _SCHEMA_CACHE_RETRY_ATTEMPTS - 1:
                raise
            await asyncio.sleep(backoff * (attempt + 1))
    raise AssertionError("unreachable: schema-cache retry loop exited without returning")


_PROFILE_FIELDS = {
    "display_name",
    "biological_sex",
    "hormone_status",
    "birth_date",
    "weight_kg",
    "height_cm",
    "resting_hr_bpm",
    "max_hr_bpm",
    "primary_sports",
    "weekly_available_hours",
    "coaching_state",
    "specialization_pct",
    "onboarding_collected",
    "dietary_restrictions",
    "nutrition_notes",
    "notes",
    "injuries_rehab",
    "constraints",
    # Threshold source metadata (issue #54)
    "max_hr_source",
    "max_hr_measured_at",
    "max_hr_notes",
    "weight_source",
    "weight_measured_at",
    "weight_notes",
    "best_times",
}

_PROFILE_ENUM_VALUES = {
    "biological_sex": {"male", "female", "not_specified"},
    "hormone_status": {"endogenous", "hrt_estrogen", "hrt_testosterone", "not_specified"},
    "coaching_state": {"onboarding", "calibrating", "active", "paused"},
    "max_hr_source": {"user", "file", "estimated"},
    "weight_source": {"user", "file", "estimated"},
}

_PROFILE_ENUM_ALIASES = {
    "biological_sex": {
        "man": "male",
        "woman": "female",
    },
    "hormone_status": {},
    "coaching_state": {},
    "max_hr_source": {},
    "weight_source": {},
}

_NOT_SPECIFIED_ALIASES = {
    "",
    "n/a",
    "na",
    "none",
    "not_disclosed",
    "not_provided",
    "not_specified",
    "prefer_not_to_say",
    "unknown",
    "unspecified",
}


def _canonical_profile_enum_token(value: str) -> str:
    return value.strip().lower().replace("-", "_").replace(" ", "_")


def _normalize_profile_enum_value(field: str, value: object) -> object:
    if value is None:
        return None
    if not isinstance(value, str):
        return _DROP_FIELD

    token = _canonical_profile_enum_token(value)
    if token in _NOT_SPECIFIED_ALIASES and "not_specified" in _PROFILE_ENUM_VALUES[field]:
        return "not_specified"

    alias = _PROFILE_ENUM_ALIASES[field].get(token)
    if alias is not None:
        return alias
    if token in _PROFILE_ENUM_VALUES[field]:
        return token
    return _DROP_FIELD


def _safe_athlete_profile_fields(fields: dict) -> dict[str, object]:
    safe_fields = {k: v for k, v in fields.items() if k in _PROFILE_FIELDS and v is not None}
    for array_field in ("primary_sports", "constraints", "injuries_rehab", "dietary_restrictions"):
        if array_field in safe_fields and isinstance(safe_fields[array_field], str):
            safe_fields[array_field] = [safe_fields[array_field]]

    for field in _PROFILE_ENUM_VALUES:
        if field not in safe_fields:
            continue
        normalized = _normalize_profile_enum_value(field, safe_fields[field])
        if normalized is _DROP_FIELD:
            del safe_fields[field]
        else:
            safe_fields[field] = normalized

    return safe_fields


def _base_activity_summary(activity: Activity) -> dict[str, Any]:
    source = activity.source
    raw_extraction = activity.raw_extraction or {}
    has_power = activity.avg_power_watts is not None or activity.normalized_power_watts is not None
    has_hr = activity.avg_hr_bpm is not None or activity.max_hr_bpm is not None
    has_gps = activity.distance_meters is not None or activity.elevation_gain_meters is not None
    return {
        "schema": SUMMARY_SCHEMA_NAME,
        "session": {
            "sport": activity.sport,
            "date_start": activity.activity_date.isoformat(),
        },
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
            "has_power": has_power,
            "has_hr": has_hr,
            "has_gps": has_gps,
            "has_rr_intervals": bool(raw_extraction.get("rr_interval_count")),
            "estimated_from_text": source == "text_extract",
        },
    }


def _add_fit_structure_summary(summary: dict[str, Any], raw_extraction: dict[str, Any]) -> None:
    if raw_extraction.get("laps"):
        summary["session"]["lap_count"] = raw_extraction.get(
            "laps_total_count", len(raw_extraction["laps"])
        )
    if raw_extraction.get("interval_summary") is not None:
        summary["session"]["interval_summary"] = raw_extraction["interval_summary"]
    if raw_extraction.get("sets"):
        # `set_count` is working sets only; Garmin's interleaved rest sets are separate.
        if raw_extraction.get("working_set_count") is not None:
            summary["session"]["set_count"] = raw_extraction["working_set_count"]
        if raw_extraction.get("rest_set_count"):
            summary["session"]["rest_set_count"] = raw_extraction["rest_set_count"]


def _add_activity_session_summary(summary: dict[str, Any], activity: Activity) -> None:
    raw_extraction = activity.raw_extraction or {}
    # Preserve the file's classification detail alongside the collapsed endurance bucket.
    if raw_extraction.get("declared_sport") is not None:
        summary["session"]["declared_sport"] = raw_extraction["declared_sport"]
    if raw_extraction.get("sub_sport") is not None:
        summary["session"]["sub_sport"] = raw_extraction["sub_sport"]
    if raw_extraction.get("device_profile_name") is not None:
        summary["session"]["device_profile_name"] = raw_extraction["device_profile_name"]
    _add_fit_structure_summary(summary, raw_extraction)
    if activity.started_at is not None:
        summary["session"]["started_at"] = activity.started_at.isoformat()
    if activity.duration_seconds is not None:
        summary["session"]["duration_moving_s"] = activity.duration_seconds
    if activity.distance_meters is not None:
        summary["session"]["distance_m"] = activity.distance_meters
    if activity.elevation_gain_meters is not None:
        summary["terrain"]["elevation_gain_m"] = activity.elevation_gain_meters


def _add_activity_stream_summary(summary: dict[str, Any], activity: Activity) -> None:
    if activity.avg_hr_bpm is not None:
        summary["heart_rate"]["avg_bpm"] = activity.avg_hr_bpm
    if activity.max_hr_bpm is not None:
        summary["heart_rate"]["max_bpm"] = activity.max_hr_bpm
    if activity.avg_power_watts is not None:
        summary["power"]["avg_w"] = activity.avg_power_watts
    if activity.normalized_power_watts is not None:
        summary["power"]["normalized_w"] = activity.normalized_power_watts
    if activity.avg_pace_sec_per_km is not None:
        summary["pace"]["avg_sec_per_km"] = activity.avg_pace_sec_per_km
    if activity.avg_cadence_rpm is not None:
        summary["cadence"]["avg_rpm"] = activity.avg_cadence_rpm


def _add_activity_context_summary(summary: dict[str, Any], activity: Activity) -> None:
    if activity.tss is not None:
        summary["load"]["primary_load"] = activity.tss
    if activity.intensity_factor is not None:
        summary["power"]["intensity_factor"] = activity.intensity_factor
    if activity.rpe is not None:
        summary["subjective"]["rpe_1_10"] = activity.rpe
    if activity.athlete_notes is not None:
        summary["subjective"]["athlete_notes"] = activity.athlete_notes
    if activity.fueling_notes is not None:
        summary["fueling"]["notes"] = activity.fueling_notes


def build_activity_summary_from_fields(activity: Activity) -> dict[str, Any]:
    summary = _base_activity_summary(activity)
    _add_activity_session_summary(summary, activity)
    _add_activity_stream_summary(summary, activity)
    _add_activity_context_summary(summary, activity)
    return summary


# Columns the materialization RPCs own (docs/ACTIVITY_MATERIALIZATION_DESIGN.md, "Changes to
# `activities`"). They are never written from an `Activity` model, which would let a plain
# `update_activity` reset a superseded or recomposed row to the model defaults.
_ACTIVITY_PROJECTION_METADATA = frozenset(
    {
        "source_count",
        "field_provenance",
        "presentation_state",
        "superseded_by_activity_id",
        "materialized_at",
    }
)
_INTERVALS_KEY_PREFIX = "intervals:"


def _activity_payload(activity: Activity) -> dict[str, Any]:
    activity_to_persist = activity
    if not activity.activity_summary:
        activity_to_persist = activity.model_copy(
            update={
                "summary_schema_version": SUMMARY_SCHEMA_VERSION,
                "activity_summary": build_activity_summary_from_fields(activity),
            }
        )
    return activity_to_persist.model_dump(
        mode="json", exclude={"created_at", "updated_at", *_ACTIVITY_PROJECTION_METADATA}
    )


def _activity_source_payload(activity: Activity) -> dict[str, Any]:
    """The evidence the writer can see; SQL derives and cross-checks everything else.

    ``source_file_key`` is the object key for every format. For Intervals the key is
    ``intervals:{id}`` and the provider id inside it is the source's ``external_id``.
    ``create_activity_with_source`` raises ``22023`` if either disagrees with the activity.
    """
    external_id: str | None = None
    if activity.source == "intervals_sync" and activity.source_file_key is not None:
        external_id = activity.source_file_key.removeprefix(_INTERVALS_KEY_PREFIX) or None
    return {"object_key": activity.source_file_key, "external_id": external_id}


class SupabaseRepository:
    """Supabase-backed adapter for all domain persistence."""

    def __init__(self, client: Any | None = None) -> None:
        # One async client (and its HTTP connection pool) per repository. The app builds
        # a single module-level repository, so this is one client per process; the
        # FastAPI lifespan releases it through ``aclose()``.
        self._client = client or self._build_client()

    async def aclose(self) -> None:
        """Close the PostgREST pool; unconfigured repositories have nothing to close."""
        if self._client is not None:
            await self._client.postgrest.aclose()

    # ── Athlete Profiles ──────────────────────────────────────

    async def get_athlete_profile(self, user_id: str) -> AthleteProfile:
        client = self._require_client()
        response = (
            await client.table("athlete_profiles").select("*").eq("user_id", user_id).execute()
        )
        rows = response.data or []
        if not rows:
            raise RecordNotFoundError(f"No athlete profile found for user '{user_id}'.")
        return AthleteProfile.model_validate(rows[0])

    async def upsert_athlete_profile(self, profile: AthleteProfile) -> AthleteProfile:
        client = self._require_client()
        payload = profile.model_dump(mode="json", exclude={"created_at", "updated_at"})
        response = (
            await client.table("athlete_profiles").upsert(payload, on_conflict="user_id").execute()
        )
        rows = response.data or []
        if not rows:
            raise RuntimeError("Supabase did not return the upserted athlete profile row.")
        return AthleteProfile.model_validate(rows[0])

    async def update_athlete_profile_fields(self, user_id: str, fields: dict) -> AthleteProfile:
        """Merge a partial dict of fields into the existing profile row (upsert on user_id)."""
        client = self._require_client()
        safe_fields = _safe_athlete_profile_fields(fields)
        safe_fields["user_id"] = user_id
        response = (
            await client.table("athlete_profiles")
            .upsert(safe_fields, on_conflict="user_id")
            .execute()
        )
        rows = response.data or []
        if not rows:
            raise RuntimeError("Supabase did not return the updated athlete profile row.")
        return AthleteProfile.model_validate(rows[0])

    # ── Sport Thresholds ──────────────────────────────────────

    async def get_active_thresholds(self, user_id: str) -> list[SportThreshold]:
        client = self._require_client()
        response = await (
            client.table("sport_thresholds")
            .select("*")
            .eq("user_id", user_id)
            .is_("superseded_at", "null")
            .order("effective_from", desc=True)
        ).execute()
        return [SportThreshold.model_validate(r) for r in (response.data or [])]

    async def get_sport_threshold_on_or_before(
        self, user_id: str, sport: str, on_date: date
    ) -> SportThreshold | None:
        """Select the newest applicable revision, retaining earlier versions for history."""
        response = await (
            self._require_client()
            .table("sport_thresholds")
            .select("*")
            .eq("user_id", user_id)
            .eq("sport", sport)
            .lte("effective_from", on_date.isoformat())
            # DESC puts active rows (NULL) first, then the most recently retired.
            # A backdated replacement takes precedence from its effective date.
            .order("superseded_at", desc=True)
            .order("effective_from", desc=True)
            .order("created_at", desc=True)
            .order("id", desc=True)
            .limit(1)
        ).execute()
        rows = response.data or []
        return SportThreshold.model_validate(rows[0]) if rows else None

    async def record_cycling_ftp(
        self, user_id: str, ftp_watts: int, effective_from: date
    ) -> SportThreshold | None:
        response = (
            await self._require_client()
            .rpc(
                "record_cycling_ftp",
                {
                    "p_user_id": user_id,
                    "p_ftp_watts": ftp_watts,
                    "p_effective_from": effective_from.isoformat(),
                },
            )
            .execute()
        )
        return SportThreshold.model_validate(response.data) if response.data else None

    async def confirm_active_threshold(self, user_id: str, sport: str) -> None:
        """Mark the athlete's active threshold for ``sport`` as user-confirmed."""
        client = self._require_client()
        await (
            client.table("sport_thresholds")
            .update({"estimation_method": "manual", "confidence": "high", "source": "user"})
            .eq("user_id", user_id)
            .eq("sport", sport)
            .is_("superseded_at", "null")
        ).execute()

    async def upsert_sport_threshold(self, threshold: SportThreshold) -> SportThreshold:
        client = self._require_client()
        # Supersede existing active threshold for this sport
        await (
            client.table("sport_thresholds")
            .update({"superseded_at": datetime.now(UTC).isoformat()})
            .eq("user_id", threshold.user_id)
            .eq("sport", threshold.sport)
            .is_("superseded_at", "null")
        ).execute()

        payload = threshold.model_dump(
            mode="json", exclude={"created_at", "updated_at", "superseded_at"}
        )
        if not payload.get("id"):
            payload["id"] = str(uuid4())
        response = await client.table("sport_thresholds").insert(payload).execute()
        rows = response.data or []
        if not rows:
            raise RuntimeError("Supabase did not return the inserted sport threshold row.")
        return SportThreshold.model_validate(rows[0])

    async def get_latest_recalibration_candidate(
        self, user_id: str, sport: str
    ) -> ThresholdRecalibrationCandidate | None:
        client = self._require_client()
        response = await (
            client.table("threshold_recalibration_candidates")
            .select("*")
            .eq("user_id", user_id)
            .eq("sport", sport)
            .order("generated_at", desc=True)
            .limit(1)
        ).execute()
        rows = response.data or []
        return ThresholdRecalibrationCandidate.model_validate(rows[0]) if rows else None

    async def create_recalibration_candidate(
        self, candidate: ThresholdRecalibrationCandidate
    ) -> ThresholdRecalibrationCandidate:
        client = self._require_client()
        payload = candidate.model_dump(mode="json", exclude={"created_at", "updated_at"})
        if not payload.get("id"):
            payload["id"] = str(uuid4())
        response = await client.rpc(
            "create_recalibration_candidate_atomic", {"p_candidate": payload}
        ).execute()
        # Declared `returns public.threshold_recalibration_candidates` (a single composite
        # row), so PostgREST returns a JSON object, not an array — same shape contract as
        # `create_training_plan_atomic`. Indexing it as a list raises `KeyError: 0`.
        row = response.data
        if not row:
            raise RuntimeError("Supabase did not return the inserted recalibration candidate row.")
        return ThresholdRecalibrationCandidate.model_validate(row)

    async def get_recalibration_candidate(
        self, user_id: str, candidate_id: str
    ) -> ThresholdRecalibrationCandidate | None:
        client = self._require_client()
        response = await (
            client.table("threshold_recalibration_candidates")
            .select("*")
            .eq("id", candidate_id)
            .eq("user_id", user_id)
        ).execute()
        rows = response.data or []
        return ThresholdRecalibrationCandidate.model_validate(rows[0]) if rows else None

    async def decide_recalibration_candidate(
        self,
        *,
        user_id: str,
        candidate_id: str,
        status: RecalibrationCandidateStatus,
        threshold: SportThreshold | None = None,
    ) -> tuple[ThresholdRecalibrationCandidate, SportThreshold | None]:
        client = self._require_client()
        threshold_payload = None
        if threshold is not None:
            threshold_payload = threshold.model_dump(
                mode="json", exclude={"created_at", "updated_at", "superseded_at"}
            )
            if not threshold_payload.get("id"):
                threshold_payload["id"] = str(uuid4())
        response = await (
            client.rpc(
                "decide_recalibration_candidate_atomic",
                {
                    "p_user_id": user_id,
                    "p_candidate_id": candidate_id,
                    "p_status": status,
                    "p_threshold": threshold_payload,
                },
            )
        ).execute()
        result = response.data
        if not result:
            raise RecordNotFoundError("Recalibration candidate not found.")
        candidate = ThresholdRecalibrationCandidate.model_validate(result["candidate"])
        saved_threshold = (
            SportThreshold.model_validate(result["threshold"])
            if result.get("threshold") is not None
            else None
        )
        return candidate, saved_threshold

    # ── Activities ────────────────────────────────────────────

    async def create_activity(
        self, activity: Activity, *, content_hash: str | None = None
    ) -> Activity:
        """Insert an activity or report an exact upload replay; Intervals still returns its row."""
        if content_hash is not None:
            await self._reject_duplicate_upload(activity.user_id, content_hash)
        try:
            created = await self._create_activity_with_source(activity, content_hash=content_hash)
        except PostgRESTAPIError as exc:
            # Only the hash index's race is translated into a named duplicate. All other DB
            # failures (including unrelated uniqueness errors) retain the central API contract.
            if (
                content_hash is not None
                and exc.code == "23505"
                and (exc.message or "").endswith('"activity_sources_content_hash_idx"')
            ):
                await self._reject_duplicate_upload(activity.user_id, content_hash)
            raise
        if created is not None:
            return created
        existing = await self._get_synced_intervals_activity(activity)
        if existing is None:
            raise RuntimeError("Supabase did not return the inserted activity row.")
        return existing

    async def _reject_duplicate_upload(self, user_id: str, content_hash: str) -> None:
        response = await (
            self._require_client()
            .table("activity_sources")
            .select("activity_id")
            .eq("user_id", user_id)
            .eq("content_hash", content_hash)
            .is_("retired_at", "null")
            .limit(1)
        ).execute()
        if response.data:
            raise DuplicateActivityUploadError(response.data[0]["activity_id"])

    async def _get_synced_intervals_activity(self, activity: Activity) -> Activity | None:
        if activity.source != "intervals_sync" or not activity.source_file_key:
            return None
        client = self._require_client()
        response = await (
            client.table("activities")
            .select("*")
            .eq("user_id", activity.user_id)
            .eq("source", "intervals_sync")
            .eq("source_file_key", activity.source_file_key)
            .limit(1)
        ).execute()
        rows = response.data or []
        return Activity.model_validate(rows[0]) if rows else None

    async def create_intervals_activity(self, activity: Activity) -> Activity | None:
        """Insert an Intervals activity, returning ``None`` when it was already synced."""
        return await self._create_activity_with_source(activity)

    async def _create_activity_with_source(
        self, activity: Activity, *, content_hash: str | None = None
    ) -> Activity | None:
        """Insert an activity and its bootstrap source atomically via the shadow-writer RPC.

        The RPC returns NULL, not an error, when an Intervals activity with the same
        ``(user_id, intervals_source_file_key)`` already exists.
        """
        client = self._require_client()
        payload = _activity_payload(activity)
        if not payload.get("id"):
            payload["id"] = str(uuid4())
        source = _activity_source_payload(activity)
        if content_hash is not None:
            source["content_hash"] = content_hash
        response = await (
            client.rpc(
                "create_activity_with_source",
                {
                    "p_user_id": activity.user_id,
                    "p_activity": payload,
                    "p_source": source,
                },
            )
        ).execute()
        row = response.data
        # A function declared `returns public.activities` that returns SQL NULL reaches us as
        # an object whose columns are all null (PostgREST does not emit JSON null for it), so
        # a missing primary key is the "already synced" signal, not just an empty body.
        if not row or row.get("id") is None:
            return None
        return Activity.model_validate(row)

    async def list_live_activity_sources(
        self, user_id: str, activity_id: str
    ) -> list[ActivitySource]:
        """Non-retired sources of one activity, oldest first (ties broken by id)."""
        client = self._require_client()
        response = await (
            client.table("activity_sources")
            .select("*")
            .eq("user_id", user_id)
            .eq("activity_id", activity_id)
            .is_("retired_at", "null")
            .order("created_at")
            .order("id")
        ).execute()
        return [ActivitySource.model_validate(r) for r in (response.data or [])]

    async def get_activity(self, user_id: str, activity_id: str) -> Activity:
        client = self._require_client()
        response = await (
            client.table("activities")
            .select("*")
            .eq("user_id", user_id)
            .eq("id", activity_id)
            .limit(1)
        ).execute()
        rows = response.data or []
        if not rows:
            raise RecordNotFoundError(
                f"No activity found for user '{user_id}' and id '{activity_id}'."
            )
        return Activity.model_validate(rows[0])

    async def update_activity(self, activity: Activity) -> Activity:
        if activity.id is None:
            raise ValueError("Activity id is required for update.")
        client = self._require_client()
        payload = _activity_payload(activity)
        # The atomic link RPCs own this reverse pointer. A stale edit must not undo a link.
        payload.pop("planned_workout_id", None)
        query = (
            client.table("activities")
            .update(payload)
            .eq("user_id", activity.user_id)
            .eq("id", activity.id)
        )
        # The DB updates this revision on every write. Do not let two read/modify/write
        # corrections to different fields overwrite one another's row or summary.
        if activity.updated_at is not None:
            query = query.eq("updated_at", activity.updated_at.isoformat())
        response = await query.execute()
        rows = response.data or []
        if not rows:
            if activity.updated_at is not None:
                await self.get_activity(
                    activity.user_id, activity.id
                )  # Preserve the 404 on deletion.
                raise ActivityUpdateConflictError(
                    "Activity changed; reload it and retry the correction."
                )
            raise RecordNotFoundError(f"No activity '{activity.id}' was updated.")
        return Activity.model_validate(rows[0])

    async def list_activities(
        self,
        user_id: str,
        *,
        sport: str | None = None,
        since: date | None = None,
        activity_date: date | None = None,
        limit: int = 50,
    ) -> list[Activity]:
        client = self._require_client()
        query = client.table("activities").select("*").eq("user_id", user_id)
        if sport:
            query = query.eq("sport", sport)
        if activity_date is not None:
            query = query.eq("activity_date", activity_date.isoformat())
        if since:
            query = query.gte("activity_date", since.isoformat())
        response = await query.order("activity_date", desc=True).limit(limit).execute()
        return [Activity.model_validate(r) for r in (response.data or [])]

    async def has_activities_between(self, user_id: str, *, start: date, end: date) -> bool:
        """Detect activity potentially missing from a CTL baseline without loading payloads."""
        client = self._require_client()
        response = await (
            client.table("activities")
            .select("id")
            .eq("user_id", user_id)
            .gte("activity_date", start.isoformat())
            .lte("activity_date", end.isoformat())
            .limit(1)
        ).execute()
        return bool(response.data)

    async def list_activity_load_samples(
        self, user_id: str, *, since: date, limit: int = 60
    ) -> list[tuple[float | None, int | None]]:
        """``(tss, duration_seconds)`` of recent activities, without the heavy payload columns.

        Feeds the athlete's observed TSS-per-hour density (#631) on every coach turn, so
        it selects two columns instead of whole rows with FIT structure.
        """
        client = self._require_client()
        response = await (
            client.table("activities")
            .select("tss,duration_seconds")
            .eq("user_id", user_id)
            .gte("activity_date", since.isoformat())
            .gt("tss", 0)
            .gte("duration_seconds", MIN_DENSITY_SAMPLE_SECONDS)
            .order("activity_date", desc=True)
            .limit(limit)
        ).execute()
        return [(row.get("tss"), row.get("duration_seconds")) for row in (response.data or [])]

    async def list_activities_between(
        self, user_id: str, *, start: date, end: date
    ) -> list[Activity]:
        client = self._require_client()
        response = await (
            client.table("activities")
            .select("*")
            .eq("user_id", user_id)
            .gte("activity_date", start.isoformat())
            .lte("activity_date", end.isoformat())
            .order("activity_date")
        ).execute()
        return [Activity.model_validate(r) for r in (response.data or [])]

    async def save_image_activity_batch(
        self,
        user_id: str,
        *,
        window: tuple[date, date],
        image_key: str | None,
        expected_snapshot: str | None = None,
        activities: list[Activity] | None = None,
    ) -> ImageActivitySnapshot | list[Activity | None]:
        """Read candidates, or commit only if those candidates still hold under the lock.

        A stale commit returns fresh candidates without writing. In a committed batch,
        each null result is a rejected row whose activity and source were rolled back.
        """
        start, end = window
        response = await (
            self._require_client()
            .rpc(
                "save_image_activity_batch",
                {
                    "p_user_id": user_id,
                    "p_start": start.isoformat(),
                    "p_end": end.isoformat(),
                    "p_image_key": image_key,
                    "p_expected_snapshot": expected_snapshot,
                    "p_activities": (
                        None if activities is None else [_activity_payload(a) for a in activities]
                    ),
                },
            )
            .execute()
        )
        data = response.data
        if "snapshot" in data:
            return ImageActivitySnapshot(
                data["snapshot"], [Activity.model_validate(row) for row in data["candidates"]]
            )
        return [None if row is None else Activity.model_validate(row) for row in data["saved"]]

    async def get_daily_activity_tss(
        self,
        user_id: str,
        *,
        since: date,
        through: date,
        sport: str | None = None,
    ) -> dict[date, float]:
        """Read all load inputs before returning totals; never return a partial history.

        The immutable primary key is the cursor: dates need not be sorted to sum daily TSS.
        An empty page ends the scan, so a server row cap below our page size cannot truncate it.
        Separate requests are not a transactional snapshot; callers coordinating concurrent
        activity changes must retry their invalidated window after those changes commit.
        """
        if since > through:
            raise ValueError("Load window start must not be after its end.")
        client = self._require_client()
        daily_tss: dict[date, float] = {}
        cursor: UUID | None = None
        while True:
            query = (
                client.table("activities")
                .select("id,activity_date,tss")
                .eq("user_id", user_id)
                .gte("activity_date", since.isoformat())
                .lte("activity_date", through.isoformat())
                .order("id")
                .limit(500)
            )
            if sport is not None:
                query = query.eq("sport", sport)
            if cursor is not None:
                query = query.gt("id", str(cursor))
            response = await query.execute()
            rows = response.data or []
            if not rows:
                return daily_tss
            for row in rows:
                activity = ActivityLoadInput.model_validate(row)
                if cursor is not None and activity.id <= cursor:
                    raise ValueError("Load input cursor did not advance.")
                cursor = activity.id
                day = activity.activity_date
                daily_tss[day] = daily_tss.get(day, 0.0) + (activity.tss or 0.0)

    async def list_synced_intervals_keys(self, user_id: str) -> set[str]:
        client = self._require_client()
        keys: set[str] = set()
        last_key: str | None = None
        page_size = 1000
        while True:
            query = (
                client.table("activities")
                .select("source_file_key")
                .eq("user_id", user_id)
                .eq("source", "intervals_sync")
                .order("source_file_key")
                .limit(page_size)
            )
            if last_key is not None:
                query = query.gt("source_file_key", last_key)
            response = await query.execute()
            rows = response.data or []
            page_keys = [
                key for row in rows if isinstance((key := row.get("source_file_key")), str) and key
            ]
            keys.update(page_keys)
            if len(rows) < page_size or not page_keys:
                return keys
            last_key = page_keys[-1]

    # ── Daily Load Snapshots ──────────────────────────────────

    async def request_load_rebuild(
        self, user_id: str, sport: str | None, since: date
    ) -> PendingLoadRebuild:
        response = (
            await self._require_client()
            .rpc(
                "request_load_rebuild",
                {
                    "p_user_id": user_id,
                    "p_sport": sport,
                    "p_since": since.isoformat(),
                },
            )
            .execute()
        )
        return PendingLoadRebuild.model_validate(response.data)

    async def _pending_load_rebuilds(self, user_id: str, today: date) -> list[PendingLoadRebuild]:
        response = await (
            self._require_client()
            .table("load_rebuild_pending")
            .select("sport,pending_from,generation")
            .eq("user_id", user_id)
            .lte("pending_from", today.isoformat())
            .order("pending_from")
            .order("sport")
            .limit(_AUTO_LOAD_SERIES_LIMIT + 1)
        ).execute()
        return [PendingLoadRebuild.model_validate(row) for row in response.data or []]

    async def _pending_load_rebuild(
        self, user_id: str, today: date, sport: str | None
    ) -> PendingLoadRebuild | None:
        query = (
            self._require_client()
            .table("load_rebuild_pending")
            .select("sport,pending_from,generation")
            .eq("user_id", user_id)
            .lte("pending_from", today.isoformat())
        )
        query = query.is_("sport", "null") if sport is None else query.eq("sport", sport)
        response = await query.limit(1).execute()
        return PendingLoadRebuild.model_validate(response.data[0]) if response.data else None

    async def get_first_scored_activity_date(
        self, user_id: str, *, sport: str | None, before: date
    ) -> date | None:
        if before == date.min:
            return None
        query = (
            self._require_client()
            .table("activities")
            .select("activity_date")
            .eq("user_id", user_id)
            .lte("activity_date", (before - timedelta(days=1)).isoformat())
            .gt("tss", 0)
        )
        if sport is not None:
            query = query.eq("sport", sport)
        response = await query.order("activity_date").limit(1).execute()
        rows = response.data or []
        return date.fromisoformat(rows[0]["activity_date"]) if rows else None

    async def finish_load_rebuild(
        self,
        user_id: str,
        work: PendingLoadRebuild,
        snapshots: list[dict],
        *,
        through: date,
        today: date,
    ) -> bool:
        response = (
            await self._require_client()
            .rpc(
                "finish_load_rebuild",
                {
                    "p_user_id": user_id,
                    "p_sport": work.sport,
                    "p_generation": str(work.generation),
                    "p_snapshots": [
                        {**row, "snapshot_date": row["snapshot_date"].isoformat()}
                        for row in snapshots
                    ],
                    "p_through": through.isoformat(),
                    "p_today": today.isoformat(),
                },
            )
            .execute()
        )
        return response.data is True

    async def refresh_training_load(self, user_id: str, today: date) -> bool:
        """Advance due series after an upload without making persistence depend on the rebuild."""
        try:
            async with asyncio.timeout(_AUTO_LOAD_BUDGET_SECONDS):
                pending = await self._pending_load_rebuilds(user_id, today)
                complete = len(pending) <= _AUTO_LOAD_SERIES_LIMIT
                for work in pending[:_AUTO_LOAD_SERIES_LIMIT]:
                    result = await rebuild_load(self, user_id, work, today, automatic=True)
                    complete = complete and result.complete
                return complete
        except (TimeoutError, httpx.HTTPError, PostgRESTAPIError, ValueError):
            logger.exception("training load remains queued after upload user_id=%s", user_id)
            return False

    async def upsert_load_snapshots(
        self, user_id: str, snapshots: list[dict], sport: str | None = None
    ) -> None:
        client = self._require_client()
        for s in snapshots:
            s["user_id"] = user_id
            s["sport"] = sport
            if "id" not in s:
                s["id"] = str(uuid4())
            s["snapshot_date"] = (
                s["snapshot_date"].isoformat()
                if isinstance(s["snapshot_date"], date)
                else s["snapshot_date"]
            )
        await (
            client.table("daily_load_snapshots").upsert(
                snapshots, on_conflict="user_id,snapshot_date,sport"
            )
        ).execute()

    async def get_latest_load(
        self, user_id: str, sport: str | None = None
    ) -> DailyLoadSnapshot | None:
        # Reads used by the coach retry outstanding work, including from other writers.
        # Don't present an older snapshot as current if only part of a rebuild finished.
        try:
            async with asyncio.timeout(_AUTO_LOAD_BUDGET_SECONDS):
                today = date.today()
                if work := await self._pending_load_rebuild(user_id, today, sport):
                    result = await rebuild_load(self, user_id, work, today, automatic=True)
                    if not result.complete:
                        raise TrainingLoadUnavailableError("Load rebuild is incomplete.")
        # Refresh errors (including PostgREST) mean unavailable load, not absent history.
        except (TimeoutError, httpx.HTTPError, PostgRESTAPIError, ValueError) as exc:
            logger.exception("unable to refresh current training load user_id=%s", user_id)
            raise TrainingLoadUnavailableError("Load refresh failed.") from exc

        client = self._require_client()
        query = client.table("daily_load_snapshots").select("*").eq("user_id", user_id)
        query = query.is_("sport", "null") if sport is None else query.eq("sport", sport)
        response = await query.order("snapshot_date", desc=True).limit(1).execute()
        rows = response.data or []
        if not rows:
            return None
        return DailyLoadSnapshot.model_validate(rows[0])

    async def get_load_snapshot_on_or_before(
        self, user_id: str, on_date: date, sport: str | None = None
    ) -> DailyLoadSnapshot | None:
        client = self._require_client()
        query = client.table("daily_load_snapshots").select("*").eq("user_id", user_id)
        query = query.is_("sport", "null") if sport is None else query.eq("sport", sport)
        response = await (
            query.lte("snapshot_date", on_date.isoformat())
            .order("snapshot_date", desc=True)
            .limit(1)
        ).execute()
        rows = response.data or []
        if not rows:
            return None
        return DailyLoadSnapshot.model_validate(rows[0])

    # ── Goals ─────────────────────────────────────────────────

    async def create_goal(self, goal: Goal) -> Goal:
        client = self._require_client()
        payload = goal.model_dump(mode="json", exclude={"created_at", "updated_at"})
        if not payload.get("id"):
            payload["id"] = str(uuid4())
        response = await client.table("goals").insert(payload).execute()
        rows = response.data or []
        if not rows:
            raise RuntimeError("Supabase did not return the inserted goal row.")
        return Goal.model_validate(rows[0])

    async def list_active_goals(self, user_id: str) -> list[Goal]:
        client = self._require_client()
        response = await (
            client.table("goals")
            .select("*")
            .eq("user_id", user_id)
            .eq("status", "active")
            .order("priority")
        ).execute()
        return [Goal.model_validate(r) for r in (response.data or [])]

    async def get_goal(self, goal_id: str, user_id: str) -> Goal:
        client = self._require_client()
        response = (
            await client.table("goals")
            .select("*")
            .eq("id", goal_id)
            .eq("user_id", user_id)
            .execute()
        )
        rows = response.data or []
        if not rows:
            raise RecordNotFoundError(f"Goal '{goal_id}' not found.")
        return Goal.model_validate(rows[0])

    async def update_goal(self, goal_id: str, user_id: str, updates: dict) -> Goal:
        client = self._require_client()
        response = (
            await client.table("goals")
            .update(updates)
            .eq("id", goal_id)
            .eq("user_id", user_id)
            .execute()
        )
        rows = response.data or []
        if not rows:
            raise RecordNotFoundError(f"Goal '{goal_id}' not found.")
        return Goal.model_validate(rows[0])

    async def update_goal_course_profile_notes(
        self, goal_id: str, user_id: str, notes: str
    ) -> Goal:
        """Atomically merge course-profile notes without overwriting sibling keys."""
        client = self._require_client()
        response = await (
            client.rpc(
                "update_goal_course_profile_notes_atomic",
                {
                    "p_goal_id": goal_id,
                    "p_user_id": user_id,
                    "p_notes": notes,
                },
            )
        ).execute()
        row = response.data
        if not row:
            raise RecordNotFoundError(f"Goal '{goal_id}' not found.")
        return Goal.model_validate(row)

    # ── Recovery Logs ─────────────────────────────────────────

    async def upsert_recovery_log(self, log: RecoveryLog) -> RecoveryLog:
        client = self._require_client()
        # Partial recovery writes cannot clear a stored value back to null through this path;
        # a future clear operation needs explicit design rather than accidental nulling.
        payload = {
            key: value
            for key, value in log.model_dump(mode="json", exclude={"created_at"}).items()
            if value is not None
        }
        if "source" not in log.model_fields_set:
            payload.pop("source", None)
        if not payload.get("id"):
            payload["id"] = str(uuid4())
        response = (
            await client.table("recovery_logs")
            .upsert(payload, on_conflict="user_id,log_date")
            .execute()
        )
        rows = response.data or []
        if not rows:
            raise RuntimeError("Supabase did not return the upserted recovery log row.")
        return RecoveryLog.model_validate(rows[0])

    async def list_recovery_logs(
        self,
        user_id: str,
        *,
        since: date | None = None,
        through: date | None = None,
        hrv_ms_range: tuple[float, float] | None = None,
        limit: int = 14,
    ) -> list[RecoveryLog]:
        client = self._require_client()
        query = client.table("recovery_logs").select("*").eq("user_id", user_id)
        if since:
            query = query.gte("log_date", since.isoformat())
        if through:
            query = query.lte("log_date", through.isoformat())
        if hrv_ms_range is not None:
            minimum, maximum = hrv_ms_range
            query = query.gte("hrv_ms", minimum).lte("hrv_ms", maximum)
        response = await query.order("log_date", desc=True).limit(limit).execute()
        return [RecoveryLog.model_validate(r) for r in (response.data or [])]

    # ── Schedule ──────────────────────────────────────────────

    async def upsert_schedule(self, schedule: ScheduleAvailability) -> ScheduleAvailability:
        client = self._require_client()
        payload = schedule.model_dump(mode="json", exclude={"created_at", "updated_at"})
        if not payload.get("id"):
            payload["id"] = str(uuid4())
        response = (
            await client.table("schedule_availability")
            .upsert(payload, on_conflict="user_id")
            .execute()
        )
        rows = response.data or []
        if not rows:
            raise RuntimeError("Supabase did not return the upserted schedule row.")
        return ScheduleAvailability.model_validate(rows[0])

    async def get_schedule(self, user_id: str) -> ScheduleAvailability | None:
        client = self._require_client()
        response = (
            await client.table("schedule_availability").select("*").eq("user_id", user_id).execute()
        )
        rows = response.data or []
        return ScheduleAvailability.model_validate(rows[0]) if rows else None

    async def upsert_schedule_override(self, override: ScheduleOverride) -> ScheduleOverride:
        client = self._require_client()
        payload = override.model_dump(mode="json", exclude={"created_at"})
        if not payload.get("id"):
            payload["id"] = str(uuid4())
        response = (
            await client.table("schedule_overrides")
            .upsert(payload, on_conflict="user_id,override_date")
            .execute()
        )
        rows = response.data or []
        if not rows:
            raise RuntimeError("Supabase did not return the upserted schedule override row.")
        return ScheduleOverride.model_validate(rows[0])

    async def list_schedule_overrides_between(
        self, user_id: str, *, start: date, end: date
    ) -> list[ScheduleOverride]:
        """Dated availability overrides in ``[start, end]`` (issue #232)."""
        client = self._require_client()
        response = await (
            client.table("schedule_overrides")
            .select("*")
            .eq("user_id", user_id)
            .gte("override_date", start.isoformat())
            .lte("override_date", end.isoformat())
            .order("override_date")
        ).execute()
        return [ScheduleOverride.model_validate(r) for r in (response.data or [])]

    # ── Training Plans ────────────────────────────────────────

    async def create_training_plan(self, plan: TrainingPlan) -> TrainingPlan:
        client = self._require_client()
        payload = plan.model_dump(mode="json", exclude={"created_at", "updated_at"})
        if not payload.get("id"):
            payload["id"] = str(uuid4())
        response = await client.rpc("create_training_plan_atomic", {"p_plan": payload}).execute()
        # ``create_training_plan_atomic`` is declared ``returns public.training_plans``
        # (a single composite row, not ``setof``), so PostgREST returns the inserted row
        # as a JSON *object*, not an array. Treating it as a list (``rows[0]``) raised
        # ``KeyError: 0`` on the dict and surfaced as an unhandled 500.
        row = response.data
        if not row:
            raise RuntimeError("Supabase did not return the inserted training plan row.")
        return TrainingPlan.model_validate(row)

    async def update_training_plan_status(self, user_id: str, plan_id: str, status: str) -> None:
        client = self._require_client()
        await (
            client.table("training_plans")
            .update({"status": status})
            .eq("user_id", user_id)
            .eq("id", plan_id)
        ).execute()

    async def update_training_plan_generation_context(
        self, user_id: str, plan_id: str, generation_context: dict[str, Any]
    ) -> None:
        """Persist a fresh ``generation_context`` (e.g. append an adjust audit entry)."""
        client = self._require_client()
        await (
            client.table("training_plans")
            .update({"generation_context": generation_context})
            .eq("user_id", user_id)
            .eq("id", plan_id)
        ).execute()

    async def get_active_plan(self, user_id: str) -> TrainingPlan | None:
        client = self._require_client()
        response = await (
            client.table("training_plans")
            .select("*")
            .eq("user_id", user_id)
            .eq("status", "active")
            .order("created_at", desc=True)
            .limit(1)
        ).execute()
        rows = response.data or []
        return TrainingPlan.model_validate(rows[0]) if rows else None

    async def create_plan_workouts(self, workouts: list[PlanWorkout]) -> list[PlanWorkout]:
        client = self._require_client()
        payloads = []
        for w in workouts:
            p = w.model_dump(mode="json", exclude={"created_at", "updated_at"})
            if not p.get("id"):
                p["id"] = str(uuid4())
            payloads.append(p)
        response = await client.table("plan_workouts").insert(payloads).execute()
        return [PlanWorkout.model_validate(r) for r in (response.data or [])]

    async def delete_future_scheduled_workouts(
        self, user_id: str, plan_id: str, from_date: date
    ) -> int:
        """Delete only *future, scheduled, unmatched* workouts for a plan.

        The single cleanup primitive shared by regeneration and adjust. Rows that
        are completed/matched (``status != 'scheduled'`` or a non-null
        ``actual_activity_id``) are history — they carry ``completion_source`` and
        the matched activity — and are never touched. Past-dated rows are likewise
        left alone. Returns the number of rows removed.
        """
        client = self._require_client()
        response = await (
            client.table("plan_workouts")
            .delete()
            .eq("user_id", user_id)
            .eq("plan_id", plan_id)
            .eq("status", "scheduled")
            .is_("actual_activity_id", "null")
            .gte("workout_date", from_date.isoformat())
        ).execute()
        return len(response.data or [])

    async def list_plan_workouts(
        self, plan_id: str, *, since: date | None = None
    ) -> list[PlanWorkout]:
        client = self._require_client()
        query = client.table("plan_workouts").select("*").eq("plan_id", plan_id)
        if since:
            query = query.gte("workout_date", since.isoformat())
        response = await query.order("workout_date").execute()
        return [PlanWorkout.model_validate(r) for r in (response.data or [])]

    async def list_plan_load_prescriptions(
        self, plan_id: str, *, start: date, end: date, limit: int
    ) -> list[PlanLoadPrescription]:
        client = self._require_client()
        response = await (
            client.table("plan_workouts")
            .select("workout_date,sport,workout_type,target_tss,status,actual_activity_id")
            .eq("plan_id", plan_id)
            .gte("workout_date", start.isoformat())
            .lte("workout_date", end.isoformat())
            .order("workout_date")
            .limit(limit)
            .execute()
        )
        return [PlanLoadPrescription.model_validate(row) for row in (response.data or [])]

    async def get_plan_workout(self, user_id: str, workout_id: str) -> PlanWorkout:
        client = self._require_client()
        response = await (
            client.table("plan_workouts")
            .select("*")
            .eq("user_id", user_id)
            .eq("id", workout_id)
            .limit(1)
        ).execute()
        rows = response.data or []
        if not rows:
            raise RecordNotFoundError(f"No plan workout '{workout_id}' for user '{user_id}'.")
        return PlanWorkout.model_validate(rows[0])

    # Only resolution-related columns may be patched; identifiers and
    # prescription fields are immutable through this path.
    _PLAN_WORKOUT_PATCHABLE_FIELDS = frozenset(
        {"status", "actual_activity_id", "completion_source"}
    )

    async def update_plan_workout_fields(
        self, user_id: str, workout_id: str, fields: dict[str, Any]
    ) -> PlanWorkout:
        if not fields:
            raise ValueError("At least one field is required to update a plan workout.")
        disallowed = set(fields) - self._PLAN_WORKOUT_PATCHABLE_FIELDS
        if disallowed:
            raise ValueError(f"Fields not patchable on plan_workouts: {sorted(disallowed)}")
        client = self._require_client()
        response = (
            await client.table("plan_workouts")
            .update(fields)
            .eq("user_id", user_id)
            .eq("id", workout_id)
            .execute()
        )
        rows = response.data or []
        if not rows:
            raise RecordNotFoundError(f"No plan workout '{workout_id}' for user '{user_id}'.")
        return PlanWorkout.model_validate(rows[0])

    @staticmethod
    def _plan_workout_from_rpc_response(response_data: object, workout_id: str) -> PlanWorkout:
        if isinstance(response_data, list):
            rows = response_data
            if not rows:
                raise RecordNotFoundError(f"No plan workout '{workout_id}' was updated.")
            return PlanWorkout.model_validate(rows[0])
        if isinstance(response_data, dict):
            return PlanWorkout.model_validate(response_data)
        raise RuntimeError("Supabase RPC did not return an updated plan workout row.")

    async def unlink_plan_workout_from_activity(
        self,
        *,
        user_id: str,
        workout_id: str,
        activity_id: str,
        expected_activity_updated_at: datetime | None,
    ) -> Activity:
        client = self._require_client()
        response = await (
            client.rpc(
                "unlink_plan_workout_at_activity_revision",
                {
                    "p_user_id": user_id,
                    "p_plan_workout_id": workout_id,
                    "p_activity_id": activity_id,
                    "p_expected_activity_updated_at": (
                        expected_activity_updated_at.isoformat()
                        if expected_activity_updated_at is not None
                        else None
                    ),
                },
            )
        ).execute()
        row = response.data
        if not row:
            raise RuntimeError("Supabase RPC did not return the unlinked activity row.")
        return Activity.model_validate(row)

    async def match_plan_workout_to_activity(
        self,
        *,
        user_id: str,
        workout_id: str,
        activity_id: str,
        completion_source: str,
        expected_activity_updated_at: datetime | None = None,
    ) -> PlanWorkout:
        client = self._require_client()
        rpc = "match_plan_workout_to_activity"
        params = {
            "p_user_id": user_id,
            "p_plan_workout_id": workout_id,
            "p_activity_id": activity_id,
            "p_completion_source": completion_source,
        }
        if expected_activity_updated_at is not None:
            rpc = "match_plan_workout_at_activity_revision"
            params["p_expected_activity_updated_at"] = expected_activity_updated_at.isoformat()
        response = await client.rpc(rpc, params).execute()
        return self._plan_workout_from_rpc_response(response.data, workout_id)

    async def resolve_plan_workout_atomic(
        self,
        *,
        user_id: str,
        workout_id: str,
        outcome: str,
        activity_id: str | None,
        source: str,
    ) -> PlanWorkout:
        client = self._require_client()
        response = await (
            client.rpc(
                "resolve_plan_workout",
                {
                    "p_user_id": user_id,
                    "p_plan_workout_id": workout_id,
                    "p_outcome": outcome,
                    "p_activity_id": activity_id,
                    "p_source": source,
                },
            )
        ).execute()
        return self._plan_workout_from_rpc_response(response.data, workout_id)

    async def list_plan_workouts_between(
        self, user_id: str, *, start: date, end: date, plan_id: str | None = None
    ) -> list[PlanWorkout]:
        """Read one plan's workouts, or include history when no plan is specified."""
        client = self._require_client()
        query = client.table("plan_workouts").select("*").eq("user_id", user_id)
        if plan_id is not None:
            query = query.eq("plan_id", plan_id)
        response = await (
            query.gte("workout_date", start.isoformat())
            .lte("workout_date", end.isoformat())
            .order("workout_date")
        ).execute()
        return [PlanWorkout.model_validate(r) for r in (response.data or [])]

    # ── Chat (unchanged from original) ────────────────────────

    async def get_or_create_chat_thread(
        self, user_id: str, *, include_messages: bool = True
    ) -> ChatThread:
        client = self._require_client()
        response = await client.table("chat_threads").select("*").eq("user_id", user_id).execute()
        rows = response.data or []
        if rows:
            thread = self._parse_chat_thread(rows[0])
        else:
            payload = {
                "id": str(uuid4()),
                "user_id": user_id,
                "state": {},
                "created_at": datetime.now(UTC).isoformat(),
                "updated_at": datetime.now(UTC).isoformat(),
            }
            created = await client.table("chat_threads").insert(payload).execute()
            created_rows = created.data or []
            if not created_rows:
                raise RuntimeError("Supabase did not return the inserted chat thread row.")
            thread = self._parse_chat_thread(created_rows[0])
        if not include_messages:
            return thread
        messages = await self.list_chat_messages(thread.id)
        return thread.model_copy(update={"messages": messages})

    async def get_coach_data_changes(self, user_id: str) -> dict[str, Any]:
        """Bounded committed-change snapshot, acknowledged by this thread's successful replies."""
        thread = await self.get_chat_thread(user_id)
        response = await (
            self._require_client().rpc(
                "get_coach_data_changes",
                {"p_user_id": user_id, "p_thread_id": thread.id if thread else None},
            )
        ).execute()
        return response.data

    async def get_chat_thread(self, user_id: str) -> ChatThread | None:
        threads = await self.list_chat_threads(user_id)
        return threads[0] if threads else None

    async def list_chat_threads(self, user_id: str) -> list[ChatThread]:
        client = self._require_client()
        response = await (
            client.table("chat_threads")
            .select("*")
            .eq("user_id", user_id)
            .order("updated_at", desc=True)
            .order("id", desc=True)
            .execute()
        )
        return [self._parse_chat_thread(row) for row in (response.data or [])]

    async def update_chat_thread_state(self, thread_id: str, state: dict[str, Any]) -> ChatThread:
        client = self._require_client()
        response = (
            await client.table("chat_threads")
            .update({"state": state})
            .eq("id", thread_id)
            .execute()
        )
        rows = response.data or []
        if not rows:
            raise RuntimeError("Supabase did not return the updated chat thread row.")
        thread = self._parse_chat_thread(rows[0])
        messages = await self.list_chat_messages(thread.id)
        return thread.model_copy(update={"messages": messages})

    async def list_chat_messages(
        self,
        thread_id: str,
        *,
        limit: int = 50,
        before: tuple[datetime, str] | None = None,
    ) -> list[ChatMessage]:
        client = self._require_client()
        query = client.table("chat_messages").select("*").eq("thread_id", thread_id)
        if before is not None:
            created_at, message_id = before
            try:
                UUID(message_id)
            except ValueError as exc:
                raise ValueError("Invalid chat message cursor.") from exc
            timestamp = created_at.isoformat()
            query = query.or_(
                f"created_at.lt.{timestamp},and(created_at.eq.{timestamp},id.lt.{message_id})"
            )
        response = (
            await query.order("created_at", desc=True).order("id", desc=True).limit(limit).execute()
        )
        rows = response.data or []
        return list(reversed([self._parse_chat_message(row) for row in rows]))

    # Keyword-only query filters mirror the parameterized chat_messages columns
    # so callers compose scoped, paginated reads without constructing raw SQL.
    async def list_chat_messages_for_search(  # noqa: PLR0913
        self,
        *,
        user_id: str,
        thread_ids: list[str],
        role: str | None = None,
        date_bounds: tuple[datetime | None, datetime | None] = (None, None),
        before_cursor: tuple[datetime, str] | None = None,
        limit: int = 200,
    ) -> list[ChatMessage]:
        """Return newest-first chat messages strictly scoped to ``user_id`` and ``thread_ids``."""
        if not thread_ids:
            return []
        client = self._require_client()
        query = client.table("chat_messages").select("*").eq("user_id", user_id)
        if len(thread_ids) == 1:
            query = query.eq("thread_id", thread_ids[0])
        else:
            query = query.in_("thread_id", thread_ids)
        if role is not None:
            query = query.eq("role", role)
        after_at, before_at = date_bounds
        if after_at is not None:
            query = query.gte("created_at", after_at.isoformat())
        if before_at is not None:
            query = query.lte("created_at", before_at.isoformat())
        if before_cursor is not None:
            created_at, message_id = before_cursor
            try:
                UUID(message_id)
            except ValueError as exc:
                raise ValueError("Invalid chat message cursor.") from exc
            timestamp = created_at.isoformat()
            query = query.or_(
                f"created_at.lt.{timestamp},and(created_at.eq.{timestamp},id.lt.{message_id})"
            )
        response = (
            await query.order("created_at", desc=True).order("id", desc=True).limit(limit).execute()
        )
        return [self._parse_chat_message(row) for row in (response.data or [])]

    async def list_user_chat_message_snapshot(
        self, thread_id: str, *, limit: int
    ) -> tuple[list[ChatMessage], int | None]:
        """Return up to ``limit`` user messages, oldest first, with the exact user-message count.

        Rows and count come from ONE PostgREST request, which PostgREST runs as a single SQL
        statement. Under READ COMMITTED a statement reads one snapshot, so a concurrently
        committed message is in both the rows and the count, or in neither. Legacy compaction
        provenance (#687) judges text uniqueness against that snapshot; paging with a cursor
        would let a message committed between page reads escape the check.
        """
        client = self._require_client()
        response = await (
            client.table("chat_messages")
            .select("*", count=CountMethod.exact)
            .eq("thread_id", thread_id)
            .eq("role", "user")
            .order("created_at")
            .order("id")
            .limit(limit)
        ).execute()
        rows = response.data or []
        return [self._parse_chat_message(row) for row in rows], response.count

    # Keyword-only arguments mirror the chat_messages columns one-to-one, the same
    # persistence-contract reasoning as the OAuth repo payload builders.
    async def create_chat_message(  # noqa: PLR0913
        self,
        *,
        thread_id: str,
        user_id: str,
        role: str,
        parts: list[MessagePart],
        metadata: dict[str, Any] | None = None,
        attachments: list[MessageAttachment] | None = None,
        message_id: str | None = None,
    ) -> ChatMessage:
        client = self._require_client()
        caller_supplied_id = message_id is not None
        message_id = message_id or str(uuid4())
        payload = {
            "id": message_id,
            "thread_id": thread_id,
            "user_id": user_id,
            "role": role,
            "parts": parts,
            "attachments": attachments or [],
            "metadata": metadata or {},
            "created_at": datetime.now(UTC).isoformat(),
        }
        query = client.table("chat_messages")
        response = (
            await query.upsert(payload, on_conflict="id", ignore_duplicates=True).execute()
            if caller_supplied_id
            else await query.insert(payload).execute()
        )
        rows = response.data or []
        if caller_supplied_id and not rows:
            existing = await (
                client.table("chat_messages")
                .select("*")
                .eq("id", message_id)
                .eq("user_id", user_id)
            ).execute()
            rows = existing.data or []
        if not rows:
            raise RuntimeError("Supabase did not return the inserted chat message row.")
        return self._parse_chat_message(rows[0])

    async def get_or_create_chat_model_state(
        self, *, thread_id: str, user_id: str
    ) -> ChatModelState:
        client = self._require_client()
        response = await (
            client.table("chat_model_states")
            .select("*")
            .eq("thread_id", thread_id)
            .eq("user_id", user_id)
        ).execute()
        rows = response.data or []
        if rows:
            return self._parse_chat_model_state(rows[0])
        now = datetime.now(UTC).isoformat()
        payload = {
            "thread_id": thread_id,
            "user_id": user_id,
            "items": [],
            "coaching_memory": [],
            "compaction_metadata": {},
            "schema_version": 1,
            "version": 0,
            "lease_id": None,
            "lease_expires_at": None,
            "created_at": now,
            "updated_at": now,
        }
        created = await (
            client.table("chat_model_states").upsert(
                payload, on_conflict="thread_id", ignore_duplicates=True
            )
        ).execute()
        created_rows = created.data or []
        if created_rows:
            return self._parse_chat_model_state(created_rows[0])
        concurrent = await (
            client.table("chat_model_states")
            .select("*")
            .eq("thread_id", thread_id)
            .eq("user_id", user_id)
        ).execute()
        concurrent_rows = concurrent.data or []
        if not concurrent_rows:
            raise RuntimeError("Supabase did not return the chat model state row.")
        return self._parse_chat_model_state(concurrent_rows[0])

    async def replace_chat_model_state(
        self,
        *,
        thread_id: str,
        user_id: str,
        replacement: ChatModelStateReplaceRequest,
    ) -> ChatModelState:
        client = self._require_client()
        payload = {
            "items": replacement.items,
            "coaching_memory": replacement.coaching_memory,
            "compaction_metadata": replacement.compaction_metadata,
            "version": replacement.expected_version + 1,
            "updated_at": datetime.now(UTC).isoformat(),
        }
        response = await (
            client.table("chat_model_states")
            .update(payload)
            .eq("thread_id", thread_id)
            .eq("user_id", user_id)
            .eq("version", replacement.expected_version)
            .eq("lease_id", replacement.lease_id)
            .gt("lease_expires_at", datetime.now(UTC).isoformat())
        ).execute()
        rows = response.data or []
        if not rows:
            raise ValueError("Chat model state lease or version conflict.")
        return self._parse_chat_model_state(rows[0])

    async def get_chat_turn_lease_status(
        self, *, thread_id: str, user_id: str
    ) -> ChatTurnLeaseStatus:
        async def _attempt() -> ChatTurnLeaseStatus:
            client = self._require_client()
            response = await (
                client.table("chat_model_states")
                .select("lease_id,lease_expires_at")
                .eq("thread_id", thread_id)
                .eq("user_id", user_id)
                .limit(1)
            ).execute()
            rows = response.data or []
            if not rows:
                return ChatTurnLeaseStatus(in_flight=False)

            lease_id = rows[0].get("lease_id")
            lease_expires_at = rows[0].get("lease_expires_at")
            if not isinstance(lease_id, str) or not isinstance(lease_expires_at, str):
                return ChatTurnLeaseStatus(in_flight=False)

            try:
                expires_at = datetime.fromisoformat(lease_expires_at.replace("Z", "+00:00"))
            except ValueError:
                return ChatTurnLeaseStatus(in_flight=False)
            if expires_at.tzinfo is None or expires_at <= datetime.now(UTC):
                return ChatTurnLeaseStatus(in_flight=False)
            # Correlate transcript receipts without exposing the lease owner ID.
            # Keep the fingerprint format in sync with the chat orchestrator.
            return ChatTurnLeaseStatus(
                in_flight=True,
                expires_at=expires_at,
                turn_id=sha256(lease_id.encode("utf-8")).hexdigest(),
            )

        return await _with_schema_cache_retry(_attempt)

    async def renew_chat_turn_lease(
        self,
        *,
        thread_id: str,
        user_id: str,
        lease_id: str,
        ttl_seconds: int,
    ) -> ChatModelState:
        async def _attempt() -> ChatModelState:
            client = self._require_client()
            now = datetime.now(UTC)
            response = await (
                client.table("chat_model_states")
                .update(
                    {
                        "lease_expires_at": (now + timedelta(seconds=ttl_seconds)).isoformat(),
                        "updated_at": now.isoformat(),
                    }
                )
                .eq("thread_id", thread_id)
                .eq("user_id", user_id)
                .eq("lease_id", lease_id)
                .gt("lease_expires_at", now.isoformat())
            ).execute()
            rows = response.data or []
            if not rows:
                raise ValueError("Chat turn lease is no longer owned by this request.")
            return self._parse_chat_model_state(rows[0])

        return await _with_schema_cache_retry(_attempt)

    async def acquire_chat_turn_lease(
        self,
        *,
        thread_id: str,
        user_id: str,
        lease_id: str,
        ttl_seconds: int,
    ) -> ChatModelState:
        # The cache miss can hit the SELECT, the UPSERT, or the version-checked UPDATE;
        # all are safe to re-run, so retry the whole operation rather than one query.
        async def _attempt() -> ChatModelState:
            current = await self.get_or_create_chat_model_state(
                thread_id=thread_id, user_id=user_id
            )
            now = datetime.now(UTC)
            if (
                current.lease_id is not None
                and current.lease_expires_at is not None
                and current.lease_expires_at > now
            ):
                if current.lease_id == lease_id:
                    return current
                raise ValueError("A chat turn is already in progress.")
            client = self._require_client()
            response = await (
                client.table("chat_model_states")
                .update(
                    {
                        "lease_id": lease_id,
                        "lease_expires_at": (now + timedelta(seconds=ttl_seconds)).isoformat(),
                        "version": current.version + 1,
                        "updated_at": now.isoformat(),
                    }
                )
                .eq("thread_id", thread_id)
                .eq("user_id", user_id)
                .eq("version", current.version)
            ).execute()
            rows = response.data or []
            if not rows:
                raise ValueError("A chat turn is already in progress.")
            return self._parse_chat_model_state(rows[0])

        return await _with_schema_cache_retry(_attempt)

    async def release_chat_turn_lease(
        self, *, thread_id: str, user_id: str, lease_id: str
    ) -> ChatModelState:
        client = self._require_client()
        response = await (
            client.table("chat_model_states")
            .update(
                {
                    "lease_id": None,
                    "lease_expires_at": None,
                    "updated_at": datetime.now(UTC).isoformat(),
                }
            )
            .eq("thread_id", thread_id)
            .eq("user_id", user_id)
            .eq("lease_id", lease_id)
        ).execute()
        rows = response.data or []
        if not rows:
            raise ValueError("Chat turn lease is no longer owned by this request.")
        return self._parse_chat_model_state(rows[0])

    # ── Internal helpers ──────────────────────────────────────

    def _build_client(self) -> SupabaseAsyncClient | None:
        # The constructor is synchronous; ``acreate_client`` only wraps it in a coroutine,
        # so the repository can still be built at import time (the #484 pattern).
        if not settings.supabase_url or not settings.supabase_service_role_key:
            return None
        return SupabaseAsyncClient(settings.supabase_url, settings.supabase_service_role_key)

    def _require_client(self) -> Any:
        if self._client is None:
            raise RepositoryNotConfiguredError(
                "Supabase is not configured. Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY."
            )
        return self._client

    @staticmethod
    def _parse_chat_thread(row: object) -> ChatThread:
        if not isinstance(row, dict):
            raise TypeError("Supabase chat thread rows must be objects.")
        return ChatThread.model_validate(row)

    @staticmethod
    def _parse_chat_message(row: object) -> ChatMessage:
        if not isinstance(row, dict):
            raise TypeError("Supabase chat message rows must be objects.")
        return ChatMessage.model_validate(row)

    @staticmethod
    def _parse_chat_model_state(row: object) -> ChatModelState:
        if not isinstance(row, dict):
            raise TypeError("Supabase chat model state rows must be objects.")
        return ChatModelState.model_validate(row)
