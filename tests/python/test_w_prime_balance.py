"""Skiba W' balance: depletion above CP, exponential reconstitution below it (issue #250)."""

import math

import pytest

from backend.engine.critical_power import (
    MAX_PLAUSIBLE_CP_WATTS,
    MAX_PLAUSIBLE_W_PRIME_JOULES,
    MIN_PLAUSIBLE_CP_WATTS,
    MIN_PLAUSIBLE_W_PRIME_JOULES,
)
from backend.engine.w_prime_balance import (
    MAX_POWER_WATTS,
    MAX_SAMPLE_INTERVAL_SECONDS,
    MAX_SEGMENTS,
    MAX_STREAM_SAMPLES,
    MAX_TOTAL_DURATION_SECONDS,
    PowerSegment,
    compute_w_prime_stream,
    recovery_tau_seconds,
    simulate_w_prime_segments,
)

CP_WATTS = 250.0
W_PRIME_JOULES = 20_000.0


def _simulate(*segments: PowerSegment):
    return simulate_w_prime_segments(list(segments), CP_WATTS, W_PRIME_JOULES)


@pytest.mark.parametrize("deficit_watts", [0.0, 50.0, 100.0, 250.0])
def test_recovery_tau_follows_skiba_2015(deficit_watts: float) -> None:
    assert recovery_tau_seconds(deficit_watts) == pytest.approx(
        546 * math.exp(-0.01 * deficit_watts) + 316, abs=1e-12
    )


def test_recovery_tau_is_exactly_862_seconds_at_cp_and_shrinks_with_deficit() -> None:
    assert recovery_tau_seconds(0.0) == 862.0
    assert recovery_tau_seconds(100.0) < recovery_tau_seconds(50.0) < 862.0


@pytest.mark.parametrize("power_watts", [260.0, 300.0, 400.0, 900.0])
def test_constant_power_exhausts_at_w_prime_over_excess_power(power_watts: float) -> None:
    time_to_exhaustion = W_PRIME_JOULES / (power_watts - CP_WATTS)

    result = _simulate(PowerSegment(time_to_exhaustion + 5, power_watts))

    assert result.summary.exhausted is True
    assert result.summary.feasible is False
    assert result.summary.first_exhaustion_seconds == pytest.approx(time_to_exhaustion, abs=1e-9)
    assert result.summary.min_w_prime_joules == pytest.approx(-5 * (power_watts - CP_WATTS))


def test_effort_ending_exactly_at_exhaustion_is_still_feasible() -> None:
    result = _simulate(PowerSegment(W_PRIME_JOULES / 50, 300.0))

    assert result.summary.exhausted is False
    assert result.summary.feasible is True
    assert result.summary.first_exhaustion_seconds is None
    assert result.summary.final_w_prime_joules == pytest.approx(0, abs=1e-9)
    assert result.summary.min_w_prime_pct == pytest.approx(0, abs=1e-9)
    assert result.summary.max_depletion_pct == pytest.approx(100)


def test_depletion_row_removes_excess_power_times_duration() -> None:
    row = _simulate(PowerSegment(120, 320.0, "hard")).segments[0]

    assert row.label == "hard"
    assert row.phase == "depletion"
    assert row.start_w_prime_joules == W_PRIME_JOULES
    assert row.end_w_prime_joules == W_PRIME_JOULES - 70 * 120
    assert row.delta_w_prime_joules == -70 * 120
    assert row.end_w_prime_pct == pytest.approx(58.0)
    assert row.tau_recovery_seconds is None


def test_recovery_row_uses_the_exact_exponential_reconstitution() -> None:
    deplete, recover = _simulate(PowerSegment(120, 350.0), PowerSegment(300, 100.0)).segments

    tau = 546 * math.exp(-0.01 * 150) + 316
    depleted = W_PRIME_JOULES - 100 * 120
    assert recover.phase == "recovery"
    assert recover.start_w_prime_joules == deplete.end_w_prime_joules == depleted
    assert recover.tau_recovery_seconds == pytest.approx(tau)
    assert recover.end_w_prime_joules == pytest.approx(
        W_PRIME_JOULES - (W_PRIME_JOULES - depleted) * math.exp(-300 / tau)
    )
    assert recover.delta_w_prime_joules == pytest.approx(recover.end_w_prime_joules - depleted)


def test_power_equal_to_cp_neither_depletes_nor_recovers() -> None:
    depleted = _simulate(PowerSegment(120, 350.0)).segments[0].end_w_prime_joules

    equilibrium = _simulate(PowerSegment(120, 350.0), PowerSegment(1800, CP_WATTS)).segments[1]

    assert equilibrium.phase == "equilibrium"
    assert equilibrium.start_w_prime_joules == depleted
    assert equilibrium.end_w_prime_joules == depleted
    assert equilibrium.delta_w_prime_joules == 0
    assert equilibrium.tau_recovery_seconds is None


def test_long_rest_restores_w_prime_without_overshooting_it() -> None:
    result = _simulate(PowerSegment(120, 350.0), PowerSegment(6 * 3600, 0.0))

    assert result.summary.final_w_prime_joules == pytest.approx(W_PRIME_JOULES, abs=1e-6)
    assert result.summary.final_w_prime_joules <= W_PRIME_JOULES


def test_summary_totals_balance_depletion_against_recovery() -> None:
    result = _simulate(PowerSegment(120, 350.0), PowerSegment(300, 100.0))

    summary = result.summary
    assert summary.total_depleted_joules == pytest.approx(12_000)
    assert summary.total_recovered_joules == pytest.approx(
        summary.final_w_prime_joules - (W_PRIME_JOULES - summary.total_depleted_joules)
    )
    assert summary.min_w_prime_joules == pytest.approx(8_000)
    assert summary.min_w_prime_pct == pytest.approx(40.0)
    assert summary.max_depletion_pct == pytest.approx(60.0)
    assert summary.final_w_prime_pct == pytest.approx(
        100 * summary.final_w_prime_joules / W_PRIME_JOULES
    )
    assert summary.total_duration_seconds == 420


def _repeats(repetitions: int) -> list[PowerSegment]:
    """3 min at 300 W (50 W over CP) with 3 min easy at 100 W between efforts."""
    return [
        segment
        for _ in range(repetitions)
        for segment in (PowerSegment(180, 300.0), PowerSegment(180, 100.0))
    ]


@pytest.mark.parametrize(("repetitions", "feasible"), [(3, True), (4, False)])
def test_intermittent_workout_is_feasible_only_until_w_prime_runs_out(
    repetitions: int, feasible: bool
) -> None:
    result = simulate_w_prime_segments(_repeats(repetitions), CP_WATTS, W_PRIME_JOULES)

    assert result.summary.feasible is feasible
    assert result.summary.exhausted is not feasible
    if not feasible:
        # The first three efforts leave 1.08 kJ, so the fourth empties W' during its effort.
        exhaustion = result.summary.first_exhaustion_seconds
        assert exhaustion is not None
        assert 3 * 360 < exhaustion < 3 * 360 + 180


def test_to_dict_is_json_ready_and_rounded() -> None:
    payload = _simulate(PowerSegment(120, 350.0, None), PowerSegment(301, 100.0)).to_dict()

    assert payload["cp_watts"] == CP_WATTS
    assert payload["w_prime_joules"] == W_PRIME_JOULES
    assert [row["phase"] for row in payload["segments"]] == ["depletion", "recovery"]
    recovery = payload["segments"][1]
    assert recovery["label"] is None
    assert recovery["tau_recovery_seconds"] == round(recovery["tau_recovery_seconds"], 3)
    assert set(payload["summary"]) >= {"exhausted", "feasible", "first_exhaustion_seconds"}


@pytest.mark.parametrize("sample_interval_seconds", [1.0, 5.0])
def test_stream_matches_segments_for_identical_piecewise_power(
    sample_interval_seconds: float,
) -> None:
    segments = [
        PowerSegment(180, 320.0, "hard-1"),
        PowerSegment(60, CP_WATTS, "steady"),
        PowerSegment(120, 150.0, "easy"),
        PowerSegment(240, 340.0, "hard-2"),
    ]
    power_stream = [
        segment.power_watts
        for segment in segments
        for _ in range(int(segment.duration_seconds / sample_interval_seconds))
    ]

    segment_result = simulate_w_prime_segments(segments, CP_WATTS, W_PRIME_JOULES)
    stream_result = compute_w_prime_stream(
        power_stream,
        CP_WATTS,
        W_PRIME_JOULES,
        sample_interval_seconds=sample_interval_seconds,
    )

    assert stream_result.sample_count == len(power_stream)
    assert stream_result.sample_interval_seconds == sample_interval_seconds
    assert stream_result.time_above_cp_seconds == pytest.approx(420.0)
    assert stream_result.time_below_cp_seconds == pytest.approx(120.0)
    assert stream_result.summary.exhausted is segment_result.summary.exhausted
    assert stream_result.summary.feasible is segment_result.summary.feasible
    assert stream_result.summary.min_w_prime_joules == pytest.approx(
        segment_result.summary.min_w_prime_joules, abs=1e-9
    )
    assert stream_result.summary.final_w_prime_joules == pytest.approx(
        segment_result.summary.final_w_prime_joules, abs=1e-9
    )
    assert stream_result.summary.total_depleted_joules == pytest.approx(
        segment_result.summary.total_depleted_joules, abs=1e-9
    )
    assert stream_result.summary.total_recovered_joules == pytest.approx(
        segment_result.summary.total_recovered_joules, abs=1e-9
    )
    assert stream_result.summary.first_exhaustion_seconds == pytest.approx(
        segment_result.summary.first_exhaustion_seconds, abs=1e-9
    )
    assert stream_result.summary.total_duration_seconds == pytest.approx(
        segment_result.summary.total_duration_seconds, abs=1e-9
    )


def test_stream_to_dict_is_compact_without_per_sample_array() -> None:
    payload = compute_w_prime_stream(
        [300.0, 300.0, 250.0, 150.0], CP_WATTS, W_PRIME_JOULES
    ).to_dict()

    assert "segments" not in payload
    assert "samples" not in payload
    assert "power_stream" not in payload
    assert payload["sample_count"] == 4
    assert payload["sample_interval_seconds"] == 1.0
    assert payload["time_above_cp_seconds"] == 2.0
    assert payload["time_below_cp_seconds"] == 1.0
    summary = payload["summary"]
    assert isinstance(summary, dict)
    assert set(summary) >= {"min_w_prime_joules", "feasible", "exhausted"}


@pytest.mark.parametrize(
    ("cp_watts", "w_prime_joules"),
    [
        (MIN_PLAUSIBLE_CP_WATTS, MIN_PLAUSIBLE_W_PRIME_JOULES),
        (MAX_PLAUSIBLE_CP_WATTS, MAX_PLAUSIBLE_W_PRIME_JOULES),
    ],
)
def test_plausible_cp_and_w_prime_boundaries_are_accepted(
    cp_watts: float, w_prime_joules: float
) -> None:
    seg_result = simulate_w_prime_segments(
        [PowerSegment(60, float(cp_watts))], float(cp_watts), float(w_prime_joules)
    )
    stream_result = compute_w_prime_stream(
        [float(cp_watts)], float(cp_watts), float(w_prime_joules)
    )

    assert seg_result.summary.feasible is True
    assert stream_result.summary.feasible is True


@pytest.mark.parametrize(
    ("cp_watts", "w_prime_joules"),
    [
        (MIN_PLAUSIBLE_CP_WATTS - 0.1, W_PRIME_JOULES),
        (MAX_PLAUSIBLE_CP_WATTS + 0.1, W_PRIME_JOULES),
        (math.nan, W_PRIME_JOULES),
        (math.inf, W_PRIME_JOULES),
        (CP_WATTS, MIN_PLAUSIBLE_W_PRIME_JOULES - 1),
        (CP_WATTS, MAX_PLAUSIBLE_W_PRIME_JOULES + 1),
        (CP_WATTS, math.nan),
        (CP_WATTS, math.inf),
    ],
)
def test_implausible_cp_or_w_prime_is_rejected_by_both_entrypoints(
    cp_watts: float, w_prime_joules: float
) -> None:
    with pytest.raises(ValueError, match="(?i)critical power|W'"):
        simulate_w_prime_segments([PowerSegment(60, 200.0)], cp_watts, w_prime_joules)
    with pytest.raises(ValueError, match="(?i)critical power|W'"):
        compute_w_prime_stream([200.0], cp_watts, w_prime_joules)


@pytest.mark.parametrize("bad_deficit", [-0.1, math.nan, math.inf])
def test_recovery_tau_rejects_invalid_deficit(bad_deficit: float) -> None:
    with pytest.raises(ValueError, match="deficit"):
        recovery_tau_seconds(bad_deficit)


@pytest.mark.parametrize(
    "segments",
    [
        [],
        [PowerSegment(10, 200.0)] * (MAX_SEGMENTS + 1),
        [PowerSegment(0, 200.0)],
        [PowerSegment(-10, 200.0)],
        [PowerSegment(math.nan, 200.0)],
        [PowerSegment(math.inf, 200.0)],
        [PowerSegment(60, -1.0)],
        [PowerSegment(60, MAX_POWER_WATTS + 1.0)],
        [PowerSegment(60, math.nan)],
        [PowerSegment(60, math.inf)],
        [PowerSegment(MAX_TOTAL_DURATION_SECONDS, 200.0), PowerSegment(1.0, 200.0)],
    ],
)
def test_simulate_segments_rejects_invalid_segments(segments: list[PowerSegment]) -> None:
    with pytest.raises(ValueError):
        simulate_w_prime_segments(segments, CP_WATTS, W_PRIME_JOULES)


def test_simulate_segments_accepts_segment_count_power_and_duration_bounds() -> None:
    boundary_segments = [PowerSegment(1.0, 0.0)] * (MAX_SEGMENTS - 2) + [
        PowerSegment(1.0, MAX_POWER_WATTS),
        PowerSegment(MAX_TOTAL_DURATION_SECONDS - (MAX_SEGMENTS - 1), CP_WATTS),
    ]

    result = simulate_w_prime_segments(boundary_segments, CP_WATTS, W_PRIME_JOULES)

    assert len(result.segments) == MAX_SEGMENTS
    assert result.summary.total_duration_seconds == pytest.approx(MAX_TOTAL_DURATION_SECONDS)


@pytest.mark.parametrize(
    ("power_stream", "sample_interval_seconds"),
    [
        ([], 1.0),
        ([200.0] * (MAX_STREAM_SAMPLES + 1), 1.0),
        ([200.0], 0.0),
        ([200.0], -1.0),
        ([200.0], MAX_SAMPLE_INTERVAL_SECONDS + 0.1),
        ([200.0], math.nan),
        ([200.0], math.inf),
        ([-1.0], 1.0),
        ([MAX_POWER_WATTS + 1.0], 1.0),
        ([math.nan], 1.0),
        ([math.inf], 1.0),
    ],
)
def test_compute_stream_rejects_invalid_inputs(
    power_stream: list[float], sample_interval_seconds: float
) -> None:
    with pytest.raises(ValueError):
        compute_w_prime_stream(
            power_stream, CP_WATTS, W_PRIME_JOULES, sample_interval_seconds=sample_interval_seconds
        )


def test_compute_stream_accepts_max_interval_and_power_bounds() -> None:
    result = compute_w_prime_stream(
        [0.0, MAX_POWER_WATTS],
        CP_WATTS,
        W_PRIME_JOULES,
        sample_interval_seconds=MAX_SAMPLE_INTERVAL_SECONDS,
    )

    assert result.sample_count == 2
    assert result.summary.total_duration_seconds == pytest.approx(2 * MAX_SAMPLE_INTERVAL_SECONDS)
