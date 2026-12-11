"""Aerobic decoupling (Pa:HR) and the LT1 estimate drawn from it (issue #250)."""

import math

import pytest

from backend.engine.aerobic_decoupling import (
    DecouplingSession,
    HalfSummary,
    PowerHrSegment,
    analyze_half_decoupling,
    analyze_segment_decoupling,
    estimate_lt1_from_decoupling,
)

TWO_HOURS_SECONDS = 7200
ONE_HOUR_SECONDS = 3600
FORTY_MINUTES_SECONDS = 2400
THIRTY_MINUTES_SECONDS = 1800
TWENTY_MINUTES_SECONDS = 1200


def _half(power_watts: float, hr_bpm: float) -> HalfSummary:
    return HalfSummary(avg_power_watts=power_watts, avg_hr_bpm=hr_bpm)


def test_decoupling_matches_the_pa_hr_formula() -> None:
    result = analyze_half_decoupling(_half(200, 140), _half(190, 147), ONE_HOUR_SECONDS)

    ef_early = 200 / 140
    ef_late = 190 / 147
    assert result.ef_early == pytest.approx(ef_early)
    assert result.ef_late == pytest.approx(ef_late)
    assert result.decoupling_pct == pytest.approx((ef_early / ef_late - 1) * 100)
    assert result.power_change_pct == pytest.approx(-5.0)
    assert result.hr_change_pct == pytest.approx(5.0)


@pytest.mark.parametrize(
    ("early_hr", "late_hr", "classification"),
    [
        (140, 140, "coupled"),
        (140, 135, "coupled"),
        (140, 146.9, "coupled"),
        (140, 147, "moderate_drift"),
        (140, 153.9, "moderate_drift"),
        (140, 154, "high_drift"),
        (140, 180, "high_drift"),
        (160, 168, "moderate_drift"),
        (150, 165, "high_drift"),
    ],
)
def test_classifies_decoupling_at_the_five_and_ten_percent_boundaries(
    early_hr: float, late_hr: float, classification: str
) -> None:
    result = analyze_half_decoupling(_half(200, early_hr), _half(200, late_hr), ONE_HOUR_SECONDS)

    assert result.classification == classification
    assert result.below_lt1_indicator == (classification == "coupled")


@pytest.mark.parametrize(
    ("duration_seconds", "late_power", "confidence", "below_lt1"),
    [
        (TWO_HOURS_SECONDS, 200, "high", True),
        (ONE_HOUR_SECONDS, 200, "high", True),
        (FORTY_MINUTES_SECONDS, 200, "medium", True),
        (TWENTY_MINUTES_SECONDS, 200, "low", True),
        (None, 200, "low", True),
        # A 20% power shift is not steady state: the efficiency ratio is not comparable.
        (TWO_HOURS_SECONDS, 160, "low", False),
    ],
)
def test_confidence_needs_duration_and_steady_power(
    duration_seconds: float | None, late_power: float, confidence: str, below_lt1: bool
) -> None:
    result = analyze_half_decoupling(_half(200, 140), _half(late_power, 140), duration_seconds)

    assert result.confidence == confidence
    assert result.below_lt1_indicator is below_lt1
    assert result.steady_state is (late_power == 200)


def test_coupled_but_not_steady_session_is_never_an_lt1_indicator() -> None:
    result = analyze_half_decoupling(_half(200, 140), _half(150, 105), TWO_HOURS_SECONDS)

    assert result.decoupling_pct == pytest.approx(0.0)
    assert result.classification == "coupled"
    assert result.steady_state is False
    assert result.below_lt1_indicator is False


def test_drifted_steady_session_is_not_below_lt1() -> None:
    result = analyze_half_decoupling(_half(200, 140), _half(200, 160), TWO_HOURS_SECONDS)

    assert result.steady_state is True
    assert result.below_lt1_indicator is False
    assert result.confidence == "high"


@pytest.mark.parametrize(
    ("duration_seconds", "late_power", "expected_fragment"),
    [
        (TWENTY_MINUTES_SECONDS, 200, "30 minutes"),
        (None, 200, "duration"),
        (TWO_HOURS_SECONDS, 160, "steady"),
        (FORTY_MINUTES_SECONDS, 200, "60 minutes"),
    ],
)
def test_caveats_explain_why_confidence_is_limited(
    duration_seconds: float | None, late_power: float, expected_fragment: str
) -> None:
    result = analyze_half_decoupling(_half(200, 140), _half(late_power, 140), duration_seconds)

    assert any(expected_fragment in caveat for caveat in result.caveats)


def test_a_long_steady_coupled_session_has_no_caveats() -> None:
    result = analyze_half_decoupling(_half(200, 140), _half(200, 141), TWO_HOURS_SECONDS)

    assert result.caveats == ()


def test_to_dict_is_json_ready_and_rounded() -> None:
    payload = analyze_half_decoupling(_half(200, 140), _half(198, 147), ONE_HOUR_SECONDS).to_dict()

    assert payload["classification"] == "moderate_drift"
    assert payload["caveats"] == []
    assert payload["decoupling_pct"] == pytest.approx(6.06, abs=0.01)
    assert all(not isinstance(v, float) or math.isfinite(v) for v in payload.values())


@pytest.mark.parametrize(
    ("early", "late", "duration_seconds"),
    [
        (_half(0, 140), _half(200, 140), None),
        (_half(200, 140), _half(-5, 140), None),
        (_half(2001, 140), _half(200, 140), None),
        (_half(200, 29), _half(200, 140), None),
        (_half(200, 140), _half(200, 241), None),
        (_half(math.nan, 140), _half(200, 140), None),
        (_half(200, math.inf), _half(200, 140), None),
        (_half(200, 140), _half(200, 140), 0),
        (_half(200, 140), _half(200, 140), -60),
        (_half(200, 140), _half(200, 140), math.nan),
    ],
)
def test_rejects_implausible_half_inputs(
    early: HalfSummary, late: HalfSummary, duration_seconds: float | None
) -> None:
    with pytest.raises(ValueError, match=r"power|heart rate|duration"):
        analyze_half_decoupling(early, late, duration_seconds)


def test_exact_fifteen_percent_power_drop_counts_as_steady_state() -> None:
    # 170 / 200 - 1 is -0.15000000000000002 in IEEE-754; |dP| / P_early is exactly 0.15.
    drop = analyze_half_decoupling(_half(200, 140), _half(170, 140), ONE_HOUR_SECONDS)
    rise = analyze_half_decoupling(_half(200, 140), _half(230, 140), ONE_HOUR_SECONDS)

    assert drop.steady_state is True
    assert rise.steady_state is True


def test_segment_decoupling_splits_even_segments_without_straddling() -> None:
    segments = [
        PowerHrSegment(duration_seconds=1800, avg_power_watts=200, avg_hr_bpm=140),
        PowerHrSegment(duration_seconds=1800, avg_power_watts=200, avg_hr_bpm=147),
    ]

    result = analyze_segment_decoupling(segments)

    assert result.session_decoupling.decoupling_pct == pytest.approx(5.0)
    assert result.session_decoupling.total_duration_seconds == pytest.approx(3600)
    assert result.session_decoupling.confidence == "high"
    assert result.hr_power_regression is None


def test_segment_decoupling_proportionally_splits_a_straddling_segment() -> None:
    # Total duration = 3600 s -> midpoint at 1800 s.
    # Segment 1 (0..1200): 1200 s in first half @ 200 W, 140 bpm
    # Segment 2 (1200..2400): 600 s in first half, 600 s in second half @ 210 W, 146 bpm
    # Segment 3 (2400..3600): 1200 s in second half @ 220 W, 154 bpm
    segments = [
        PowerHrSegment(duration_seconds=1200, avg_power_watts=200, avg_hr_bpm=140),
        PowerHrSegment(duration_seconds=1200, avg_power_watts=210, avg_hr_bpm=146),
        PowerHrSegment(duration_seconds=1200, avg_power_watts=220, avg_hr_bpm=154),
    ]

    result = analyze_segment_decoupling(segments)

    early_power = (1200 * 200 + 600 * 210) / 1800
    early_hr = (1200 * 140 + 600 * 146) / 1800
    late_power = (600 * 210 + 1200 * 220) / 1800
    late_hr = (600 * 146 + 1200 * 154) / 1800
    expected = analyze_half_decoupling(
        HalfSummary(early_power, early_hr),
        HalfSummary(late_power, late_hr),
        total_duration_seconds=3600,
    )
    assert result.session_decoupling == expected


@pytest.mark.parametrize("heart_rate", [30, 240])
def test_segment_decoupling_preserves_constant_hr_at_input_bounds(heart_rate: float) -> None:
    segments = [PowerHrSegment(duration, 2000, heart_rate) for duration in (1393.2, 1888.4)]

    result = analyze_segment_decoupling(segments).session_decoupling

    assert result.ef_early == pytest.approx(2000 / heart_rate)
    assert result.ef_late == pytest.approx(result.ef_early)
    assert result.decoupling_pct == pytest.approx(0.0)


def test_segment_decoupling_fits_exact_ols_hr_power_regression() -> None:
    # Exact linear relationship: HR = 0.4 * power + 60
    segments = [
        PowerHrSegment(duration_seconds=900, avg_power_watts=180, avg_hr_bpm=132),
        PowerHrSegment(duration_seconds=900, avg_power_watts=200, avg_hr_bpm=140),
        PowerHrSegment(duration_seconds=900, avg_power_watts=220, avg_hr_bpm=148),
        PowerHrSegment(duration_seconds=900, avg_power_watts=240, avg_hr_bpm=156),
    ]

    result = analyze_segment_decoupling(segments)

    assert result.hr_power_regression is not None
    assert result.hr_power_regression.slope_bpm_per_watt == pytest.approx(0.4)
    assert result.hr_power_regression.intercept_bpm == pytest.approx(60.0)
    assert result.hr_power_regression.r_squared == pytest.approx(1.0)
    assert result.hr_power_regression.sample_count == 4
    reg_dict = result.hr_power_regression.to_dict()
    assert reg_dict == {
        "slope_bpm_per_watt": 0.4,
        "intercept_bpm": 60.0,
        "r_squared": 1.0,
        "sample_count": 4,
    }


def test_segment_decoupling_omits_regression_when_power_spread_is_too_narrow() -> None:
    segments = [
        PowerHrSegment(duration_seconds=1200, avg_power_watts=200, avg_hr_bpm=140),
        PowerHrSegment(duration_seconds=1200, avg_power_watts=204, avg_hr_bpm=142),
        PowerHrSegment(duration_seconds=1200, avg_power_watts=209, avg_hr_bpm=144),
    ]

    result = analyze_segment_decoupling(segments)

    assert result.hr_power_regression is None


def test_segment_decoupling_handles_constant_hr_with_wide_power_spread() -> None:
    segments = [
        PowerHrSegment(duration_seconds=1200, avg_power_watts=180, avg_hr_bpm=140),
        PowerHrSegment(duration_seconds=1200, avg_power_watts=200, avg_hr_bpm=140),
        PowerHrSegment(duration_seconds=1200, avg_power_watts=220, avg_hr_bpm=140),
    ]

    result = analyze_segment_decoupling(segments)

    assert result.hr_power_regression is not None
    assert result.hr_power_regression.slope_bpm_per_watt == pytest.approx(0.0)
    assert result.hr_power_regression.r_squared == pytest.approx(0.0)


@pytest.mark.parametrize(
    "segments",
    [
        [],
        [PowerHrSegment(duration_seconds=1800, avg_power_watts=200, avg_hr_bpm=140)],
        [
            PowerHrSegment(duration_seconds=0, avg_power_watts=200, avg_hr_bpm=140),
            PowerHrSegment(duration_seconds=1800, avg_power_watts=200, avg_hr_bpm=140),
        ],
        [
            PowerHrSegment(duration_seconds=1800, avg_power_watts=-10, avg_hr_bpm=140),
            PowerHrSegment(duration_seconds=1800, avg_power_watts=200, avg_hr_bpm=140),
        ],
        [
            PowerHrSegment(duration_seconds=1800, avg_power_watts=200, avg_hr_bpm=25),
            PowerHrSegment(duration_seconds=1800, avg_power_watts=200, avg_hr_bpm=140),
        ],
    ],
)
def test_segment_decoupling_rejects_invalid_segments(segments: list[PowerHrSegment]) -> None:
    with pytest.raises(ValueError, match=r"segment|duration|power|heart rate"):
        analyze_segment_decoupling(segments)


def test_estimate_lt1_groups_calculated_five_percent_drift_consistently() -> None:
    # This mathematically exact 5% drift is computed just below 5% in floating point.
    boundary = analyze_half_decoupling(_half(200, 160), _half(200, 168), ONE_HOUR_SECONDS)
    sessions = [
        DecouplingSession(avg_power_watts=180, decoupling_pct=4.9, duration_seconds=3600),
        DecouplingSession(
            avg_power_watts=200,
            decoupling_pct=boundary.decoupling_pct,
            duration_seconds=3600,
        ),
    ]

    estimate = estimate_lt1_from_decoupling(sessions)

    assert boundary.classification == "moderate_drift"
    assert estimate.coupled_session_count == 1
    assert estimate.drifted_session_count == 1
    assert estimate.lower_bound_watts == pytest.approx(180.0)
    assert estimate.upper_bound_watts == pytest.approx(200.0)
    assert estimate.estimated_lt1_watts == pytest.approx(200.0)


def test_estimate_lt1_solves_linear_crossing_with_high_confidence() -> None:
    # Exact linear relationship: decoupling_pct = 0.1 * power - 16 -> 5% at 210 W
    sessions = [
        DecouplingSession(avg_power_watts=180, decoupling_pct=2.0, duration_seconds=3600),
        DecouplingSession(avg_power_watts=200, decoupling_pct=4.0, duration_seconds=3600),
        DecouplingSession(avg_power_watts=220, decoupling_pct=6.0, duration_seconds=3600),
        DecouplingSession(avg_power_watts=240, decoupling_pct=8.0, duration_seconds=3600),
    ]

    estimate = estimate_lt1_from_decoupling(sessions)

    assert estimate.estimated_lt1_watts == pytest.approx(210.0)
    assert estimate.lower_bound_watts == pytest.approx(200.0)
    assert estimate.upper_bound_watts == pytest.approx(220.0)
    assert estimate.coupled_session_count == 2
    assert estimate.drifted_session_count == 2
    assert estimate.total_session_count == 4
    assert estimate.slope_pct_per_watt == pytest.approx(0.1)
    assert estimate.r_squared == pytest.approx(1.0)
    assert estimate.confidence == "high"
    payload = estimate.to_dict()
    assert payload["estimated_lt1_watts"] == pytest.approx(210.0)
    assert payload["confidence"] == "high"


def test_estimate_lt1_clamps_regression_to_observed_bracket() -> None:
    # Outliers pull the OLS 5% crossing below highest coupled power (200 W), so it clamps to 200 W.
    sessions = [
        DecouplingSession(avg_power_watts=150, decoupling_pct=4.8, duration_seconds=3600),
        DecouplingSession(avg_power_watts=200, decoupling_pct=4.9, duration_seconds=3600),
        DecouplingSession(avg_power_watts=210, decoupling_pct=15.0, duration_seconds=3600),
        DecouplingSession(avg_power_watts=220, decoupling_pct=20.0, duration_seconds=3600),
    ]

    estimate = estimate_lt1_from_decoupling(sessions)

    assert estimate.estimated_lt1_watts is not None
    assert 200.0 <= estimate.estimated_lt1_watts <= 210.0
    assert estimate.lower_bound_watts == pytest.approx(200.0)
    assert estimate.upper_bound_watts == pytest.approx(210.0)


def test_estimate_lt1_assigns_medium_confidence_for_three_sessions_and_low_for_two() -> None:
    three_sessions = [
        DecouplingSession(avg_power_watts=190, decoupling_pct=3.0, duration_seconds=3600),
        DecouplingSession(avg_power_watts=210, decoupling_pct=5.0, duration_seconds=3600),
        DecouplingSession(avg_power_watts=230, decoupling_pct=7.0, duration_seconds=3600),
    ]
    two_sessions = three_sessions[:2]

    medium = estimate_lt1_from_decoupling(three_sessions)
    low = estimate_lt1_from_decoupling(two_sessions)

    assert medium.confidence == "medium"
    assert medium.estimated_lt1_watts == pytest.approx(210.0)
    assert low.confidence == "low"
    assert low.estimated_lt1_watts == pytest.approx(210.0)


def test_estimate_lt1_downgrades_four_noisy_sessions_to_medium_confidence() -> None:
    # Positive slope across 4 sessions, but high scatter yields R^2 < 0.7 -> medium confidence.
    sessions = [
        DecouplingSession(avg_power_watts=180, decoupling_pct=4.5, duration_seconds=3600),
        DecouplingSession(avg_power_watts=200, decoupling_pct=1.0, duration_seconds=3600),
        DecouplingSession(avg_power_watts=220, decoupling_pct=9.0, duration_seconds=3600),
        DecouplingSession(avg_power_watts=240, decoupling_pct=5.5, duration_seconds=3600),
    ]

    estimate = estimate_lt1_from_decoupling(sessions)

    assert estimate.slope_pct_per_watt is not None
    assert estimate.slope_pct_per_watt > 0
    assert estimate.r_squared is not None
    assert estimate.r_squared < 0.7
    assert estimate.confidence == "medium"


def test_estimate_lt1_handles_overlapping_coupled_and_drifted_sessions() -> None:
    # Coupled at 210 W and drifted at 200 W overlap; regression is clamped to [200, 210].
    sessions = [
        DecouplingSession(avg_power_watts=180, decoupling_pct=2.0, duration_seconds=3600),
        DecouplingSession(avg_power_watts=200, decoupling_pct=5.2, duration_seconds=3600),
        DecouplingSession(avg_power_watts=210, decoupling_pct=4.8, duration_seconds=3600),
        DecouplingSession(avg_power_watts=240, decoupling_pct=9.0, duration_seconds=3600),
    ]

    estimate = estimate_lt1_from_decoupling(sessions)

    assert estimate.lower_bound_watts == pytest.approx(200.0)
    assert estimate.upper_bound_watts == pytest.approx(210.0)
    assert estimate.estimated_lt1_watts is not None
    assert 200.0 <= estimate.estimated_lt1_watts <= 210.0
    assert "overlap" in estimate.note.lower()


def test_estimate_lt1_falls_back_to_midpoint_when_slope_is_non_positive() -> None:
    # Higher power was coupled while lower power drifted -> inverted slope.
    sessions = [
        DecouplingSession(avg_power_watts=190, decoupling_pct=8.0, duration_seconds=3600),
        DecouplingSession(avg_power_watts=210, decoupling_pct=3.0, duration_seconds=3600),
    ]

    estimate = estimate_lt1_from_decoupling(sessions)

    assert estimate.estimated_lt1_watts == pytest.approx(200.0)
    assert estimate.lower_bound_watts == pytest.approx(190.0)
    assert estimate.upper_bound_watts == pytest.approx(210.0)
    assert estimate.confidence == "low"
    assert "increase" in estimate.note.lower() or "midpoint" in estimate.note.lower()


def test_estimate_lt1_handles_all_coupled_sessions() -> None:
    sessions = [
        DecouplingSession(avg_power_watts=180, decoupling_pct=1.5, duration_seconds=3600),
        DecouplingSession(avg_power_watts=205, decoupling_pct=4.2, duration_seconds=3600),
    ]

    estimate = estimate_lt1_from_decoupling(sessions)

    assert estimate.estimated_lt1_watts is None
    assert estimate.lower_bound_watts == pytest.approx(205.0)
    assert estimate.upper_bound_watts is None
    assert estimate.confidence == "low"
    assert "coupled" in estimate.note.lower()


def test_estimate_lt1_handles_all_drifted_sessions() -> None:
    sessions = [
        DecouplingSession(avg_power_watts=220, decoupling_pct=5.1, duration_seconds=3600),
        DecouplingSession(avg_power_watts=240, decoupling_pct=9.4, duration_seconds=3600),
    ]

    estimate = estimate_lt1_from_decoupling(sessions)

    assert estimate.estimated_lt1_watts is None
    assert estimate.lower_bound_watts is None
    assert estimate.upper_bound_watts == pytest.approx(220.0)
    assert estimate.confidence == "low"
    assert "drift" in estimate.note.lower()


def test_estimate_lt1_handles_identical_power_across_coupled_and_drifted_sessions() -> None:
    sessions = [
        DecouplingSession(avg_power_watts=200, decoupling_pct=4.0, duration_seconds=3600),
        DecouplingSession(avg_power_watts=200, decoupling_pct=6.0, duration_seconds=3600),
    ]

    estimate = estimate_lt1_from_decoupling(sessions)

    assert estimate.estimated_lt1_watts == pytest.approx(200.0)
    assert estimate.lower_bound_watts == pytest.approx(200.0)
    assert estimate.upper_bound_watts == pytest.approx(200.0)
    assert estimate.slope_pct_per_watt is None
    assert estimate.confidence == "low"


@pytest.mark.parametrize(
    "sessions",
    [
        [],
        [DecouplingSession(avg_power_watts=200, decoupling_pct=3.0, duration_seconds=3600)],
        [
            DecouplingSession(
                avg_power_watts=200, decoupling_pct=3.0, duration_seconds=TWENTY_MINUTES_SECONDS
            ),
            DecouplingSession(
                avg_power_watts=220, decoupling_pct=6.0, duration_seconds=THIRTY_MINUTES_SECONDS
            ),
        ],
        [
            DecouplingSession(avg_power_watts=0, decoupling_pct=3.0, duration_seconds=3600),
            DecouplingSession(avg_power_watts=220, decoupling_pct=6.0, duration_seconds=3600),
        ],
        [
            DecouplingSession(avg_power_watts=200, decoupling_pct=math.nan, duration_seconds=3600),
            DecouplingSession(avg_power_watts=220, decoupling_pct=6.0, duration_seconds=3600),
        ],
    ],
)
def test_estimate_lt1_rejects_invalid_sessions(sessions: list[DecouplingSession]) -> None:
    with pytest.raises(ValueError, match=r"session|30 minutes|power|decoupling|duration"):
        estimate_lt1_from_decoupling(sessions)
