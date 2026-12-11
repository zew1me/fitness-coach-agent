"""Skiba W' balance: depletion above critical power, reconstitution below it (issue #250).

W' is the finite work capacity above critical power (CP). Riding at power P > CP spends it
at a constant rate; riding below CP restores it exponentially. For constant power over a
step of dt seconds the balance has a closed form, so no numerical integration is needed:

    P > CP:  W'bal(end) = W'bal(start) - (P - CP) * dt
    P = CP:  W'bal(end) = W'bal(start)
    P < CP:  W'bal(end) = W' - (W' - W'bal(start)) * exp(-dt / tau)

with the recovery time constant of Skiba et al. (2015), where D = CP - P is how far the
athlete rides below CP:

    tau(D) = 546 * exp(-0.01 * D) + 316   seconds

Source: Skiba P.F., Fulford J., Clarke D.C., Vanhatalo A., Jones A.M. "Intramuscular
determinants of the ability to recover work capacity above critical power." Eur J Appl
Physiol 115 (2015) 703-713, building on Skiba et al., Med Sci Sports Exerc 44 (2012) 1526.

The balance is not clamped at zero. A negative value is the work the athlete would still
owe, so it tells the coach how far past feasible a workout is. The first crossing of zero
is reported as the exhaustion time.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Literal

from backend.engine.critical_power import (
    MAX_PLAUSIBLE_CP_WATTS,
    MAX_PLAUSIBLE_W_PRIME_JOULES,
    MIN_PLAUSIBLE_CP_WATTS,
    MIN_PLAUSIBLE_W_PRIME_JOULES,
)

# Skiba 2015 recovery time constant: tau = 546 * exp(-0.01 * D) + 316 seconds.
TAU_AMPLITUDE_SECONDS = 546.0
TAU_DECAY_PER_WATT = 0.01
TAU_FLOOR_SECONDS = 316.0

MAX_SEGMENTS = 500
MAX_POWER_WATTS = 3_000.0
MAX_TOTAL_DURATION_SECONDS = 28_800.0
MAX_STREAM_SAMPLES = 28_800
MAX_SAMPLE_INTERVAL_SECONDS = 60.0
DEFAULT_SAMPLE_INTERVAL_SECONDS = 1.0

# Float noise only: a balance that lands on zero within this is exactly spent, not exhausted.
EXHAUSTION_TOLERANCE_JOULES = 1e-6
PERCENT = 100.0
OUTPUT_DECIMALS = 3

Phase = Literal["depletion", "equilibrium", "recovery"]


@dataclass(frozen=True)
class PowerSegment:
    duration_seconds: float
    power_watts: float
    label: str | None = None


@dataclass(frozen=True)
class SegmentResult:
    label: str | None
    duration_seconds: float
    power_watts: float
    phase: Phase
    start_w_prime_joules: float
    end_w_prime_joules: float
    end_w_prime_pct: float
    delta_w_prime_joules: float
    tau_recovery_seconds: float | None


@dataclass(frozen=True)
class WPrimeSummary:
    min_w_prime_joules: float
    min_w_prime_pct: float
    max_depletion_pct: float
    final_w_prime_joules: float
    final_w_prime_pct: float
    total_depleted_joules: float
    total_recovered_joules: float
    exhausted: bool
    feasible: bool
    first_exhaustion_seconds: float | None
    total_duration_seconds: float


@dataclass(frozen=True)
class WPrimeSimulation:
    cp_watts: float
    w_prime_joules: float
    segments: tuple[SegmentResult, ...]
    summary: WPrimeSummary

    def to_dict(self) -> dict[str, object]:
        return _rounded(asdict(self))


@dataclass(frozen=True)
class WPrimeStreamAnalysis:
    cp_watts: float
    w_prime_joules: float
    sample_count: int
    sample_interval_seconds: float
    time_above_cp_seconds: float
    time_below_cp_seconds: float
    summary: WPrimeSummary

    def to_dict(self) -> dict[str, object]:
        return _rounded(asdict(self))


@dataclass(frozen=True)
class _Step:
    w_end: float
    phase: Phase
    tau_seconds: float | None
    # Seconds into the step at which the balance first fell below zero, if it did.
    exhaustion_offset_seconds: float | None


def recovery_tau_seconds(deficit_watts: float) -> float:
    """Reconstitution time constant for riding `deficit_watts` below CP (Skiba 2015)."""
    if not math.isfinite(deficit_watts) or deficit_watts < 0:
        raise ValueError("Power deficit below critical power must be finite and non-negative.")
    return TAU_AMPLITUDE_SECONDS * math.exp(-TAU_DECAY_PER_WATT * deficit_watts) + TAU_FLOOR_SECONDS


def _validate_athlete_parameters(cp_watts: float, w_prime_joules: float) -> None:
    """Reject CP or W' values outside physiologically plausible bounds."""
    if (
        not math.isfinite(cp_watts)
        or not MIN_PLAUSIBLE_CP_WATTS <= cp_watts <= MAX_PLAUSIBLE_CP_WATTS
    ):
        raise ValueError(
            f"Critical power must be between {MIN_PLAUSIBLE_CP_WATTS} and "
            f"{MAX_PLAUSIBLE_CP_WATTS} W."
        )
    if (
        not math.isfinite(w_prime_joules)
        or not MIN_PLAUSIBLE_W_PRIME_JOULES <= w_prime_joules <= MAX_PLAUSIBLE_W_PRIME_JOULES
    ):
        raise ValueError(
            f"W' must be between {MIN_PLAUSIBLE_W_PRIME_JOULES} and "
            f"{MAX_PLAUSIBLE_W_PRIME_JOULES} J."
        )


def _validate_power(power_watts: float) -> None:
    if not math.isfinite(power_watts) or not 0 <= power_watts <= MAX_POWER_WATTS:
        raise ValueError(f"Power must be between 0 and {int(MAX_POWER_WATTS)} W.")


def _validate_segments(segments: Sequence[PowerSegment]) -> None:
    if not 1 <= len(segments) <= MAX_SEGMENTS:
        raise ValueError(f"Segment simulation requires between 1 and {MAX_SEGMENTS} segments.")
    total_duration = 0.0
    for segment in segments:
        if not math.isfinite(segment.duration_seconds) or segment.duration_seconds <= 0:
            raise ValueError("Each segment duration must be a positive finite number of seconds.")
        _validate_power(segment.power_watts)
        total_duration += segment.duration_seconds
    if total_duration > MAX_TOTAL_DURATION_SECONDS:
        raise ValueError(
            f"Total workout duration cannot exceed {int(MAX_TOTAL_DURATION_SECONDS)} seconds."
        )


def _validate_stream(power_stream: Sequence[float], sample_interval_seconds: float) -> None:
    if (
        not math.isfinite(sample_interval_seconds)
        or not 0 < sample_interval_seconds <= MAX_SAMPLE_INTERVAL_SECONDS
    ):
        raise ValueError(
            "Sample interval must be positive and at most "
            f"{int(MAX_SAMPLE_INTERVAL_SECONDS)} seconds."
        )
    if not 1 <= len(power_stream) <= MAX_STREAM_SAMPLES:
        raise ValueError(f"Power stream requires between 1 and {MAX_STREAM_SAMPLES} samples.")
    for power_watts in power_stream:
        _validate_power(power_watts)


def _advance(
    w_start: float, power_watts: float, duration_seconds: float, cp_watts: float, w_prime: float
) -> _Step:
    """Exact balance after `duration_seconds` at constant power, from `w_start`."""
    if power_watts > cp_watts:
        excess = power_watts - cp_watts
        w_end = w_start - excess * duration_seconds
        crossed = w_end < -EXHAUSTION_TOLERANCE_JOULES
        return _Step(w_end, "depletion", None, max(w_start, 0.0) / excess if crossed else None)
    if power_watts == cp_watts:
        return _Step(w_start, "equilibrium", None, None)
    tau = recovery_tau_seconds(cp_watts - power_watts)
    w_end = w_prime - (w_prime - w_start) * math.exp(-duration_seconds / tau)
    return _Step(w_end, "recovery", tau, None)


class _Tracker:
    """Running W' balance and the summary statistics both entrypoints report."""

    def __init__(self, cp_watts: float, w_prime_joules: float) -> None:
        self.cp_watts = cp_watts
        self.w_prime_joules = w_prime_joules
        self.balance = w_prime_joules
        self.elapsed_seconds = 0.0
        self.min_balance = w_prime_joules
        self.total_depleted = 0.0
        self.total_recovered = 0.0
        self.time_above_cp_seconds = 0.0
        self.time_below_cp_seconds = 0.0
        self.first_exhaustion_seconds: float | None = None

    def advance(self, power_watts: float, duration_seconds: float) -> _Step:
        step = _advance(
            self.balance, power_watts, duration_seconds, self.cp_watts, self.w_prime_joules
        )
        delta = step.w_end - self.balance
        if step.phase == "depletion":
            self.total_depleted -= delta
            self.time_above_cp_seconds += duration_seconds
        elif step.phase == "recovery":
            self.total_recovered += delta
            self.time_below_cp_seconds += duration_seconds
        if self.first_exhaustion_seconds is None and step.exhaustion_offset_seconds is not None:
            self.first_exhaustion_seconds = self.elapsed_seconds + step.exhaustion_offset_seconds
        self.elapsed_seconds += duration_seconds
        self.balance = step.w_end
        # Within one constant-power step the balance is monotonic, so step ends hold the minimum.
        self.min_balance = min(self.min_balance, self.balance)
        return step

    def pct(self, joules: float) -> float:
        return PERCENT * joules / self.w_prime_joules

    def summary(self) -> WPrimeSummary:
        exhausted = self.first_exhaustion_seconds is not None
        return WPrimeSummary(
            min_w_prime_joules=self.min_balance,
            min_w_prime_pct=self.pct(self.min_balance),
            max_depletion_pct=self.pct(self.w_prime_joules - self.min_balance),
            final_w_prime_joules=self.balance,
            final_w_prime_pct=self.pct(self.balance),
            total_depleted_joules=self.total_depleted,
            total_recovered_joules=self.total_recovered,
            exhausted=exhausted,
            feasible=not exhausted,
            first_exhaustion_seconds=self.first_exhaustion_seconds,
            total_duration_seconds=self.elapsed_seconds,
        )


def simulate_w_prime_segments(
    segments: Sequence[PowerSegment], cp_watts: float, w_prime_joules: float
) -> WPrimeSimulation:
    """Replay a workout of constant-power segments and report W' balance per segment."""
    _validate_athlete_parameters(cp_watts, w_prime_joules)
    _validate_segments(segments)
    tracker = _Tracker(cp_watts, w_prime_joules)
    rows: list[SegmentResult] = []
    for segment in segments:
        start = tracker.balance
        step = tracker.advance(segment.power_watts, segment.duration_seconds)
        rows.append(
            SegmentResult(
                label=segment.label,
                duration_seconds=segment.duration_seconds,
                power_watts=segment.power_watts,
                phase=step.phase,
                start_w_prime_joules=start,
                end_w_prime_joules=step.w_end,
                end_w_prime_pct=tracker.pct(step.w_end),
                delta_w_prime_joules=step.w_end - start,
                tau_recovery_seconds=step.tau_seconds,
            )
        )
    return WPrimeSimulation(cp_watts, w_prime_joules, tuple(rows), tracker.summary())


def compute_w_prime_stream(
    power_stream: Sequence[float],
    cp_watts: float,
    w_prime_joules: float,
    sample_interval_seconds: float = DEFAULT_SAMPLE_INTERVAL_SECONDS,
) -> WPrimeStreamAnalysis:
    """Replay a uniformly sampled power stream and return a compact W' balance summary."""
    _validate_athlete_parameters(cp_watts, w_prime_joules)
    _validate_stream(power_stream, sample_interval_seconds)
    tracker = _Tracker(cp_watts, w_prime_joules)
    for power_watts in power_stream:
        tracker.advance(power_watts, sample_interval_seconds)
    return WPrimeStreamAnalysis(
        cp_watts=cp_watts,
        w_prime_joules=w_prime_joules,
        sample_count=len(power_stream),
        sample_interval_seconds=sample_interval_seconds,
        time_above_cp_seconds=tracker.time_above_cp_seconds,
        time_below_cp_seconds=tracker.time_below_cp_seconds,
        summary=tracker.summary(),
    )


def _rounded(payload: dict[str, object]) -> dict[str, object]:
    """Round every float in a nested payload for a compact JSON response."""
    return {key: _round_any(value) for key, value in payload.items()}


def _round_any(value: object) -> object:
    if isinstance(value, float):
        rounded = round(value, OUTPUT_DECIMALS)
        return 0.0 if rounded == 0 else rounded
    if isinstance(value, dict):
        return {key: _round_any(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_round_any(item) for item in value]
    return value
