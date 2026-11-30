import pytest

from backend.engine.gpx_parser import _normalize_tcx_sport
from backend.engine.sport import CANONICAL_SPORTS, canonical_sport, normalize_sport
from backend.services.activity_text import ActivityTextExtraction
from backend.services.intervals import map_intervals_activity


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ("Trail_Run", "running"),
        ("trail run", "running"),
        ("TrailRun", "running"),
        ("  RIDE  ", "cycling"),
        ("mountain-biking", "cycling"),
        ("Open Water Swim", "swimming"),
        ("Hike", "hiking"),
        ("rowing", "rowing"),
        ("Walk", "walking"),
        ("Surf", "surfing"),
        ("Surfing", "surfing"),
        ("windsurfing", None),
        ("Kayak", "kayaking"),
        ("kayaking", "kayaking"),
        ("stand_up_paddleboarding", "stand_up_paddleboarding"),
        ("stand-up paddleboard", "stand_up_paddleboarding"),
        ("SUP", "stand_up_paddleboarding"),
        ("paddling", None),
        ("strength_training", "strength"),
        ("Weight Training", "strength"),
        ("WeightTraining", "strength"),
        ("gym", "strength"),
        ("Yoga", "yoga"),
        ("flexibility_training", "mobility"),
        ("1", None),
        ("kitesurfing", None),
        ("", None),
        (None, None),
    ],
)
def test_canonical_sport_normalizes_known_dialects(declared: object, expected: str | None) -> None:
    assert canonical_sport(declared) == expected


def test_canonical_sport_does_not_guess_fit_training() -> None:
    # FIT `training` covers strength, yoga, mobility and cardio alike; only its
    # sub_sport can say which, so the bare word must stay unrecognised.
    assert canonical_sport("training") is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Strength Training", "strength"),
        ("Kite Surfing", "kite_surfing"),
        ("  ", None),
        (None, None),
    ],
)
def test_normalize_sport_keeps_unrecognised_words_in_snake_case(
    value: object, expected: str | None
) -> None:
    assert normalize_sport(value) == expected


def test_every_canonical_value_is_its_own_canonical_form() -> None:
    for sport in CANONICAL_SPORTS - {"general"}:
        assert canonical_sport(sport) == sport


@pytest.mark.parametrize(
    ("intervals_type", "expected"),
    [
        ("Ride", "cycling"),
        ("VirtualRide", "cycling"),
        ("EBikeRide", "cycling"),
        ("EMountainBikeRide", "cycling"),
        ("MountainBikeRide", "cycling"),
        ("GravelRide", "cycling"),
        ("Handcycle", "cycling"),
        ("Velomobile", "cycling"),
        ("Run", "running"),
        ("VirtualRun", "running"),
        ("TrailRun", "running"),
        ("Swim", "swimming"),
        ("Rowing", "rowing"),
        ("Hike", "hiking"),
        ("Walk", "walking"),
        ("Snowshoe", "walking"),
        ("WeightTraining", "strength"),
        ("Crossfit", "strength"),
        ("Yoga", "yoga"),
        # Not in the old Intervals map: stays unknown rather than guessed.
        ("Workout", "general"),
    ],
)
def test_intervals_sync_keeps_its_previous_mapping(intervals_type: str, expected: str) -> None:
    activity = map_intervals_activity(
        "user-1",
        {"id": "activity-1", "type": intervals_type, "start_date_local": "2026-07-14T08:30:00"},
    )

    assert activity is not None
    assert activity.sport == expected


def test_intervals_sync_recognizes_surfing() -> None:
    activity = map_intervals_activity(
        "user-1",
        {"id": "activity-1", "type": "Surfing", "start_date_local": "2026-07-14T08:30:00"},
    )
    assert activity is not None
    assert activity.sport == "surfing"


@pytest.mark.parametrize(
    ("intervals_type", "expected"),
    [
        ("Kayaking", "kayaking"),
        ("StandUpPaddling", "stand_up_paddleboarding"),
        ("SUP", "stand_up_paddleboarding"),
    ],
)
def test_intervals_water_sports(intervals_type: str, expected: str) -> None:
    activity = map_intervals_activity(
        "user-1",
        {"id": "activity-1", "type": intervals_type, "start_date_local": "2026-07-14T08:30:00"},
    )
    assert activity is not None
    assert activity.sport == expected


def test_text_extraction_canonicalizes_sport() -> None:
    extraction = ActivityTextExtraction.model_validate({"sport": "strength_training"})

    assert extraction.sport == "strength"


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ("Biking", "cycling"),
        ("Running", "running"),
        ("Walk", "walking"),
        ("Snowboarding", "downhillskiing"),
        ("Other", "other"),
        (None, "general"),
    ],
)
def test_tcx_sport_goes_through_the_shared_vocabulary(declared: str | None, expected: str) -> None:
    assert _normalize_tcx_sport(declared) == expected
