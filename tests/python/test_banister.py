import math
from datetime import date, timedelta

import pytest

from backend.engine.banister import (
    DEFAULT_PROJECTION_DAYS,
    MAX_DAILY_TSS,
    MAX_HISTORY_SPAN_DAYS,
    MAX_PROJECTION_DAYS,
    BanisterParams,
    DailyLoad,
    TaperProjection,
    model_banister,
)

START = date(2026, 1, 1)
CLOSED_FORM_TOLERANCE = 1e-9


def _loads(values: list[float], start: date = START) -> list[DailyLoad]:
    return [DailyLoad(start + timedelta(days=offset), tss) for offset, tss in enumerate(values)]


def _end(values: list[float], start: date = START) -> date:
    return start + timedelta(days=len(values) - 1)


def _closed_form(loads: list[DailyLoad], day: date, tau_days: float) -> float:
    """Direct impulse-response sum: sum_i w_i * exp(-(t - t_i) / tau) over loads up to `day`."""
    return sum(
        load.tss * math.exp(-(day - load.load_date).days / tau_days)
        for load in loads
        if load.load_date <= day
    )


def _closed_form_performance(loads: list[DailyLoad], day: date, params: BanisterParams) -> float:
    return (
        params.baseline_performance
        + params.k_fitness * _closed_form(loads, day, params.tau_fitness_days)
        - params.k_fatigue * _closed_form(loads, day, params.tau_fatigue_days)
    )


_PARAM_SETS = [
    BanisterParams(),
    BanisterParams(
        tau_fitness_days=60.0,
        tau_fatigue_days=10.0,
        k_fitness=0.7,
        k_fatigue=3.5,
        baseline_performance=100.0,
    ),
]
_IRREGULAR_HISTORY = [60.0, 0.0, 0.0, 95.5, 120.0, 0.0, 30.0, 0.0, 0.0, 0.0, 210.0, 45.0] * 12


@pytest.mark.parametrize("params", _PARAM_SETS)
def test_recurrence_matches_the_closed_form_exponential_sum(params: BanisterParams) -> None:
    loads = _loads(_IRREGULAR_HISTORY)
    as_of = _end(_IRREGULAR_HISTORY)

    current = model_banister(loads, as_of, params).current

    assert current.point_date == as_of
    assert current.daily_tss == _IRREGULAR_HISTORY[-1]
    assert current.fitness == pytest.approx(
        _closed_form(loads, as_of, params.tau_fitness_days), abs=CLOSED_FORM_TOLERANCE
    )
    assert current.fatigue == pytest.approx(
        _closed_form(loads, as_of, params.tau_fatigue_days), abs=CLOSED_FORM_TOLERANCE
    )
    assert current.performance == pytest.approx(
        _closed_form_performance(loads, as_of, params), abs=CLOSED_FORM_TOLERANCE
    )


def test_rest_days_decay_fitness_and_fatigue_without_new_load() -> None:
    loads = _loads([100.0])
    day_of_load = model_banister(loads, START).current

    rested = model_banister(loads, START + timedelta(days=10)).current

    assert day_of_load.fitness == pytest.approx(100.0)
    assert day_of_load.fatigue == pytest.approx(100.0)
    assert rested.daily_tss == 0.0
    assert rested.fitness == pytest.approx(100.0 * math.exp(-10 / 45))
    assert rested.fatigue == pytest.approx(100.0 * math.exp(-10 / 15))


def test_same_day_loads_are_summed() -> None:
    split = [DailyLoad(START, 40.0), DailyLoad(START, 60.0), DailyLoad(START, 25.0)]
    combined = [DailyLoad(START, 125.0)]
    as_of = START + timedelta(days=3)

    assert model_banister(split, as_of).current == model_banister(combined, as_of).current


def test_summary_counts_history_activity_and_load() -> None:
    values = [50.0, 0.0, 0.0, 80.0, 0.0]
    loads = [*_loads(values), DailyLoad(START + timedelta(days=3), 20.0)]

    analysis = model_banister(loads, _end(values))

    assert analysis.history_days == len(values)
    assert analysis.active_days == 2
    assert analysis.total_tss == 150.0
    assert analysis.as_of_date == _end(values)


def test_historical_peak_is_the_best_modelled_day() -> None:
    # One session on day 0, then rest: fatigue (k=2, tau=15) outweighs fitness at first, so
    # performance rises as fatigue clears and peaks before fitness has decayed away.
    loads = _loads([100.0] + [0.0] * 59)

    analysis = model_banister(loads, _end([0.0] * 60))

    expected_day = max(
        range(60),
        key=lambda offset: _closed_form_performance(
            loads, START + timedelta(days=offset), BanisterParams()
        ),
    )
    assert analysis.historical_peak_date == START + timedelta(days=expected_day)
    assert analysis.historical_peak_performance == pytest.approx(
        _closed_form_performance(loads, analysis.historical_peak_date, BanisterParams())
    )
    assert analysis.historical_peak_date != START


def test_steady_training_zero_tss_taper_peaks_around_day_15_to_17() -> None:
    # 200 days of steady load reaches >98% of steady-state fitness (tau_f=45); zero-TSS taper
    # then peaks near the analytical steady-state optimum 22.5 * ln(2) ~= 15.6 days (day 16-17).
    history = _loads([80.0] * 200)
    as_of = _end([80.0] * 200)

    analysis = model_banister(history, as_of, projection_days=28)

    assert isinstance(analysis.projection, TaperProjection)
    projection = analysis.projection
    assert len(projection.series) == 28
    assert 15 <= projection.days_to_peak <= 17
    assert projection.peak_date == as_of + timedelta(days=projection.days_to_peak)
    assert projection.peak_performance == pytest.approx(
        _closed_form_performance(history, projection.peak_date, BanisterParams()),
        abs=CLOSED_FORM_TOLERANCE,
    )
    assert projection.performance_gain_over_current == pytest.approx(
        projection.peak_performance - analysis.current.performance,
        abs=CLOSED_FORM_TOLERANCE,
    )
    assert projection.performance_gain_over_current > 0


def test_projection_incorporates_planned_loads_and_matches_closed_form() -> None:
    history = _loads([90.0] * 30)
    as_of = _end([90.0] * 30)
    planned = [
        DailyLoad(as_of + timedelta(days=2), 30.0),
        DailyLoad(as_of + timedelta(days=2), 20.0),
        DailyLoad(as_of + timedelta(days=5), 40.0),
    ]
    params = BanisterParams(
        tau_fitness_days=50.0,
        tau_fatigue_days=12.0,
        k_fitness=1.2,
        k_fatigue=2.4,
        baseline_performance=50.0,
    )

    analysis = model_banister(
        history,
        as_of,
        params,
        planned_loads=planned,
        projection_days=10,
    )

    assert analysis.projection is not None
    assert len(analysis.projection.series) == 10
    combined = [*history, *planned]
    for point in analysis.projection.series:
        assert point.fitness == pytest.approx(
            _closed_form(combined, point.point_date, params.tau_fitness_days),
            abs=CLOSED_FORM_TOLERANCE,
        )
        assert point.fatigue == pytest.approx(
            _closed_form(combined, point.point_date, params.tau_fatigue_days),
            abs=CLOSED_FORM_TOLERANCE,
        )
        assert point.performance == pytest.approx(
            _closed_form_performance(combined, point.point_date, params),
            abs=CLOSED_FORM_TOLERANCE,
        )
    assert analysis.projection.series[1].daily_tss == 50.0
    assert analysis.projection.series[2].daily_tss == 0.0


def test_projection_reports_day_zero_peak_when_already_past_peak() -> None:
    # 120 days of steady load followed by 25 days of rest puts the athlete past peak, so
    # performance declines across any further zero-TSS projection.
    values = [80.0] * 120 + [0.0] * 25
    analysis = model_banister(_loads(values), _end(values), projection_days=14)

    assert analysis.projection is not None
    assert analysis.projection.days_to_peak == 0
    assert analysis.projection.peak_date == _end(values)
    assert analysis.projection.peak_performance == pytest.approx(analysis.current.performance)
    assert analysis.projection.performance_gain_over_current == pytest.approx(0.0)


def test_projection_rejects_horizon_past_maximum_date_without_planned_loads() -> None:
    as_of = date.max - timedelta(days=1)
    loads = [DailyLoad(as_of, 50.0)]

    with pytest.raises(ValueError, match="maximum supported date"):
        model_banister(loads, projection_days=2)

    analysis = model_banister(loads, projection_days=1)
    assert analysis.projection is not None
    assert analysis.projection.series[-1].point_date == date.max


def test_defaults_and_zero_projection_and_to_dict() -> None:
    loads = [DailyLoad(START, 75.0), DailyLoad(START + timedelta(days=2), 100.0)]

    default_analysis = model_banister(loads)
    assert default_analysis.as_of_date == START + timedelta(days=2)
    assert default_analysis.projection is not None
    assert len(default_analysis.projection.series) == DEFAULT_PROJECTION_DAYS

    payload = default_analysis.to_dict()
    assert payload["as_of_date"] == (START + timedelta(days=2)).isoformat()
    assert payload["params"]["tau_fitness_days"] == 45.0
    assert payload["current"]["date"] == (START + timedelta(days=2)).isoformat()
    assert payload["history_days"] == 3
    assert payload["active_days"] == 2
    assert payload["total_tss"] == 175.0
    assert len(payload["projection"]["series"]) == DEFAULT_PROJECTION_DAYS

    no_projection = model_banister(loads, START + timedelta(days=2), projection_days=0)
    assert no_projection.projection is None
    assert no_projection.to_dict()["projection"] is None


def test_allows_maximum_history_span_and_rejects_excess() -> None:
    end_allowed = START + timedelta(days=MAX_HISTORY_SPAN_DAYS)
    analysis = model_banister([DailyLoad(START, 80.0), DailyLoad(end_allowed, 60.0)], end_allowed)
    assert analysis.history_days == MAX_HISTORY_SPAN_DAYS + 1

    end_too_far = START + timedelta(days=MAX_HISTORY_SPAN_DAYS + 1)
    with pytest.raises(ValueError, match="730"):
        model_banister([DailyLoad(START, 80.0)], end_too_far)


@pytest.mark.parametrize(
    "params",
    [
        BanisterParams(tau_fitness_days=19.9),
        BanisterParams(tau_fitness_days=90.1),
        BanisterParams(tau_fitness_days=math.nan),
        BanisterParams(tau_fatigue_days=2.9),
        BanisterParams(tau_fatigue_days=30.1),
        BanisterParams(tau_fatigue_days=math.inf),
        BanisterParams(tau_fitness_days=25.0, tau_fatigue_days=25.0),
        BanisterParams(tau_fitness_days=20.0, tau_fatigue_days=25.0),
        BanisterParams(k_fitness=0.0),
        BanisterParams(k_fitness=-1.0),
        BanisterParams(k_fitness=10.1),
        BanisterParams(k_fitness=math.nan),
        BanisterParams(k_fatigue=0.0),
        BanisterParams(k_fatigue=-0.5),
        BanisterParams(k_fatigue=10.1),
        BanisterParams(k_fatigue=math.inf),
        BanisterParams(baseline_performance=math.nan),
        BanisterParams(baseline_performance=-math.inf),
    ],
)
def test_rejects_invalid_params(params: BanisterParams) -> None:
    with pytest.raises(ValueError):
        model_banister([DailyLoad(START, 50.0)], START, params)


@pytest.mark.parametrize(
    ("daily_loads", "as_of", "planned_loads", "projection_days"),
    [
        ([], START, (), 14),
        ([DailyLoad(START, -1.0)], START, (), 14),
        ([DailyLoad(START, math.nan)], START, (), 14),
        ([DailyLoad(START, math.inf)], START, (), 14),
        ([DailyLoad(START, MAX_DAILY_TSS + 1.0)], START, (), 14),
        ([DailyLoad(START, 1200.0), DailyLoad(START, 900.0)], START, (), 14),
        ([DailyLoad(START + timedelta(days=1), 50.0)], START, (), 14),
        ([DailyLoad(START, 50.0)], START, (), -1),
        ([DailyLoad(START, 50.0)], START, (), MAX_PROJECTION_DAYS + 1),
        ([DailyLoad(START, 50.0)], START, [DailyLoad(START, 40.0)], 14),
        ([DailyLoad(START, 50.0)], START, [DailyLoad(START - timedelta(days=1), 40.0)], 14),
        ([DailyLoad(START, 50.0)], START, [DailyLoad(START + timedelta(days=15), 40.0)], 14),
        ([DailyLoad(START, 50.0)], START, [DailyLoad(START + timedelta(days=1), 40.0)], 0),
        ([DailyLoad(START, 50.0)], START, [DailyLoad(START + timedelta(days=1), -5.0)], 14),
        ([DailyLoad(START, 50.0)], START, [DailyLoad(START + timedelta(days=1), math.nan)], 14),
        (
            [DailyLoad(START, 50.0)],
            START,
            [
                DailyLoad(START + timedelta(days=1), 1500.0),
                DailyLoad(START + timedelta(days=1), 600.0),
            ],
            14,
        ),
    ],
)
def test_rejects_invalid_loads_and_projection_windows(
    daily_loads: list[DailyLoad],
    as_of: date,
    planned_loads: tuple[DailyLoad, ...] | list[DailyLoad],
    projection_days: int,
) -> None:
    with pytest.raises(ValueError):
        model_banister(
            daily_loads,
            as_of,
            planned_loads=planned_loads,
            projection_days=projection_days,
        )
