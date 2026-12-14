from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

# The Strava integration permits display in calendar/profile, not AI processing or derivatives.
AI_EXCLUDED_ACTIVITY_SOURCES = frozenset({"strava_sync"})


class ActivityLoadInput(BaseModel):
    """Compact, validated input for daily load aggregation."""

    id: UUID
    activity_date: date
    tss: float | None = Field(default=None, allow_inf_nan=False)


class Activity(BaseModel):
    id: str | None = None
    user_id: str
    sport: str
    activity_date: date
    started_at: datetime | None = None

    duration_seconds: int | None = None
    distance_meters: float | None = None
    elevation_gain_meters: float | None = None
    avg_hr_bpm: int | None = None
    max_hr_bpm: int | None = None
    avg_power_watts: int | None = None
    normalized_power_watts: int | None = None
    avg_pace_sec_per_km: int | None = None
    avg_cadence_rpm: int | None = None

    tss: float | None = None
    intensity_factor: float | None = None
    zone_distribution: dict[str, float] | None = None

    rpe: int | None = None
    athlete_notes: str | None = None
    fatigue_notes: str | None = None
    fueling_notes: str | None = None

    source: str = "manual"
    source_file_key: str | None = None
    raw_extraction: dict[str, Any] | None = None
    summary_schema_version: int = 1
    activity_summary: dict[str, Any] = Field(default_factory=dict)

    planned_workout_id: str | None = None

    # Projection metadata owned by the materialization RPCs (see the activity materialization
    # design doc). Read-only here: `_activity_payload` never writes them, so a plain update
    # cannot clobber them.
    source_count: int = 1
    field_provenance: dict[str, Any] = Field(default_factory=dict)
    presentation_state: Literal["active", "superseded"] = "active"
    superseded_by_activity_id: str | None = None
    materialized_at: datetime | None = None

    created_at: datetime | None = None
    updated_at: datetime | None = None

    @property
    def declared_sport(self) -> str | None:
        """The source discipline, before it was folded into a training bucket."""
        raw = self.raw_extraction or {}
        intervals = raw.get("intervals_summary")
        session = self.activity_summary.get("session")
        for value in (
            raw.get("declared_sport"),
            intervals.get("type") if isinstance(intervals, dict) else None,
            session.get("declared_sport") if isinstance(session, dict) else None,
        ):
            if isinstance(value, str) and value.strip():
                return value
        return None


ActivitySourceProvider = Literal[
    "garmin", "intervals", "strava", "wahoo", "coros", "polar", "suunto", "athlete", "unknown"
]
ActivityIngestFormat = Literal[
    "athlete_override",
    "fit",
    "tcx",
    "gpx",
    "intervals_api",
    "strava_api",
    "text",
    "screenshot",
    "manual",
]


class ActivitySource(BaseModel):
    """One ingested input behind an activity (`activity_sources` row).

    Evidence fields are immutable in the database; only `activity_id` and `retired_at` move.
    """

    id: str
    user_id: str
    activity_id: str
    origin_activity_id: str
    provider: ActivitySourceProvider
    ingest_format: ActivityIngestFormat
    external_id: str | None = None
    object_key: str | None = None
    content_hash: str | None = None
    payload_fingerprint: str | None = None
    fields: dict[str, Any] = Field(default_factory=dict)
    raw_extraction: dict[str, Any] | None = None
    recorded_at: datetime | None = None
    retired_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class PendingLoadRebuild(BaseModel):
    sport: str | None
    pending_from: date
    generation: UUID


class DailyLoadSnapshot(BaseModel):
    id: str | None = None
    user_id: str
    snapshot_date: date
    sport: str | None = None  # None = aggregate

    daily_tss: float = 0
    ctl: float = 0
    atl: float = 0
    tsb: float = 0


GoalType = Literal["event", "mountain", "improvement", "maintenance", "secondary"]

# Compatibility aliases are accepted at the backend boundary, then persisted canonically.
GOAL_TYPE_ALIASES: dict[str, GoalType] = {"race": "event"}


class _GoalPayloadFields(BaseModel):
    goal_type: GoalType | None = None
    sport: str | None = None
    title: str | None = None
    description: str | None = None
    target_date: date | None = None

    target_ctl: float | None = None
    target_metric_name: str | None = None
    target_metric_value: float | None = None

    course_distance_meters: float | None = None
    course_elevation_gain_meters: float | None = None
    course_avg_grade_pct: float | None = None
    course_max_grade_pct: float | None = None
    course_profile: dict[str, Any] | None = None
    course_profile_notes: str | None = None

    improvement_metric: str | None = None
    improvement_target_value: float | None = None
    improvement_baseline_value: float | None = None

    priority: int | None = None
    status: str | None = None

    @field_validator("goal_type", mode="before")
    @classmethod
    def normalize_goal_type_alias(cls, value: object) -> object:
        if isinstance(value, str):
            return GOAL_TYPE_ALIASES.get(value, value)
        return value


class GoalCreatePayload(_GoalPayloadFields):
    """Strict fields accepted when creating a goal."""

    goal_type: GoalType
    title: str


class GoalUpdatePayload(_GoalPayloadFields):
    """Partial goal fields; explicit null values remain distinguishable from omissions."""


class Goal(BaseModel):
    id: str | None = None
    user_id: str

    goal_type: GoalType
    sport: str | None = None
    title: str
    description: str | None = None
    target_date: date | None = None

    target_ctl: float | None = None
    target_metric_name: str | None = None
    target_metric_value: float | None = None

    # Course / terrain spec
    course_distance_meters: float | None = None
    course_elevation_gain_meters: float | None = None
    course_avg_grade_pct: float | None = None
    course_max_grade_pct: float | None = None
    course_profile: dict[str, Any] | None = None

    # Improvement goal spec
    improvement_metric: str | None = None
    improvement_target_value: float | None = None
    improvement_baseline_value: float | None = None

    priority: int = 1
    status: str = "active"

    created_at: datetime | None = None
    updated_at: datetime | None = None


class TrainingPlan(BaseModel):
    id: str | None = None
    user_id: str

    title: str
    plan_type: str  # full_cycle | mesocycle | weekly | adjustment
    status: str = "active"

    start_date: date
    end_date: date
    target_goal_id: str | None = None

    phases: list[dict[str, Any]] = Field(default_factory=list)
    generation_context: dict[str, Any] | None = None
    weekly_tss_target: float | None = None
    weekly_hours_target: float | None = None

    created_at: datetime | None = None
    updated_at: datetime | None = None


class PlanLoadPrescription(BaseModel):
    """Only the planned-workout fields used by the CTL projection."""

    workout_date: date
    sport: str
    workout_type: str
    target_tss: float | None
    status: str
    actual_activity_id: str | None
    completion_source: Literal["auto_matched", "athlete_confirmed", "coach_confirmed"] | None = None


class PlanWorkout(BaseModel):
    id: str | None = None
    plan_id: str
    user_id: str

    workout_date: date
    day_of_week: int
    week_number: int
    phase_name: str | None = None

    sport: str
    title: str
    description: str | None = None
    workout_type: str

    target_duration_minutes: int | None = None
    target_distance_meters: float | None = None
    target_tss: float | None = None
    target_intensity_factor: float | None = None
    zone_targets: dict[str, float] | None = None
    intervals: list[dict[str, Any]] | None = None

    status: str = "scheduled"
    actual_activity_id: str | None = None
    completion_source: Literal["auto_matched", "athlete_confirmed", "coach_confirmed"] | None = None

    created_at: datetime | None = None
    updated_at: datetime | None = None
