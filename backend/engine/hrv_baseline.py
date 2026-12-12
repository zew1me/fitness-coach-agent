"""Personal HRV baseline and z-scores from daily RMSSD readings (issue #250).

Daily RMSSD is right-skewed, so every statistic here is computed on ln(RMSSD), the
transform used throughout the HRV-guided training literature (Plews et al. 2013,
"Training adaptation and heart rate variability in elite endurance athletes: opening
the door to effective monitoring", Sports Med 43:773-781; Plews et al. 2014, "Monitoring
training with heart-rate variability: how much compliance is needed for valid assessment?",
Int J Sports Physiol Perform 9:783-790; Buchheit 2014, "Monitoring training status with HR
measures: do all roads lead to Rome?", Front Physiol 5:73).

The acute window (default last 7 days) and the baseline window (the 28 days before it)
are disjoint, so a recent drop cannot pull its own reference level down. The state is the
acute mean's z-score against that baseline. The smallest worthwhile change (SWC) is the
conventional 0.5 x between-day SD (Buchheit 2014) mapped back to ms with exp().

A time-aware EWMA is also reported: for a gap of dt days the smoothing weight is
alpha = 1 - exp(-dt / tau), so a missed week fades the old level instead of being
treated as one step.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import date
from statistics import fmean, stdev
from typing import Literal

MIN_RMSSD_MS = 1.0
MAX_RMSSD_MS = 500.0

DEFAULT_BASELINE_WINDOW_DAYS = 28
DEFAULT_ROLLING_WINDOW_DAYS = 7
DEFAULT_SHORT_EWMA_TAU_DAYS = 7.0
DEFAULT_BASELINE_EWMA_TAU_DAYS = 28.0
MIN_BASELINE_WINDOW_DAYS = 14
MAX_BASELINE_WINDOW_DAYS = 90
MIN_ROLLING_WINDOW_DAYS = 3
MAX_ROLLING_WINDOW_DAYS = 14

# Same sample gates as lib/agent/readiness-hrv.ts so prompt and tool agree on "enough data".
MIN_ACUTE_READINGS = 3
MIN_BASELINE_READINGS = 7
MIN_BASELINE_SPAN_DAYS = 10
# A flat baseline (identical readings, a stuck sensor) has no spread to scale a z-score by.
MIN_BASELINE_LN_SD = 1e-6
SWC_SD_MULTIPLIER = 0.5

SUPPRESSED_Z = -1.5
BELOW_BASELINE_Z = -0.5
ELEVATED_Z = 0.5
SATURATION_Z = 1.5

ROUND_DIGITS = 4

Status = Literal["ready", "insufficient_data"]
AutonomicState = Literal[
    "suppressed",
    "below_baseline",
    "normal",
    "elevated",
    "parasympathetic_saturation",
    "insufficient_data",
]

_CAUTION = (
    "HRV alone is not a reason to cut load: weigh it with sleep, resting heart rate, "
    "soreness, mood and how the planned session feels."
)
_STATE_GUIDANCE: dict[str, str] = {
    "suppressed": (
        "Your {days}-day HRV is well below your usual range. Check sleep, illness, stress and "
        f"recent load before changing anything. {_CAUTION}"
    ),
    "below_baseline": (
        "Your {days}-day HRV is a little below your usual range. Keep an eye on the trend. "
        f"{_CAUTION}"
    ),
    "normal": f"Your {{days}}-day HRV is within your usual range. {_CAUTION}",
    "elevated": (
        "Your {days}-day HRV is a little above your usual range, which is usually a good sign. "
        f"{_CAUTION}"
    ),
    "parasympathetic_saturation": (
        "Your {days}-day HRV is far above your usual range. Very high values can reflect "
        "parasympathetic saturation or a measurement issue rather than extra readiness. "
        f"{_CAUTION}"
    ),
}
_NO_BASELINE_GUIDANCE = (
    f"There is not yet enough HRV history for a personal baseline. It needs at least "
    f"{MIN_BASELINE_READINGS} readings spanning {MIN_BASELINE_SPAN_DAYS} days before the recent "
    "{days}-day window. Keep logging and treat single readings as noise."
)
_FLAT_BASELINE_GUIDANCE = (
    "The baseline readings are almost identical, so there is no spread to compare against. "
    "That can mean a stuck sensor or repeated values; check the data source before "
    "reading anything into HRV."
)
_NO_ACUTE_GUIDANCE = (
    f"There are fewer than {MIN_ACUTE_READINGS} HRV readings in the last {{days}} days, so a "
    "rolling average would be unreliable. A baseline exists; log a few more mornings."
)


@dataclass(frozen=True)
class HrvReading:
    log_date: date
    rmssd_ms: float


@dataclass(frozen=True)
class HrvBaselineConfig:
    as_of_date: date | None = None
    baseline_window_days: int = DEFAULT_BASELINE_WINDOW_DAYS
    rolling_window_days: int = DEFAULT_ROLLING_WINDOW_DAYS
    short_ewma_tau_days: float = DEFAULT_SHORT_EWMA_TAU_DAYS
    baseline_ewma_tau_days: float = DEFAULT_BASELINE_EWMA_TAU_DAYS


@dataclass(frozen=True)
class HrvBaselineAnalysis:
    status: Status
    as_of_date: date
    latest_date: date
    latest_rmssd_ms: float
    latest_ln_rmssd: float
    rolling_rmssd_ms: float | None
    rolling_ln_rmssd: float | None
    rolling_count: int
    ewma_short_rmssd_ms: float
    ewma_baseline_rmssd_ms: float
    baseline_established: bool
    baseline_rmssd_mean_ms: float | None
    baseline_ln_mean: float | None
    baseline_ln_sd: float | None
    baseline_count: int
    baseline_span_days: int
    swc_lower_rmssd_ms: float | None
    swc_upper_rmssd_ms: float | None
    rolling_z_score: float | None
    latest_z_score: float | None
    ewma_z_score: float | None
    autonomic_state: AutonomicState
    guidance: str

    def to_dict(self) -> dict[str, object]:
        payload = {key: _jsonable(value) for key, value in asdict(self).items()}
        # The establishment threshold is smaller than the default rounding precision.
        payload["baseline_ln_sd"] = self.baseline_ln_sd
        return payload


@dataclass(frozen=True)
class _AcuteStats:
    count: int
    mean_ms: float | None
    mean_ln: float | None


@dataclass(frozen=True)
class _BaselineStats:
    count: int
    span_days: int
    mean_ms: float | None
    ln_mean: float | None
    ln_sd: float | None
    established: bool


def analyze_hrv_baseline(
    readings: list[HrvReading], config: HrvBaselineConfig | None = None
) -> HrvBaselineAnalysis:
    """Compare the latest week of RMSSD with the personal baseline that precedes it."""
    config = config or HrvBaselineConfig()
    _validate_config(config)
    as_of, points = _prepare_points(readings, config.as_of_date)
    rolling = config.rolling_window_days
    acute = _acute_stats(_in_window(points, as_of, 0, rolling - 1))
    baseline = _baseline_stats(
        _in_window(points, as_of, rolling, rolling + config.baseline_window_days - 1)
    )

    latest_date, latest_ms = points[-1]
    latest_ln = math.log(latest_ms)
    ewma_short_ln = _time_aware_ewma_ln(points, config.short_ewma_tau_days)
    ewma_baseline_ln = _time_aware_ewma_ln(points, config.baseline_ewma_tau_days)
    rolling_z = _z_score(acute.mean_ln, baseline)
    state = _classify_state(rolling_z)
    swc_lower, swc_upper = _swc_bounds(baseline)
    return HrvBaselineAnalysis(
        status="ready" if rolling_z is not None else "insufficient_data",
        as_of_date=as_of,
        latest_date=latest_date,
        latest_rmssd_ms=latest_ms,
        latest_ln_rmssd=latest_ln,
        rolling_rmssd_ms=acute.mean_ms,
        rolling_ln_rmssd=acute.mean_ln,
        rolling_count=acute.count,
        ewma_short_rmssd_ms=math.exp(ewma_short_ln),
        ewma_baseline_rmssd_ms=math.exp(ewma_baseline_ln),
        baseline_established=baseline.established,
        baseline_rmssd_mean_ms=baseline.mean_ms,
        baseline_ln_mean=baseline.ln_mean,
        baseline_ln_sd=baseline.ln_sd,
        baseline_count=baseline.count,
        baseline_span_days=baseline.span_days,
        swc_lower_rmssd_ms=swc_lower,
        swc_upper_rmssd_ms=swc_upper,
        rolling_z_score=rolling_z,
        latest_z_score=_z_score(latest_ln, baseline),
        ewma_z_score=_z_score(ewma_short_ln, baseline),
        autonomic_state=state,
        guidance=_guidance(state, baseline, acute, rolling),
    )


def _validate_config(config: HrvBaselineConfig) -> None:
    if not MIN_BASELINE_WINDOW_DAYS <= config.baseline_window_days <= MAX_BASELINE_WINDOW_DAYS:
        raise ValueError(
            f"baseline_window_days must be between {MIN_BASELINE_WINDOW_DAYS} and "
            f"{MAX_BASELINE_WINDOW_DAYS}."
        )
    if not MIN_ROLLING_WINDOW_DAYS <= config.rolling_window_days <= MAX_ROLLING_WINDOW_DAYS:
        raise ValueError(
            f"rolling_window_days must be between {MIN_ROLLING_WINDOW_DAYS} and "
            f"{MAX_ROLLING_WINDOW_DAYS}."
        )
    short, long = config.short_ewma_tau_days, config.baseline_ewma_tau_days
    if not (0 < short < long < math.inf):
        raise ValueError("EWMA time constants must be finite and satisfy 0 < short < baseline.")


def _prepare_points(
    readings: list[HrvReading], as_of_date: date | None
) -> tuple[date, list[tuple[date, float]]]:
    """Drop invalid values, keep the last reading per date, and cut off after as_of."""
    by_date: dict[date, float] = {}
    for reading in readings:
        if math.isfinite(reading.rmssd_ms) and MIN_RMSSD_MS <= reading.rmssd_ms <= MAX_RMSSD_MS:
            by_date[reading.log_date] = reading.rmssd_ms
    as_of = as_of_date or max(by_date, default=None)
    points = sorted((day, value) for day, value in by_date.items() if as_of and day <= as_of)
    if as_of is None or not points:
        raise ValueError(
            f"No valid HRV readings: RMSSD must be {MIN_RMSSD_MS:g}-{MAX_RMSSD_MS:g} ms "
            "and dated on or before the analysis date."
        )
    return as_of, points


def _in_window(
    points: list[tuple[date, float]], as_of: date, newest_offset: int, oldest_offset: int
) -> list[tuple[date, float]]:
    """Points whose age in days (0 = as_of) lies in [newest_offset, oldest_offset]."""
    return [
        (day, value)
        for day, value in points
        if newest_offset <= (as_of - day).days <= oldest_offset
    ]


def _acute_stats(window: list[tuple[date, float]]) -> _AcuteStats:
    if len(window) < MIN_ACUTE_READINGS:
        return _AcuteStats(len(window), None, None)
    values = [value for _, value in window]
    return _AcuteStats(len(window), fmean(values), fmean(math.log(value) for value in values))


def _baseline_stats(window: list[tuple[date, float]]) -> _BaselineStats:
    span_days = (window[-1][0] - window[0][0]).days + 1 if window else 0
    if len(window) < MIN_BASELINE_READINGS or span_days < MIN_BASELINE_SPAN_DAYS:
        return _BaselineStats(len(window), span_days, None, None, None, False)
    logs = [math.log(value) for _, value in window]
    ln_sd = stdev(logs)
    return _BaselineStats(
        len(window),
        span_days,
        fmean(value for _, value in window),
        fmean(logs),
        ln_sd,
        ln_sd >= MIN_BASELINE_LN_SD,
    )


def _time_aware_ewma_ln(points: list[tuple[date, float]], tau_days: float) -> float:
    """Compute a time-aware EWMA on ln(RMSSD) with alpha = 1 - exp(-dt / tau)."""
    prev_day, first_value = points[0]
    ewma = math.log(first_value)
    for day, value in points[1:]:
        dt_days = (day - prev_day).days
        alpha = 1.0 - math.exp(-dt_days / tau_days)
        ewma += alpha * (math.log(value) - ewma)
        prev_day = day
    return ewma


def _z_score(ln_value: float | None, baseline: _BaselineStats) -> float | None:
    if ln_value is None or not baseline.established:
        return None
    if baseline.ln_mean is None or baseline.ln_sd is None:
        return None
    return (ln_value - baseline.ln_mean) / baseline.ln_sd


def _swc_bounds(baseline: _BaselineStats) -> tuple[float | None, float | None]:
    if not baseline.established or baseline.ln_mean is None or baseline.ln_sd is None:
        return None, None
    half_width = SWC_SD_MULTIPLIER * baseline.ln_sd
    return math.exp(baseline.ln_mean - half_width), math.exp(baseline.ln_mean + half_width)


def _classify_state(z_score: float | None) -> AutonomicState:
    if z_score is None:
        return "insufficient_data"
    if z_score <= SUPPRESSED_Z:
        return "suppressed"
    if z_score < BELOW_BASELINE_Z:
        return "below_baseline"
    if z_score <= ELEVATED_Z:
        return "normal"
    if z_score <= SATURATION_Z:
        return "elevated"
    return "parasympathetic_saturation"


def _guidance(
    state: AutonomicState, baseline: _BaselineStats, acute: _AcuteStats, rolling_days: int
) -> str:
    if state != "insufficient_data":
        return _STATE_GUIDANCE[state].format(days=rolling_days)
    if baseline.ln_sd is not None and not baseline.established:
        return _FLAT_BASELINE_GUIDANCE
    if not baseline.established:
        return _NO_BASELINE_GUIDANCE.format(days=rolling_days)
    if acute.mean_ln is None:
        return _NO_ACUTE_GUIDANCE.format(days=rolling_days)
    return _NO_BASELINE_GUIDANCE.format(days=rolling_days)


def _jsonable(value: object) -> object:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float):
        return round(value, ROUND_DIGITS)
    return value
