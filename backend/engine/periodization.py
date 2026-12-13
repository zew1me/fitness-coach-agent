"""Periodization logic for training plan skeleton generation.

Seiler-influenced phase selection, weekly TSS targets, and workout type distribution.
Works backward from target event date to allocate Base → Build → Peak → Taper.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from backend.engine.load_progression import LoadProgression, plan_load_progression


@dataclass(frozen=True)
class PhaseTemplate:
    name: str
    min_weeks: int
    max_weeks: int
    z1_z2_pct: int  # percentage of TSS in Z1-Z2
    weekly_tss_ramp_pct: float  # per-week increase (e.g., 0.05 = 5%)
    max_hiit_per_week: int
    description: str


PHASE_TEMPLATES = {
    "base": PhaseTemplate(
        name="Base",
        min_weeks=4,
        max_weeks=8,
        z1_z2_pct=80,
        weekly_tss_ramp_pct=0.04,
        max_hiit_per_week=2,
        description="Aerobic volume building. Mostly Z1-Z2 with light tempo.",
    ),
    "build": PhaseTemplate(
        name="Build",
        min_weeks=4,
        max_weeks=6,
        z1_z2_pct=75,
        weekly_tss_ramp_pct=0.06,
        max_hiit_per_week=3,
        description="Threshold and VO2max development. Increasing intensity.",
    ),
    "peak": PhaseTemplate(
        name="Peak",
        min_weeks=2,
        max_weeks=3,
        z1_z2_pct=70,
        weekly_tss_ramp_pct=0.0,
        max_hiit_per_week=3,
        description="Race-specific sharpening. Intensity high, volume steady or decreasing.",
    ),
    "taper": PhaseTemplate(
        name="Taper",
        min_weeks=1,
        max_weeks=2,
        z1_z2_pct=80,
        weekly_tss_ramp_pct=-0.35,
        max_hiit_per_week=2,
        description="Volume drops 30-50%. Maintain intensity. Freshness before event.",
    ),
    "recovery": PhaseTemplate(
        name="Recovery",
        min_weeks=1,
        max_weeks=1,
        z1_z2_pct=90,
        weekly_tss_ramp_pct=-0.40,
        max_hiit_per_week=0,
        description="Active recovery. Reduced volume and intensity.",
    ),
}

SHORT_EVENT_MAX_WEEKS = 8


@dataclass
class PhasePlan:
    name: str
    start_week: int
    end_week: int
    focus: str
    target_weekly_tss: float
    z1_z2_pct: int
    max_hiit_per_week: int
    description: str
    # Optional per-phase fueling guidance (issue #53). Empty by default so
    # skeletons built without nutrition context — and plans persisted before this
    # field existed — round-trip unchanged.
    nutrition_focus: str = ""

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "start_week": self.start_week,
            "end_week": self.end_week,
            "focus": self.focus,
            # Stored phases are the recomposition inputs, not display values.
            "target_weekly_tss": self.target_weekly_tss,
            "z1_z2_pct": self.z1_z2_pct,
            "max_hiit_per_week": self.max_hiit_per_week,
            "description": self.description,
            "nutrition_focus": self.nutrition_focus,
        }


@dataclass
class PlanSkeleton:
    phases: list[PhasePlan]
    total_weeks: int
    start_date: date
    end_date: date
    starting_weekly_tss: float
    # Set only for goal-directed plans (issue #631): the weekly CTL ramp the TSS
    # targets were derived from, so callers can explain and persist it.
    load_progression: LoadProgression | None = None


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# Keyword-only, mostly defaulted planning inputs; each is an independent knob the
# callers set explicitly, so grouping them would only add a wrapper type.
def build_plan_skeleton(  # noqa: PLR0913
    *,
    current_ctl: float,
    target_date: date | None,
    available_hours_per_week: float,
    goal_type: str = "event",
    recovery_week_frequency: int = 4,
    start_date: date | None = None,
    goal_directed: bool = False,
    target_ctl: float | None = None,
    tss_per_hour: float | None = None,
) -> PlanSkeleton:
    """Generate a periodized plan skeleton.

    For event goals, works backward from target_date.
    For maintenance/improvement, creates rolling mesocycles.

    ``goal_directed`` plans (performance plans, issue #631) take their weekly TSS
    and reduced-week cadence from ``plan_load_progression`` instead of the fixed
    percentage ramps, so build weeks actually raise CTL toward ``target_ctl``.
    For legacy ramps, ``recovery_week_frequency`` is the full block length,
    including the reduced week. Goal-directed plans ignore it.
    """
    plan_start = start_date or date.today()

    if goal_directed:
        return _goal_directed_periodization(
            plan_start=plan_start,
            current_ctl=current_ctl,
            target_ctl=target_ctl,
            target_date=target_date if goal_type in ("event", "mountain") else None,
            available_hours_per_week=available_hours_per_week,
            tss_per_hour=tss_per_hour,
            goal_type=goal_type,
        )

    # Estimate starting weekly TSS from CTL (CTL ≈ average daily TSS, so weekly ≈ CTL * 7)
    starting_weekly_tss = _clamp(current_ctl * 7, 100, available_hours_per_week * 80)

    if target_date and goal_type in ("event", "mountain"):
        return _event_periodization(
            plan_start=plan_start,
            target_date=target_date,
            starting_weekly_tss=starting_weekly_tss,
            recovery_week_frequency=recovery_week_frequency,
        )
    return _rolling_periodization(
        plan_start=plan_start,
        starting_weekly_tss=starting_weekly_tss,
        total_weeks=12,
        recovery_week_frequency=recovery_week_frequency,
        goal_type=goal_type,
    )


def _event_periodization(
    *,
    plan_start: date,
    target_date: date,
    starting_weekly_tss: float,
    recovery_week_frequency: int,
) -> PlanSkeleton:
    """Work backward from event date: Taper → Peak → Build → fill remaining with Base."""
    total_days = (target_date - plan_start).days
    total_weeks = max(4, total_days // 7)

    # Allocate phases backward
    taper_weeks = 1 if total_weeks <= SHORT_EVENT_MAX_WEEKS else 2
    peak_weeks = min(3, max(2, total_weeks // 6))
    build_weeks = min(6, max(4, total_weeks // 3))
    base_weeks = max(0, total_weeks - taper_weeks - peak_weeks - build_weeks)

    phases: list[PhasePlan] = []
    week = 1
    tss = starting_weekly_tss

    # Count recovery weeks across phase boundaries; taper already reduces volume.
    def _add_phase(name: str, weeks: int, tss_start: float) -> float:
        if weeks <= 0:
            return tss_start
        tmpl = PHASE_TEMPLATES[name.lower()]
        current_tss = tss_start
        block_start = week

        for w in range(weeks):
            actual_week = block_start + w
            if name != "taper" and actual_week % recovery_week_frequency == 0:
                phases.append(
                    PhasePlan(
                        name="Recovery",
                        start_week=actual_week,
                        end_week=actual_week,
                        focus="recovery",
                        target_weekly_tss=current_tss * 0.6,
                        z1_z2_pct=90,
                        max_hiit_per_week=0,
                        description=PHASE_TEMPLATES["recovery"].description,
                    )
                )
            else:
                phases.append(
                    PhasePlan(
                        name=tmpl.name,
                        start_week=actual_week,
                        end_week=actual_week,
                        focus=name.lower(),
                        target_weekly_tss=current_tss,
                        z1_z2_pct=tmpl.z1_z2_pct,
                        max_hiit_per_week=tmpl.max_hiit_per_week,
                        description=tmpl.description,
                    )
                )
                # Ramp TSS (max 10% per week)
                ramp = min(0.10, tmpl.weekly_tss_ramp_pct)
                current_tss = current_tss * (1 + ramp)
        return current_tss

    tss = _add_phase("base", base_weeks, tss)
    week += base_weeks
    tss = _add_phase("build", build_weeks, tss)
    week += build_weeks
    _add_phase("peak", peak_weeks, tss)
    week += peak_weeks
    _add_phase("taper", taper_weeks, tss * 0.65)

    end_date = plan_start + timedelta(weeks=total_weeks)

    return PlanSkeleton(
        phases=phases,
        total_weeks=total_weeks,
        start_date=plan_start,
        end_date=end_date,
        starting_weekly_tss=starting_weekly_tss,
    )


def _rolling_periodization(
    *,
    plan_start: date,
    starting_weekly_tss: float,
    total_weeks: int,
    recovery_week_frequency: int,
    goal_type: str,
) -> PlanSkeleton:
    """Rolling mesocycles for maintenance/improvement (no target event date)."""
    phases: list[PhasePlan] = []
    tss = starting_weekly_tss

    focus = "base" if goal_type == "maintenance" else "build"
    tmpl = PHASE_TEMPLATES[focus]

    for w in range(1, total_weeks + 1):
        if w % recovery_week_frequency == 0:
            phases.append(
                PhasePlan(
                    name="Recovery",
                    start_week=w,
                    end_week=w,
                    focus="recovery",
                    target_weekly_tss=tss * 0.6,
                    z1_z2_pct=90,
                    max_hiit_per_week=0,
                    description=PHASE_TEMPLATES["recovery"].description,
                )
            )
        else:
            phases.append(
                PhasePlan(
                    name=tmpl.name,
                    start_week=w,
                    end_week=w,
                    focus=focus,
                    target_weekly_tss=tss,
                    z1_z2_pct=tmpl.z1_z2_pct,
                    max_hiit_per_week=tmpl.max_hiit_per_week,
                    description=tmpl.description,
                )
            )
            ramp = min(0.10, tmpl.weekly_tss_ramp_pct)
            tss = tss * (1 + ramp)

    end_date = plan_start + timedelta(weeks=total_weeks)

    return PlanSkeleton(
        phases=phases,
        total_weeks=total_weeks,
        start_date=plan_start,
        end_date=end_date,
        starting_weekly_tss=starting_weekly_tss,
    )


ROLLING_PLAN_WEEKS = 12
_TAPER_FACTOR = 0.65


def _event_phase_lengths(total_weeks: int) -> tuple[int, int, int, int]:
    """Return (base, build, peak, taper) week counts that sum to ``total_weeks``."""
    taper_weeks = 1 if total_weeks <= SHORT_EVENT_MAX_WEEKS else 2
    loading_weeks = total_weeks - taper_weeks
    peak_weeks = min(loading_weeks, 3, max(2, total_weeks // 6))
    build_weeks = min(loading_weeks - peak_weeks, 6, max(4, total_weeks // 3))
    base_weeks = loading_weeks - peak_weeks - build_weeks
    return base_weeks, build_weeks, peak_weeks, taper_weeks


def _phase_week(name: str, week: int, tss: float) -> PhasePlan:
    tmpl = PHASE_TEMPLATES[name]
    return PhasePlan(
        name=tmpl.name,
        start_week=week,
        end_week=week,
        focus=name,
        target_weekly_tss=tss,
        z1_z2_pct=tmpl.z1_z2_pct,
        max_hiit_per_week=tmpl.max_hiit_per_week,
        description=tmpl.description,
    )


_MIN_GOAL_DIRECTED_EVENT_WEEKS = 4


class EventTooSoonError(ValueError):
    """The standard goal-directed phases cannot fit before the event."""


# Keyword-only planning inputs forwarded from build_plan_skeleton; see the note there.
def _goal_directed_periodization(  # noqa: PLR0913
    *,
    plan_start: date,
    current_ctl: float,
    target_ctl: float | None,
    target_date: date | None,
    available_hours_per_week: float,
    tss_per_hour: float | None,
    goal_type: str,
) -> PlanSkeleton:
    """Periodize from the Load Calibration ramp: build weeks raise CTL in band.

    Event plans keep the Base → Build → Peak → Taper order; the ramp runs through
    base and build, peak weeks hold the CTL reached, and the taper drops load. The
    reduced-week cadence runs across all loading weeks, so no stretch longer than
    the block shape passes without a reduced week (the taper itself is reduced).
    """
    if target_date is not None:
        total_weeks = (target_date - plan_start).days // 7
        if total_weeks < _MIN_GOAL_DIRECTED_EVENT_WEEKS:
            raise EventTooSoonError(
                "This event is less than four weeks away. "
                "Supply an exact schedule instead of a generated build."
            )
        base_weeks, build_weeks, peak_weeks, taper_weeks = _event_phase_lengths(total_weeks)
    else:
        total_weeks = ROLLING_PLAN_WEEKS
        base_weeks = total_weeks if goal_type == "maintenance" else 0
        build_weeks = total_weeks - base_weeks
        peak_weeks = taper_weeks = 0

    loading_weeks = base_weeks + build_weeks + peak_weeks
    progression = plan_load_progression(
        current_ctl=current_ctl,
        target_ctl=target_ctl,
        available_hours=available_hours_per_week,
        weeks=loading_weeks,
        tss_per_hour=tss_per_hour,
        hold_from_week=base_weeks + build_weeks + 1 if peak_weeks else None,
    )

    phases: list[PhasePlan] = []
    last_loading_tss = progression.weeks[0].weekly_tss if progression.weeks else 0.0
    for target in progression.weeks:
        if target.kind == "recovery":
            phases.append(_phase_week("recovery", target.week, target.weekly_tss))
            continue
        if target.week <= base_weeks:
            name = "base"
        elif target.week <= base_weeks + build_weeks:
            name = "build"
        else:
            name = "peak"
        phases.append(_phase_week(name, target.week, target.weekly_tss))
        last_loading_tss = target.weekly_tss
    phases.extend(
        _phase_week("taper", loading_weeks + offset + 1, last_loading_tss * _TAPER_FACTOR)
        for offset in range(taper_weeks)
    )

    return PlanSkeleton(
        phases=phases,
        total_weeks=total_weeks,
        start_date=plan_start,
        end_date=plan_start + timedelta(weeks=total_weeks),
        starting_weekly_tss=phases[0].target_weekly_tss if phases else 0.0,
        load_progression=progression,
    )
