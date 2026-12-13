"""Goal-directed weekly load targets: the Load Calibration ramp (issue #631, epic #610 §12/§14).

A build block has to raise CTL, and CTL only rises when the average daily load sits
above it. Holding weekly TSS at about ``7 * CTL`` is maintenance, not building: it is
what made earlier plans flat toward a stated CTL goal. This module turns "current CTL,
goal CTL, weekly hours" into weekly TSS targets that climb at the calibrated ramp,
with reduced weeks on a fixed block shape and an honest ``limited_by`` reason whenever
a week falls short of the band.

The model is the same exponentially weighted average that ``training_load`` uses
(``CTL += (TSS - CTL) / 42`` each day), solved for the constant daily load that moves
CTL by a chosen amount over one week. Everything here is pure and deterministic.

Provisional calibration (epic #610 decisions 12 and 14):

- CTL ramp of about +3/week when CTL is at most 45, and +4 to +8/week above it.
- 3:1 blocks (three build weeks, then a reduced week) by default; 2:1 only for very low
  usual load. No stretch of more than four weeks passes without a reduced week.
- Falling short of the band only because of stated availability is acceptable, and is
  reported as ``limited_by="availability"`` so the coach can say so.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from backend.engine.training_load import CTL_DAYS

DAYS_PER_WEEK = 7

# Fraction of a CTL gap that one week of constant daily load closes under the
# 42-day EWMA: 1 - (1 - 1/42) ** 7 ≈ 0.155.
WEEKLY_CTL_RESPONSE = 1 - (1 - 1 / CTL_DAYS) ** DAYS_PER_WEEK

# CTL at or below this ramps at the lower band (decision 12).
LOW_BAND_CTL_LIMIT = 45.0

# Usual load (CTL) below this is a couch-start or comeback level, which starts on a
# 2:1 block instead of 3:1 (decision 14). Provisional: ~1.5-2 h/week of easy work.
VERY_LOW_USUAL_CTL = 15.0

# A reduced week drops load to this share of the build week before it: a 35% cut,
# inside the 20-35% range the golden scenarios treat as a genuine recovery week.
RECOVERY_WEEK_FACTOR = 0.65

# Weekly TSS one hour of training carries when nothing better is known. 50 TSS/h is
# roughly endurance pace with a little intensity (IF ~0.71). Callers should pass the
# athlete's own observed density when they have it.
DEFAULT_TSS_PER_HOUR = 50.0
MIN_TSS_PER_HOUR = 35.0
MAX_TSS_PER_HOUR = 70.0

# A week counts as on-band when it reaches at least this share of the band's
# lower-edge ramp; small rounding and session granularity should not read as "flat".
_ON_BAND_TOLERANCE = 0.8
# CTL per week a ramp may exceed the band top before it reads as above band. This covers
# whole-TSS rounding (1 TSS/week moves CTL ~0.02), not a planned overshoot.
_ABOVE_BAND_TOLERANCE = 0.1
# A week counts as reduced when it drops to this share of the week before or below.
_REDUCED_WEEK_RATIO = 0.85
MAX_WEEKS_WITHOUT_REDUCTION = 4

WeekKind = Literal["build", "hold", "recovery"]
LimitReason = Literal["availability", "target_reached"]


@dataclass(frozen=True)
class RampBand:
    """CTL change per week the calibration allows, in CTL points."""

    low: float
    target: float
    high: float

    def to_dict(self) -> dict[str, float]:
        return {"low": self.low, "target": self.target, "high": self.high}


def ctl_ramp_band(ctl: float) -> RampBand:
    """Return the provisional Load Calibration ramp band for an athlete at ``ctl``."""
    if ctl <= LOW_BAND_CTL_LIMIT:
        return RampBand(low=3.0, target=3.0, high=5.0)
    return RampBand(low=4.0, target=4.0, high=8.0)


def build_weeks_per_block(usual_ctl: float) -> int:
    """Build weeks before each reduced week: 3:1 by default, 2:1 for very low usual load."""
    return 2 if usual_ctl < VERY_LOW_USUAL_CTL else 3


def maintenance_weekly_tss(ctl: float) -> float:
    """Weekly TSS that holds CTL where it is (CTL is a daily average)."""
    return max(0.0, ctl) * DAYS_PER_WEEK


def weekly_tss_for_ramp(ctl: float, ramp: float) -> float:
    """Weekly TSS, spread evenly, that moves CTL by ``ramp`` points in one week."""
    daily = max(0.0, ctl) + ramp / WEEKLY_CTL_RESPONSE
    return max(0.0, daily) * DAYS_PER_WEEK


def ctl_after_week(ctl: float, weekly_tss: float) -> float:
    """Project CTL after one week of ``weekly_tss`` spread evenly across the days."""
    daily = weekly_tss / DAYS_PER_WEEK
    return daily - (daily - ctl) * (1 - WEEKLY_CTL_RESPONSE)


def ctl_ramp_for_week(ctl: float, weekly_tss: float) -> float:
    """CTL change one week of ``weekly_tss`` produces from ``ctl``."""
    return ctl_after_week(ctl, weekly_tss) - ctl


def clamp_tss_per_hour(value: float | None) -> float:
    """Bound an observed TSS/hour density to a plausible endurance range."""
    if value is None or value <= 0:
        return DEFAULT_TSS_PER_HOUR
    return max(MIN_TSS_PER_HOUR, min(MAX_TSS_PER_HOUR, value))


MIN_DENSITY_SAMPLE_SECONDS = 20 * 60
_MIN_DENSITY_SAMPLES = 3
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def observed_tss_per_hour(sessions: Sequence[tuple[float | None, int | None]]) -> float | None:
    """Median TSS per hour across scored sessions of at least 20 minutes.

    ``sessions`` are ``(tss, duration_seconds)`` pairs. Returns ``None`` with fewer
    than three usable sessions, so a single odd workout never sets the density.
    """
    densities = sorted(
        tss / (duration / 3600)
        for tss, duration in sessions
        if tss is not None and tss > 0 and duration and duration >= MIN_DENSITY_SAMPLE_SECONDS
    )
    if len(densities) < _MIN_DENSITY_SAMPLES:
        return None
    middle = len(densities) // 2
    if len(densities) % 2:
        return densities[middle]
    return (densities[middle - 1] + densities[middle]) / 2


def effective_weekly_hours(stated_hours: float | None, weekly_pattern: dict | None) -> float | None:
    """Weekly hours the athlete can train: the stated total, bounded by the day caps.

    The weekday pattern only bounds the total when every available day carries a
    ``max_hours`` cap; an uncapped available day means the pattern says nothing
    about the weekly total.
    """
    pattern_total: float | None = None
    if weekly_pattern:
        total = 0.0
        for day in _WEEKDAYS:
            entry = weekly_pattern.get(day)
            # A weekday missing from the pattern is available (as the composer reads
            # it) and therefore uncapped.
            entry = entry if isinstance(entry, dict) else {}
            if entry.get("available") is False:
                continue
            cap = entry.get("max_hours")
            if not isinstance(cap, int | float):
                total = -1.0
                break
            total += float(cap)
        pattern_total = total if total >= 0 else None
    candidates = [value for value in (stated_hours, pattern_total) if value is not None]
    return min(candidates) if candidates else None


@dataclass(frozen=True)
class WeekTarget:
    week: int
    kind: WeekKind
    weekly_tss: float
    start_ctl: float
    end_ctl: float
    limited_by: LimitReason | None = None

    @property
    def ctl_change(self) -> float:
        return self.end_ctl - self.start_ctl

    def to_dict(self) -> dict[str, object]:
        return {
            "week": self.week,
            "kind": self.kind,
            "weekly_tss": round(self.weekly_tss),
            "projected_ctl": round(self.end_ctl, 1),
            "ctl_change": round(self.ctl_change, 1),
            "limited_by": self.limited_by,
        }


@dataclass(frozen=True)
class LoadProgression:
    current_ctl: float
    target_ctl: float | None
    band: RampBand
    tss_per_hour: float
    available_hours: float
    build_weeks_per_block: int
    weeks: list[WeekTarget] = field(default_factory=list)

    @property
    def maintenance_weekly_tss(self) -> float:
        return maintenance_weekly_tss(self.current_ctl)

    @property
    def availability_cap_weekly_tss(self) -> float:
        return self.available_hours * self.tss_per_hour

    @property
    def availability_limited(self) -> bool:
        return any(week.limited_by == "availability" for week in self.weeks)

    def to_dict(self) -> dict[str, object]:
        return {
            "current_ctl": round(self.current_ctl, 1),
            "target_ctl": self.target_ctl,
            "ramp_band_ctl_per_week": self.band.to_dict(),
            "maintenance_weekly_tss": round(self.maintenance_weekly_tss),
            "band_weekly_tss": {
                "low": round(weekly_tss_for_ramp(self.current_ctl, self.band.low)),
                "high": round(weekly_tss_for_ramp(self.current_ctl, self.band.high)),
            },
            "available_hours": round(self.available_hours, 1),
            "tss_per_hour": round(self.tss_per_hour, 1),
            "availability_cap_weekly_tss": round(self.availability_cap_weekly_tss),
            "availability_limited": self.availability_limited,
            "block_shape": f"{self.build_weeks_per_block}:1",
            "weeks": [week.to_dict() for week in self.weeks],
        }


def _week_kind_for(week: int, build_weeks: int) -> WeekKind:
    return "recovery" if week % (build_weeks + 1) == 0 else "build"


# Keyword-only inputs that each describe an independent athlete fact or caller
# choice; grouping them into a wrapper type would only rename the same arguments.
def plan_load_progression(  # noqa: PLR0913
    *,
    current_ctl: float,
    target_ctl: float | None,
    available_hours: float,
    weeks: int,
    tss_per_hour: float | None = None,
    hold_from_week: int | None = None,
) -> LoadProgression:
    """Weekly TSS targets that ramp CTL toward ``target_ctl`` within the band.

    Build weeks aim for the band's target ramp, capped by availability
    (``available_hours * tss_per_hour``) and by the goal: once the projected CTL
    reaches ``target_ctl`` the plan holds there. Every ``build_weeks + 1``-th week is
    reduced to ``RECOVERY_WEEK_FACTOR`` of the build week before it, without
    raising CTL past the goal. Weeks from
    ``hold_from_week`` on (event peaks) hold the projected CTL instead of ramping.
    """
    density = clamp_tss_per_hour(tss_per_hour)
    hours = max(0.0, available_hours)
    cap = hours * density
    start_ctl = max(0.0, current_ctl)
    block = build_weeks_per_block(start_ctl)
    band = ctl_ramp_band(start_ctl)

    targets: list[WeekTarget] = []
    ctl = start_ctl
    last_build_tss = min(maintenance_weekly_tss(ctl), cap)
    for week in range(1, weeks + 1):
        kind = _week_kind_for(week, block)
        limited_by: LimitReason | None = None
        if kind == "recovery":
            weekly_tss = last_build_tss * RECOVERY_WEEK_FACTOR
            if target_ctl is not None:
                goal_tss = weekly_tss_for_ramp(ctl, max(0.0, target_ctl - ctl))
                if weekly_tss > goal_tss:
                    weekly_tss = goal_tss
                    limited_by = "target_reached"
        else:
            ramp = ctl_ramp_band(ctl).target
            if hold_from_week is not None and week >= hold_from_week:
                ramp = 0.0
                kind = "hold"
            if target_ctl is not None and ctl + ramp >= target_ctl:
                ramp = max(0.0, target_ctl - ctl)
                limited_by = "target_reached"
                kind = "hold" if ramp == 0 else kind
            weekly_tss = weekly_tss_for_ramp(ctl, ramp)
            if weekly_tss > cap:
                weekly_tss = cap
                limited_by = "availability"
            last_build_tss = weekly_tss
        end_ctl = ctl_after_week(ctl, weekly_tss)
        targets.append(
            WeekTarget(
                week=week,
                kind=kind,
                weekly_tss=weekly_tss,
                start_ctl=ctl,
                end_ctl=end_ctl,
                limited_by=limited_by,
            )
        )
        ctl = end_ctl

    return LoadProgression(
        current_ctl=start_ctl,
        target_ctl=target_ctl,
        band=band,
        tss_per_hour=density,
        available_hours=hours,
        build_weeks_per_block=block,
        weeks=targets,
    )


PlanAssessment = Literal[
    "building_in_band", "below_band", "above_band", "maintenance", "below_maintenance", "unscored"
]
# Mean CTL change per build week inside which a plan only holds fitness.
_MAINTENANCE_RAMP = 1.0


@dataclass(frozen=True)
class PlannedWeekCheck:
    week: int
    planned_tss: float
    start_ctl: float
    ctl_change: float
    reduced: bool
    days: int

    def to_dict(self) -> dict[str, object]:
        return {
            "week": self.week,
            "days": self.days,
            "planned_tss": round(self.planned_tss),
            "projected_ctl_change": round(self.ctl_change, 1),
            "reduced_week": self.reduced,
        }


def _assessment_for(
    build_weeks: list[PlannedWeekCheck], *, availability_capped: bool
) -> PlanAssessment:
    if not build_weeks:
        return "maintenance"
    # The band changes when the projected CTL crosses 45, just as in generation.
    ramps_and_bands = [(week.ctl_change, ctl_ramp_band(week.start_ctl)) for week in build_weeks]
    if any(ramp > band.high + _ABOVE_BAND_TOLERANCE for ramp, band in ramps_and_bands):
        return "above_band"
    total_ramp = sum(ramp for ramp, _ in ramps_and_bands)
    mean_ramp = total_ramp / len(build_weeks)
    if mean_ramp < -_MAINTENANCE_RAMP:
        return "below_maintenance"
    if mean_ramp < _MAINTENANCE_RAMP:
        return "maintenance"
    minimum_total_ramp = sum(band.low for _, band in ramps_and_bands) * _ON_BAND_TOLERANCE
    if total_ramp >= minimum_total_ramp or availability_capped:
        return "building_in_band"
    return "below_band"


def _project_planned_weeks(
    weekly_tss: list[float], *, start_ctl: float, week_days: list[int] | None
) -> list[PlannedWeekCheck]:
    checks: list[PlannedWeekCheck] = []
    ctl = start_ctl
    previous_full_tss = 0.0
    days_by_week = week_days if week_days is not None else [DAYS_PER_WEEK] * len(weekly_tss)
    for week, (planned, days) in enumerate(zip(weekly_tss, days_by_week, strict=True), start=1):
        reduced = False
        if days == DAYS_PER_WEEK:
            change = ctl_ramp_for_week(ctl, planned)
            reduced = previous_full_tss > 0 and planned <= previous_full_tss * _REDUCED_WEEK_RATIO
            previous_full_tss = planned
        else:
            # Smooth over the actual number of days, not an invented full week.
            response = 1 - (1 - 1 / CTL_DAYS) ** days
            change = (planned / days - ctl) * response
        checks.append(PlannedWeekCheck(week, planned, ctl, change, reduced, days))
        ctl += change
    return checks


def _goal_grading_ctl(
    full_weeks: list[PlannedWeekCheck],
    build_weeks: list[PlannedWeekCheck],
    *,
    start_ctl: float,
    goal_threshold: float,
) -> float:
    if not full_weeks:
        return start_ctl
    final_week = full_weeks[-1]
    end_ctl = final_week.start_ctl + final_week.ctl_change
    # A trailing recovery week can lower CTL without undoing a goal-capped build.
    # Only credit the build's finish if there were no unexplained shortfalls on the
    # way up: each build week must either ramp in band or reach/hold the goal.
    if (
        final_week.reduced
        and build_weeks
        and all(
            week.ctl_change >= ctl_ramp_band(week.start_ctl).low * _ON_BAND_TOLERANCE
            or week.start_ctl + week.ctl_change >= goal_threshold
            for week in build_weeks
        )
    ):
        last_build = build_weeks[-1]
        return max(end_ctl, last_build.start_ctl + last_build.ctl_change)
    return end_ctl


# Keyword-only inputs mirroring plan_load_progression, with optional window lengths.
def assess_planned_weeks(  # noqa: PLR0913
    weekly_tss: list[float],
    *,
    current_ctl: float,
    target_ctl: float | None,
    available_hours: float,
    tss_per_hour: float | None = None,
    unscored_sessions: int = 0,
    week_days: list[int] | None = None,
) -> dict[str, Any]:
    """Grade a prescribed sequence of weekly TSS totals against the ramp band.

    Used on plans the coach writes by hand, so the coach sees in the same turn
    whether the plan actually builds, holds (maintenance), or overshoots. Reduced
    weeks are excluded from the ramp average; a plan whose build weeks are capped by
    stated availability can be reported as building in band, but only if it builds.
    The availability limit is reported even if the plan only holds or loses CTL.
    Partial weeks contribute to the CTL projection, not the weekly ramp or cadence grade.
    """
    start_ctl = max(0.0, current_ctl)
    band = ctl_ramp_band(start_ctl)
    cap = max(0.0, available_hours) * clamp_tss_per_hour(tss_per_hour)
    checks = _project_planned_weeks(weekly_tss, start_ctl=start_ctl, week_days=week_days)
    ctl = checks[-1].start_ctl + checks[-1].ctl_change if checks else start_ctl
    full_weeks = [check for check in checks if check.days == DAYS_PER_WEEK]
    build_weeks = [check for check in full_weeks if not check.reduced]
    # Partial days stay in projected_end_ctl but do not affect the goal exception.
    graded_end_ctl = (
        _goal_grading_ctl(
            full_weeks, build_weeks, start_ctl=start_ctl, goal_threshold=target_ctl - 0.5
        )
        if target_ctl is not None
        else start_ctl
    )
    goal_reached = target_ctl is not None and graded_end_ctl >= target_ctl - 0.5
    built_to_goal = (
        goal_reached
        and target_ctl is not None
        and bool(full_weeks)
        and full_weeks[0].start_ctl < min(target_ctl, graded_end_ctl)
    )
    at_cap = all(cap * 0.95 <= check.planned_tss <= cap for check in build_weeks)
    availability_capped = at_cap and any(
        cap < weekly_tss_for_ramp(check.start_ctl, ctl_ramp_band(check.start_ctl).low)
        for check in build_weeks
    )
    assessment = _assessment_for(build_weeks, availability_capped=availability_capped)
    if not full_weeks or (unscored_sessions and not any(w.planned_tss > 0 for w in full_weeks)):
        assessment = "unscored"
    elif built_to_goal and assessment != "above_band":
        assessment = "building_in_band"

    longest_run = run = 0
    for check in full_weeks:
        run = 0 if check.reduced else run + 1
        longest_run = max(longest_run, run)

    return {
        "assessment": assessment,
        "ramp_band_ctl_per_week": band.to_dict(),
        "maintenance_weekly_tss": round(maintenance_weekly_tss(current_ctl)),
        "band_weekly_tss_low": round(weekly_tss_for_ramp(current_ctl, band.low)),
        "availability_cap_weekly_tss": round(cap),
        "availability_limited": availability_capped
        and not goal_reached
        and assessment in {"building_in_band", "maintenance", "below_maintenance"},
        "projected_end_ctl": round(ctl, 1),
        "net_ctl_change": round(ctl - start_ctl, 1),
        "target_ctl": target_ctl,
        "weeks": [check.to_dict() for check in checks],
        "longest_stretch_without_reduced_week": longest_run,
        "missing_reduced_week": longest_run > MAX_WEEKS_WITHOUT_REDUCTION,
        "unscored_sessions": unscored_sessions,
    }
