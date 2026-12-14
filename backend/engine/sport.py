"""One sport vocabulary for every ingestion path (issue #604).

Activities arrive from FIT/GPX/TCX uploads, Intervals sync, chat text, and coach edits,
and each source spells the same sport differently (`Ride`, `virtualride`,
`strength_training`, `WeightTraining`, ...). Sport is a hard equality gate in plan
matching (`backend/services/compliance.py`), so two spellings of one sport can fail
to match. Every ingestion path and the matcher collapse to the same small set of
endurance buckets instead of keeping its own table.

The buckets group sports that produce the same training stimulus: e-bike and mountain
biking are still ``cycling``; inline skating and cross-country skiing join ``running``;
and kayaking / canoeing / stand-up paddleboarding join ``rowing`` because a paddle sport
is a paddle sport. Sports that do not map onto an endurance bucket (team sports,
motorsport, towed water sports, other snow sports, ...) fold into ``general`` rather than
minting one category each. The source's own spelling is
still preserved where it matters: FIT recordings keep their decoded ``sport`` and
``sub_sport`` in the activity summary, so the collapse loses nothing downstream can use.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

# What we call a sport we cannot determine. A permitted value in the
# `sport_thresholds` check constraint, so nothing downstream needs to learn it.
UNKNOWN_SPORT = "general"

SportSource = Literal["sport", "sub_sport", "declared_type", "pace", "unknown"]
SportConfidence = Literal["low", "medium", "high"]
_UNSPECIFIED_SPORT_KEYS = frozenset(
    {"", "all", "general", "generic", "invalid", "other", "unknown"}
)


@dataclass(frozen=True)
class SportResolution:
    """The saved bucket and what chose it; advisory candidates are separate evidence."""

    sport: str
    source: SportSource

    @property
    def confidence(self) -> SportConfidence:
        if self.source == "unknown":
            return "low"
        return "medium" if self.source == "pace" else "high"


# Keys are alphanumeric-only casefolded spellings; see `_alias_key`. ``Training`` is
# deliberately absent: FIT's top-level `training` covers strength, yoga, mobility and
# cardio sessions alike, so it is resolved through the file's `sub_sport` (see
# `resolve_sport`).
_SPORT_ALIASES: Mapping[str, str] = {
    # cycling — e-bikes and mountain bikes are still cycling.
    "bike": "cycling",
    "biking": "cycling",
    "cycle": "cycling",
    "cycling": "cycling",
    "ebike": "cycling",
    "ebikeride": "cycling",
    "ebiking": "cycling",
    "emountainbikeride": "cycling",
    "gravelride": "cycling",
    "handcycle": "cycling",
    "mountainbikeride": "cycling",
    "mountainbiking": "cycling",
    "mtb": "cycling",
    "ride": "cycling",
    "roadcycling": "cycling",
    "velomobile": "cycling",
    "virtualride": "cycling",
    # running — gliding endurance sports have a similar sustained aerobic stimulus.
    "run": "running",
    "running": "running",
    "crosscountryskiing": "running",
    "inlineskating": "running",
    "trailrun": "running",
    "trailrunning": "running",
    "virtualrun": "running",
    "wheelchairpushrun": "running",
    # swimming
    "openwaterswim": "swimming",
    "swim": "swimming",
    "swimming": "swimming",
    # paddling family: rowing, kayaking, canoeing and SUP are one stimulus.
    "canoeing": "rowing",
    "kayak": "rowing",
    "kayaking": "rowing",
    "paddling": "rowing",
    "row": "rowing",
    "rowing": "rowing",
    "standuppaddleboard": "rowing",
    "standuppaddleboarding": "rowing",
    "standuppaddling": "rowing",
    "sup": "rowing",
    # hiking
    "hike": "hiking",
    "hiking": "hiking",
    "mountaineering": "hiking",
    # walking
    "geocaching": "walking",
    "snowshoe": "walking",
    "snowshoeing": "walking",
    "walk": "walking",
    "walking": "walking",
    "wheelchairpushwalk": "walking",
    # strength: matches Intervals' mapping and the plan `workout_type` value
    "crossfit": "strength",
    "gym": "strength",
    "strength": "strength",
    "strengthtraining": "strength",
    "weightlifting": "strength",
    "weights": "strength",
    "weighttraining": "strength",
    # yoga / mobility
    "yoga": "yoga",
    "flexibility": "mobility",
    "flexibilitytraining": "mobility",
    "mobility": "mobility",
    "stretching": "mobility",
    # generic aerobic conditioning
    "cardio": "cardio",
    "hiit": "cardio",
    "jumprope": "cardio",
    # Recognised Garmin sports that are not an endurance bucket fold to `general`
    # rather than each getting its own category.
    "alpineskiing": "general",
    "americanfootball": "general",
    "archery": "general",
    "baseball": "general",
    "basketball": "general",
    "boating": "general",
    "boxing": "general",
    "cricket": "general",
    "dance": "general",
    "discgolf": "general",
    "diving": "general",
    "downhillskiing": "general",
    "driving": "general",
    "fishing": "general",
    "fitnessequipment": "general",
    "floorclimbing": "general",
    "flying": "general",
    "general": "general",
    "generic": "general",
    "golf": "general",
    "grinding": "general",
    "hanggliding": "general",
    "hockey": "general",
    "horsebackriding": "general",
    "hunting": "general",
    "iceskating": "general",
    "jumpmaster": "general",
    "kitesurfing": "general",
    "lacrosse": "general",
    "meditation": "general",
    "mixedmartialarts": "general",
    "motorcycling": "general",
    "motorsports": "general",
    "multisport": "general",
    "parasport": "general",
    "poolapnea": "general",
    "racket": "general",
    "rafting": "general",
    "rockclimbing": "general",
    "rugby": "general",
    "sailing": "general",
    "shooting": "general",
    "skydiving": "general",
    "snorkeling": "general",
    "snowboarding": "general",
    "snowmobiling": "general",
    "soccer": "general",
    "surf": "general",
    "surfing": "general",
    "tactical": "general",
    "teamsport": "general",
    "tennis": "general",
    "transition": "general",
    "videogaming": "general",
    "volleyball": "general",
    "wakeboarding": "general",
    "wakesurfing": "general",
    "waterskiing": "general",
    "watersport": "general",
    "watertubing": "general",
    "windsurfing": "general",
    "wintersport": "general",
}

# ``sub_sport`` resolutions for the only ambiguous FIT parent, `training`. Anything
# unlisted stays `general` rather than being guessed. Garmin enum names are keyed with
# underscores stripped, matching `_alias_key`.
_SUB_SPORT_RESOLUTIONS: Mapping[str, str] = {
    "cardiotraining": "cardio",
    "flexibilitytraining": "mobility",
    "strengthtraining": "strength",
    "yoga": "yoga",
}

# FIT IDs from Garmin's official `Sport` enum (profile 21.222.0).
_GARMIN_SPORT_NAMES_BY_ID: Mapping[int, str] = {
    0: "generic",
    1: "running",
    2: "cycling",
    3: "transition",
    4: "fitness_equipment",
    5: "swimming",
    6: "basketball",
    7: "soccer",
    8: "tennis",
    9: "american_football",
    10: "training",
    11: "walking",
    12: "cross_country_skiing",
    13: "alpine_skiing",
    14: "snowboarding",
    15: "rowing",
    16: "mountaineering",
    17: "hiking",
    18: "multisport",
    19: "paddling",
    20: "flying",
    21: "e_biking",
    22: "motorcycling",
    23: "boating",
    24: "driving",
    25: "golf",
    26: "hang_gliding",
    27: "horseback_riding",
    28: "hunting",
    29: "fishing",
    30: "inline_skating",
    31: "rock_climbing",
    32: "sailing",
    33: "ice_skating",
    34: "sky_diving",
    35: "snowshoeing",
    36: "snowmobiling",
    37: "stand_up_paddleboarding",
    38: "surfing",
    39: "wakeboarding",
    40: "water_skiing",
    41: "kayaking",
    42: "rafting",
    43: "windsurfing",
    44: "kitesurfing",
    45: "tactical",
    46: "jumpmaster",
    47: "boxing",
    48: "floor_climbing",
    49: "baseball",
    53: "diving",
    56: "shooting",
    58: "winter_sport",
    59: "grinding",
    62: "hiit",
    63: "video_gaming",
    64: "racket",
    65: "wheelchair_push_walk",
    66: "wheelchair_push_run",
    67: "meditation",
    68: "para_sport",
    69: "disc_golf",
    70: "team_sport",
    71: "cricket",
    72: "rugby",
    73: "hockey",
    74: "lacrosse",
    75: "volleyball",
    76: "water_tubing",
    77: "wakesurfing",
    78: "water_sport",
    79: "archery",
    80: "mixed_martial_arts",
    81: "motor_sports",
    82: "snorkeling",
    83: "dance",
    84: "jump_rope",
    85: "pool_apnea",
    86: "mobility",
    87: "geocaching",
    88: "canoeing",
    254: "all",
    255: "invalid",
}

# FIT IDs from the official `SubSport` enum (same profile).
_GARMIN_SUB_SPORT_NAMES_BY_ID: Mapping[int, str] = {
    0: "generic",
    1: "treadmill",
    2: "street",
    3: "trail",
    4: "track",
    5: "spin",
    6: "indoor_cycling",
    7: "road",
    8: "mountain",
    9: "downhill",
    10: "recumbent",
    11: "cyclocross",
    12: "hand_cycling",
    13: "track_cycling",
    14: "indoor_rowing",
    15: "elliptical",
    16: "stair_climbing",
    17: "lap_swimming",
    18: "open_water",
    19: "flexibility_training",
    20: "strength_training",
    21: "warm_up",
    22: "match",
    23: "exercise",
    24: "challenge",
    25: "indoor_skiing",
    26: "cardio_training",
    27: "indoor_walking",
    28: "e_bike_fitness",
    29: "bmx",
    30: "casual_walking",
    31: "speed_walking",
    32: "bike_to_run_transition",
    33: "run_to_bike_transition",
    34: "swim_to_bike_transition",
    35: "atv",
    36: "motocross",
    37: "backcountry",
    38: "resort",
    39: "rc_drone",
    40: "wingsuit",
    41: "whitewater",
    42: "skate_skiing",
    43: "yoga",
    44: "pilates",
    45: "indoor_running",
    46: "gravel_cycling",
    47: "e_bike_mountain",
    48: "commuting",
    49: "mixed_surface",
    50: "navigate",
    51: "track_me",
    52: "map",
    53: "single_gas_diving",
    54: "multi_gas_diving",
    55: "gauge_diving",
    56: "apnea_diving",
    57: "apnea_hunting",
    58: "virtual_activity",
    59: "obstacle",
    62: "breathing",
    63: "ccr_diving",
    65: "sail_race",
    66: "expedition",
    67: "ultra",
    68: "indoor_climbing",
    69: "bouldering",
    70: "hiit",
    71: "indoor_grinding",
    72: "hunting_with_dogs",
    73: "amrap",
    74: "emom",
    75: "tabata",
    77: "esport",
    78: "triathlon",
    79: "duathlon",
    80: "brick",
    81: "swim_run",
    82: "adventure_race",
    83: "trucker_workout",
    84: "pickleball",
    85: "padel",
    86: "indoor_wheelchair_walk",
    87: "indoor_wheelchair_run",
    88: "indoor_hand_cycling",
    90: "field",
    91: "ice",
    92: "ultimate",
    93: "platform",
    94: "squash",
    95: "badminton",
    96: "racquetball",
    97: "table_tennis",
    98: "overland",
    99: "trolling_motor",
    110: "fly_canopy",
    111: "fly_paraglide",
    112: "fly_paramotor",
    113: "fly_pressurized",
    114: "fly_navigate",
    115: "fly_timer",
    116: "fly_altimeter",
    117: "fly_wx",
    118: "fly_vfr",
    119: "fly_ifr",
    121: "dynamic_apnea",
    123: "enduro",
    124: "rucking",
    125: "rally",
    126: "pool_triathlon",
    127: "e_bike_enduro",
    147: "station",
    254: "all",
    255: "invalid",
}

CANONICAL_SPORTS: frozenset[str] = frozenset({*_SPORT_ALIASES.values(), UNKNOWN_SPORT})


def _alias_key(value: object) -> str:
    return "".join(char for char in str(value).casefold() if char.isalnum())


def _fit_enum_name(value: object, names_by_id: Mapping[int, str]) -> object:
    """Translate numeric enum values that an older FIT decoder does not know."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return names_by_id.get(value, value)
    if isinstance(value, str) and value.strip().isdigit():
        numeric = int(value.strip())
        return names_by_id.get(numeric, value)
    return value


def supports_running_pace(value: object) -> bool:
    """Whether distance and duration describe actual running, not an aggregate alias.

    Gliding endurance sports share the running load/matching bucket, but their speed is
    not valid evidence for a running threshold. Legacy activities without a separate
    source classification can pass their stored ``sport`` to retain prior eligibility.
    """
    return _alias_key(value) in {"run", "running", "trailrun", "trailrunning", "virtualrun"}


def fit_sport_name(value: object) -> str | None:
    """Return the decoded Garmin sport name, including newer numeric enum IDs."""
    decoded = _fit_enum_name(value, _GARMIN_SPORT_NAMES_BY_ID)
    return str(decoded).lower() if decoded is not None else None


def fit_sub_sport_name(value: object) -> str | None:
    """Return the decoded Garmin sub-sport name, including newer numeric enum IDs."""
    decoded = _fit_enum_name(value, _GARMIN_SUB_SPORT_NAMES_BY_ID)
    return str(decoded).lower() if decoded is not None else None


def canonical_sport(value: object) -> str | None:
    """Map a declared sport onto the canonical set, or ``None`` if unrecognised.

    Casefolds and drops non-alphanumerics, so ``Trail_Run``, ``trail run``, and
    ``TrailRun`` all collapse to the same key. Returning ``None`` rather than
    guessing matters: Strava writes a numeric ``<type>1</type>``, which must fall
    through to inference instead of poisoning the result.
    """
    if value is None:
        return None
    return _SPORT_ALIASES.get(_alias_key(value))


def normalize_sport(value: object) -> str | None:
    """Canonicalize when recognised, otherwise keep the source's word in snake_case.

    For sources whose value is still meaningful when we do not recognise it (chat
    text naming ``orienteering``), so it is stored consistently instead of dropped.
    """
    if value is None:
        return None
    canonical = canonical_sport(value)
    if canonical is not None:
        return canonical
    words = "".join(char if char.isalnum() else " " for char in str(value).casefold()).split()
    return "_".join(words) or None


def is_unspecified_sport(value: str | None) -> bool:
    """Distinguish generic labels from concrete disciplines that bucket to ``general``."""
    return value is None or _alias_key(value) in _UNSPECIFIED_SPORT_KEYS


def correction_discipline_key(value: object) -> str:
    """Keep distinctions used by matching and running metrics, not spelling-only aliases."""
    canonical = canonical_sport(value)
    key = _alias_key(value)
    if canonical == UNKNOWN_SPORT:
        return UNKNOWN_SPORT if key in _UNSPECIFIED_SPORT_KEYS else key
    if canonical == "running" and not supports_running_pace(value):
        return key
    return canonical or UNKNOWN_SPORT


def is_ambiguous_fit_sport(sport: str | None, sub_sport: str | None) -> bool:
    """Whether the decoded FIT labels leave room for a hint without contradicting the file."""
    return is_unspecified_sport(sub_sport) and (
        _alias_key(sport) == "training" or is_unspecified_sport(sport)
    )


def resolve_sport_with_provenance(sport: object, sub_sport: object = None) -> SportResolution:
    """A recognized parent wins; only ``training`` resolves via the FIT sub-sport table."""
    sport_name = fit_sport_name(sport)
    canonical = canonical_sport(sport_name)
    if canonical is not None:
        return SportResolution(
            canonical, "unknown" if is_unspecified_sport(sport_name) else "sport"
        )
    if _alias_key(sport_name) == "training":
        resolved = _SUB_SPORT_RESOLUTIONS.get(_alias_key(fit_sub_sport_name(sub_sport)))
        if resolved is not None:
            return SportResolution(resolved, "sub_sport")
    return SportResolution(UNKNOWN_SPORT, "unknown")


def resolve_sport(sport: object, sub_sport: object = None) -> str:
    """Resolve a declared sport to its bucket, or the existing ``general`` fallback."""
    return resolve_sport_with_provenance(sport, sub_sport).sport
