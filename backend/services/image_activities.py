"""Save workouts the coach read from an athlete's image (issue #700).

An athlete can send a screenshot of a training log, calendar or app activity list and ask
for those workouts to be logged. The lead coach reads the rows from the image and passes
them as structured values. Nothing here reads the image or asks a model to re-extract the
numbers: each row is validated and checked against the training log, then built as a
``screenshot_extract`` activity. Its bootstrap source therefore records
``ingest_format = 'screenshot'``, so provenance says the numbers were read from an image,
not recorded by a device or typed by the athlete.

Duplicate protection is deliberately conservative. A device or provider recording is
better evidence than a row read off a picture, so a row is skipped when the training log
already holds a compatible workout on the same date. The row is saved only when every
metric both sides carry shows it is clearly a different session, or when the athlete has
confirmed it is a separate workout. An exact replay of a confirmed row is still skipped.
When one save lacks an image key, an equal row is ambiguous, not an exact replay, if
both are confirmed or the earlier save's date has since been corrected. A changed
transcription on the same image with the same core measurements is also ambiguous.
Defer those writes until the athlete clarifies.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from hashlib import sha256
from json import dumps
from re import fullmatch
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.engine.sport import UNKNOWN_SPORT, SportResolution, canonical_sport
from backend.models.training import Activity
from backend.repos.supabase_repo import build_activity_summary_from_fields
from backend.services.activity_text import SUMMARY_SCHEMA_VERSION

IMAGE_ACTIVITY_SOURCE = "screenshot_extract"
MAX_IMAGE_ACTIVITY_ROWS = 60
# Bound response size; oversized ambiguity sets cannot be confirmed through this flow.
MAX_CONFIRMATION_CANDIDATES = 20
# One screenshot shows weeks of training, not years. The bound also caps the duplicate
# lookup, which loads every activity in the rows' date range.
MAX_IMAGE_ACTIVITY_SPAN_DAYS = 92
# The coach resolves dates in the athlete's timezone, which can be a day ahead of UTC.
_FUTURE_DATE_TOLERANCE = timedelta(days=1)
# Below this ratio (shorter / longer) a metric shows two different sessions. It is loose
# enough that moving time against elapsed time, or a rounded distance, still matches.
_DISTINCT_METRIC_RATIO = 0.67


class ImageActivityRow(BaseModel):
    """One workout as read from the image. Values the image does not show stay null."""

    model_config = ConfigDict(extra="forbid")

    activity_date: date
    sport: str = Field(min_length=1, max_length=64)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    duration_seconds: int | None = Field(default=None, gt=0, le=172_800)
    distance_meters: float | None = Field(default=None, gt=0, le=1_000_000)
    elevation_gain_meters: float | None = Field(default=None, ge=0, le=20_000)
    avg_hr_bpm: int | None = Field(default=None, ge=30, le=240)
    max_hr_bpm: int | None = Field(default=None, ge=30, le=250)
    avg_power_watts: int | None = Field(default=None, gt=0, le=2_000)
    tss: float | None = Field(default=None, ge=0, le=2_000)
    # Set only after the athlete confirms that a row reported as a duplicate is a
    # separate workout. It overrides the duplicate check and nothing else. The engine
    # cannot see the athlete's reply, so like other athlete-confirmed writes (for example
    # resolve-plan-workout's ``source``) this is the coach's assertion on the athlete's
    # token; ``athlete_confirmed_distinct`` records that assertion, not a verified action.
    confirmed_distinct: bool | None = None
    # Echo the current ambiguity token only after the athlete confirms a new workout.
    key_change_confirmation: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class SaveActivitiesFromImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_url: str | None = Field(default=None, min_length=1, max_length=2_048)
    source_app: str | None = Field(default=None, min_length=1, max_length=64)
    activities: list[ImageActivityRow] = Field(min_length=1, max_length=MAX_IMAGE_ACTIVITY_ROWS)

    @model_validator(mode="after")
    def _bounded_date_span(self) -> SaveActivitiesFromImageRequest:
        dates = [row.activity_date for row in self.activities]
        if (max(dates) - min(dates)).days > MAX_IMAGE_ACTIVITY_SPAN_DAYS:
            raise ValueError(
                f"Rows span more than {MAX_IMAGE_ACTIVITY_SPAN_DAYS} days; "
                "save them in separate calls by date range."
            )
        return self


@dataclass(frozen=True)
class ImageRowDecision:
    """What to do with one row before anything is written."""

    status: Literal["save", "duplicate", "invalid", "needs_confirmation"]
    reason: str | None = None
    existing: Activity | None = None
    confirmation_token: str | None = None
    possible_existing: tuple[Activity, ...] = ()


def resolve_image_sport(declared: str) -> SportResolution:
    """Bucket the sport the image shows; an unrecognised label is honestly ``general``."""
    bucket = canonical_sport(declared)
    if bucket is None:
        return SportResolution(UNKNOWN_SPORT, "unknown")
    return SportResolution(bucket, "declared_type")


def verified_image_object_key(user_id: str, resolved_key: str | None) -> str | None:
    """Keep an image reference only when it names the athlete's own upload.

    The reference is provenance, not a prerequisite: a key outside the athlete's prefix
    (a mistyped or invented URL) is dropped rather than failing the save. Relative
    segments are refused so a key cannot climb out of that prefix.
    """
    if not resolved_key or not resolved_key.startswith(f"users/{user_id}/"):
        return None
    if not fullmatch(r"[\w./-]+", resolved_key) or any(
        segment in {"", ".", ".."} for segment in resolved_key.split("/")
    ):
        return None
    return resolved_key


def _metric_ratio(ours: float | None, theirs: float | None) -> float | None:
    if ours is None or theirs is None or ours <= 0 or theirs <= 0:
        return None
    return min(ours, theirs) / max(ours, theirs)


def _image_row_record(row: ImageActivityRow) -> dict[str, Any]:
    """The values read from the image, as stored in ``raw_extraction.image_row``."""
    return row.model_dump(
        mode="json", exclude={"confirmed_distinct", "key_change_confirmation"}, exclude_none=True
    )


def _replay_sport_key(declared: str) -> str:
    bucket = resolve_image_sport(declared).sport
    # `general` is not a sport identity: e.g. tennis and soccer both land there.
    return declared.strip().casefold() if bucket == UNKNOWN_SPORT else bucket


def _same_image_row(row: ImageActivityRow, stored: Any) -> bool:
    if not isinstance(stored, dict) or not isinstance(sport := stored.get("sport"), str):
        return False
    return {**stored, "sport": row.sport} == _image_row_record(row) and (
        _replay_sport_key(sport) == _replay_sport_key(row.sport)
    )


def _similarity(row: ImageActivityRow, sport: str, existing: Activity) -> float | None:
    """Score a same-day candidate, or ``None`` when it cannot be the same workout."""
    if existing.activity_date != row.activity_date:
        return None
    # Not every stored sport is a canonical bucket, so compare buckets, not spellings.
    existing_sport = canonical_sport(existing.sport) or existing.sport
    # A generic label on either side carries no sport evidence, so it cannot rule out a match.
    if sport != existing_sport and UNKNOWN_SPORT not in (sport, existing_sport):
        return None
    score = 1.0
    for ratio in (
        _metric_ratio(row.duration_seconds, existing.duration_seconds),
        _metric_ratio(row.distance_meters, existing.distance_meters),
    ):
        if ratio is None:
            continue
        if ratio < _DISTINCT_METRIC_RATIO:
            return None
        score *= ratio
    return score


def _is_exact_replay(
    row: ImageActivityRow, existing: Activity, image_object_key: str | None
) -> bool:
    """Whether ``existing`` is this exact image row, saved by an earlier call.

    Exact replays are reserved before heuristic matching so retrying a partially saved
    batch cannot let an earlier row take the stored activity that proves a later row
    already saved. Confirmed rows match only confirmed saves so confirming a second
    identical session still saves when an earlier unconfirmed copy exists; unconfirmed
    rows leave confirmed saves for confirmed rows in the exact pass before falling back
    to heuristic matching.
    """
    raw = existing.raw_extraction or {}
    return (
        existing.source == IMAGE_ACTIVITY_SOURCE
        and existing.source_file_key == image_object_key
        and (raw.get("athlete_confirmed_distinct") is True) == bool(row.confirmed_distinct)
        and _same_image_row(row, raw.get("image_row"))
    )


def _same_key_reread(row: ImageActivityRow, activity: Activity, image_key: str | None) -> bool:
    stored = (activity.raw_extraction or {}).get("image_row")
    if (
        image_key is None
        or activity.source_file_key != image_key
        or activity.source != IMAGE_ACTIVITY_SOURCE
        or not isinstance(stored, dict)
        or stored.get("activity_date") != row.activity_date.isoformat()
        or not isinstance(sport := stored.get("sport"), str)
        or _replay_sport_key(sport) != _replay_sport_key(row.sport)
        or _same_image_row(row, stored)
    ):
        return False
    comparable = [
        (incoming, stored[field])
        for field, incoming in (
            ("duration_seconds", row.duration_seconds),
            ("distance_meters", row.distance_meters),
        )
        if incoming is not None and stored.get(field) is not None
    ]
    return bool(comparable) and all(incoming == prior for incoming, prior in comparable)


def _confirmation_token(
    image_object_key: str | None,
    values: dict[str, Any],
    replay_candidates: Sequence[Activity],
    same_day_candidates: Sequence[Activity],
) -> str:
    replay_ids = sorted((str(a.id), a.source_file_key) for a in replay_candidates)
    same_day_ids = sorted(str(a.id) for a in same_day_candidates)
    state = dumps([image_object_key, values, replay_ids, same_day_ids], sort_keys=True)
    return sha256(state.encode()).hexdigest()


def _same_image_different_row(
    row: ImageActivityRow, activity: Activity, image_object_key: str | None
) -> bool:
    # A different row from this same image is evidence of another workout,
    # not a heuristic match. Without a key we cannot establish that link.
    return (
        image_object_key is not None
        and activity.source == IMAGE_ACTIVITY_SOURCE
        and activity.source_file_key == image_object_key
        and isinstance((activity.raw_extraction or {}).get("image_row"), dict)
        and not _same_image_row(row, (activity.raw_extraction or {}).get("image_row"))
    )


def _ambiguous_replay(
    row: ImageActivityRow,
    candidates: Sequence[Activity],
    image_object_key: str | None,
    same_day_candidates: Sequence[Activity],
) -> ImageRowDecision | None:
    rereads = [a for a in candidates if _same_key_reread(row, a, image_object_key)]
    # A missing key makes a confirmed or date-corrected equal row ambiguous.
    key_changes = [
        activity
        for activity in candidates
        if activity.source == IMAGE_ACTIVITY_SOURCE
        and (activity.source_file_key is None) != (image_object_key is None)
        and (
            (
                row.confirmed_distinct
                and (activity.raw_extraction or {}).get("athlete_confirmed_distinct") is True
            )
            or activity.activity_date != row.activity_date
        )
        and _same_image_row(row, (activity.raw_extraction or {}).get("image_row"))
    ]
    possible = rereads + key_changes
    # A previously held replay can cease to qualify before the athlete replies.
    # A supplied token must still cover any now-visible same-day matches.
    if not possible and not (
        row.confirmed_distinct and row.key_change_confirmation and same_day_candidates
    ):
        return None
    # Scope the coach's confirmation to this row, incoming key, possible replays, and
    # same-day heuristic candidates so a recording arriving before the resend does not
    # slip past confirmed_distinct. This is a state token, not authorization or row identity.
    values = {**_image_row_record(row), "sport": _replay_sport_key(row.sport)}
    confirmation_token = _confirmation_token(
        image_object_key, values, possible, same_day_candidates
    )
    # Disclose every candidate covered by the token, not just the first match.
    # A large set must be reconciled separately rather than silently truncated.
    all_candidates = {str(a.id): a for a in (*possible, *same_day_candidates)}
    if len(all_candidates) > MAX_CONFIRMATION_CANDIDATES:
        return ImageRowDecision(
            "needs_confirmation",
            reason=(
                "Too many possible existing workouts to confirm here; "
                "reconcile the training log first."
            ),
        )
    disclosed = tuple(all_candidates[key] for key in sorted(all_candidates))
    if row.confirmed_distinct and row.key_change_confirmation == confirmation_token:
        return None
    possible_ids = {str(a.id) for a in possible}
    other_same_day = [a for a in same_day_candidates if str(a.id) not in possible_ids]
    if row.confirmed_distinct and other_same_day and row.key_change_confirmation is not None:
        return ImageRowDecision(
            "needs_confirmation",
            reason=(
                "A matching workout on this date is now logged; confirm this is another workout."
            ),
            existing=other_same_day[0],
            confirmation_token=confirmation_token,
            possible_existing=disclosed,
        )
    return ImageRowDecision(
        "needs_confirmation",
        reason=(
            "The same image has a similar saved row with different details."
            if rereads
            else "The image reference changed and this may be an already logged workout."
        ),
        existing=possible[0],
        confirmation_token=confirmation_token,
        possible_existing=disclosed,
    )


def _invalid_reason(row: ImageActivityRow, today: date) -> str | None:
    if row.activity_date > today + _FUTURE_DATE_TOLERANCE:
        return "activity_date is in the future"
    if row.duration_seconds is None and row.distance_meters is None:
        return "no duration or distance was read for this row"
    return None


def _assign_one_to_one(options: dict[int, list[Activity]]) -> dict[int, Activity]:
    """Match as many rows as possible, each to a different existing activity.

    Augmenting paths (Kuhn's algorithm): a row may give up its preferred activity to a row
    that has no other candidate, so a greedy first pick never leaves a logged workout to be
    saved again. Options are ordered best first, so closer matches win when it does not
    cost a match.
    """
    owners: dict[str, int] = {}

    def claim(index: int, seen: set[str]) -> bool:
        for activity in options[index]:
            key = str(activity.id)
            if key in seen:
                continue
            seen.add(key)
            if key not in owners or claim(owners[key], seen):
                owners[key] = index
                return True
        return False

    for index in options:
        claim(index, set())
    by_id = {str(activity.id): activity for row in options.values() for activity in row}
    return {index: by_id[key] for key, index in owners.items()}


def _heuristic_candidates(row: ImageActivityRow, candidates: Sequence[Activity]) -> list[Activity]:
    sport = resolve_image_sport(row.sport).sport
    scored = [
        (score, activity)
        for activity in candidates
        if (score := _similarity(row, sport, activity)) is not None
    ]
    return [activity for _, activity in sorted(scored, key=lambda p: -p[0])]


def plan_image_rows(
    rows: Sequence[ImageActivityRow],
    existing: Iterable[Activity],
    *,
    today: date,
    image_object_key: str | None = None,
) -> list[ImageRowDecision]:
    """Decide each row against the activities that existed before this call.

    Rows in one call are never compared with each other: the image lists them as separate
    workouts, and two identical commutes on one day are real. Exact stored-row replays are
    reserved one-to-one before heuristic matching runs on the remaining rows and
    activities, so retrying a partially saved batch cannot let an earlier row take the
    activity that proves a later row was already saved. Each existing activity can absorb
    at most one row, so one synced ride cannot hide two rides read from the image.
    """
    candidates = [
        activity
        for activity in existing
        if activity.id is not None and activity.presentation_state == "active"
    ]
    invalid = {
        index: reason
        for index, row in enumerate(rows)
        if (reason := _invalid_reason(row, today)) is not None
    }
    exact_options = {
        index: exact
        for index, row in enumerate(rows)
        if index not in invalid
        and (exact := [a for a in candidates if _is_exact_replay(row, a, image_object_key)])
    }
    matches = _assign_one_to_one(exact_options)

    used_ids = {str(activity.id) for activity in matches.values()}
    remaining_candidates = [a for a in candidates if str(a.id) not in used_ids]
    same_day_by_row = {
        index: _heuristic_candidates(
            row,
            [
                a
                for a in remaining_candidates
                if not _same_image_different_row(row, a, image_object_key)
            ],
        )
        for index, row in enumerate(rows)
        if index not in invalid and index not in matches
    }
    # Exact replays reserve their activity; heuristic matches do not erase evidence
    # that another row may be a corrected replay or a changed transcription.
    ambiguities = {
        index: ambiguity
        for index, row in enumerate(rows)
        if index in same_day_by_row
        and (
            ambiguity := _ambiguous_replay(
                row, remaining_candidates, image_object_key, same_day_by_row[index]
            )
        )
    }
    # Match rows without a replay hold first so a held row cannot take a sibling's only
    # same-day match, while still reporting an uncontested same-day duplicate before
    # asking to confirm an earlier image save (avoiding a confirmed_distinct bypass).
    heuristic_options = {
        index: same_day_by_row[index]
        for in_ambiguities in (False, True)
        for index, row in enumerate(rows)
        if index in same_day_by_row
        and not row.confirmed_distinct
        and (index in ambiguities) is in_ambiguities
    }
    matches.update(_assign_one_to_one(heuristic_options))

    decisions = []
    for index in range(len(rows)):
        if index in invalid:
            decisions.append(ImageRowDecision("invalid", reason=invalid[index]))
        elif index in matches:
            decisions.append(ImageRowDecision("duplicate", existing=matches[index]))
        else:
            decisions.append(ambiguities.get(index) or ImageRowDecision("save"))
    return decisions


def build_image_activity(
    row: ImageActivityRow,
    *,
    user_id: str,
    source_app: str | None,
    image_object_key: str | None,
) -> Activity:
    """Build the ``screenshot_extract`` activity for one row, recording where it came from."""
    resolution = resolve_image_sport(row.sport)
    raw_extraction: dict[str, Any] = {
        "entered_from": "image",
        "image_row": _image_row_record(row),
        "declared_sport": row.sport,
        "sport_source": resolution.source,
        "sport_confidence": resolution.confidence,
    }
    if source_app is not None:
        raw_extraction["source_app"] = source_app
    if image_object_key is not None:
        raw_extraction["image_object_key"] = image_object_key
    if row.tss is not None:
        raw_extraction["tss_source"] = "image"
    if row.confirmed_distinct:
        raw_extraction["athlete_confirmed_distinct"] = True
    activity = Activity(
        user_id=user_id,
        sport=resolution.sport,
        activity_date=row.activity_date,
        duration_seconds=row.duration_seconds,
        distance_meters=row.distance_meters,
        elevation_gain_meters=row.elevation_gain_meters,
        avg_hr_bpm=row.avg_hr_bpm,
        max_hr_bpm=row.max_hr_bpm,
        avg_power_watts=row.avg_power_watts,
        tss=row.tss,
        source=IMAGE_ACTIVITY_SOURCE,
        # The activity_sources bootstrap copies this to object_key, linking the evidence
        # row to the image the values were read from.
        source_file_key=image_object_key,
        raw_extraction=raw_extraction,
        summary_schema_version=SUMMARY_SCHEMA_VERSION,
    )
    activity.activity_summary = build_activity_summary_from_fields(activity)
    return activity


def activity_brief(activity: Activity) -> dict[str, object]:
    """The fields the coach needs to report a row, without the full stored payload."""
    return {
        "id": activity.id,
        "activity_date": activity.activity_date.isoformat(),
        "sport": activity.sport,
        "duration_seconds": activity.duration_seconds,
        "distance_meters": activity.distance_meters,
        "tss": activity.tss,
        "source": activity.source,
    }
