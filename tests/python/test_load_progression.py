"""Tests for backend/engine/load_progression.py — the Load Calibration ramp (#631)."""

from datetime import date, timedelta

import pytest

from backend.engine.load_progression import (
    MAX_WEEKS_WITHOUT_REDUCTION,
    assess_planned_weeks,
    build_weeks_per_block,
    ctl_after_week,
    ctl_ramp_band,
    effective_weekly_hours,
    maintenance_weekly_tss,
    observed_tss_per_hour,
    plan_load_progression,
    weekly_tss_for_ramp,
)
from backend.engine.periodization import build_plan_skeleton
from backend.engine.training_load import recompute_load_series
from backend.services.plan_composer import PlanComposerPolicy, compose_plan_workouts

START = date(2026, 11, 23)  # a Monday


def test_ramp_band_follows_the_ctl_breakpoint() -> None:
    assert ctl_ramp_band(35.7).target == 3
    assert ctl_ramp_band(45).target == 3
    high = ctl_ramp_band(45.1)
    assert (high.low, high.high) == (4, 8)


def test_weekly_tss_for_ramp_matches_the_ewma_used_for_snapshots() -> None:
    weekly = weekly_tss_for_ramp(35.7, 3)
    # ~385 TSS/week: well above the ~250 maintenance load that kept plans flat.
    assert 375 <= weekly <= 390
    assert maintenance_weekly_tss(35.7) == pytest.approx(249.9)

    start = date(2026, 1, 1)
    series = recompute_load_series(
        {start + timedelta(days=i): weekly / 7 for i in range(7)},
        start,
        start + timedelta(days=6),
        initial_ctl=35.7,
        initial_atl=35.7,
    )
    assert series[-1]["ctl"] == pytest.approx(38.7, abs=0.1)
    assert ctl_after_week(35.7, weekly) == pytest.approx(38.7, abs=0.05)


def test_maintenance_load_holds_ctl() -> None:
    assert ctl_after_week(35.7, maintenance_weekly_tss(35.7)) == pytest.approx(35.7)


def test_progression_ramps_in_band_until_goal_then_holds() -> None:
    progression = plan_load_progression(
        current_ctl=30, target_ctl=40, available_hours=12, weeks=8, tss_per_hour=60
    )
    weeks = progression.weeks
    assert [w.kind for w in weeks[:4]] == ["build", "build", "build", "recovery"]
    for week in weeks[:3]:
        assert week.ctl_change == pytest.approx(3, abs=0.01)
        assert week.limited_by is None
    assert weeks[2].end_ctl == pytest.approx(39, abs=0.01)
    assert weeks[3].weekly_tss == pytest.approx(weeks[2].weekly_tss * 0.65)
    # After the reduced week the ramp closes only the remaining gap, then holds at 40.
    assert weeks[4].limited_by == "target_reached"
    assert weeks[4].end_ctl == pytest.approx(40, abs=0.01)
    assert weeks[5].kind == "hold"
    assert max(w.end_ctl for w in weeks) <= 40 + 1e-6


def test_recovery_week_cannot_raise_ctl_past_the_goal() -> None:
    progression = plan_load_progression(
        current_ctl=10, target_ctl=16, available_hours=6, weeks=4, tss_per_hour=50
    )
    recovery = progression.weeks[2]
    assert recovery.kind == "recovery"
    assert recovery.weekly_tss == pytest.approx(maintenance_weekly_tss(16))
    assert recovery.limited_by == "target_reached"
    assert max(week.end_ctl for week in progression.weeks) == pytest.approx(16)


def test_progression_without_goal_keeps_ramping() -> None:
    progression = plan_load_progression(
        current_ctl=50, target_ctl=None, available_hours=15, weeks=3, tss_per_hour=60
    )
    assert [round(w.ctl_change, 2) for w in progression.weeks] == [4.0, 4.0, 4.0]


def test_progression_reports_availability_limits_honestly() -> None:
    progression = plan_load_progression(
        current_ctl=35.7, target_ctl=40, available_hours=6, weeks=4, tss_per_hour=60
    )
    first = progression.weeks[0]
    assert first.weekly_tss == pytest.approx(360)
    assert first.limited_by == "availability"
    assert progression.availability_limited
    # Still building, not maintenance.
    assert first.ctl_change > 2
    summary = progression.to_dict()
    assert summary["maintenance_weekly_tss"] == 250
    assert summary["availability_cap_weekly_tss"] == 360
    assert summary["block_shape"] == "3:1"


def test_very_low_usual_load_starts_on_two_to_one_blocks() -> None:
    assert build_weeks_per_block(11.8) == 2
    assert build_weeks_per_block(15) == 3
    progression = plan_load_progression(
        current_ctl=11.8, target_ctl=35, available_hours=6, weeks=6, tss_per_hour=50
    )
    assert [w.kind for w in progression.weeks] == [
        "build",
        "build",
        "recovery",
        "build",
        "build",
        "recovery",
    ]


def test_density_uses_median_of_usable_sessions() -> None:
    sessions = [(125, 7200), (79, 3600), (86, 5400), (None, 2700), (10, 600)]
    assert observed_tss_per_hour(sessions) == pytest.approx(62.5)
    assert observed_tss_per_hour(sessions[:2]) is None


def test_effective_hours_uses_day_caps_only_when_every_day_is_capped() -> None:
    capped = {
        "monday": {"available": True, "max_hours": 1},
        "tuesday": {"available": True, "max_hours": 1},
        "wednesday": {"available": True, "max_hours": 1},
        "thursday": {"available": True, "max_hours": 1},
        "friday": {"available": False},
        "saturday": {"available": True, "max_hours": 1.5},
        "sunday": {"available": True, "max_hours": 1},
    }
    assert effective_weekly_hours(8, capped) == 6.5
    assert effective_weekly_hours(6, capped) == 6
    assert effective_weekly_hours(None, capped) == 6.5
    assert effective_weekly_hours(6, {"monday": {"available": False}}) == 6
    assert effective_weekly_hours(None, None) is None


def test_assessment_flags_a_flat_plan_as_maintenance() -> None:
    check = assess_planned_weeks(
        [250, 250, 250, 175], current_ctl=35.7, target_ctl=40, available_hours=6, tss_per_hour=60
    )
    assert check["assessment"] == "maintenance"
    assert check["maintenance_weekly_tss"] == 250
    assert check["weeks"][3]["reduced_week"] is True


def test_assessment_accepts_an_in_band_or_availability_capped_plan() -> None:
    in_band = assess_planned_weeks(
        [385, 400, 280, 260], current_ctl=35.7, target_ctl=40, available_hours=8, tss_per_hour=60
    )
    assert in_band["assessment"] == "building_in_band"

    capped = assess_planned_weeks(
        [330, 330, 330, 215], current_ctl=35.7, target_ctl=45, available_hours=5.5, tss_per_hour=60
    )
    assert capped["assessment"] == "building_in_band"
    assert capped["availability_limited"] is True


def test_above_cap_does_not_get_the_availability_exception() -> None:
    check = assess_planned_weeks(
        [320, 330, 340, 220], current_ctl=35.7, target_ctl=50, available_hours=4, tss_per_hour=60
    )
    assert check["assessment"] == "below_band"
    assert check["availability_limited"] is False


def test_availability_does_not_limit_a_ramp_that_fits() -> None:
    check = assess_planned_weeks(
        [390], current_ctl=35.7, target_ctl=50, available_hours=6.5, tss_per_hour=60
    )
    assert check["assessment"] == "building_in_band"
    assert check["availability_limited"] is False


@pytest.mark.parametrize(("cap", "expected"), [(180, "below_maintenance"), (250, "maintenance")])
def test_availability_cap_does_not_turn_holding_or_decline_into_building(cap, expected) -> None:
    check = assess_planned_weeks(
        [cap, cap, cap, cap * 0.65],
        current_ctl=35.7,
        target_ctl=45,
        available_hours=cap / 60,
        tss_per_hour=60,
    )
    assert check["assessment"] == expected
    assert check["availability_limited"] is True


def test_assessment_flags_the_baseline_replay_plan() -> None:
    # The hand-written plan from the first eval baseline (#631 comment).
    check = assess_planned_weeks(
        [148, 175, 112, 199],
        current_ctl=35.7,
        target_ctl=40,
        available_hours=6,
        tss_per_hour=60,
        unscored_sessions=2,
    )
    assert check["assessment"] == "below_maintenance"
    assert check["unscored_sessions"] == 2


def test_assessment_separates_a_small_ramp_from_maintenance() -> None:
    # The last build week hits the goal, but the early weeks ramp too slowly for
    # the trailing recovery week to qualify this as a goal-capped build.
    check = assess_planned_weeks(
        [320, 330, 340, 230], current_ctl=35.7, target_ctl=40, available_hours=10, tss_per_hour=60
    )
    assert check["assessment"] == "below_band"


def test_assessment_uses_the_band_at_the_start_of_each_build_week() -> None:
    # Once the first week moves CTL from 44 to 48, +7 is inside the higher band.
    weekly = [weekly_tss_for_ramp(ctl, ramp) for ctl, ramp in [(44, 4), (48, 7), (55, 7)]]
    check = assess_planned_weeks(weekly, current_ctl=44, target_ctl=None, available_hours=18)
    assert check["assessment"] == "building_in_band"


def test_partial_trailing_day_does_not_turn_a_losing_week_into_goal_progress() -> None:
    check = assess_planned_weeks(
        [200, 300], current_ctl=42, target_ctl=45, available_hours=20, week_days=[7, 1]
    )
    assert check["projected_end_ctl"] >= 45  # The extra day is still projected.
    assert check["assessment"] == "below_maintenance"


def test_full_week_reaching_the_goal_keeps_the_goal_exception_with_a_partial_day() -> None:
    check = assess_planned_weeks(
        [weekly_tss_for_ramp(44, 1), 0],
        current_ctl=44,
        target_ctl=45,
        available_hours=20,
        week_days=[7, 1],
    )
    assert check["assessment"] == "building_in_band"


def test_ramp_just_above_the_band_top_is_above_band() -> None:
    # +5.8 CTL in one week from CTL 42 exceeds the +5 top of the low band.
    check = assess_planned_weeks(
        [weekly_tss_for_ramp(42, 5.8)], current_ctl=42, target_ctl=None, available_hours=20
    )
    assert check["assessment"] == "above_band"

    at_top = assess_planned_weeks(
        [round(weekly_tss_for_ramp(42, 5))], current_ctl=42, target_ctl=None, available_hours=20
    )
    assert at_top["assessment"] == "building_in_band"


@pytest.mark.parametrize("target_ctl", [None, 40])
def test_assessment_flags_overshoot_even_if_goal_reached(target_ctl) -> None:
    overshoot = assess_planned_weeks(
        [700, 720], current_ctl=35.7, target_ctl=target_ctl, available_hours=15, tss_per_hour=60
    )
    assert overshoot["assessment"] == "above_band"


@pytest.mark.parametrize(
    ("weekly_tss", "expected"), [(350, "maintenance"), (240, "below_maintenance")]
)
def test_assessment_preserves_holding_or_decline_when_already_above_goal(weekly_tss, expected):
    check = assess_planned_weeks(
        [weekly_tss] * 3, current_ctl=50, target_ctl=40, available_hours=10, tss_per_hour=60
    )
    assert check["projected_end_ctl"] >= 40
    assert check["assessment"] == expected


def test_a_smaller_positive_ramp_that_reaches_the_goal_is_accepted() -> None:
    check = assess_planned_weeks(
        [weekly_tss_for_ramp(39, 1)], current_ctl=39, target_ctl=40, available_hours=10
    )
    assert check["projected_end_ctl"] == 40
    assert check["assessment"] == "building_in_band"


def test_trailing_recovery_week_preserves_goal_capped_build_grade() -> None:
    progression = plan_load_progression(current_ctl=39, target_ctl=40, available_hours=10, weeks=4)
    check = assess_planned_weeks(
        [week.weekly_tss for week in progression.weeks],
        current_ctl=39,
        target_ctl=40,
        available_hours=10,
    )

    assert progression.weeks[-2].end_ctl == pytest.approx(40)
    assert check["weeks"][-1]["reduced_week"] is True
    assert check["projected_end_ctl"] < 39
    assert check["assessment"] == "building_in_band"


def test_assessment_flags_missing_reduced_weeks() -> None:
    endless = assess_planned_weeks(
        [300, 320, 340, 360, 380], current_ctl=35.7, target_ctl=None, available_hours=10
    )
    assert endless["longest_stretch_without_reduced_week"] == 5
    assert endless["missing_reduced_week"] is True


@pytest.mark.parametrize(
    ("days", "missing", "expected"),
    [(7, 0, "below_maintenance"), (7, 1, "unscored"), (4, 0, "unscored")],
)
def test_assessment_distinguishes_known_zero_from_missing_load(days, missing, expected):
    check = assess_planned_weeks(
        [0],
        current_ctl=30,
        target_ctl=None,
        available_hours=6,
        unscored_sessions=missing,
        week_days=[days],
    )
    assert check["assessment"] == expected


def test_repeated_zero_tss_weeks_are_not_additional_reductions() -> None:
    check = assess_planned_weeks([300, 0, 0], current_ctl=30, target_ctl=None, available_hours=6)
    assert [week["reduced_week"] for week in check["weeks"]] == [False, True, False]


def _longest_unreduced_run(weekly: list[float]) -> int:
    longest = run = 0
    previous: float | None = None
    for tss in weekly:
        reduced = previous is not None and tss <= previous * 0.85
        run = 0 if reduced else run + 1
        longest = max(longest, run)
        previous = tss
    return longest


@pytest.mark.parametrize("weeks_to_event", [4, 6, 9, 13, 20, 26])
def test_goal_directed_event_plans_never_go_four_weeks_without_reduction(
    weeks_to_event: int,
) -> None:
    skeleton = build_plan_skeleton(
        current_ctl=40,
        target_date=START + timedelta(weeks=weeks_to_event),
        available_hours_per_week=10,
        goal_type="event",
        start_date=START,
        goal_directed=True,
        tss_per_hour=55,
    )
    weekly = [p.target_weekly_tss for p in sorted(skeleton.phases, key=lambda p: p.start_week)]
    assert len(weekly) == skeleton.total_weeks
    assert [p.start_week for p in sorted(skeleton.phases, key=lambda p: p.start_week)] == list(
        range(1, skeleton.total_weeks + 1)
    )
    assert _longest_unreduced_run(weekly) <= MAX_WEEKS_WITHOUT_REDUCTION
    assert skeleton.phases[-1].name == "Taper"


def test_goal_directed_rolling_plan_progresses_toward_target_ctl() -> None:
    skeleton = build_plan_skeleton(
        current_ctl=35.7,
        target_date=None,
        available_hours_per_week=6,
        goal_type="improvement",
        start_date=START,
        goal_directed=True,
        target_ctl=40,
        tss_per_hour=60,
    )
    assert skeleton.load_progression is not None
    first = skeleton.phases[0]
    # Week 1 builds from 250 maintenance up to the 6 h availability cap.
    assert first.target_weekly_tss == pytest.approx(360)
    assert skeleton.phases[3].name == "Recovery"
    # The 6 h cap slows the ramp, but CTL still reaches the goal within the first block.
    assert skeleton.load_progression.weeks[1].end_ctl == pytest.approx(40, abs=0.1)
    assert max(w.end_ctl for w in skeleton.load_progression.weeks) <= 40 + 1e-6


def test_composed_week_fits_the_hours_its_tss_was_sized_for() -> None:
    skeleton = build_plan_skeleton(
        current_ctl=35.7,
        target_date=None,
        available_hours_per_week=6,
        goal_type="improvement",
        start_date=START,
        goal_directed=True,
        target_ctl=45,
        tss_per_hour=60,
    )
    workouts = compose_plan_workouts(
        skeleton,
        user_id="athlete-1",
        plan_id="plan-1",
        sport="cycling",
        policy=PlanComposerPolicy(training_model="performance", easy_tss_per_hour=60),
    )
    for week in range(1, skeleton.total_weeks + 1):
        minutes = sum(w.target_duration_minutes or 0 for w in workouts if w.week_number == week)
        assert minutes <= 6 * 60 + 5, (week, minutes)


def test_build_week_grade_can_coexist_with_a_net_decline_after_recovery() -> None:
    check = assess_planned_weeks(
        [460, 0], current_ctl=42, target_ctl=None, available_hours=10, tss_per_hour=60
    )
    assert check["assessment"] == "building_in_band"
    assert check["projected_end_ctl"] < 42
    assert check["net_ctl_change"] < 0


def test_partial_opening_week_does_not_credit_a_losing_full_week() -> None:
    result = assess_planned_weeks(
        [300, 200], current_ctl=42, target_ctl=45, available_hours=10, week_days=[1, 7]
    )
    assert result["assessment"] == "below_maintenance"
    assert result["projected_end_ctl"] == 45.1


def test_small_full_week_gain_to_goal_is_credited() -> None:
    result = assess_planned_weeks([300], current_ctl=42, target_ctl=42.1, available_hours=10)
    assert result["assessment"] == "building_in_band"
