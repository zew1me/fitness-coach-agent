"""Aerobic decoupling (Pa:HR) and the LT1 estimate drawn from it (issue #250).

Aerobic decoupling compares the efficiency factor (EF = power / heart rate) of the first and
second half of a steady aerobic session. Heart rate that climbs while power holds means the
athlete is drifting above the first ventilatory/lactate threshold (LT1):

    decoupling % = ((HR_late / P_late) / (HR_early / P_early) - 1) * 100

Friel's rule of thumb (The Cyclist's Training Bible; TrainingPeaks "Pa:HR") reads under 5% as
"aerobically coupled" and 5-10% as a developing aerobic base, with larger drift pointing to
fatigue, heat or dehydration. The 5% line is the standard field proxy for LT1.

When multiple steady sessions (>=30 min) span intensities both below and above 5% decoupling,
an ordinary least-squares fit of decoupling_pct ~ power estimates the 5% crossing, clamped to
the observed transition bracket [min(highest_coupled, lowest_drifted),
max(highest_coupled, lowest_drifted)] so noisy outliers cannot extrapolate past empirical data.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import fmean, linear_regression
from typing import Literal

LT1_DECOUPLING_THRESHOLD_PCT = 5.0
HIGH_DRIFT_THRESHOLD_PCT = 10.0
MIN_STEADY_DURATION_SECONDS = 30 * 60
MIN_HIGH_CONFIDENCE_DURATION_SECONDS = 60 * 60
# Efficiency is only comparable between halves when the power barely changed.
MAX_STEADY_POWER_SHIFT_RATIO = 0.15
MIN_HR_BPM = 30.0
MAX_HR_BPM = 240.0
MAX_POWER_WATTS = 2000.0
# A single session never needs more than a day; a larger value is a unit error.
MAX_DURATION_SECONDS = 24 * 60 * 60
MIN_SEGMENTS = 2
MIN_SLOPE_POINTS = 3
MIN_SLOPE_POWER_SPREAD_WATTS = 10.0
MIN_LT1_SESSIONS = 2

_SECONDS_PER_MINUTE = 60
_PERCENT = 100.0
_HALF_DIVISOR = 2.0
_VARIANCE_EPSILON = 1e-12
# Absorb roundoff from dividing the two HR-per-watt values and converting to percent.
_DRIFT_THRESHOLD_TOLERANCE_PCT = 1e-12
_MIN_DECOUPLING_PCT = -100.0
_MAX_DECOUPLING_PCT = 500.0
_HIGH_CONFIDENCE_LT1_SESSIONS = 4
_MEDIUM_CONFIDENCE_LT1_SESSIONS = 3
_HIGH_CONFIDENCE_LT1_R_SQUARED = 0.7
_EF_DECIMALS = 4
_PCT_DECIMALS = 2
_WATTS_DECIMALS = 1
_SLOPE_DECIMALS = 4

Classification = Literal["coupled", "moderate_drift", "high_drift"]
Confidence = Literal["low", "medium", "high"]


@dataclass(frozen=True)
class HalfSummary:
    avg_power_watts: float
    avg_hr_bpm: float


@dataclass(frozen=True)
class PowerHrSegment:
    duration_seconds: float
    avg_power_watts: float
    avg_hr_bpm: float


@dataclass(frozen=True)
class DecouplingSession:
    avg_power_watts: float
    decoupling_pct: float
    duration_seconds: float


@dataclass(frozen=True)
class SessionDecoupling:
    ef_early: float
    ef_late: float
    decoupling_pct: float
    power_change_pct: float
    hr_change_pct: float
    steady_state: bool
    below_lt1_indicator: bool
    classification: Classification
    confidence: Confidence
    total_duration_seconds: float | None
    caveats: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "ef_early": round(self.ef_early, _EF_DECIMALS),
            "ef_late": round(self.ef_late, _EF_DECIMALS),
            "decoupling_pct": round(self.decoupling_pct, _PCT_DECIMALS),
            "power_change_pct": round(self.power_change_pct, _PCT_DECIMALS),
            "hr_change_pct": round(self.hr_change_pct, _PCT_DECIMALS),
            "steady_state": self.steady_state,
            "below_lt1_indicator": self.below_lt1_indicator,
            "classification": self.classification,
            "confidence": self.confidence,
            "total_duration_seconds": self.total_duration_seconds,
            "caveats": list(self.caveats),
        }


@dataclass(frozen=True)
class HrPowerRegression:
    slope_bpm_per_watt: float
    intercept_bpm: float
    r_squared: float
    sample_count: int

    def to_dict(self) -> dict[str, object]:
        return {
            "slope_bpm_per_watt": round(self.slope_bpm_per_watt, _SLOPE_DECIMALS),
            "intercept_bpm": round(self.intercept_bpm, _PCT_DECIMALS),
            "r_squared": round(self.r_squared, _SLOPE_DECIMALS),
            "sample_count": self.sample_count,
        }


@dataclass(frozen=True)
class SegmentDecouplingAnalysis:
    session_decoupling: SessionDecoupling
    hr_power_regression: HrPowerRegression | None


@dataclass(frozen=True)
class Lt1Estimate:
    estimated_lt1_watts: float | None
    lower_bound_watts: float | None
    upper_bound_watts: float | None
    coupled_session_count: int
    drifted_session_count: int
    total_session_count: int
    slope_pct_per_watt: float | None
    r_squared: float | None
    confidence: Confidence
    note: str

    def to_dict(self) -> dict[str, object]:
        return {
            "estimated_lt1_watts": (
                round(self.estimated_lt1_watts, _WATTS_DECIMALS)
                if self.estimated_lt1_watts is not None
                else None
            ),
            "lower_bound_watts": (
                round(self.lower_bound_watts, _WATTS_DECIMALS)
                if self.lower_bound_watts is not None
                else None
            ),
            "upper_bound_watts": (
                round(self.upper_bound_watts, _WATTS_DECIMALS)
                if self.upper_bound_watts is not None
                else None
            ),
            "coupled_session_count": self.coupled_session_count,
            "drifted_session_count": self.drifted_session_count,
            "total_session_count": self.total_session_count,
            "slope_pct_per_watt": (
                round(self.slope_pct_per_watt, _SLOPE_DECIMALS)
                if self.slope_pct_per_watt is not None
                else None
            ),
            "r_squared": (
                round(self.r_squared, _SLOPE_DECIMALS) if self.r_squared is not None else None
            ),
            "confidence": self.confidence,
            "note": self.note,
        }


def _validate_power_and_hr(label: str, avg_power_watts: float, avg_hr_bpm: float) -> None:
    if not 0 < avg_power_watts <= MAX_POWER_WATTS:
        raise ValueError(
            f"The {label} average power must be above 0 and at most {MAX_POWER_WATTS:.0f} W."
        )
    if not MIN_HR_BPM <= avg_hr_bpm <= MAX_HR_BPM:
        raise ValueError(
            f"The {label} average heart rate must be {MIN_HR_BPM:.0f}-{MAX_HR_BPM:.0f} bpm."
        )


def _validate_duration(total_duration_seconds: float | None, *, label: str = "total") -> None:
    if total_duration_seconds is None:
        return
    if not 0 < total_duration_seconds <= MAX_DURATION_SECONDS:
        raise ValueError(
            f"The {label} duration must be above 0 and at most {MAX_DURATION_SECONDS} seconds."
        )


def _classify(decoupling_pct: float) -> Classification:
    if decoupling_pct >= HIGH_DRIFT_THRESHOLD_PCT - _DRIFT_THRESHOLD_TOLERANCE_PCT:
        return "high_drift"
    if decoupling_pct >= LT1_DECOUPLING_THRESHOLD_PCT - _DRIFT_THRESHOLD_TOLERANCE_PCT:
        return "moderate_drift"
    return "coupled"


def _confidence(total_duration_seconds: float | None, *, steady_state: bool) -> Confidence:
    if total_duration_seconds is None or not steady_state:
        return "low"
    if total_duration_seconds >= MIN_HIGH_CONFIDENCE_DURATION_SECONDS:
        return "high"
    if total_duration_seconds >= MIN_STEADY_DURATION_SECONDS:
        return "medium"
    return "low"


def _caveats(
    total_duration_seconds: float | None, power_change_pct: float, *, steady_state: bool
) -> tuple[str, ...]:
    caveats: list[str] = []
    if not steady_state:
        caveats.append(
            f"Power changed {power_change_pct:+.1f}% between halves, so the session was not "
            "steady; the efficiency comparison is unreliable."
        )
    if total_duration_seconds is None:
        caveats.append("The session duration was not given, so confidence is capped at low.")
    elif total_duration_seconds < MIN_STEADY_DURATION_SECONDS:
        caveats.append(
            f"The session lasted under {MIN_STEADY_DURATION_SECONDS // _SECONDS_PER_MINUTE} "
            "minutes; at least 30 minutes of steady aerobic work is needed for a reliable read."
        )
    elif total_duration_seconds < MIN_HIGH_CONFIDENCE_DURATION_SECONDS:
        caveats.append(
            "Sessions of 60 minutes or more give the most reliable decoupling; this one "
            "is moderate confidence at best."
        )
    return tuple(caveats)


def _ols_fit(xs: list[float], ys: list[float]) -> tuple[float, float, float]:
    """Return (slope, intercept, r_squared) for ordinary least-squares y ~ x."""
    regression = linear_regression(xs, ys)
    mean_y = fmean(ys)
    ss_tot = sum((y - mean_y) ** 2 for y in ys)
    if ss_tot <= _VARIANCE_EPSILON:
        r_squared = 0.0
    else:
        ss_res = sum(
            (y - (regression.slope * x + regression.intercept)) ** 2
            for x, y in zip(xs, ys, strict=True)
        )
        r_squared = max(0.0, min(1.0, 1.0 - ss_res / ss_tot))
    return regression.slope, regression.intercept, r_squared


def analyze_half_decoupling(
    first_half: HalfSummary,
    second_half: HalfSummary,
    total_duration_seconds: float | None = None,
) -> SessionDecoupling:
    """Aerobic decoupling from the average power and heart rate of each half of a session."""
    _validate_power_and_hr("first half's", first_half.avg_power_watts, first_half.avg_hr_bpm)
    _validate_power_and_hr("second half's", second_half.avg_power_watts, second_half.avg_hr_bpm)
    _validate_duration(total_duration_seconds)

    ef_early = first_half.avg_power_watts / first_half.avg_hr_bpm
    ef_late = second_half.avg_power_watts / second_half.avg_hr_bpm
    early_hr_per_watt = first_half.avg_hr_bpm / first_half.avg_power_watts
    late_hr_per_watt = second_half.avg_hr_bpm / second_half.avg_power_watts
    if not (math.isfinite(early_hr_per_watt) and math.isfinite(late_hr_per_watt)):
        raise ValueError("The decoupling calculation exceeded the supported numeric range.")
    decoupling_pct = (late_hr_per_watt / early_hr_per_watt - 1.0) * _PERCENT
    power_delta_ratio = (
        second_half.avg_power_watts - first_half.avg_power_watts
    ) / first_half.avg_power_watts
    steady_state = abs(power_delta_ratio) <= MAX_STEADY_POWER_SHIFT_RATIO
    power_change_pct = power_delta_ratio * _PERCENT
    hr_change_pct = (
        (second_half.avg_hr_bpm - first_half.avg_hr_bpm) / first_half.avg_hr_bpm
    ) * _PERCENT
    if not (math.isfinite(decoupling_pct) and math.isfinite(power_change_pct)):
        raise ValueError("The decoupling calculation exceeded the supported numeric range.")
    classification = _classify(decoupling_pct)
    return SessionDecoupling(
        ef_early=ef_early,
        ef_late=ef_late,
        decoupling_pct=decoupling_pct,
        power_change_pct=power_change_pct,
        hr_change_pct=hr_change_pct,
        steady_state=steady_state,
        below_lt1_indicator=steady_state and classification == "coupled",
        classification=classification,
        confidence=_confidence(total_duration_seconds, steady_state=steady_state),
        total_duration_seconds=total_duration_seconds,
        caveats=_caveats(total_duration_seconds, power_change_pct, steady_state=steady_state),
    )


def _validate_segments(segments: list[PowerHrSegment]) -> float:
    if len(segments) < MIN_SEGMENTS:
        raise ValueError(
            f"Segment decoupling analysis needs at least {MIN_SEGMENTS} power/HR segments."
        )
    total_duration = 0.0
    for idx, segment in enumerate(segments, start=1):
        _validate_duration(segment.duration_seconds, label=f"segment {idx}")
        _validate_power_and_hr(f"segment {idx}", segment.avg_power_watts, segment.avg_hr_bpm)
        total_duration += segment.duration_seconds
    _validate_duration(total_duration)
    return total_duration


def _weighted_average(values: list[float], weights: list[float], duration: float) -> float:
    average = sum(value * weight for value, weight in zip(values, weights, strict=True)) / duration
    # Roundoff can otherwise move an average past a validated input bound.
    return max(min(values), min(max(values), average))


def _summarize_half(overlaps: list[tuple[PowerHrSegment, float]], duration: float) -> HalfSummary:
    weights = [overlap for _, overlap in overlaps]
    return HalfSummary(
        avg_power_watts=_weighted_average(
            [segment.avg_power_watts for segment, _ in overlaps], weights, duration
        ),
        avg_hr_bpm=_weighted_average(
            [segment.avg_hr_bpm for segment, _ in overlaps], weights, duration
        ),
    )


def _split_segments_at_midpoint(
    segments: list[PowerHrSegment], total_duration: float
) -> tuple[HalfSummary, HalfSummary]:
    midpoint = total_duration / _HALF_DIVISOR
    early: list[tuple[PowerHrSegment, float]] = []
    late: list[tuple[PowerHrSegment, float]] = []
    elapsed = 0.0

    for segment in segments:
        seg_end = elapsed + segment.duration_seconds
        early_overlap = min(seg_end, midpoint) - elapsed
        late_overlap = seg_end - max(elapsed, midpoint)
        if early_overlap > 0:
            early.append((segment, early_overlap))
        if late_overlap > 0:
            late.append((segment, late_overlap))
        elapsed = seg_end

    return _summarize_half(early, midpoint), _summarize_half(late, midpoint)


def _fit_hr_power_regression(segments: list[PowerHrSegment]) -> HrPowerRegression | None:
    if len(segments) < MIN_SLOPE_POINTS:
        return None
    powers = [segment.avg_power_watts for segment in segments]
    if max(powers) - min(powers) < MIN_SLOPE_POWER_SPREAD_WATTS:
        return None
    hrs = [segment.avg_hr_bpm for segment in segments]
    slope, intercept, r_squared = _ols_fit(powers, hrs)
    return HrPowerRegression(
        slope_bpm_per_watt=slope,
        intercept_bpm=intercept,
        r_squared=r_squared,
        sample_count=len(segments),
    )


def analyze_segment_decoupling(segments: list[PowerHrSegment]) -> SegmentDecouplingAnalysis:
    """Split time-ordered segments at the exact duration midpoint and fit HR~power when possible."""
    total_duration = _validate_segments(segments)
    first_half, second_half = _split_segments_at_midpoint(segments, total_duration)
    session_decoupling = analyze_half_decoupling(
        first_half, second_half, total_duration_seconds=total_duration
    )
    return SegmentDecouplingAnalysis(
        session_decoupling=session_decoupling,
        hr_power_regression=_fit_hr_power_regression(segments),
    )


def _validate_lt1_sessions(sessions: list[DecouplingSession]) -> None:
    if len(sessions) < MIN_LT1_SESSIONS:
        raise ValueError(
            f"Estimating LT1 from decoupling needs at least {MIN_LT1_SESSIONS} steady sessions."
        )
    min_minutes = MIN_STEADY_DURATION_SECONDS // _SECONDS_PER_MINUTE
    for idx, session in enumerate(sessions, start=1):
        if not 0 < session.avg_power_watts <= MAX_POWER_WATTS:
            raise ValueError(
                f"Session {idx} average power must be above 0 and at most {MAX_POWER_WATTS:.0f} W."
            )
        if not MIN_STEADY_DURATION_SECONDS <= session.duration_seconds <= MAX_DURATION_SECONDS:
            raise ValueError(
                f"Session {idx} lasted under {min_minutes} minutes or exceeded 24 hours; "
                f"LT1 estimation requires steady sessions of at least {min_minutes} minutes."
            )
        if not (
            math.isfinite(session.decoupling_pct)
            and _MIN_DECOUPLING_PCT < session.decoupling_pct <= _MAX_DECOUPLING_PCT
        ):
            raise ValueError(
                f"Session {idx} decoupling percentage must be finite and within "
                f"({_MIN_DECOUPLING_PCT:.0f}%, {_MAX_DECOUPLING_PCT:.0f}%]."
            )


def _lt1_confidence(session_count: int, slope: float, r_squared: float) -> Confidence:
    if slope <= 0:
        return "low"
    if (
        session_count >= _HIGH_CONFIDENCE_LT1_SESSIONS
        and r_squared >= _HIGH_CONFIDENCE_LT1_R_SQUARED
    ):
        return "high"
    if session_count >= _MEDIUM_CONFIDENCE_LT1_SESSIONS:
        return "medium"
    return "low"


def _estimate_bracketed_lt1(
    sessions: list[DecouplingSession],
    highest_coupled: float,
    lowest_drifted: float,
    counts: tuple[int, int],
) -> Lt1Estimate:
    coupled_count, drifted_count = counts
    total_count = len(sessions)
    # Use the ordered transition band so noisy overlapping sessions stay bounded without inverting.
    bracket_low = min(highest_coupled, lowest_drifted)
    bracket_high = max(highest_coupled, lowest_drifted)
    midpoint = (bracket_low + bracket_high) / _HALF_DIVISOR

    powers = [session.avg_power_watts for session in sessions]
    decouplings = [session.decoupling_pct for session in sessions]
    if max(powers) - min(powers) <= _VARIANCE_EPSILON:
        return Lt1Estimate(
            estimated_lt1_watts=midpoint,
            lower_bound_watts=bracket_low,
            upper_bound_watts=bracket_high,
            coupled_session_count=coupled_count,
            drifted_session_count=drifted_count,
            total_session_count=total_count,
            slope_pct_per_watt=None,
            r_squared=None,
            confidence="low",
            note=(
                "All sessions were performed at the same power, so LT1 is placed at that power "
                "with low confidence; test across a wider power range to refine it."
            ),
        )

    slope, intercept, r_squared = _ols_fit(powers, decouplings)
    if slope <= 0:
        return Lt1Estimate(
            estimated_lt1_watts=midpoint,
            lower_bound_watts=bracket_low,
            upper_bound_watts=bracket_high,
            coupled_session_count=coupled_count,
            drifted_session_count=drifted_count,
            total_session_count=total_count,
            slope_pct_per_watt=slope,
            r_squared=r_squared,
            confidence="low",
            note=(
                "Decoupling did not increase with power (heat, fatigue, or hydration may be "
                "confounding the trend), so LT1 falls back to the bracket midpoint with low "
                "confidence."
            ),
        )

    raw_lt1 = (LT1_DECOUPLING_THRESHOLD_PCT - intercept) / slope
    estimated_lt1 = max(bracket_low, min(bracket_high, raw_lt1))
    confidence = _lt1_confidence(total_count, slope, r_squared)
    overlap_note = (
        " Coupled and drifted intensities overlapped, so the regression crossing is clamped "
        "to the overlap band."
        if highest_coupled > lowest_drifted
        else ""
    )
    return Lt1Estimate(
        estimated_lt1_watts=estimated_lt1,
        lower_bound_watts=bracket_low,
        upper_bound_watts=bracket_high,
        coupled_session_count=coupled_count,
        drifted_session_count=drifted_count,
        total_session_count=total_count,
        slope_pct_per_watt=slope,
        r_squared=r_squared,
        confidence=confidence,
        note=(
            f"Estimated 5% decoupling crossing at {estimated_lt1:.0f} W "
            f"(bracket {bracket_low:.0f}-{bracket_high:.0f} W).{overlap_note}"
        ),
    )


def estimate_lt1_from_decoupling(sessions: list[DecouplingSession]) -> Lt1Estimate:
    """Estimate LT1 power from multiple steady sessions' aerobic decoupling percentages."""
    _validate_lt1_sessions(sessions)
    coupled: list[DecouplingSession] = []
    drifted: list[DecouplingSession] = []
    for session in sessions:
        if _classify(session.decoupling_pct) == "coupled":
            coupled.append(session)
        else:
            drifted.append(session)
    total_count = len(sessions)

    if not drifted:
        lower_bound = max(s.avg_power_watts for s in coupled)
        return Lt1Estimate(
            estimated_lt1_watts=None,
            lower_bound_watts=lower_bound,
            upper_bound_watts=None,
            coupled_session_count=len(coupled),
            drifted_session_count=0,
            total_session_count=total_count,
            slope_pct_per_watt=None,
            r_squared=None,
            confidence="low",
            note=(
                f"All {total_count} sessions stayed aerobically coupled (<5% drift), so LT1 is "
                f"likely above {lower_bound:.0f} W. Add steady sessions at slightly higher power "
                "to bracket LT1."
            ),
        )

    if not coupled:
        upper_bound = min(s.avg_power_watts for s in drifted)
        return Lt1Estimate(
            estimated_lt1_watts=None,
            lower_bound_watts=None,
            upper_bound_watts=upper_bound,
            coupled_session_count=0,
            drifted_session_count=len(drifted),
            total_session_count=total_count,
            slope_pct_per_watt=None,
            r_squared=None,
            confidence="low",
            note=(
                f"All {total_count} sessions drifted (>=5% decoupling), so LT1 is likely below "
                f"{upper_bound:.0f} W. Add steady sessions at lower power to bracket LT1."
            ),
        )

    highest_coupled = max(s.avg_power_watts for s in coupled)
    lowest_drifted = min(s.avg_power_watts for s in drifted)
    return _estimate_bracketed_lt1(
        sessions, highest_coupled, lowest_drifted, (len(coupled), len(drifted))
    )
