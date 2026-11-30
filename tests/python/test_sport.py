import pytest

from backend.engine.gpx_parser import _normalize_tcx_sport
from backend.engine.sport import (
    _GARMIN_SPORT_NAMES_BY_ID,
    _GARMIN_SUB_SPORT_NAMES_BY_ID,
    CANONICAL_SPORTS,
    canonical_sport,
    fit_sub_sport_name,
    normalize_sport,
    resolve_sport,
)
from backend.services.activity_text import ActivityTextExtraction
from backend.services.intervals import map_intervals_activity


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ("Trail_Run", "running"),
        ("trail run", "running"),
        ("TrailRun", "running"),
        ("Inline Skating", "running"),
        ("cross-country_skiing", "running"),
        ("  RIDE  ", "cycling"),
        ("mountain-biking", "cycling"),
        ("e_biking", "cycling"),
        ("Open Water Swim", "swimming"),
        ("Hike", "hiking"),
        ("mountaineering", "hiking"),
        ("rowing", "rowing"),
        ("kayaking", "rowing"),
        ("canoeing", "rowing"),
        ("stand_up_paddleboarding", "rowing"),
        ("SUP", "rowing"),
        ("Walk", "walking"),
        ("snowshoeing", "walking"),
        ("strength_training", "strength"),
        ("Weight Training", "strength"),
        ("WeightTraining", "strength"),
        ("gym", "strength"),
        ("Yoga", "yoga"),
        ("flexibility_training", "mobility"),
        ("hiit", "cardio"),
        # Non-endurance Garmin sports fold into the one shared bucket.
        ("surfing", "general"),
        ("surf", "general"),
        ("windsurfing", "general"),
        ("kitesurfing", "general"),
        ("snowboarding", "general"),
        ("basketball", "general"),
        # `training` stays unrecognised so only its sub_sport can resolve it.
        ("training", None),
        ("1", None),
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


# Every Garmin `Sport` enum value (fit-java-sdk, profile 21.222.0), spelled the way
# the FIT decoder writes it, must map somewhere — an endurance bucket or `general`.
# `training`, `all` and `invalid` are the deliberate exceptions: `training` resolves
# via sub_sport, and the latter two are meta values.
_GARMIN_SPORT_ENUM = [
    ("generic", "general"),
    ("running", "running"),
    ("cycling", "cycling"),
    ("transition", "general"),
    ("fitness_equipment", "general"),
    ("swimming", "swimming"),
    ("basketball", "general"),
    ("soccer", "general"),
    ("tennis", "general"),
    ("american_football", "general"),
    ("walking", "walking"),
    ("cross_country_skiing", "running"),
    ("alpine_skiing", "general"),
    ("snowboarding", "general"),
    ("rowing", "rowing"),
    ("mountaineering", "hiking"),
    ("hiking", "hiking"),
    ("multisport", "general"),
    ("paddling", "rowing"),
    ("flying", "general"),
    ("e_biking", "cycling"),
    ("motorcycling", "general"),
    ("boating", "general"),
    ("driving", "general"),
    ("golf", "general"),
    ("hang_gliding", "general"),
    ("horseback_riding", "general"),
    ("hunting", "general"),
    ("fishing", "general"),
    ("inline_skating", "running"),
    ("rock_climbing", "general"),
    ("sailing", "general"),
    ("ice_skating", "general"),
    ("sky_diving", "general"),
    ("snowshoeing", "walking"),
    ("snowmobiling", "general"),
    ("stand_up_paddleboarding", "rowing"),
    ("surfing", "general"),
    ("wakeboarding", "general"),
    ("water_skiing", "general"),
    ("kayaking", "rowing"),
    ("rafting", "general"),
    ("windsurfing", "general"),
    ("kitesurfing", "general"),
    ("tactical", "general"),
    ("jumpmaster", "general"),
    ("boxing", "general"),
    ("floor_climbing", "general"),
    ("baseball", "general"),
    ("diving", "general"),
    ("shooting", "general"),
    ("winter_sport", "general"),
    ("grinding", "general"),
    ("hiit", "cardio"),
    ("video_gaming", "general"),
    ("racket", "general"),
    ("wheelchair_push_walk", "walking"),
    ("wheelchair_push_run", "running"),
    ("meditation", "general"),
    ("para_sport", "general"),
    ("disc_golf", "general"),
    ("team_sport", "general"),
    ("cricket", "general"),
    ("rugby", "general"),
    ("hockey", "general"),
    ("lacrosse", "general"),
    ("volleyball", "general"),
    ("water_tubing", "general"),
    ("wakesurfing", "general"),
    ("water_sport", "general"),
    ("archery", "general"),
    ("mixed_martial_arts", "general"),
    ("motor_sports", "general"),
    ("snorkeling", "general"),
    ("dance", "general"),
    ("jump_rope", "cardio"),
    ("pool_apnea", "general"),
    ("mobility", "mobility"),
    ("geocaching", "walking"),
    ("canoeing", "rowing"),
    ("training", None),
    ("all", None),
    ("invalid", None),
]


@pytest.mark.parametrize(("sport", "expected"), _GARMIN_SPORT_ENUM)
def test_every_garmin_sport_enum_value_maps(sport: str, expected: str | None) -> None:
    assert canonical_sport(sport) == expected
    if sport not in {"all", "invalid"}:
        numeric = next(key for key, name in _GARMIN_SPORT_NAMES_BY_ID.items() if name == sport)
        assert resolve_sport(numeric) == resolve_sport(sport)


@pytest.mark.parametrize(("numeric", "expected"), sorted(_GARMIN_SUB_SPORT_NAMES_BY_ID.items()))
def test_every_garmin_sub_sport_id_decodes_to_its_official_name(
    numeric: int, expected: str
) -> None:
    assert fit_sub_sport_name(numeric) == expected
    assert fit_sub_sport_name(expected.upper()) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Strength Training", "strength"),
        # Kitesurfing is a recognised non-endurance sport, so it folds to `general`.
        ("Kite Surfing", "general"),
        # Truly unknown words still survive in snake_case rather than being dropped.
        ("orienteering", "orienteering"),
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
    ("sport", "sub_sport", "expected"),
    [
        # The one ambiguous FIT parent disambiguates through sub_sport.
        ("training", "strength_training", "strength"),
        ("training", "yoga", "yoga"),
        ("training", "flexibility_training", "mobility"),
        ("training", "cardio_training", "cardio"),
        ("training", "pilates", "general"),
        ("training", None, "general"),
        # A recognised parent wins; its sub_sport is only detail.
        ("running", "trail", "running"),
        ("cycling", "indoor_cycling", "cycling"),
        # An unrecognised parent is not rescued by an unrelated sub_sport.
        ("", "strength_training", "general"),
    ],
)
def test_resolve_sport_uses_sub_sport_only_for_training(
    sport: str, sub_sport: str | None, expected: str
) -> None:
    assert resolve_sport(sport, sub_sport) == expected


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
        ("Kayaking", "rowing"),
        ("StandUpPaddling", "rowing"),
        ("SUP", "rowing"),
        ("Hike", "hiking"),
        ("Walk", "walking"),
        ("Snowshoe", "walking"),
        ("WeightTraining", "strength"),
        ("Crossfit", "strength"),
        ("Yoga", "yoga"),
        ("Surfing", "general"),
        # Not in the old Intervals map: stays unknown rather than guessed.
        ("Workout", "general"),
    ],
)
def test_intervals_sync_maps_to_the_shared_buckets(intervals_type: str, expected: str) -> None:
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
        # Snow sports fold into the shared `general` bucket now.
        ("Snowboarding", "general"),
        ("DownhillSkiing", "general"),
        # Truly unknown TCX sports keep their lowercase spelling.
        ("Other", "other"),
        (None, "general"),
    ],
)
def test_tcx_sport_goes_through_the_shared_vocabulary(declared: str | None, expected: str) -> None:
    assert _normalize_tcx_sport(declared) == expected
