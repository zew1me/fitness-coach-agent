from __future__ import annotations

from collections.abc import Collection
from datetime import date, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

import api.index as api_index
from backend.models.auth import UserContext

_TEST_USER = UserContext(
    user_id="athlete-banister-1",
    scopes=["profile:read"],
    client_id="test-client",
    grant_id="grant-banister-1",
)
_ENDPOINT = "/api/engine/model-banister"
_AS_OF = date(2026, 6, 15)


async def _post_model_banister(
    payload: dict[str, object], *, authenticated: bool = True
) -> httpx.Response:
    if authenticated:
        api_index.app.dependency_overrides[api_index.require_user_context] = lambda: _TEST_USER
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.post(_ENDPOINT, json=payload)
    finally:
        api_index.app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_model_banister_requires_authentication() -> None:
    response = await _post_model_banister({}, authenticated=False)
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_model_banister_runs_on_explicit_daily_and_planned_loads() -> None:
    daily_loads = [
        {"load_date": (_AS_OF - timedelta(days=offset)).isoformat(), "tss": 80.0}
        for offset in range(29, -1, -1)
    ]
    planned_loads = [
        {"load_date": (_AS_OF + timedelta(days=2)).isoformat(), "tss": 35.0},
        {"load_date": (_AS_OF + timedelta(days=5)).isoformat(), "tss": 25.0},
    ]

    response = await _post_model_banister(
        {
            "daily_loads": daily_loads,
            "planned_loads": planned_loads,
            "as_of_date": _AS_OF.isoformat(),
            "sport": None,
            "tau_fitness_days": 50.0,
            "tau_fatigue_days": 12.0,
            "k_fitness": 1.1,
            "k_fatigue": 2.2,
            "baseline_performance": 10.0,
            "projection_days": 10,
        }
    )

    assert response.status_code == 200
    body = response.json()
    assert body["as_of_date"] == _AS_OF.isoformat()
    assert body["params"] == {
        "tau_fitness_days": 50.0,
        "tau_fatigue_days": 12.0,
        "k_fitness": 1.1,
        "k_fatigue": 2.2,
        "baseline_performance": 10.0,
    }
    assert body["history_days"] == 30
    assert body["active_days"] == 30
    assert body["total_tss"] == 2400.0
    assert body["current"]["date"] == _AS_OF.isoformat()
    assert len(body["projection"]["series"]) == 10
    assert body["projection"]["series"][1]["daily_tss"] == 35.0
    assert body["projection"]["series"][4]["daily_tss"] == 25.0


@pytest.mark.asyncio
@pytest.mark.parametrize("sport", ["cycling", " Cycling ", "bike"])
async def test_model_banister_falls_back_to_stored_daily_tss_and_accepts_explicit_nulls(
    monkeypatch: pytest.MonkeyPatch,
    sport: str,
) -> None:
    captured: dict[str, object] = {}

    async def fake_get_daily_activity_tss(
        user_id: str,
        *,
        since: date,
        through: date,
        sport: str | None = None,
        exclude_sources: Collection[str] = (),
    ) -> dict[date, float]:
        captured.update(
            user_id=user_id,
            since=since,
            through=through,
            sport=sport,
            exclude_sources=exclude_sources,
        )
        return {
            _AS_OF - timedelta(days=20): 90.0,
            _AS_OF - timedelta(days=10): 110.0,
            _AS_OF: 70.0,
        }

    monkeypatch.setattr(api_index.repo, "get_daily_activity_tss", fake_get_daily_activity_tss)

    response = await _post_model_banister(
        {
            "daily_loads": None,
            "planned_loads": None,
            "as_of_date": _AS_OF.isoformat(),
            "sport": sport,
            "tau_fitness_days": None,
            "tau_fatigue_days": None,
            "k_fitness": None,
            "k_fatigue": None,
            "baseline_performance": None,
            "projection_days": None,
        }
    )

    assert response.status_code == 200
    assert captured == {
        "user_id": _TEST_USER.user_id,
        "since": _AS_OF - timedelta(days=180),
        "through": _AS_OF,
        "sport": "cycling",
        "exclude_sources": {"strava_sync"},
    }
    body = response.json()
    assert body["as_of_date"] == _AS_OF.isoformat()
    assert body["params"]["tau_fitness_days"] == 45.0
    assert body["params"]["tau_fatigue_days"] == 15.0
    assert body["total_tss"] == 270.0
    assert len(body["projection"]["series"]) == 14


@pytest.mark.asyncio
async def test_model_banister_returns_422_when_stored_history_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_empty_tss(
        _user_id: str,
        *,
        since: date,
        through: date,
        sport: str | None = None,
        exclude_sources: Collection[str] = (),
    ) -> dict[date, float]:
        return {}

    monkeypatch.setattr(api_index.repo, "get_daily_activity_tss", fake_empty_tss)

    response = await _post_model_banister({"daily_loads": None, "as_of_date": _AS_OF.isoformat()})

    assert response.status_code == 422
    assert "No recorded training load" in response.json()["detail"]


@pytest.mark.asyncio
async def test_model_banister_rejects_explicit_empty_history_without_reading_stored_loads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored_loads = AsyncMock(return_value={_AS_OF: 90.0})
    monkeypatch.setattr(api_index.repo, "get_daily_activity_tss", stored_loads)

    response = await _post_model_banister({"daily_loads": [], "as_of_date": _AS_OF.isoformat()})

    assert response.status_code == 422
    assert response.json()["detail"] == "At least one daily training load is required."
    stored_loads.assert_not_called()


@pytest.mark.asyncio
async def test_model_banister_rejects_lookback_before_minimum_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored_loads = AsyncMock()
    monkeypatch.setattr(api_index.repo, "get_daily_activity_tss", stored_loads)

    response = await _post_model_banister({"daily_loads": None, "as_of_date": date.min.isoformat()})

    assert response.status_code == 422
    assert response.json()["detail"] == (
        "as_of_date is too early for the 180-day training load lookback."
    )
    stored_loads.assert_not_called()


@pytest.mark.asyncio
async def test_model_banister_rejects_default_projection_past_maximum_date() -> None:
    response = await _post_model_banister(
        {"daily_loads": [{"load_date": date.max.isoformat(), "tss": 50.0}]}
    )

    assert response.status_code == 422
    assert "maximum supported date" in response.json()["detail"]


@pytest.mark.asyncio
async def test_model_banister_allows_zero_projection_days() -> None:
    response = await _post_model_banister(
        {
            "daily_loads": [{"load_date": date.max.isoformat(), "tss": 65.0}],
            "as_of_date": date.max.isoformat(),
            "projection_days": 0,
        }
    )

    assert response.status_code == 200
    assert response.json()["projection"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {
            "daily_loads": [{"load_date": _AS_OF.isoformat(), "tss": 80.0}],
            "tau_fitness_days": 25.0,
            "tau_fatigue_days": 25.0,
        },
        {
            "daily_loads": [{"load_date": _AS_OF.isoformat(), "tss": 80.0}],
            "tau_fitness_days": 10.0,
        },
        {
            "daily_loads": [{"load_date": _AS_OF.isoformat(), "tss": 80.0}],
            "tau_fatigue_days": 35.0,
        },
        {
            "daily_loads": [{"load_date": _AS_OF.isoformat(), "tss": 80.0}],
            "k_fitness": 0.0,
        },
        {
            "daily_loads": [{"load_date": _AS_OF.isoformat(), "tss": 80.0}],
            "k_fatigue": 11.0,
        },
        {
            "daily_loads": [{"load_date": _AS_OF.isoformat(), "tss": -5.0}],
        },
        {
            "daily_loads": [{"load_date": _AS_OF.isoformat(), "tss": 2500.0}],
        },
        {
            "daily_loads": [
                {"load_date": _AS_OF.isoformat(), "tss": 1200.0},
                {"load_date": _AS_OF.isoformat(), "tss": 900.0},
            ],
        },
        {
            "daily_loads": [{"load_date": (_AS_OF + timedelta(days=1)).isoformat(), "tss": 50.0}],
            "as_of_date": _AS_OF.isoformat(),
        },
        {
            "daily_loads": [{"load_date": _AS_OF.isoformat(), "tss": 50.0}],
            "as_of_date": _AS_OF.isoformat(),
            "planned_loads": [{"load_date": _AS_OF.isoformat(), "tss": 40.0}],
        },
        {
            "daily_loads": [{"load_date": _AS_OF.isoformat(), "tss": 50.0}],
            "as_of_date": _AS_OF.isoformat(),
            "projection_days": 43,
        },
    ],
)
async def test_model_banister_rejects_invalid_inputs_with_422(
    payload: dict[str, object],
) -> None:
    response = await _post_model_banister(payload)
    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("tau_fitness_days,tau_fatigue_days", [(20.0, 30.0), (25.0, 25.0)])
async def test_model_banister_rejects_invalid_time_constants_before_reading_history(
    monkeypatch: pytest.MonkeyPatch,
    tau_fitness_days: float,
    tau_fatigue_days: float,
) -> None:
    stored_loads = AsyncMock(side_effect=httpx.ConnectError("upstream down"))
    monkeypatch.setattr(api_index.repo, "get_daily_activity_tss", stored_loads)

    response = await _post_model_banister(
        {
            "daily_loads": None,
            "as_of_date": _AS_OF.isoformat(),
            "tau_fitness_days": tau_fitness_days,
            "tau_fatigue_days": tau_fatigue_days,
        }
    )

    assert response.status_code == 422
    assert response.json()["detail"] == (
        "Fatigue time constant (tau_fatigue_days) must be shorter than fitness "
        "time constant (tau_fitness_days)."
    )
    stored_loads.assert_not_called()


@pytest.mark.asyncio
async def test_model_banister_returns_503_when_load_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failing_tss(
        _user_id: str,
        *,
        since: date,
        through: date,
        sport: str | None = None,
        exclude_sources: Collection[str] = (),
    ) -> dict[date, float]:
        raise httpx.ConnectError("upstream down")

    monkeypatch.setattr(api_index.repo, "get_daily_activity_tss", failing_tss)

    response = await _post_model_banister({"as_of_date": _AS_OF.isoformat()})

    assert response.status_code == 503
