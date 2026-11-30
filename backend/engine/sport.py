"""One sport vocabulary for every ingestion path (issue #604).

Activities arrive from FIT/GPX/TCX uploads, Intervals sync, chat text, and coach edits,
and each source spells the same sport differently (`Ride`, `virtualride`,
`strength_training`, `WeightTraining`, ...). Sport is a hard equality gate in plan
matching (`backend/services/compliance.py`), so two spellings of one sport can fail
to match. Supported ingestion paths and the matcher use this shared table; FIT
recordings and plan-workout writes are not yet canonicalized at ingestion.
"""

from __future__ import annotations

from collections.abc import Mapping

# What we call a sport we cannot determine. A permitted value in the
# `sport_thresholds` check constraint, so nothing downstream needs to learn it.
UNKNOWN_SPORT = "general"

# Keys are alphanumeric-only casefolded spellings; see `_alias_key`. Map only what we
# recognise: an unrecognised value must stay distinguishable from a recognised one so
# callers can fall through to inference (uploads) or keep the source's own word (text).
#
# Deliberately absent: FIT's top-level `training`. It covers strength, yoga, mobility
# and cardio sessions alike, so it is resolved only through the file's `sub_sport`.
_SPORT_ALIASES: Mapping[str, str] = {
    # cycling
    "bike": "cycling",
    "biking": "cycling",
    "cycle": "cycling",
    "cycling": "cycling",
    "ebikeride": "cycling",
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
    # running
    "run": "running",
    "running": "running",
    "trailrun": "running",
    "trailrunning": "running",
    "virtualrun": "running",
    # swimming
    "openwaterswim": "swimming",
    "swim": "swimming",
    "swimming": "swimming",
    # rowing
    "row": "rowing",
    "rowing": "rowing",
    # hiking / walking
    "hike": "hiking",
    "hiking": "hiking",
    "snowshoe": "walking",
    "walk": "walking",
    "walking": "walking",
    # strength: matches Intervals' mapping and the plan `workout_type` value
    "crossfit": "strength",
    "gym": "strength",
    "strength": "strength",
    "strengthtraining": "strength",
    "weightlifting": "strength",
    "weights": "strength",
    "weighttraining": "strength",
    # Water sports stay distinct: a surf session is not swimming or windsurfing.
    "surf": "surfing",
    "surfing": "surfing",
    "kayak": "kayaking",
    "kayaking": "kayaking",
    "standuppaddleboard": "stand_up_paddleboarding",
    "standuppaddleboarding": "stand_up_paddleboarding",
    "standuppaddling": "stand_up_paddleboarding",
    "sup": "stand_up_paddleboarding",
    # yoga / mobility
    "yoga": "yoga",
    "flexibility": "mobility",
    "flexibilitytraining": "mobility",
    "mobility": "mobility",
    "stretching": "mobility",
}

CANONICAL_SPORTS: frozenset[str] = frozenset({*_SPORT_ALIASES.values(), UNKNOWN_SPORT})


def _alias_key(value: object) -> str:
    return "".join(char for char in str(value).casefold() if char.isalnum())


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
    text naming ``kitesurfing``), so it is stored consistently instead of dropped.
    """
    if value is None:
        return None
    canonical = canonical_sport(value)
    if canonical is not None:
        return canonical
    words = "".join(char if char.isalnum() else " " for char in str(value).casefold()).split()
    return "_".join(words) or None
