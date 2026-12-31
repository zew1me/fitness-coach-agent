"""GPX, FIT, and TCX file parsing to structured activity data."""

from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, date, datetime, timedelta
from functools import cache
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from backend.engine.course_profile import (
    CourseProfile,
    build_course_points,
    summarize_course,
    summarize_course_with_totals,
)
from backend.engine.hrv import HRVSummary, summarize_hrv
from backend.engine.sport import (
    UNKNOWN_SPORT,
    SportConfidence,
    SportResolution,
    SportSource,
    canonical_sport,
    fit_sport_name,
    fit_sub_sport_name,
    is_ambiguous_fit_sport,
    is_unspecified_sport,
    resolve_sport,
    resolve_sport_with_provenance,
)
from backend.engine.tss import normalized_power_from_records

if TYPE_CHECKING:
    from backend.models.training import PlanWorkout

CYCLING_INFERRED_PACE_SEC_KM = 180
MIN_RR_INTERVAL_MS = 300
MAX_RR_INTERVAL_MS = 2000
SECONDS_TO_MS_THRESHOLD = 10

# Upper bounds on FIT laps and strength sets persisted into JSON `raw_extraction`
# payloads so extreme multi-hundred-lap/set files stay compact in Postgres and
# coach tool responses. Interval summaries are always computed across all laps
# before truncation.
MAX_SERIALIZED_FIT_LAPS = 100
MAX_SERIALIZED_FIT_SETS = 100
# FIT `set.category` / `set.category_subtype` are arrays (up to 127 uint16 slots each).
# Real devices write one or two; capping keeps one malformed set from bloating a payload.
MAX_SERIALIZED_FIT_SET_EXERCISES = 8

_FIT_INTENSITY_NAMES: dict[int, str] = {
    0: "active",
    1: "rest",
    2: "warmup",
    3: "cooldown",
    4: "recovery",
    5: "interval",
    6: "other",
}
_FIT_LAP_TRIGGER_NAMES: dict[int, str] = {
    0: "manual",
    1: "time",
    2: "distance",
    3: "position_start",
    4: "position_lap",
    5: "position_waypoint",
    6: "position_marked",
    7: "session_end",
    8: "fitness_equipment",
}
_FIT_SET_TYPE_NAMES: dict[int, str] = {
    0: "rest",
    1: "active",
}
_FIT_BASE_UNIT_NAMES: dict[int, str] = {
    0: "other",
    1: "kilogram",
    2: "pound",
}
# FIT `exercise_category` IDs from Garmin's official FIT SDK profile (extends
# fitparse 1.2.0, which stops at 32=`run`). Excludes 65534 (`unknown`).
_GARMIN_EXERCISE_CATEGORY_NAMES_BY_ID: dict[int, str] = {
    0: "bench_press",
    1: "calf_raise",
    2: "cardio",
    3: "carry",
    4: "chop",
    5: "core",
    6: "crunch",
    7: "curl",
    8: "deadlift",
    9: "flye",
    10: "hip_raise",
    11: "hip_stability",
    12: "hip_swing",
    13: "hyperextension",
    14: "lateral_raise",
    15: "leg_curl",
    16: "leg_raise",
    17: "lunge",
    18: "olympic_lift",
    19: "plank",
    20: "plyo",
    21: "pull_up",
    22: "push_up",
    23: "row",
    24: "shoulder_press",
    25: "shoulder_stability",
    26: "shrug",
    27: "sit_up",
    28: "squat",
    29: "total_body",
    30: "triceps_extension",
    31: "warm_up",
    32: "run",
    33: "bike",
    34: "cardio_sensors",
    35: "move",
    36: "pose",
    37: "banded_exercises",
    38: "battle_rope",
    39: "elliptical",
    40: "floor_climb",
    41: "indoor_bike",
    42: "indoor_row",
    43: "ladder",
    44: "sandbag",
    45: "sled",
    46: "sledge_hammer",
    47: "stair_stepper",
    49: "suspension",
    50: "tire",
    52: "run_indoor",
    53: "bike_outdoor",
}
_FIT_MESSAGE_INDEX_MASK = 0x0FFF
_FIT_MESSAGE_INDEX_INVALID = 0xFFFF
_SPECIFIC_WORKOUT_INTENSITIES = frozenset({"warmup", "rest", "recovery", "cooldown", "interval"})
# FIT `weight` uses uint16 scaled by 16 with 65534 (0xFFFE) as a "calculating"
# sentinel. fitparse divides raw 65534 by 16 into 4095.875 instead of filtering it.
_FIT_WEIGHT_CALCULATING_RAW = 65534
_FIT_WEIGHT_CALCULATING_KG = _FIT_WEIGHT_CALCULATING_RAW / 16
_FIT_EXERCISE_UNKNOWN_MIN = 65534
_IGNORED_FIT_LABELS = frozenset({"", "invalid", "unknown"})
_IGNORED_FIT_SPORTS = frozenset({"", "all", "invalid", "unknown"})
_MIN_INTERVAL_LAPS = 2
_MIN_WORK_POWER_SPREAD_LAPS = 2
_MIN_STRENGTH_SETS_WITH_REPS = 2
_FIT_REPETITIONS_INVALID = 0xFFFF  # Repetition count is a FIT uint16.


@dataclass(frozen=True)
class FitLap:
    """Structured summary of one FIT ``lap`` message."""

    lap_index: int
    start_time: str | None = None
    elapsed_duration_seconds: float | None = None
    moving_duration_seconds: float | None = None
    distance_meters: float | None = None
    elevation_gain_meters: float | None = None
    avg_hr_bpm: int | None = None
    max_hr_bpm: int | None = None
    avg_power_watts: int | None = None
    normalized_power_watts: int | None = None
    avg_cadence_rpm: int | None = None
    intensity: str | None = None
    lap_trigger: str | None = None
    sport: str | None = None
    sub_sport: str | None = None
    wkt_step_index: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {key: value for key, value in asdict(self).items() if value is not None}


@dataclass(frozen=True)
class FitSet:
    """Structured summary of one FIT strength ``set`` message."""

    set_index: int
    set_type: str | None = None
    repetitions: int | None = None
    weight_kg: float | None = None
    weight_display_unit: str | None = None
    duration_seconds: float | None = None
    # Slot-aligned (category, subtype) pairs, so a superset keeps each exercise intact.
    exercises: list[dict[str, Any]] | None = None
    exercises_total_count: int | None = None
    start_time: str | None = None
    wkt_step_index: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {key: value for key, value in asdict(self).items() if value is not None}


class SportCandidate(TypedDict):
    """An upload-time hint, never authority to assign a sport or complete a workout."""

    sport: Literal["strength"]
    reason: Literal["sets", "planned_strength"]


def planned_fit_sport_candidate(
    activity_date: date, workouts: Iterable[PlanWorkout]
) -> SportCandidate | None:
    """Suggest strength for a dated ambiguous FIT; caller supplies the athlete's active plan.

    Only consult the plan if the file did not already provide a sets candidate. Unlike
    plan matching, the date must agree exactly: this is a hint, not a match.
    """
    if any(
        workout.workout_date == activity_date
        and workout.workout_type == "strength"
        and workout.status == "scheduled"
        and workout.actual_activity_id is None
        for workout in workouts
    ):
        return {"sport": "strength", "reason": "planned_strength"}
    return None


@dataclass
class ParsedActivity:
    """Structured activity data extracted from a workout activity file."""

    sport: str
    activity_date: date
    started_at: datetime | None = None
    duration_seconds: int | None = None
    elapsed_duration_seconds: int | None = None
    moving_duration_seconds: int | None = None
    distance_meters: float | None = None
    elevation_gain_meters: float | None = None
    avg_hr_bpm: int | None = None
    avg_hr_source: Literal["fit_session", "fit_1hz_records"] | None = None
    max_hr_bpm: int | None = None
    avg_power_watts: int | None = None
    avg_cadence_rpm: int | None = None
    power_stream: list[int] | None = None
    normalized_power_watts: int | None = None
    normalized_power_source: str | None = None
    fit_session_count: int = 0
    rr_intervals_ms: list[int] | None = None
    hrv_summary: HRVSummary | None = None
    utc_offset_seconds: int | None = None
    # Keep the file's own classification alongside the chosen endurance bucket.
    declared_sport: str | None = None
    sub_sport: str | None = None
    device_profile_name: str | None = None
    # Per-lap splits, strength sets, and multi-lap interval summary (FIT recordings).
    laps: list[FitLap] | None = None
    sets: list[FitSet] | None = None
    interval_summary: dict[str, Any] | None = None
    sport_source: SportSource = "unknown"
    sport_confidence: SportConfidence = "low"
    sport_candidates: tuple[SportCandidate, ...] = ()


@dataclass
class ParsedCourse:
    """A planned route, not something the athlete has done.

    Course files carry no time signal, so there is no duration, no heart rate, and
    nothing to score. They exist so the coach can advise on pacing and preparation —
    they must never be persisted as a completed activity.
    """

    sport: str
    profile: CourseProfile
    name: str | None = None


def _declared_type_resolution(sport: str, declaration: str | None) -> SportResolution:
    return SportResolution(
        sport, "unknown" if is_unspecified_sport(declaration) else "declared_type"
    )


@dataclass
class _GpxSummary:
    total_distance: float = 0.0
    total_elevation_gain: float = 0.0
    hr_values: list[int] = dataclass_field(default_factory=list)
    power_values: list[int] = dataclass_field(default_factory=list)
    cadence_values: list[int] = dataclass_field(default_factory=list)
    rr_intervals: list[int] = dataclass_field(default_factory=list)
    start_time: datetime | None = None
    end_time: datetime | None = None
    # First recognized `<type>` from a <trk> or <rte>, before bucketing.
    declared_sport: str | None = None
    name: str | None = None
    # Counted so route fallback can tell "no track" from "a track with one point";
    # `total_distance == 0` cannot, and would double-count a file carrying both.
    point_count: int = 0
    # (distance_from_previous_point, elevation) per point, for course grade math.
    segments: list[tuple[float, float | None]] = dataclass_field(default_factory=list)

    @property
    def duration(self) -> int | None:
        if self.start_time is None or self.end_time is None:
            return None
        return int((self.end_time - self.start_time).total_seconds())

    @property
    def is_course(self) -> bool:
        """A GPX that describes no elapsed time is a route, not a recording.

        GPX has no course/activity marker of its own, so time is the only evidence
        the format offers — but the test has to be *elapsed* time, not the mere
        presence of a ``<time>`` element. Planning tools write synthetic timestamps:
        one on the first point, or the same instant on every point. Testing for
        absence-of-any-timestamp let those through as activities with a fabricated
        sport, no duration, and a real chance of satisfying a planned workout.

        A recording always spans a positive interval. A course never does, however
        many timestamps someone stamped on it. An empty or waypoint-only file has no
        interval either, and reporting it as a zero-distance course beats writing a
        phantom workout dated today.
        """
        return not self.duration

    @property
    def sport_resolution(self) -> SportResolution:
        declared_bucket = canonical_sport(self.declared_sport)
        if declared_bucket is not None:
            return _declared_type_resolution(declared_bucket, self.declared_sport)
        if self.duration and self.total_distance > 0:
            pace_sec_km = self.duration / (self.total_distance / 1000)
            sport = "cycling" if pace_sec_km < CYCLING_INFERRED_PACE_SEC_KM else "running"
            return SportResolution(sport, "pace")
        # Pace inference needs time, and a course has none. Saying "running" here —
        # as this did — labelled every uploaded ride a run.
        return SportResolution(UNKNOWN_SPORT, "unknown")


def parse_gpx(file_path: str | Path) -> ParsedActivity | ParsedCourse:
    """Parse a GPX file into a recorded activity, or a course if it has no timestamps."""
    import gpxpy

    with Path(file_path).open() as f:
        gpx = gpxpy.parse(f)

    summary = _extract_gpx_summary(gpx)
    resolution = summary.sport_resolution
    if summary.is_course:
        return ParsedCourse(
            sport=resolution.sport,
            profile=summarize_course(build_course_points(summary.segments)),
            name=summary.name,
        )

    duration = summary.duration
    activity_date = summary.start_time.date() if summary.start_time else date.today()
    hr_values = summary.hr_values
    power_values = summary.power_values
    cadence_values = summary.cadence_values
    rr_intervals = summary.rr_intervals

    return ParsedActivity(
        sport=resolution.sport,
        activity_date=activity_date,
        started_at=summary.start_time,
        duration_seconds=duration,
        # GPX's only duration signal is the timestamp span between first/last
        # point, i.e. wall-clock time including any gaps — treat it as elapsed,
        # not moving time.
        elapsed_duration_seconds=duration,
        distance_meters=round(summary.total_distance, 1) if summary.total_distance > 0 else None,
        elevation_gain_meters=round(summary.total_elevation_gain, 1)
        if summary.total_elevation_gain > 0
        else None,
        avg_hr_bpm=round(sum(hr_values) / len(hr_values)) if hr_values else None,
        max_hr_bpm=max(hr_values) if hr_values else None,
        avg_power_watts=round(sum(power_values) / len(power_values)) if power_values else None,
        avg_cadence_rpm=round(sum(cadence_values) / len(cadence_values))
        if cadence_values
        else None,
        power_stream=power_values if power_values else None,
        rr_intervals_ms=rr_intervals if rr_intervals else None,
        hrv_summary=summarize_hrv(rr_intervals) if rr_intervals else None,
        declared_sport=summary.declared_sport,
        sport_source=resolution.source,
        sport_confidence=resolution.confidence,
    )


def _extract_gpx_summary(gpx: Any) -> _GpxSummary:
    summary = _GpxSummary()
    for track in gpx.tracks:
        _absorb_gpx_container_metadata(summary, track)
        for segment in track.segments:
            _accumulate_gpx_segment(summary, segment.points)

    # <rte>/<rtept> is how Garmin Course and RideWithGPS exports commonly describe a
    # route, and walking only <trk> reported those as zero distance and zero
    # vertical. Fall back rather than add: a Garmin course can carry a track *and* a
    # redundant route, and summing both would double every number.
    # Decide once, before the loop. Re-reading `point_count` inside it made the first
    # route disable every route after it, so a course split across several <rte>
    # elements — which is how RideWithGPS and Garmin often export one — reported only
    # its first leg.
    has_track_points = summary.point_count > 0
    for route in gpx.routes:
        _absorb_gpx_container_metadata(summary, route)
        if not has_track_points:
            _accumulate_gpx_segment(summary, route.points)

    return summary


def _absorb_gpx_container_metadata(summary: _GpxSummary, container: Any) -> None:
    """Keep the first recognized sport and the first name from a <trk> or <rte>.

    Read from routes even when their points are skipped: a track with no <type>
    sitting beside a route that has one should still resolve.
    """
    if summary.declared_sport is None:
        declared = getattr(container, "type", None)
        if isinstance(declared, str) and canonical_sport(declared) is not None:
            summary.declared_sport = declared
    if summary.name is None:
        name = getattr(container, "name", None)
        summary.name = str(name) if name else None


def _accumulate_gpx_segment(summary: _GpxSummary, points: list[Any]) -> None:
    if not points:
        return

    if summary.start_time is None and points[0].time:
        summary.start_time = points[0].time
    if points[-1].time:
        summary.end_time = points[-1].time

    summary.point_count += len(points)

    for index, point in enumerate(points):
        segment_distance = 0.0
        if index > 0:
            segment_distance = _accumulate_gpx_point_distance(summary, point, points[index - 1])
        summary.segments.append((segment_distance, point.elevation))
        for ext in point.extensions or []:
            _extract_gpx_extension(
                ext,
                summary.hr_values,
                summary.power_values,
                summary.cadence_values,
                summary.rr_intervals,
            )


def _accumulate_gpx_point_distance(summary: _GpxSummary, point: Any, previous_point: Any) -> float:
    """Add one point-to-point step to the running totals, returning its distance."""
    step = point.distance_2d(previous_point) or 0
    summary.total_distance += step
    ele_diff = (point.elevation or 0) - (previous_point.elevation or 0)
    if ele_diff > 0:
        summary.total_elevation_gain += ele_diff
    return step


def _extract_gpx_extension(
    ext: Any,
    hr_values: list[int],
    power_values: list[int],
    cadence_values: list[int],
    rr_intervals: list[int],
) -> None:
    """Extract HR, power, cadence, and RR intervals from GPX extension elements."""
    tag = _local_name(ext.tag)

    if tag == "TrackPointExtension":
        _extract_gpx_trackpoint_extension(ext, hr_values, cadence_values, rr_intervals)
        return

    _extract_gpx_simple_extension(tag, ext.text, hr_values, power_values, rr_intervals)

    for child in ext:
        _extract_gpx_extension(child, hr_values, power_values, cadence_values, rr_intervals)


def _extract_gpx_trackpoint_extension(
    ext: Any,
    hr_values: list[int],
    cadence_values: list[int],
    rr_intervals: list[int],
) -> None:
    for child in ext:
        child_tag = _local_name(child.tag)
        if child_tag == "hr" and child.text:
            hr_values.append(int(child.text))
        elif child_tag == "cad" and child.text:
            cadence_values.append(int(child.text))
        elif _is_rr_tag(child_tag) and child.text:
            _append_rr_interval(rr_intervals, child.text)


def _extract_gpx_simple_extension(
    tag: str,
    text: str | None,
    hr_values: list[int],
    power_values: list[int],
    rr_intervals: list[int],
) -> None:
    if tag == "power" and text:
        power_values.append(int(text))
    elif tag == "hr" and text:
        hr_values.append(int(text))
    elif _is_rr_tag(tag) and text:
        _append_rr_interval(rr_intervals, text)


@dataclass(frozen=True)
class _FitSessionWindow:
    """Boundaries and sport of one FIT ``session`` for lap attribution."""

    start_time: datetime | None = None
    elapsed_seconds: float | None = None
    first_lap_index: int | None = None
    num_laps: int | None = None
    sport: str | None = None


@dataclass
class _FitSessionSummary:
    # Raw `session.sport`, kept verbatim until `resolved_sport` collapses it below.
    sport: str = "general"
    sub_sport: str | None = None
    device_profile_name: str | None = None
    start_time: datetime | None = None
    elapsed_total: float = 0.0
    timer_total: float = 0.0
    have_elapsed: bool = False
    have_timer: bool = False
    distance: float | None = None
    elevation_gain: float | None = None
    avg_hr: int | None = None
    max_hr: int | None = None
    avg_power: int | None = None
    normalized_power: int | None = None
    avg_cadence: int | None = None
    sessions: list[_FitSessionWindow] = dataclass_field(default_factory=list)

    @property
    def declared_sport(self) -> str:
        # fitparse 1.2.0 emits newer sport enums as numbers; restore their official names.
        return fit_sport_name(self.sport) or UNKNOWN_SPORT

    @property
    def sport_resolution(self) -> SportResolution:
        return resolve_sport_with_provenance(self.sport, self.sub_sport)

    def set_start_time(self, value: Any) -> None:
        if isinstance(value, datetime) and (self.start_time is None or value < self.start_time):
            self.start_time = value

    def add_elapsed_time(self, value: Any) -> None:
        self.elapsed_total += float(value)
        self.have_elapsed = True

    def add_timer_time(self, value: Any) -> None:
        self.timer_total += float(value)
        self.have_timer = True

    def add_distance(self, value: Any) -> None:
        self.distance = (self.distance or 0.0) + float(value)

    def add_elevation_gain(self, value: Any) -> None:
        self.elevation_gain = (self.elevation_gain or 0.0) + float(value)

    def set_avg_hr(self, value: Any) -> None:
        self.avg_hr = int(value)

    def set_max_hr(self, value: Any) -> None:
        self.max_hr = int(value)

    def set_avg_power(self, value: Any) -> None:
        self.avg_power = int(value)

    def set_normalized_power(self, value: Any) -> None:
        self.normalized_power = _fit_int(value)

    def set_avg_cadence(self, value: Any) -> None:
        self.avg_cadence = int(value)


_FitFieldApplier = Callable[[_FitSessionSummary, Any], None]

_FIT_SESSION_FIELD_APPLIERS: dict[str, _FitFieldApplier] = {
    "start_time": _FitSessionSummary.set_start_time,
    "total_elapsed_time": _FitSessionSummary.add_elapsed_time,
    "total_timer_time": _FitSessionSummary.add_timer_time,
    "total_distance": _FitSessionSummary.add_distance,
    "total_ascent": _FitSessionSummary.add_elevation_gain,
    "avg_heart_rate": _FitSessionSummary.set_avg_hr,
    "max_heart_rate": _FitSessionSummary.set_max_hr,
    "avg_power": _FitSessionSummary.set_avg_power,
    "normalized_power": _FitSessionSummary.set_normalized_power,
    "avg_cadence": _FitSessionSummary.set_avg_cadence,
}


def _extract_fit_session_summary(fit: Any) -> _FitSessionSummary:
    summary = _FitSessionSummary()

    # A FIT file can contain multiple `session` messages (multi-sport/"brick"
    # workouts). Sum durations across all of them rather than overwriting, so
    # a trailing short session doesn't silently replace the real total.
    for record in fit.get_messages("session"):
        fields = {field.name: field.value for field in record.fields if field.value is not None}
        session_start = fields.get("start_time")
        session_elapsed = _fit_float(fields.get("total_elapsed_time"), digits=3)
        if session_elapsed is None:
            session_elapsed = _fit_float(fields.get("total_timer_time"), digits=3)
        summary.sessions.append(
            _FitSessionWindow(
                start_time=_as_naive_utc(session_start)
                if isinstance(session_start, datetime)
                else None,
                elapsed_seconds=session_elapsed,
                first_lap_index=_fit_int(fields.get("first_lap_index")),
                num_laps=_fit_int(fields.get("num_laps")),
                sport=fit_sport_name(fields.get("sport")),
            )
        )
        if "sport" in fields or len(summary.sessions) == 1:
            # Keep a lone sub_sport as evidence against a hint. Only a later session
            # with an explicit parent can replace the pair, so evidence never mixes.
            summary.sport = str(fields.get("sport", UNKNOWN_SPORT)).lower()
            summary.sub_sport = fit_sub_sport_name(fields.get("sub_sport"))
        for name, value in fields.items():
            if name in {"sport", "sub_sport"}:
                continue
            applier = _FIT_SESSION_FIELD_APPLIERS.get(name)
            if applier is not None:
                applier(summary, value)

    return summary


_MIN_FIT_UTC_OFFSET_SECONDS = -12 * 60 * 60
_MAX_FIT_UTC_OFFSET_SECONDS = 14 * 60 * 60


def _as_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _extract_fit_utc_offset_seconds(fit: Any) -> int | None:
    for message in fit.get_messages("activity"):
        timestamps = {
            field.name: field.value
            for field in message.fields
            if field.name in {"local_timestamp", "timestamp"}
        }
        timestamp = timestamps.get("timestamp")
        local_timestamp = timestamps.get("local_timestamp")
        if not isinstance(timestamp, datetime) or not isinstance(local_timestamp, datetime):
            continue
        offset_minutes = round(
            (_as_naive_utc(local_timestamp) - _as_naive_utc(timestamp)).total_seconds() / 60
        )
        offset_seconds = offset_minutes * 60
        if _MIN_FIT_UTC_OFFSET_SECONDS <= offset_seconds <= _MAX_FIT_UTC_OFFSET_SECONDS:
            return offset_seconds
    return None


def _fit_field(message: Any, name: str) -> Any:
    for field in message.fields:
        if field.name == name and field.value is not None:
            return field.value
    return None


def _extract_fit_course(fit: Any) -> ParsedCourse | None:
    """Build a course from a FIT file's ``course`` message, or ``None`` if it has none.

    Unlike GPX, FIT says outright which it is: a course file carries a ``course``
    message (global message 31) and no ``session``. Its timestamps, where present,
    are synthetic, so absence-of-time is the wrong test here.
    """
    if any(True for _ in fit.get_messages("session")):
        # A recording that happens to embed the course it followed is still a
        # recording.
        return None

    course_messages = list(fit.get_messages("course"))
    # `file_id.type` is the file's own declaration of what it is and is the stronger
    # signal; the `course` message corroborates it. Keying on the message alone meant
    # a course file that omitted it was persisted as an activity dated today.
    declares_course = any(
        str(_fit_field(message, "type") or "").lower() == "course"
        for message in fit.get_messages("file_id")
    )
    if not course_messages and not declares_course:
        return None

    course = course_messages[0] if course_messages else None
    name = _fit_field(course, "name") if course else None
    sport = resolve_sport(_fit_field(course, "sport")) if course else UNKNOWN_SPORT

    # `lap` carries the authoritative totals. `record` is walked only for grades,
    # and a course without a usable record stream simply reports grades as None.
    distance: float | None = None
    elevation_gain: float | None = None
    for lap in fit.get_messages("lap"):
        lap_distance = _fit_field(lap, "total_distance")
        if lap_distance is not None:
            distance = (distance or 0.0) + float(lap_distance)
        lap_ascent = _fit_field(lap, "total_ascent")
        if lap_ascent is not None:
            elevation_gain = (elevation_gain or 0.0) + float(lap_ascent)

    return ParsedCourse(
        sport=sport,
        profile=summarize_course_with_totals(
            _fit_course_points(fit),
            distance_meters=distance,
            elevation_gain_meters=elevation_gain,
        ),
        name=str(name) if name else None,
    )


def _fit_course_points(fit: Any) -> list[Any]:
    """Course points from the record stream: cumulative distance plus altitude."""
    segments: list[tuple[float, float | None]] = []
    # None until the first record with a distance, which anchors the scale rather
    # than travelling. Starting at 0.0 charged the first record's whole cumulative
    # reading as a step, so a stream that opens part-way along the route invented
    # that much distance — the GPX and TCX paths both start their first point at zero.
    previous_distance: float | None = None
    for record in fit.get_messages("record"):
        distance = _fit_field(record, "distance")
        if distance is None:
            continue
        altitude = _fit_field(record, "enhanced_altitude")
        if altitude is None:
            altitude = _fit_field(record, "altitude")
        cumulative = float(distance)
        step = max(0.0, cumulative - previous_distance) if previous_distance is not None else 0.0
        segments.append((step, float(altitude) if altitude is not None else None))
        previous_distance = cumulative
    return build_course_points(segments)


def _fit_power_records(fit: Any) -> Iterator[tuple[datetime, int]]:
    for record in fit.get_messages("record"):
        timestamp = _fit_field(record, "timestamp")
        watts = _fit_int(_fit_field(record, "power"))
        if isinstance(timestamp, datetime) and watts is not None and watts >= 0:
            yield _as_naive_utc(timestamp), watts


def _fit_normalized_power(
    fit: Any, session: _FitSessionSummary, duration_seconds: int | None
) -> tuple[int | None, str | None]:
    if len(session.sessions) != 1 or session.sport_resolution.sport != "cycling":
        return None, None
    if session.normalized_power is not None and session.normalized_power > 0:
        return session.normalized_power, "fit_session"
    if duration_seconds and (
        watts := normalized_power_from_records(_fit_power_records(fit), duration_seconds)
    ):
        return watts, "fit_1hz_records"
    return None, None


_FIT_INVALID_HR = 255  # FIT's uint8 sentinel, not a measured heart rate.
_MIN_FIT_RECORD_HR_COVERAGE = 0.9


def _fit_record_average_hr(
    fit: Any,
    duration_seconds: int,
    *,
    start_time: datetime,
    end_time: datetime,
) -> int | None:
    """Use dense recorded HR within the session window; do not fill gaps."""
    last_timestamp: datetime | None = None
    previous: tuple[datetime, int] | None = None
    one_second = timedelta(seconds=1)
    covered_seconds = hr_sum = 0
    for record in fit.get_messages("record"):
        timestamp = _fit_field(record, "timestamp")
        bpm = _fit_int(_fit_field(record, "heart_rate"))
        if not isinstance(timestamp, datetime) or bpm is None or not 0 < bpm < _FIT_INVALID_HR:
            continue
        timestamp = _as_naive_utc(timestamp)
        if last_timestamp is not None and timestamp <= last_timestamp:
            return None
        last_timestamp = timestamp
        if not start_time <= timestamp <= end_time:
            previous = None
            continue
        if previous is not None and timestamp - previous[0] == one_second:
            covered_seconds += 1
            hr_sum += previous[1] + bpm
        previous = (timestamp, bpm)
    # A few HR samples do not speak for the whole timer duration. Count intervals,
    # not samples, because a continuous recording can include both endpoints.
    if not duration_seconds * _MIN_FIT_RECORD_HR_COVERAGE <= covered_seconds <= duration_seconds:
        return None
    return round(hr_sum / (2 * covered_seconds))


def _fit_average_hr(
    fit: Any, session: _FitSessionSummary, duration_seconds: int | None
) -> tuple[int | None, Literal["fit_session", "fit_1hz_records"] | None]:
    if session.avg_hr is not None and 0 < session.avg_hr < _FIT_INVALID_HR:
        return session.avg_hr, "fit_session"
    if (
        len(session.sessions) == 1
        # Without both durations, a session start, or when durations differ, record
        # timestamps cannot establish which seconds belong to the active timer.
        and session.have_elapsed
        and session.have_timer
        and session.elapsed_total == session.timer_total
        and (session_start := session.sessions[0].start_time) is not None
        and duration_seconds
        and duration_seconds > 0
        and (
            bpm := _fit_record_average_hr(
                fit,
                duration_seconds,
                start_time=session_start,
                end_time=session_start + timedelta(seconds=session.elapsed_total),
            )
        )
    ):
        return bpm, "fit_1hz_records"
    return None, None


def _extract_fit_rr_intervals(fit: Any) -> list[int]:
    rr_intervals: list[int] = []
    for record in fit.get_messages("hrv"):
        for field in record.fields:
            if field.name != "time" or field.value is None:
                continue
            values = field.value if isinstance(field.value, list) else [field.value]
            for value in values:
                _append_rr_interval(rr_intervals, value)
    return rr_intervals


def _fit_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric) or numeric < 0:
        return None
    return round(numeric)


def _fit_float(value: Any, *, digits: int) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric) or numeric < 0:
        return None
    return round(numeric, digits)


def _fit_iso_timestamp(value: Any) -> str | None:
    if isinstance(value, datetime):
        # fitparse yields naive datetimes that are UTC; say so, as `started_at` does.
        return (value if value.tzinfo is not None else value.replace(tzinfo=UTC)).isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _fit_enum_label(
    value: Any,
    table: dict[int, str],
    *,
    ignored: frozenset[str] = _IGNORED_FIT_LABELS,
) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        label = table.get(value)
        return label if label is not None and label not in ignored else None
    text = str(value).strip().lower()
    if text.isdigit():
        label = table.get(int(text))
        return label if label is not None and label not in ignored else None
    return text if text not in ignored else None


def _fit_lap_sport_label(value: Any, resolver: Callable[[object], str | None]) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    label = resolver(value)
    return label if label is not None and label not in _IGNORED_FIT_SPORTS else None


def _parse_int_literal(text: str) -> int | None:
    stripped = text.strip()
    digits = stripped[1:] if stripped[:1] in {"+", "-"} else stripped
    return int(stripped) if digits.isdigit() else None


def _fit_message_index(field: Any) -> int | None:
    """Decode a FIT ``message_index`` uint16, stripping the selected/reserved flag bits.

    fitparse renders a few raw values as flag names (``mask``, ``selected``), so the raw
    value is authoritative; ``value`` is only consulted for synthetic fields without one.
    """
    if field is None:
        return None
    raw = getattr(field, "raw_value", None)
    if raw is None:
        raw = getattr(field, "value", field)
    if isinstance(raw, str):
        raw = _parse_int_literal(raw)
    if not isinstance(raw, int) or isinstance(raw, bool):
        return None
    if not 0 <= raw < _FIT_MESSAGE_INDEX_INVALID:
        return None
    return raw & _FIT_MESSAGE_INDEX_MASK


def _extract_fit_workout_step_intensities(fit: Any) -> dict[int, str]:
    """Map FIT ``workout_step`` message index -> intensity label."""
    step_intensities: dict[int, str] = {}
    explicit_indices: set[int] = set()
    positional_intensities: dict[int, str] = {}
    for seq_idx, message in enumerate(fit.get_messages("workout_step")):
        fields_by_name = {field.name: field for field in message.fields if field.value is not None}
        step_index = _fit_message_index(fields_by_name.get("message_index"))
        if step_index is not None:
            explicit_indices.add(step_index)
        intensity_field = fields_by_name.get("intensity")
        intensity = _fit_enum_label(
            intensity_field.value if intensity_field else None, _FIT_INTENSITY_NAMES
        )
        if intensity is None:
            continue
        if step_index is None:
            positional_intensities[seq_idx] = intensity
        else:
            step_intensities[step_index] = intensity
    # An explicit index owns its slot even if the step did not report an intensity.
    step_intensities.update(
        (index, value)
        for index, value in positional_intensities.items()
        if index not in explicit_indices
    )
    return step_intensities


def _resolve_lap_intensity(
    lap_intensity: str | None,
    wkt_step_index: int | None,
    step_intensities: dict[int, str],
) -> str | None:
    """Resolve lap intensity, consulting linked ``workout_step`` when lap lacks phase detail."""
    step_intensity = step_intensities.get(wkt_step_index) if wkt_step_index is not None else None
    if lap_intensity is None:
        return step_intensity
    if lap_intensity == "active" and step_intensity in _SPECIFIC_WORKOUT_INTENSITIES:
        return step_intensity
    return lap_intensity


@dataclass(frozen=True)
class _ExtractedFitLap:
    lap: FitLap
    fit_lap_index: int
    has_explicit_index: bool
    start_dt: datetime | None


def _extract_fit_lap(
    message: Any,
    lap_index: int,
    raw_lap_index: int,
    step_intensities: dict[int, str],
) -> _ExtractedFitLap | None:
    fields_by_name = {field.name: field for field in message.fields if field.value is not None}
    if not fields_by_name:
        return None
    fields = {name: field.value for name, field in fields_by_name.items()}
    wkt_step_index = _fit_message_index(fields_by_name.get("wkt_step_index"))
    lap_intensity = _fit_enum_label(fields.get("intensity"), _FIT_INTENSITY_NAMES)
    resolved_intensity = _resolve_lap_intensity(lap_intensity, wkt_step_index, step_intensities)
    raw_start = fields.get("start_time")
    lap = FitLap(
        lap_index=lap_index,
        start_time=_fit_iso_timestamp(raw_start),
        elapsed_duration_seconds=_fit_float(fields.get("total_elapsed_time"), digits=2),
        moving_duration_seconds=_fit_float(fields.get("total_timer_time"), digits=2),
        distance_meters=_fit_float(fields.get("total_distance"), digits=1),
        elevation_gain_meters=_fit_float(fields.get("total_ascent"), digits=1),
        avg_hr_bpm=_fit_int(fields.get("avg_heart_rate")),
        max_hr_bpm=_fit_int(fields.get("max_heart_rate")),
        avg_power_watts=_fit_int(fields.get("avg_power")),
        normalized_power_watts=_fit_int(fields.get("normalized_power")),
        avg_cadence_rpm=_fit_int(fields.get("avg_cadence")),
        intensity=resolved_intensity,
        lap_trigger=_fit_enum_label(fields.get("lap_trigger"), _FIT_LAP_TRIGGER_NAMES),
        sport=_fit_lap_sport_label(fields.get("sport"), fit_sport_name),
        sub_sport=_fit_lap_sport_label(fields.get("sub_sport"), fit_sub_sport_name),
        wkt_step_index=wkt_step_index,
    )
    if len(lap.to_dict()) <= 1:
        return None
    msg_index = _fit_message_index(fields_by_name.get("message_index"))
    return _ExtractedFitLap(
        lap=lap,
        fit_lap_index=raw_lap_index if msg_index is None else msg_index,
        has_explicit_index=msg_index is not None,
        start_dt=_as_naive_utc(raw_start) if isinstance(raw_start, datetime) else None,
    )


def _extract_fit_laps(fit: Any, step_intensities: dict[int, str]) -> list[_ExtractedFitLap]:
    laps: list[_ExtractedFitLap] = []
    for raw_lap_index, message in enumerate(fit.get_messages("lap")):
        extracted = _extract_fit_lap(message, len(laps) + 1, raw_lap_index, step_intensities)
        if extracted is not None:
            laps.append(extracted)
    return laps


def _fit_set_weight_kg(field: Any) -> float | None:
    if field is None or getattr(field, "raw_value", None) == _FIT_WEIGHT_CALCULATING_RAW:
        return None
    value = field.value
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and value.strip().lower() in {"calculating", *_IGNORED_FIT_LABELS}:
        return None
    weight_kg = _fit_float(value, digits=2)
    if weight_kg is None or math.isclose(
        weight_kg, _FIT_WEIGHT_CALCULATING_KG, rel_tol=0.0, abs_tol=1e-2
    ):
        return None
    return weight_kg


def _as_fit_sequence(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list | tuple):
        return list(value)
    return [value]


def _fit_enum_scalar(value: Any) -> int | str | None:
    """Normalize one FIT enum slot to its raw ID or a lower-case label.

    Anything that is not a scalar (``None``, ``bool``, a nested sequence from a malformed
    multidimensional field, floats) is treated as an invalid slot.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        return None
    parsed = _parse_int_literal(value)
    if parsed is not None:
        return parsed
    text = value.strip().lower()
    return None if text in _IGNORED_FIT_LABELS else text


def _fit_exercise_label_table(values: Any) -> dict[int, str]:
    """Keep only real exercise IDs (excluding the 65534+ ``unknown`` sentinels) and labels."""
    if not isinstance(values, dict):
        return {}
    table: dict[int, str] = {}
    for key, label in values.items():
        text = str(label).strip().lower()
        if (
            isinstance(key, int)
            and 0 <= key < _FIT_EXERCISE_UNKNOWN_MIN
            and text not in _IGNORED_FIT_LABELS
        ):
            table[key] = text
    return table


def _decode_exercise_entry(value: Any, table: dict[int, str]) -> tuple[str | None, int | None]:
    """Decode one exercise slot into ``(label, id)``; an unknown ID keeps its number."""
    scalar = _fit_enum_scalar(value)
    if isinstance(scalar, int):
        if not 0 <= scalar < _FIT_EXERCISE_UNKNOWN_MIN:
            return None, None
        return table.get(scalar), scalar
    if scalar is None:
        return None, None
    matched_id = next((key for key, label in table.items() if label == scalar), None)
    return scalar, matched_id


@cache
def _exercise_category_table() -> dict[int, str]:
    from fitparse.profile import FIELD_TYPES

    table = _fit_exercise_label_table(getattr(FIELD_TYPES.get("exercise_category"), "values", None))
    table.update(_GARMIN_EXERCISE_CATEGORY_NAMES_BY_ID)
    return table


@cache
def _exercise_subtype_table(category: str | None) -> dict[int, str]:
    """Subtype IDs are namespaced per category (``<category>_exercise_name``)."""
    if category is None:
        return {}
    from fitparse.profile import FIELD_TYPES

    return _fit_exercise_label_table(
        getattr(FIELD_TYPES.get(f"{category}_exercise_name"), "values", None)
    )


def _extract_fit_set_exercises(
    raw_category: Any,
    raw_subtype: Any,
) -> tuple[list[dict[str, Any]] | None, int]:
    """Decode slot-aligned ``(category, category_subtype)`` pairs without cross-slot borrowing.

    Returns the (capped) exercises and the total number of decodable slots. A slot without
    a valid category is dropped: its subtype ID has no namespace to be read in.
    """
    category_table = _exercise_category_table()
    raw_categories = _as_fit_sequence(raw_category)
    raw_subtypes = _as_fit_sequence(raw_subtype)

    exercises: list[dict[str, Any]] = []
    for index, raw_cat in enumerate(raw_categories):
        category, category_id = _decode_exercise_entry(raw_cat, category_table)
        if category is None and category_id is None:
            continue
        raw_sub = raw_subtypes[index] if index < len(raw_subtypes) else None
        subtype, subtype_id = _decode_exercise_entry(raw_sub, _exercise_subtype_table(category))
        exercise = {
            "category": category,
            "category_id": category_id,
            "subtype": subtype,
            "subtype_id": subtype_id,
        }
        exercises.append({key: value for key, value in exercise.items() if value is not None})

    return (exercises[:MAX_SERIALIZED_FIT_SET_EXERCISES] or None), len(exercises)


def _extract_fit_set(message: Any, set_index: int) -> FitSet | None:
    fields_by_name = {field.name: field for field in message.fields if field.value is not None}
    if not fields_by_name:
        return None
    category_field = fields_by_name.get("category")
    subtype_field = fields_by_name.get("category_subtype")
    exercises, exercise_count = _extract_fit_set_exercises(
        category_field.value if category_field else None,
        subtype_field.value if subtype_field else None,
    )
    fit_set = FitSet(
        set_index=set_index,
        set_type=_fit_enum_label(
            fields_by_name["set_type"].value if "set_type" in fields_by_name else None,
            _FIT_SET_TYPE_NAMES,
        ),
        repetitions=_fit_int(
            fields_by_name["repetitions"].value if "repetitions" in fields_by_name else None
        ),
        weight_kg=_fit_set_weight_kg(fields_by_name.get("weight")),
        weight_display_unit=_fit_enum_label(
            fields_by_name["weight_display_unit"].value
            if "weight_display_unit" in fields_by_name
            else None,
            _FIT_BASE_UNIT_NAMES,
        ),
        duration_seconds=_fit_float(
            fields_by_name["duration"].value if "duration" in fields_by_name else None,
            digits=2,
        ),
        exercises=exercises,
        exercises_total_count=(
            exercise_count if exercise_count > MAX_SERIALIZED_FIT_SET_EXERCISES else None
        ),
        start_time=_fit_iso_timestamp(
            fields_by_name["start_time"].value if "start_time" in fields_by_name else None
        ),
        wkt_step_index=_fit_message_index(fields_by_name.get("wkt_step_index")),
    )
    return fit_set if len(fit_set.to_dict()) > 1 else None


def _extract_fit_sets(fit: Any) -> list[FitSet]:
    sets: list[FitSet] = []
    for message in fit.get_messages("set"):
        fit_set = _extract_fit_set(message, len(sets) + 1)
        if fit_set is not None:
            sets.append(fit_set)
    return sets


def _fit_sport_candidates(
    session: _FitSessionSummary, sets: Sequence[FitSet]
) -> tuple[SportCandidate, ...]:
    # Sets are file-wide, not attributed to individual sessions. Do not borrow another
    # session's lifts or contradict a concrete discipline (even one bucketed as general).
    if len(session.sessions) != 1 or not is_ambiguous_fit_sport(
        session.declared_sport, session.sub_sport
    ):
        return ()
    rep_sets = sum(
        1
        for fit_set in sets
        if fit_set.set_type == "active"
        and 0 < (fit_set.repetitions or 0) < _FIT_REPETITIONS_INVALID
    )
    if rep_sets >= _MIN_STRENGTH_SETS_WITH_REPS:
        return ({"sport": "strength", "reason": "sets"},)
    return ()


def _lap_duration(lap: FitLap) -> float | None:
    """Best duration for one lap: positive timer time, else positive elapsed time.

    Timer time is ``0`` for a lap spent auto-paused (standing rest), so it must not
    shadow a real elapsed duration. Returns ``0.0`` when every known duration is zero
    and ``None`` when the lap carries no duration at all.
    """
    known = [
        value
        for value in (lap.moving_duration_seconds, lap.elapsed_duration_seconds)
        if value is not None
    ]
    return next((value for value in known if value > 0), 0.0 if known else None)


def _weighted_mean_int(pairs: Sequence[tuple[int, float | None]]) -> int | None:
    """Duration-weighted mean over laps with a positive duration only.

    Laps with a zero or unknown duration carry no time to weight and are excluded rather
    than letting them silently switch the whole mean to an unweighted average.
    """
    positive_weighted = [
        (val, weight) for val, weight in pairs if weight is not None and weight > 0
    ]
    if not positive_weighted:
        return None
    total_weight = sum(weight for _, weight in positive_weighted)
    return round(sum(val * weight for val, weight in positive_weighted) / total_weight)


def _add_phase_duration_metrics(summary: dict[str, Any], phase: str, laps: list[FitLap]) -> None:
    """Total one phase's lap time as a scalar, flagging laps whose duration is unknown."""
    durations = [dur for lap in laps if (dur := _lap_duration(lap)) is not None]
    if not durations:
        return
    summary[f"{phase}_total_duration_seconds"] = round(sum(durations), 1)
    summary[f"{phase}_duration_laps_counted"] = len(durations)
    if len(durations) < len(laps):
        summary[f"{phase}_duration_partial"] = True


def _add_work_distance(summary: dict[str, Any], work_laps: list[FitLap]) -> None:
    work_distances = [lap.distance_meters for lap in work_laps if lap.distance_meters is not None]
    if work_distances:
        summary["work_total_distance_meters"] = round(sum(work_distances), 1)
        if len(work_distances) < len(work_laps):
            summary["work_distance_partial"] = True


def _add_work_lap_metrics(summary: dict[str, Any], work_laps: list[FitLap]) -> None:
    _add_phase_duration_metrics(summary, "work", work_laps)
    _add_work_distance(summary, work_laps)

    positive_power_pairs = [
        (lap.avg_power_watts, dur)
        for lap in work_laps
        if lap.avg_power_watts is not None and (dur := _lap_duration(lap)) is not None and dur > 0
    ]
    avg_power = _weighted_mean_int(positive_power_pairs)
    if avg_power is not None:
        summary["work_avg_power_watts"] = avg_power
        if len(positive_power_pairs) < len(work_laps):
            summary["work_avg_power_partial"] = True
        if len(positive_power_pairs) >= _MIN_WORK_POWER_SPREAD_LAPS:
            powers = [val for val, _ in positive_power_pairs]
            summary["work_min_power_watts"] = min(powers)
            summary["work_max_power_watts"] = max(powers)

    positive_hr_pairs = [
        (lap.avg_hr_bpm, dur)
        for lap in work_laps
        if lap.avg_hr_bpm is not None and (dur := _lap_duration(lap)) is not None and dur > 0
    ]
    avg_hr = _weighted_mean_int(positive_hr_pairs)
    if avg_hr is not None:
        summary["work_avg_hr_bpm"] = avg_hr
        if len(positive_hr_pairs) < len(work_laps):
            summary["work_avg_hr_partial"] = True

    max_hrs = [lap.max_hr_bpm for lap in work_laps if lap.max_hr_bpm is not None]
    if max_hrs:
        summary["work_max_hr_bpm"] = max(max_hrs)


def _summarize_fit_intervals(laps: list[FitLap]) -> dict[str, Any] | None:
    """Derive a compact scalar interval summary for one session's laps.

    Returns ``None`` for single-lap steady sessions or uniform auto-lap splits that
    carry no explicit phase tags (warmup/interval/recovery/rest/cooldown).
    """
    # A zero-length lap (double-pressed lap button, trailing session-end lap) is noise: it
    # would inflate phase counts without contributing time, so it is excluded and counted.
    timed_laps = [lap for lap in laps if _lap_duration(lap) != 0]
    zero_duration_laps = len(laps) - len(timed_laps)
    laps = timed_laps
    if len(laps) < _MIN_INTERVAL_LAPS:
        return None

    warmup_laps = [lap for lap in laps if lap.intensity == "warmup"]
    cooldown_laps = [lap for lap in laps if lap.intensity == "cooldown"]
    recovery_laps = [lap for lap in laps if lap.intensity in {"rest", "recovery"}]
    interval_laps = [lap for lap in laps if lap.intensity == "interval"]
    active_laps = [lap for lap in laps if lap.intensity == "active"]

    if interval_laps:
        work_laps = interval_laps
    elif active_laps and (recovery_laps or warmup_laps or cooldown_laps):
        work_laps = active_laps
    else:
        return None

    summary: dict[str, Any] = {
        "total_laps": len(laps),
        "work_lap_count": len(work_laps),
        "recovery_lap_count": len(recovery_laps),
    }
    if warmup_laps:
        summary["warmup_lap_count"] = len(warmup_laps)
    if cooldown_laps:
        summary["cooldown_lap_count"] = len(cooldown_laps)
    if zero_duration_laps:
        summary["zero_duration_laps_ignored"] = zero_duration_laps

    _add_work_lap_metrics(summary, work_laps)

    _add_phase_duration_metrics(summary, "recovery", recovery_laps)
    return summary


def _windows_overlap(windows: list[tuple[Any, Any, int]]) -> bool:
    """True when any two sorted ``(start, end, session)`` windows overlap."""
    ordered = sorted(windows)
    return any(current[0] < previous[1] for previous, current in pairwise(ordered))


def _group_laps_by_window(
    extracted_laps: list[_ExtractedFitLap],
    windows: list[tuple[Any, Any, int]],
    session_count: int,
    key: Callable[[_ExtractedFitLap], Any],
    *,
    ignore_unmatched_zero_laps: bool = False,
) -> list[list[FitLap]] | None:
    """Assign each lap to the one window containing ``key(lap)``; ``None`` if any is ambiguous."""
    if _windows_overlap(windows):
        return None
    grouped: list[list[FitLap]] = [[] for _ in range(session_count)]
    for item in extracted_laps:
        position = key(item)
        if position is None:
            return None
        matches = [index for start, end, index in windows if start <= position < end]
        if not matches and ignore_unmatched_zero_laps and _lap_duration(item.lap) == 0:
            continue
        if len(matches) != 1:
            return None
        grouped[matches[0]].append(item.lap)
    return grouped


def _partition_laps_by_session_indices(
    extracted_laps: list[_ExtractedFitLap],
    sessions: list[_FitSessionWindow],
) -> list[list[FitLap]] | None:
    # Positions need not share the explicit indices' origin. Mixing them can move a
    # lap across a session boundary even when all lap messages are in time order.
    if len({item.has_explicit_index for item in extracted_laps}) > 1:
        return None
    windows: list[tuple[int, int, int]] = []
    for session_idx, session in enumerate(sessions):
        if session.first_lap_index is None or session.num_laps is None:
            return None
        if session.num_laps > 0:
            start = session.first_lap_index
            windows.append((start, start + session.num_laps, session_idx))
    return _group_laps_by_window(
        extracted_laps, windows, len(sessions), lambda item: item.fit_lap_index
    )


def _partition_laps_by_session_timestamps(
    extracted_laps: list[_ExtractedFitLap],
    sessions: list[_FitSessionWindow],
) -> list[list[FitLap]] | None:
    windows: list[tuple[datetime, datetime, int]] = []
    for session_idx, session in enumerate(sessions):
        if session.start_time is None or not session.elapsed_seconds:
            return None
        end = session.start_time + timedelta(seconds=session.elapsed_seconds)
        windows.append((session.start_time, end, session_idx))
    # A zero-length lap at a session's end can lie outside all half-open windows.
    return _group_laps_by_window(
        extracted_laps,
        windows,
        len(sessions),
        lambda item: item.start_dt,
        ignore_unmatched_zero_laps=True,
    )


def _summarize_fit_intervals_across_sessions(
    extracted_laps: list[_ExtractedFitLap],
    sessions: list[_FitSessionWindow],
) -> dict[str, Any] | None:
    """Compute an interval summary only within unambiguous single-session boundaries."""
    if not extracted_laps:
        return None
    if len(sessions) <= 1:
        return _summarize_fit_intervals([item.lap for item in extracted_laps])

    partitioned = _partition_laps_by_session_indices(extracted_laps, sessions)
    if partitioned is None:
        partitioned = _partition_laps_by_session_timestamps(extracted_laps, sessions)
    if partitioned is None:
        return None

    session_summaries = [
        (session_idx, summary)
        for session_idx, session_laps in enumerate(partitioned)
        if (summary := _summarize_fit_intervals(session_laps)) is not None
    ]
    if len(session_summaries) != 1:
        return None
    session_idx, summary = session_summaries[0]
    summary["session_number"] = session_idx + 1
    if (sport := sessions[session_idx].sport) is not None:
        summary["session_sport"] = sport
    return summary


def parse_fit(file_path: str | Path) -> ParsedActivity | ParsedCourse:
    """Parse a Garmin .FIT file into a recorded activity, or a course if it is one."""
    from fitparse import FitFile

    fit = FitFile(str(file_path))

    course = _extract_fit_course(fit)
    if course is not None:
        return course

    session_summary = _extract_fit_session_summary(fit)
    utc_offset_seconds = _extract_fit_utc_offset_seconds(fit)
    rr_intervals = _extract_fit_rr_intervals(fit)
    step_intensities = _extract_fit_workout_step_intensities(fit)
    extracted_laps = _extract_fit_laps(fit, step_intensities)
    laps = [item.lap for item in extracted_laps]
    sets = _extract_fit_sets(fit)
    interval_summary = _summarize_fit_intervals_across_sessions(
        extracted_laps, session_summary.sessions
    )

    elapsed_duration_seconds = (
        int(session_summary.elapsed_total) if session_summary.have_elapsed else None
    )
    moving_duration_seconds = (
        int(session_summary.timer_total) if session_summary.have_timer else None
    )
    duration = (
        moving_duration_seconds if moving_duration_seconds is not None else elapsed_duration_seconds
    )

    np_watts, np_source = _fit_normalized_power(fit, session_summary, duration)
    avg_hr, avg_hr_source = _fit_average_hr(fit, session_summary, duration)
    activity_date = datetime.now(UTC).date()
    if session_summary.start_time is not None:
        local_start_time = _as_naive_utc(session_summary.start_time)
        if utc_offset_seconds is not None:
            local_start_time += timedelta(seconds=utc_offset_seconds)
        activity_date = local_start_time.date()

    # The editable device profile name is only a hint; sport/sub_sport decide the bucket.
    for message in fit.get_messages("sport"):
        profile_name = _fit_field(message, "name")
        if profile_name is not None and session_summary.device_profile_name is None:
            session_summary.device_profile_name = str(profile_name)

    resolution = session_summary.sport_resolution
    return ParsedActivity(
        sport=resolution.sport,
        activity_date=activity_date,
        started_at=session_summary.start_time,
        duration_seconds=duration,
        elapsed_duration_seconds=elapsed_duration_seconds,
        moving_duration_seconds=moving_duration_seconds,
        distance_meters=session_summary.distance,
        elevation_gain_meters=session_summary.elevation_gain,
        avg_hr_bpm=avg_hr,
        avg_hr_source=avg_hr_source,
        max_hr_bpm=session_summary.max_hr,
        avg_power_watts=session_summary.avg_power,
        avg_cadence_rpm=session_summary.avg_cadence,
        normalized_power_watts=np_watts,
        normalized_power_source=np_source,
        fit_session_count=len(session_summary.sessions),
        rr_intervals_ms=rr_intervals if rr_intervals else None,
        hrv_summary=summarize_hrv(rr_intervals) if rr_intervals else None,
        utc_offset_seconds=utc_offset_seconds,
        declared_sport=session_summary.declared_sport,
        sub_sport=session_summary.sub_sport,
        device_profile_name=session_summary.device_profile_name,
        laps=laps if laps else None,
        sets=sets if sets else None,
        interval_summary=interval_summary,
        sport_source=resolution.source,
        sport_confidence=resolution.confidence,
        sport_candidates=_fit_sport_candidates(session_summary, sets),
    )


@dataclass
class _TcxSummary:
    sport: str
    start_time: datetime | None
    total_duration: float = 0.0
    max_distance: float = 0.0
    hr_values: list[int] = dataclass_field(default_factory=list)
    rr_intervals: list[int] = dataclass_field(default_factory=list)

    @property
    def duration(self) -> int | None:
        return round(self.total_duration) if self.total_duration > 0 else None

    @property
    def distance(self) -> float | None:
        return self.max_distance if self.max_distance > 0 else None


def parse_tcx(file_path: str | Path) -> ParsedActivity | ParsedCourse:
    """Parse a Garmin TCX file into a recorded activity, or a course if it is one.

    A TCX declares which it is structurally — ``<Activities>`` versus ``<Courses>`` —
    so, unlike GPX, timestamps are not the test. Course trackpoints legitimately
    carry (synthetic) ``<Time>`` elements.

    ``Activity`` is checked first so that today's behaviour is preserved exactly for
    every file that already parses, including a hybrid carrying both sections. Only
    the case that used to raise changes.
    """
    root = ET.parse(file_path).getroot()
    activity = next(
        (element for element in root.iter() if _local_name(element.tag) == "Activity"),
        None,
    )
    if activity is None:
        course = next(
            (element for element in root.iter() if _local_name(element.tag) == "Course"),
            None,
        )
        if course is not None:
            return _parse_tcx_course(course)
        raise ValueError("TCX file does not contain an Activity.")

    summary = _extract_tcx_summary(activity)
    duration = summary.duration
    hr_values = summary.hr_values
    rr_intervals = summary.rr_intervals

    activity_date = summary.start_time.date() if summary.start_time else date.today()
    declared_sport = activity.attrib.get("Sport")
    resolution = _declared_type_resolution(summary.sport, declared_sport)
    return ParsedActivity(
        sport=resolution.sport,
        activity_date=activity_date,
        started_at=summary.start_time,
        duration_seconds=duration,
        # TCX's duration is the sum of each Lap's TotalTimeSeconds, which is
        # Garmin's per-lap timer time (excludes auto-pause) — treat it as
        # moving time, not elapsed.
        moving_duration_seconds=duration,
        distance_meters=summary.distance,
        avg_hr_bpm=round(sum(hr_values) / len(hr_values)) if hr_values else None,
        max_hr_bpm=max(hr_values) if hr_values else None,
        rr_intervals_ms=rr_intervals if rr_intervals else None,
        hrv_summary=summarize_hrv(rr_intervals) if rr_intervals else None,
        declared_sport=declared_sport,
        sport_source=resolution.source,
        sport_confidence=resolution.confidence,
    )


def _tcx_trackpoint_position(trackpoint: ET.Element) -> tuple[float, float] | None:
    latitude = _first_text(trackpoint, "LatitudeDegrees")
    longitude = _first_text(trackpoint, "LongitudeDegrees")
    if not latitude or not longitude:
        return None
    return float(latitude), float(longitude)


def _parse_tcx_course(course: ET.Element) -> ParsedCourse:
    """Build a course from a TCX ``<Course>`` element.

    The Course schema has no sport attribute, so sport stays unknown and the coach
    asks. Distance prefers the trackpoints' own cumulative ``DistanceMeters``, which
    is what Garmin writes and is authoritative when present.

    ``DistanceMeters`` is optional on a Trackpoint, though. Falling back to the
    previous cumulative value made every delta zero, so a file without it reported a
    coherent-looking "0 m course with 800 m of climbing" — the totals silently wrong
    while the elevation was right. Where the trackpoint carries a position instead,
    the distance is derived from coordinates, the same measurement the GPX path uses.
    """
    from gpxpy.geo import haversine_distance

    segments: list[tuple[float, float | None]] = []
    traveled = 0.0
    previous_position: tuple[float, float] | None = None

    for trackpoint in course.iter():
        if _local_name(trackpoint.tag) != "Trackpoint":
            continue
        altitude_text = _first_text(trackpoint, "AltitudeMeters")
        elevation = float(altitude_text) if altitude_text else None
        distance_text = _first_text(trackpoint, "DistanceMeters")
        position = _tcx_trackpoint_position(trackpoint)

        # One running total, advanced by every step whatever its source. A declared
        # DistanceMeters is cumulative, so its step is the gap to that total — which
        # re-anchors the scale no matter how much position-derived movement came
        # first. Keeping a separate declared-only baseline got both orders wrong: a
        # course declaring 178 m came out at 267 m when the declared reading came
        # first, and at 89 m when it came last.
        if distance_text:
            step = max(0.0, float(distance_text) - traveled)
        elif position is not None and previous_position is not None:
            step = haversine_distance(*previous_position, *position) or 0.0
        else:
            step = 0.0
        traveled += step

        if position is not None:
            previous_position = position
        segments.append((step, elevation))

    return ParsedCourse(
        sport=UNKNOWN_SPORT,
        profile=summarize_course(build_course_points(segments)),
        name=_first_text(course, "Name"),
    )


def _extract_tcx_summary(activity: ET.Element) -> _TcxSummary:
    summary = _TcxSummary(
        sport=_normalize_tcx_sport(activity.attrib.get("Sport")),
        start_time=_parse_datetime(_first_text(activity, "Id")),
    )

    for element in activity.iter():
        _accumulate_tcx_element(summary, element)

    return summary


def _accumulate_tcx_element(summary: _TcxSummary, element: ET.Element) -> None:
    tag = _local_name(element.tag)
    if tag == "TotalTimeSeconds" and element.text:
        summary.total_duration += float(element.text)
    elif tag == "DistanceMeters" and element.text:
        summary.max_distance = max(summary.max_distance, float(element.text))
    elif tag == "Time" and summary.start_time is None:
        summary.start_time = _parse_datetime(element.text)
    elif tag == "HeartRateBpm":
        _append_tcx_heart_rate(summary.hr_values, element)
    elif _is_rr_tag(tag) and element.text:
        _append_rr_interval(summary.rr_intervals, element.text)


def _append_tcx_heart_rate(hr_values: list[int], element: ET.Element) -> None:
    value = _first_text(element, "Value")
    if value:
        hr_values.append(int(value))


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _is_rr_tag(tag: str) -> bool:
    return tag.lower() in {"rr", "rri", "rrinterval", "rr_interval"}


def _append_rr_interval(rr_intervals: list[int], value: int | float | str) -> None:
    try:
        interval = float(value)
    except (TypeError, ValueError):
        return

    if interval < SECONDS_TO_MS_THRESHOLD:
        interval *= 1000
    if MIN_RR_INTERVAL_MS <= interval <= MAX_RR_INTERVAL_MS:
        rr_intervals.append(round(interval))


def _parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _first_text(element: ET.Element, tag_name: str) -> str | None:
    for child in element.iter():
        if _local_name(child.tag) == tag_name and child.text:
            return child.text
    return None


def _normalize_tcx_sport(sport: str | None) -> str:
    if not sport:
        return UNKNOWN_SPORT
    canonical = canonical_sport(sport)
    if canonical is not None:
        return canonical
    normalized = sport.lower()
    if normalized in {"snowboarding", "downhillskiing"}:
        return "downhillskiing"
    return normalized
