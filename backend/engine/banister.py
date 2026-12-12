"""Banister impulse-response model of fitness, fatigue and performance (issue #250).

Banister et al. (1975) model performance on day t as a baseline plus a slowly decaying
"fitness" response to every past training impulse minus a faster, larger "fatigue" response:

    p(t) = p0 + k_f * sum_i w_i * exp(-(t - t_i) / tau_f)
              - k_g * sum_i w_i * exp(-(t - t_i) / tau_g)

with w_i the training load (TSS) on day t_i. Summing over every past day is equivalent to the
one-step recurrence evaluated once per calendar day:

    fitness(t) = fitness(t - 1) * exp(-1 / tau_f) + w_t
    fatigue(t) = fatigue(t - 1) * exp(-1 / tau_g) + w_t

Rest days carry w = 0 and so only decay. The recurrence is what runs here; the tests prove it
equals the direct sum to within 1e-9.

Unlike CTL/ATL (``training_load.py``), which use a normalised EWMA and so describe load, this
model weights fatigue against fitness, so it can express that performance peaks some days after
training stops. The default time constants and gains are population priors, not fitted to one
athlete, so the result is a relative index for planning taper timing, not predicted watts or pace.

Taper projection peaks are evaluated across the full taper horizon starting from ``as_of_date``
(day 0) through ``as_of_date + projection_days``. If performance declines on every projected day
(for example when the athlete is already past peak or adding heavy load), ``days_to_peak`` is 0
and ``performance_gain_over_current`` is 0.0.

Reference: Banister, Calvert, Savage & Bach (1975), "A systems model of training for athletic
performance", Australian Journal of Sports Medicine 7, 57-61; Busso (2003), "Variable dose-response
relationship between exercise training and performance", Med Sci Sports Exerc 35(7), 1188-1195.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

DEFAULT_TAU_FITNESS_DAYS = 45.0
DEFAULT_TAU_FATIGUE_DAYS = 15.0
DEFAULT_K_FITNESS = 1.0
DEFAULT_K_FATIGUE = 2.0
DEFAULT_BASELINE_PERFORMANCE = 0.0
DEFAULT_PROJECTION_DAYS = 14

MIN_TAU_FITNESS_DAYS = 20.0
MAX_TAU_FITNESS_DAYS = 90.0
MIN_TAU_FATIGUE_DAYS = 3.0
MAX_TAU_FATIGUE_DAYS = 30.0
MAX_K_FITNESS = 10.0
MAX_K_FATIGUE = 10.0
MAX_DAILY_TSS = 2000.0
MAX_HISTORY_SPAN_DAYS = 730
MAX_PROJECTION_DAYS = 42

_ROUND_DIGITS = 3


@dataclass(frozen=True)
class DailyLoad:
    load_date: date
    tss: float


@dataclass(frozen=True)
class BanisterParams:
    tau_fitness_days: float = DEFAULT_TAU_FITNESS_DAYS
    tau_fatigue_days: float = DEFAULT_TAU_FATIGUE_DAYS
    k_fitness: float = DEFAULT_K_FITNESS
    k_fatigue: float = DEFAULT_K_FATIGUE
    baseline_performance: float = DEFAULT_BASELINE_PERFORMANCE

    def validate(self) -> None:
        """Reject invalid parameters without loading or simulating training history."""
        _validate_time_constants(self)
        _validate_gains_and_baseline(self)

    def to_dict(self) -> dict[str, float]:
        return {
            "tau_fitness_days": self.tau_fitness_days,
            "tau_fatigue_days": self.tau_fatigue_days,
            "k_fitness": self.k_fitness,
            "k_fatigue": self.k_fatigue,
            "baseline_performance": self.baseline_performance,
        }


@dataclass(frozen=True)
class BanisterPoint:
    point_date: date
    daily_tss: float
    fitness: float
    fatigue: float
    performance: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.point_date.isoformat(),
            "daily_tss": round(self.daily_tss, _ROUND_DIGITS),
            "fitness": round(self.fitness, _ROUND_DIGITS),
            "fatigue": round(self.fatigue, _ROUND_DIGITS),
            "performance": round(self.performance, _ROUND_DIGITS),
        }


@dataclass(frozen=True)
class TaperProjection:
    peak_date: date
    peak_performance: float
    days_to_peak: int
    performance_gain_over_current: float
    series: tuple[BanisterPoint, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "peak_date": self.peak_date.isoformat(),
            "peak_performance": round(self.peak_performance, _ROUND_DIGITS),
            "days_to_peak": self.days_to_peak,
            "performance_gain_over_current": round(
                self.performance_gain_over_current, _ROUND_DIGITS
            ),
            "series": [point.to_dict() for point in self.series],
        }


@dataclass(frozen=True)
class BanisterAnalysis:
    as_of_date: date
    params: BanisterParams
    current: BanisterPoint
    history_days: int
    active_days: int
    total_tss: float
    historical_peak_date: date
    historical_peak_performance: float
    projection: TaperProjection | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of_date": self.as_of_date.isoformat(),
            "params": self.params.to_dict(),
            "current": self.current.to_dict(),
            "history_days": self.history_days,
            "active_days": self.active_days,
            "total_tss": round(self.total_tss, _ROUND_DIGITS),
            "historical_peak_date": self.historical_peak_date.isoformat(),
            "historical_peak_performance": round(self.historical_peak_performance, _ROUND_DIGITS),
            "projection": self.projection.to_dict() if self.projection is not None else None,
        }


def model_banister(
    daily_loads: Iterable[DailyLoad],
    as_of_date: date | None = None,
    params: BanisterParams | None = None,
    *,
    planned_loads: Iterable[DailyLoad] = (),
    projection_days: int = DEFAULT_PROJECTION_DAYS,
) -> BanisterAnalysis:
    """Run the Banister recurrence through ``as_of_date`` and project a taper horizon."""
    resolved_params = params if params is not None else BanisterParams()
    resolved_params.validate()
    _validate_projection_days(projection_days)

    history = _aggregate_loads(daily_loads)
    if not history:
        raise ValueError("At least one daily training load is required.")

    resolved_as_of = as_of_date if as_of_date is not None else max(history)
    start = _validate_history_window(history, resolved_as_of)

    planned = _aggregate_loads(planned_loads)
    _validate_planned_window(planned, resolved_as_of, projection_days)

    history_days = (resolved_as_of - start).days + 1
    points = _simulate(start, history_days, history, resolved_params, None)
    current = points[-1]
    peak = _peak(points)
    projection = _project(current, planned, projection_days, resolved_params)

    return BanisterAnalysis(
        as_of_date=resolved_as_of,
        params=resolved_params,
        current=current,
        history_days=history_days,
        active_days=sum(1 for tss in history.values() if tss > 0),
        total_tss=sum(history.values()),
        historical_peak_date=peak.point_date,
        historical_peak_performance=peak.performance,
        projection=projection,
    )


def _validate_time_constants(params: BanisterParams) -> None:
    if (
        not math.isfinite(params.tau_fitness_days)
        or not MIN_TAU_FITNESS_DAYS <= params.tau_fitness_days <= MAX_TAU_FITNESS_DAYS
    ):
        raise ValueError(
            f"tau_fitness_days must be between {int(MIN_TAU_FITNESS_DAYS)} "
            f"and {int(MAX_TAU_FITNESS_DAYS)}."
        )
    if (
        not math.isfinite(params.tau_fatigue_days)
        or not MIN_TAU_FATIGUE_DAYS <= params.tau_fatigue_days <= MAX_TAU_FATIGUE_DAYS
    ):
        raise ValueError(
            f"tau_fatigue_days must be between {int(MIN_TAU_FATIGUE_DAYS)} "
            f"and {int(MAX_TAU_FATIGUE_DAYS)}."
        )
    if params.tau_fatigue_days >= params.tau_fitness_days:
        raise ValueError(
            "Fatigue time constant (tau_fatigue_days) must be shorter than fitness "
            "time constant (tau_fitness_days)."
        )


def _validate_gains_and_baseline(params: BanisterParams) -> None:
    if not math.isfinite(params.k_fitness) or not 0 < params.k_fitness <= MAX_K_FITNESS:
        raise ValueError(f"k_fitness must be greater than 0 and at most {int(MAX_K_FITNESS)}.")
    if not math.isfinite(params.k_fatigue) or not 0 < params.k_fatigue <= MAX_K_FATIGUE:
        raise ValueError(f"k_fatigue must be greater than 0 and at most {int(MAX_K_FATIGUE)}.")
    if not math.isfinite(params.baseline_performance):
        raise ValueError("baseline_performance must be a finite number.")


def _validate_projection_days(projection_days: int) -> None:
    if isinstance(projection_days, bool) or not 0 <= projection_days <= MAX_PROJECTION_DAYS:
        raise ValueError(f"projection_days must be between 0 and {MAX_PROJECTION_DAYS}.")


def _aggregate_loads(loads: Iterable[DailyLoad]) -> dict[date, float]:
    totals: dict[date, float] = {}
    for load in loads:
        if isinstance(load.tss, bool) or not math.isfinite(load.tss) or load.tss < 0:
            raise ValueError("Daily TSS must be a finite non-negative number.")
        updated = totals.get(load.load_date, 0.0) + load.tss
        if updated > MAX_DAILY_TSS:
            raise ValueError(
                f"Total daily TSS on {load.load_date.isoformat()} exceeds "
                f"the maximum of {int(MAX_DAILY_TSS)}."
            )
        totals[load.load_date] = updated
    return totals


def _validate_history_window(history: Mapping[date, float], as_of_date: date) -> date:
    latest = max(history)
    if latest > as_of_date:
        raise ValueError(
            f"Historical load date {latest.isoformat()} is after "
            f"as_of_date {as_of_date.isoformat()}."
        )
    start = min(history)
    if (as_of_date - start).days > MAX_HISTORY_SPAN_DAYS:
        raise ValueError(f"Training history span cannot exceed {MAX_HISTORY_SPAN_DAYS} days.")
    return start


def _validate_planned_window(
    planned: Mapping[date, float], as_of_date: date, projection_days: int
) -> None:
    if projection_days > (date.max - as_of_date).days:
        raise ValueError("The projection window extends beyond the maximum supported date.")
    if not planned:
        return
    projection_end = as_of_date + timedelta(days=projection_days)
    earliest = min(planned)
    if earliest <= as_of_date:
        raise ValueError(
            f"Planned load date {earliest.isoformat()} must be after "
            f"as_of_date {as_of_date.isoformat()}."
        )
    latest = max(planned)
    if latest > projection_end:
        raise ValueError(
            f"Planned load date {latest.isoformat()} is beyond the {projection_days}-day "
            f"projection window ending {projection_end.isoformat()}."
        )


def _project(
    current: BanisterPoint,
    planned: Mapping[date, float],
    projection_days: int,
    params: BanisterParams,
) -> TaperProjection | None:
    if projection_days == 0:
        return None
    series = tuple(
        _simulate(
            current.point_date + timedelta(days=1),
            projection_days,
            planned,
            params,
            current,
        )
    )
    peak = _peak([current, *series])
    return TaperProjection(
        peak_date=peak.point_date,
        peak_performance=peak.performance,
        days_to_peak=(peak.point_date - current.point_date).days,
        performance_gain_over_current=peak.performance - current.performance,
        series=series,
    )


def _simulate(
    start: date,
    days: int,
    loads: Mapping[date, float],
    params: BanisterParams,
    previous: BanisterPoint | None,
) -> list[BanisterPoint]:
    points: list[BanisterPoint] = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        previous = _next_point(previous, day, loads.get(day, 0.0), params)
        points.append(previous)
    return points


def _next_point(
    previous: BanisterPoint | None, day: date, tss: float, params: BanisterParams
) -> BanisterPoint:
    fitness = previous.fitness if previous else 0.0
    fatigue = previous.fatigue if previous else 0.0
    fitness = fitness * math.exp(-1 / params.tau_fitness_days) + tss
    fatigue = fatigue * math.exp(-1 / params.tau_fatigue_days) + tss
    performance = (
        params.baseline_performance + params.k_fitness * fitness - params.k_fatigue * fatigue
    )
    return BanisterPoint(day, tss, fitness, fatigue, performance)


def _peak(points: Iterable[BanisterPoint]) -> BanisterPoint:
    # max() keeps the first of equal values, so a tie resolves to the earliest day.
    return max(points, key=lambda point: point.performance)
