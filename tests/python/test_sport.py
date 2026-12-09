import pytest

from backend.engine.gpx_parser import _normalize_tcx_sport
from backend.engine.sport import (
    CANONICAL_SPORTS,
    canonical_sport,
    fit_sport_name,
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


# Independent Garmin profile 21.222.0 references. These are deliberately not
# derived from the production lookup tables they verify.
_GARMIN_SPORT_IDS = [
    (0, "generic"),
    (1, "running"),
    (2, "cycling"),
    (3, "transition"),
    (4, "fitness_equipment"),
    (5, "swimming"),
    (6, "basketball"),
    (7, "soccer"),
    (8, "tennis"),
    (9, "american_football"),
    (10, "training"),
    (11, "walking"),
    (12, "cross_country_skiing"),
    (13, "alpine_skiing"),
    (14, "snowboarding"),
    (15, "rowing"),
    (16, "mountaineering"),
    (17, "hiking"),
    (18, "multisport"),
    (19, "paddling"),
    (20, "flying"),
    (21, "e_biking"),
    (22, "motorcycling"),
    (23, "boating"),
    (24, "driving"),
    (25, "golf"),
    (26, "hang_gliding"),
    (27, "horseback_riding"),
    (28, "hunting"),
    (29, "fishing"),
    (30, "inline_skating"),
    (31, "rock_climbing"),
    (32, "sailing"),
    (33, "ice_skating"),
    (34, "sky_diving"),
    (35, "snowshoeing"),
    (36, "snowmobiling"),
    (37, "stand_up_paddleboarding"),
    (38, "surfing"),
    (39, "wakeboarding"),
    (40, "water_skiing"),
    (41, "kayaking"),
    (42, "rafting"),
    (43, "windsurfing"),
    (44, "kitesurfing"),
    (45, "tactical"),
    (46, "jumpmaster"),
    (47, "boxing"),
    (48, "floor_climbing"),
    (49, "baseball"),
    (53, "diving"),
    (56, "shooting"),
    (58, "winter_sport"),
    (59, "grinding"),
    (62, "hiit"),
    (63, "video_gaming"),
    (64, "racket"),
    (65, "wheelchair_push_walk"),
    (66, "wheelchair_push_run"),
    (67, "meditation"),
    (68, "para_sport"),
    (69, "disc_golf"),
    (70, "team_sport"),
    (71, "cricket"),
    (72, "rugby"),
    (73, "hockey"),
    (74, "lacrosse"),
    (75, "volleyball"),
    (76, "water_tubing"),
    (77, "wakesurfing"),
    (78, "water_sport"),
    (79, "archery"),
    (80, "mixed_martial_arts"),
    (81, "motor_sports"),
    (82, "snorkeling"),
    (83, "dance"),
    (84, "jump_rope"),
    (85, "pool_apnea"),
    (86, "mobility"),
    (87, "geocaching"),
    (88, "canoeing"),
    (254, "all"),
    (255, "invalid"),
]
_GARMIN_SPORT_IDS_BY_NAME = {name: numeric for numeric, name in _GARMIN_SPORT_IDS}
_GARMIN_SUB_SPORT_IDS = [
    (0, "generic"),
    (1, "treadmill"),
    (2, "street"),
    (3, "trail"),
    (4, "track"),
    (5, "spin"),
    (6, "indoor_cycling"),
    (7, "road"),
    (8, "mountain"),
    (9, "downhill"),
    (10, "recumbent"),
    (11, "cyclocross"),
    (12, "hand_cycling"),
    (13, "track_cycling"),
    (14, "indoor_rowing"),
    (15, "elliptical"),
    (16, "stair_climbing"),
    (17, "lap_swimming"),
    (18, "open_water"),
    (19, "flexibility_training"),
    (20, "strength_training"),
    (21, "warm_up"),
    (22, "match"),
    (23, "exercise"),
    (24, "challenge"),
    (25, "indoor_skiing"),
    (26, "cardio_training"),
    (27, "indoor_walking"),
    (28, "e_bike_fitness"),
    (29, "bmx"),
    (30, "casual_walking"),
    (31, "speed_walking"),
    (32, "bike_to_run_transition"),
    (33, "run_to_bike_transition"),
    (34, "swim_to_bike_transition"),
    (35, "atv"),
    (36, "motocross"),
    (37, "backcountry"),
    (38, "resort"),
    (39, "rc_drone"),
    (40, "wingsuit"),
    (41, "whitewater"),
    (42, "skate_skiing"),
    (43, "yoga"),
    (44, "pilates"),
    (45, "indoor_running"),
    (46, "gravel_cycling"),
    (47, "e_bike_mountain"),
    (48, "commuting"),
    (49, "mixed_surface"),
    (50, "navigate"),
    (51, "track_me"),
    (52, "map"),
    (53, "single_gas_diving"),
    (54, "multi_gas_diving"),
    (55, "gauge_diving"),
    (56, "apnea_diving"),
    (57, "apnea_hunting"),
    (58, "virtual_activity"),
    (59, "obstacle"),
    (62, "breathing"),
    (63, "ccr_diving"),
    (65, "sail_race"),
    (66, "expedition"),
    (67, "ultra"),
    (68, "indoor_climbing"),
    (69, "bouldering"),
    (70, "hiit"),
    (71, "indoor_grinding"),
    (72, "hunting_with_dogs"),
    (73, "amrap"),
    (74, "emom"),
    (75, "tabata"),
    (77, "esport"),
    (78, "triathlon"),
    (79, "duathlon"),
    (80, "brick"),
    (81, "swim_run"),
    (82, "adventure_race"),
    (83, "trucker_workout"),
    (84, "pickleball"),
    (85, "padel"),
    (86, "indoor_wheelchair_walk"),
    (87, "indoor_wheelchair_run"),
    (88, "indoor_hand_cycling"),
    (90, "field"),
    (91, "ice"),
    (92, "ultimate"),
    (93, "platform"),
    (94, "squash"),
    (95, "badminton"),
    (96, "racquetball"),
    (97, "table_tennis"),
    (98, "overland"),
    (99, "trolling_motor"),
    (110, "fly_canopy"),
    (111, "fly_paraglide"),
    (112, "fly_paramotor"),
    (113, "fly_pressurized"),
    (114, "fly_navigate"),
    (115, "fly_timer"),
    (116, "fly_altimeter"),
    (117, "fly_wx"),
    (118, "fly_vfr"),
    (119, "fly_ifr"),
    (121, "dynamic_apnea"),
    (123, "enduro"),
    (124, "rucking"),
    (125, "rally"),
    (126, "pool_triathlon"),
    (127, "e_bike_enduro"),
    (147, "station"),
    (254, "all"),
    (255, "invalid"),
]


@pytest.mark.parametrize(("sport", "expected"), _GARMIN_SPORT_ENUM)
def test_every_garmin_sport_enum_value_maps(sport: str, expected: str | None) -> None:
    assert canonical_sport(sport) == expected
    if sport not in {"all", "invalid"}:
        assert resolve_sport(_GARMIN_SPORT_IDS_BY_NAME[sport]) == resolve_sport(sport)


@pytest.mark.parametrize(("numeric", "expected"), _GARMIN_SPORT_IDS)
def test_every_garmin_sport_id_decodes_to_its_official_name(numeric: int, expected: str) -> None:
    assert fit_sport_name(numeric) == expected


@pytest.mark.parametrize(("numeric", "expected"), _GARMIN_SUB_SPORT_IDS)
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

    assert extraction.sport == "strength_training"
    assert extraction.sport_bucket == "strength"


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
