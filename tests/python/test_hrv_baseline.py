import math
from datetime import date, timedelta
from typing import Any

import pytest

from backend.engine.hrv_baseline import (
    HrvBaselineAnalysis,
    HrvBaselineConfig,
    HrvReading,
    _classify_state,
    analyze_hrv_baseline,
)

AS_OF = date(2026, 3, 31)
BASELINE_CENTER_MS = 60.0
# The wobble pattern is balanced over 28 days, so the baseline ln-mean is exactly
# ln(60) and the sample SD is 0.1 * sqrt(sum(p^2) / (n - 1)) = 0.1 * sqrt(17.5 / 27).
WOBBLE = (-1.0, 1.0, -0.5, 0.5)
WOBBLE_SCALE = 0.1
BASELINE_LN_SD = WOBBLE_SCALE * math.sqrt(17.5 / 27)
BASELINE_OFFSETS = range(7, 35)
ACUTE_OFFSETS = range(7)


def _reading(offset_days: int, rmssd_ms: float) -> HrvReading:
    return HrvReading(AS_OF - timedelta(days=offset_days), rmssd_ms)


def _baseline() -> list[HrvReading]:
    return [
        _reading(offset, BASELINE_CENTER_MS * math.exp(WOBBLE_SCALE * WOBBLE[offset % 4]))
        for offset in BASELINE_OFFSETS
    ]


def _acute_at_z(z_score: float) -> list[HrvReading]:
    value = math.exp(math.log(BASELINE_CENTER_MS) + z_score * BASELINE_LN_SD)
    return [_reading(offset, value) for offset in ACUTE_OFFSETS]


def _analyze(readings: list[HrvReading], **config: Any) -> HrvBaselineAnalysis:
    return analyze_hrv_baseline(readings, HrvBaselineConfig(as_of_date=AS_OF, **config))


@pytest.mark.parametrize(
    ("z_score", "state"),
    [
        (-2.5, "suppressed"),
        (-1.0, "below_baseline"),
        (0.0, "normal"),
        (1.0, "elevated"),
        (2.5, "parasympathetic_saturation"),
    ],
)
def test_state_follows_the_rolling_z_score_of_a_stable_baseline(z_score: float, state: str) -> None:
    analysis = _analyze([*_baseline(), *_acute_at_z(z_score)])

    assert analysis.status == "ready"
    assert analysis.baseline_established is True
    assert analysis.rolling_z_score == pytest.approx(z_score, abs=1e-9)
    assert analysis.autonomic_state == state
    assert "alone" in analysis.guidance


@pytest.mark.parametrize(
    ("z_score", "state"),
    [
        (-1.5, "suppressed"),
        (-1.4999, "below_baseline"),
        (-0.5001, "below_baseline"),
        (-0.5, "normal"),
        (0.5, "normal"),
        (0.5001, "elevated"),
        (1.5, "elevated"),
        (1.5001, "parasympathetic_saturation"),
        (None, "insufficient_data"),
    ],
)
def test_state_boundaries_are_inclusive_where_specified(z_score: float | None, state: str) -> None:
    assert _classify_state(z_score) == state


def test_baseline_statistics_and_smallest_worthwhile_change() -> None:
    analysis = _analyze([*_baseline(), *_acute_at_z(0.0)])

    assert analysis.baseline_count == len(BASELINE_OFFSETS)
    assert analysis.baseline_span_days == len(BASELINE_OFFSETS)
    assert analysis.baseline_ln_mean == pytest.approx(math.log(BASELINE_CENTER_MS), abs=1e-12)
    assert analysis.baseline_ln_sd == pytest.approx(BASELINE_LN_SD, abs=1e-12)
    assert analysis.swc_lower_rmssd_ms == pytest.approx(
        math.exp(math.log(BASELINE_CENTER_MS) - 0.5 * BASELINE_LN_SD)
    )
    assert analysis.swc_upper_rmssd_ms == pytest.approx(
        math.exp(math.log(BASELINE_CENTER_MS) + 0.5 * BASELINE_LN_SD)
    )
    assert analysis.rolling_count == len(ACUTE_OFFSETS)
    assert analysis.rolling_rmssd_ms == pytest.approx(BASELINE_CENTER_MS)
    assert analysis.rolling_ln_rmssd == pytest.approx(math.log(BASELINE_CENTER_MS))
    assert analysis.latest_date == AS_OF
    assert analysis.latest_z_score == pytest.approx(0.0, abs=1e-9)
    assert analysis.baseline_ln_mean is not None
    assert analysis.baseline_ln_sd is not None
    assert analysis.ewma_short_rmssd_ms > 0
    assert analysis.ewma_baseline_rmssd_ms > 0
    assert analysis.ewma_z_score == pytest.approx(
        (math.log(analysis.ewma_short_rmssd_ms) - analysis.baseline_ln_mean)
        / analysis.baseline_ln_sd,
        abs=1e-9,
    )


def test_baseline_is_disjoint_from_the_acute_window() -> None:
    steady = _analyze([*_baseline(), *_acute_at_z(0.0)])
    crashed = _analyze([*_baseline(), *_acute_at_z(-6.0)])

    assert crashed.baseline_ln_mean == steady.baseline_ln_mean
    assert crashed.baseline_ln_sd == steady.baseline_ln_sd
    assert crashed.baseline_count == steady.baseline_count
    assert crashed.rolling_z_score == pytest.approx(-6.0, abs=1e-9)
    assert crashed.autonomic_state == "suppressed"


def test_readings_outside_the_windows_are_ignored() -> None:
    older = [_reading(offset, 400.0) for offset in range(35, 60)]
    readings = [*_baseline(), *_acute_at_z(0.0)]

    assert _analyze([*older, *readings]).baseline_ln_mean == _analyze(readings).baseline_ln_mean


def test_window_lengths_are_configurable() -> None:
    readings = [_reading(offset, 50.0 + offset) for offset in range(0, 60)]

    analysis = _analyze(readings, baseline_window_days=14, rolling_window_days=3)

    assert analysis.rolling_count == 3
    assert analysis.baseline_count == 14
    assert analysis.baseline_span_days == 14


def test_the_last_duplicate_for_a_date_wins() -> None:
    readings = [*_baseline(), *_acute_at_z(0.0)]
    reference = _analyze(readings)

    duplicated = _analyze([_reading(0, 1.5), *readings, _reading(0, BASELINE_CENTER_MS)])

    assert duplicated.rolling_count == reference.rolling_count
    assert duplicated.latest_rmssd_ms == pytest.approx(BASELINE_CENTER_MS)
    assert duplicated.rolling_z_score == pytest.approx(reference.rolling_z_score)


def test_invalid_values_are_dropped_before_deduplication() -> None:
    readings = [*_baseline(), *_acute_at_z(0.0)]
    invalid = [
        _reading(1, 0.5),
        _reading(2, 501.0),
        _reading(3, math.nan),
        _reading(4, math.inf),
        _reading(5, -10.0),
    ]

    analysis = _analyze([*readings, *invalid])

    assert analysis.rolling_count == len(ACUTE_OFFSETS)
    assert analysis.rolling_z_score == pytest.approx(0.0, abs=1e-9)


def test_as_of_defaults_to_the_latest_reading_and_later_readings_are_dropped() -> None:
    readings = [*_baseline(), *_acute_at_z(0.0)]
    future = [_reading(-1, 400.0), _reading(-2, 400.0)]

    defaulted = analyze_hrv_baseline(readings)
    anchored = _analyze([*readings, *future])

    assert defaulted.as_of_date == AS_OF
    assert anchored.latest_date == AS_OF
    assert anchored.rolling_z_score == defaulted.rolling_z_score


@pytest.mark.parametrize(
    ("offsets", "expected_count", "expected_span"),
    [
        (range(7, 13), 6, 6),  # fewer than 7 readings
        (range(7, 15), 8, 8),  # enough readings but under 10 days
        (range(7, 35, 4), 7, 25),  # sparse but valid
    ],
)
def test_baseline_needs_seven_readings_over_ten_days(
    offsets: range, expected_count: int, expected_span: int
) -> None:
    baseline = [_reading(offset, 55.0 + offset) for offset in offsets]

    analysis = _analyze([*baseline, *_acute_at_z(0.0)])

    assert analysis.baseline_count == expected_count
    assert analysis.baseline_span_days == expected_span
    established = expected_count >= 7 and expected_span >= 10
    assert analysis.baseline_established is established
    assert (analysis.status == "ready") is established
    if not established:
        assert analysis.rolling_z_score is None
        assert analysis.latest_z_score is None
        assert analysis.ewma_z_score is None
        assert analysis.autonomic_state == "insufficient_data"
        assert analysis.swc_lower_rmssd_ms is None
        assert "baseline" in analysis.guidance


def test_zero_variance_baseline_is_guarded() -> None:
    flat_baseline = [_reading(offset, BASELINE_CENTER_MS) for offset in BASELINE_OFFSETS]
    acute = [_reading(offset, 45.0) for offset in ACUTE_OFFSETS]

    analysis = _analyze([*flat_baseline, *acute])

    assert analysis.baseline_count == len(BASELINE_OFFSETS)
    assert analysis.baseline_span_days == len(BASELINE_OFFSETS)
    assert analysis.baseline_ln_sd == pytest.approx(0.0, abs=1e-12)
    assert analysis.baseline_established is False
    assert analysis.status == "insufficient_data"
    assert analysis.autonomic_state == "insufficient_data"
    assert analysis.rolling_z_score is None
    assert analysis.latest_z_score is None
    assert analysis.ewma_z_score is None
    assert analysis.swc_lower_rmssd_ms is None
    assert analysis.swc_upper_rmssd_ms is None
    assert "spread" in analysis.guidance


def test_serialization_preserves_small_nonzero_baseline_sd() -> None:
    baseline = [_reading(offset, 60.0 + 0.001 * (offset % 2)) for offset in BASELINE_OFFSETS]
    analysis = _analyze([*baseline, *_acute_at_z(0.0)])

    assert analysis.status == "ready"
    assert analysis.to_dict()["baseline_ln_sd"] == pytest.approx(analysis.baseline_ln_sd)


def test_time_aware_ewma_accounts_for_irregular_gaps() -> None:
    # Offsets from AS_OF: 20, 19 (dt=1), 12 (dt=7), 9 (dt=3), 0 (dt=9).
    series = [
        (20, 60.0),
        (19, 72.0),
        (12, 48.0),
        (9, 54.0),
        (0, 80.0),
    ]
    readings = [_reading(offset, value) for offset, value in series]
    short_tau = 7.0
    long_tau = 28.0

    def expected_ewma(tau: float) -> float:
        ewma = math.log(series[0][1])
        prev_offset = series[0][0]
        for offset, value in series[1:]:
            dt = prev_offset - offset
            alpha = 1.0 - math.exp(-dt / tau)
            ewma += alpha * (math.log(value) - ewma)
            prev_offset = offset
        return math.exp(ewma)

    analysis = _analyze(
        readings,
        short_ewma_tau_days=short_tau,
        baseline_ewma_tau_days=long_tau,
    )

    assert analysis.ewma_short_rmssd_ms == pytest.approx(expected_ewma(short_tau), rel=1e-12)
    assert analysis.ewma_baseline_rmssd_ms == pytest.approx(expected_ewma(long_tau), rel=1e-12)
    # After a jump to 80 ms following a 9-day gap, short tau reacts more strongly than long tau.
    assert analysis.ewma_short_rmssd_ms > analysis.ewma_baseline_rmssd_ms


def test_acute_window_needs_three_readings() -> None:
    analysis = _analyze([*_baseline(), _reading(0, 60.0), _reading(1, 61.0)])

    assert analysis.rolling_count == 2
    assert analysis.rolling_rmssd_ms is None
    assert analysis.rolling_z_score is None
    assert analysis.baseline_established is True
    assert analysis.status == "insufficient_data"
    assert analysis.autonomic_state == "insufficient_data"
    assert analysis.latest_z_score is not None
    assert analysis.ewma_z_score is not None


def test_to_dict_is_json_ready() -> None:
    payload = _analyze([*_baseline(), *_acute_at_z(0.0)]).to_dict()

    assert set(payload) == {
        "status",
        "as_of_date",
        "latest_date",
        "latest_rmssd_ms",
        "latest_ln_rmssd",
        "rolling_rmssd_ms",
        "rolling_ln_rmssd",
        "rolling_count",
        "ewma_short_rmssd_ms",
        "ewma_baseline_rmssd_ms",
        "baseline_established",
        "baseline_rmssd_mean_ms",
        "baseline_ln_mean",
        "baseline_ln_sd",
        "baseline_count",
        "baseline_span_days",
        "swc_lower_rmssd_ms",
        "swc_upper_rmssd_ms",
        "rolling_z_score",
        "latest_z_score",
        "ewma_z_score",
        "autonomic_state",
        "guidance",
    }
    assert payload["as_of_date"] == AS_OF.isoformat()
    assert payload["latest_date"] == AS_OF.isoformat()
    assert payload["status"] == "ready"
    assert payload["autonomic_state"] == "normal"
    swc_lower = payload["swc_lower_rmssd_ms"]
    baseline_mean = payload["baseline_rmssd_mean_ms"]
    assert isinstance(swc_lower, float)
    assert isinstance(baseline_mean, float)
    assert swc_lower < baseline_mean


@pytest.mark.parametrize(
    "config",
    [
        {"baseline_window_days": 13},
        {"baseline_window_days": 91},
        {"rolling_window_days": 2},
        {"rolling_window_days": 15},
        {"short_ewma_tau_days": 0.0},
        {"short_ewma_tau_days": -1.0},
        {"short_ewma_tau_days": 28.0},
        {"short_ewma_tau_days": 40.0},
        {"short_ewma_tau_days": math.nan},
        {"baseline_ewma_tau_days": math.inf, "short_ewma_tau_days": 7.0},
    ],
)
def test_invalid_configuration_is_rejected(config: dict[str, float]) -> None:
    with pytest.raises(ValueError, match="must be"):
        _analyze(_baseline(), **config)


@pytest.mark.parametrize(
    "readings",
    [
        [],
        [_reading(0, 0.5), _reading(1, math.nan), _reading(2, 900.0)],
    ],
)
def test_nothing_valid_is_rejected(readings: list[HrvReading]) -> None:
    with pytest.raises(ValueError, match="No valid HRV readings"):
        analyze_hrv_baseline(readings)


def test_readings_only_after_as_of_are_rejected() -> None:
    with pytest.raises(ValueError, match="No valid HRV readings"):
        analyze_hrv_baseline([_reading(-3, 60.0)], HrvBaselineConfig(as_of_date=AS_OF))
