"""API tests for POST /api/engine/analyze-aerobic-decoupling (issue #250)."""

from __future__ import annotations

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from api import index as api_index
from backend.models.auth import UserContext

_HALF_EARLY = {"avg_power_watts": 200, "avg_hr_bpm": 140}
_HALF_LATE = {"avg_power_watts": 200, "avg_hr_bpm": 147}
_SEGMENTS = [
    {"duration_seconds": 1200, "avg_power_watts": 180, "avg_hr_bpm": 132},
    {"duration_seconds": 1200, "avg_power_watts": 200, "avg_hr_bpm": 140},
    {"duration_seconds": 1200, "avg_power_watts": 220, "avg_hr_bpm": 148},
]
_SESSIONS = [
    {"avg_power_watts": 180, "decoupling_pct": 2.0, "duration_seconds": 3600},
    {"avg_power_watts": 200, "decoupling_pct": 4.0, "duration_seconds": 3600},
    {"avg_power_watts": 220, "decoupling_pct": 6.0, "duration_seconds": 3600},
    {"avg_power_watts": 240, "decoupling_pct": 8.0, "duration_seconds": 3600},
]


async def _post_decoupling(payload: dict[str, object]) -> httpx.Response:
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["profile:read"],
        client_id="test-client",
        grant_id="grant-1",
    )
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.post("/api/engine/analyze-aerobic-decoupling", json=payload)
    finally:
        api_index.app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_analyze_aerobic_decoupling_from_halves() -> None:
    response = await _post_decoupling(
        {
            "first_half": _HALF_EARLY,
            "second_half": _HALF_LATE,
            "total_duration_seconds": 3600,
            "segments": None,
            "sessions": None,
        }
    )

    assert response.status_code == 200
    body = response.json()
    assert body["session_decoupling"]["decoupling_pct"] == pytest.approx(5.0)
    assert body["session_decoupling"]["classification"] == "moderate_drift"
    assert body["session_decoupling"]["confidence"] == "high"
    assert body["hr_power_regression"] is None
    assert body["lt1_estimate"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("early_power", "late_power"),
    [(1e-310, 1e-310), (1e-310, 200), (200, 1e-310), (2000, 1e-305), (1e-305, 2000)],
)
async def test_analyze_aerobic_decoupling_rejects_nonfinite_calculations(
    early_power: float, late_power: float
) -> None:
    response = await _post_decoupling(
        {
            "first_half": {"avg_power_watts": early_power, "avg_hr_bpm": 140},
            "second_half": {"avg_power_watts": late_power, "avg_hr_bpm": 140},
        }
    )

    assert response.status_code == 422
    assert "numeric range" in response.json()["detail"]


@pytest.mark.asyncio
async def test_analyze_aerobic_decoupling_from_segments() -> None:
    response = await _post_decoupling(
        {
            "first_half": None,
            "second_half": None,
            "total_duration_seconds": None,
            "segments": _SEGMENTS,
            "sessions": None,
        }
    )

    assert response.status_code == 200
    body = response.json()
    assert body["session_decoupling"]["total_duration_seconds"] == pytest.approx(3600)
    assert body["hr_power_regression"] == {
        "slope_bpm_per_watt": 0.4,
        "intercept_bpm": 60.0,
        "r_squared": 1.0,
        "sample_count": 3,
    }
    assert body["lt1_estimate"] is None


@pytest.mark.asyncio
async def test_analyze_aerobic_decoupling_from_sessions() -> None:
    response = await _post_decoupling(
        {
            "first_half": None,
            "second_half": None,
            "total_duration_seconds": None,
            "segments": None,
            "sessions": _SESSIONS,
        }
    )

    assert response.status_code == 200
    body = response.json()
    assert body["session_decoupling"] is None
    assert body["hr_power_regression"] is None
    assert body["lt1_estimate"]["estimated_lt1_watts"] == pytest.approx(210.0)
    assert body["lt1_estimate"]["confidence"] == "high"


@pytest.mark.asyncio
async def test_analyze_aerobic_decoupling_combines_segments_and_sessions() -> None:
    response = await _post_decoupling(
        {
            "first_half": None,
            "second_half": None,
            "total_duration_seconds": None,
            "segments": _SEGMENTS,
            "sessions": _SESSIONS,
        }
    )

    assert response.status_code == 200
    body = response.json()
    assert body["session_decoupling"] is not None
    assert body["hr_power_regression"] is not None
    assert body["lt1_estimate"]["estimated_lt1_watts"] == pytest.approx(210.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {},
        {
            "first_half": None,
            "second_half": None,
            "total_duration_seconds": None,
            "segments": None,
            "sessions": None,
        },
        {"first_half": _HALF_EARLY, "second_half": None},
        {"first_half": None, "second_half": _HALF_LATE},
        {"first_half": _HALF_EARLY, "second_half": _HALF_LATE, "segments": _SEGMENTS},
        {"segments": [_SEGMENTS[0]]},
        {"sessions": [_SESSIONS[0]]},
        {
            "sessions": [
                {"avg_power_watts": 190, "decoupling_pct": 3.0, "duration_seconds": 1200},
                {"avg_power_watts": 220, "decoupling_pct": 6.0, "duration_seconds": 3600},
            ]
        },
        {
            "first_half": {"avg_power_watts": 0, "avg_hr_bpm": 140},
            "second_half": _HALF_LATE,
        },
    ],
)
async def test_analyze_aerobic_decoupling_rejects_invalid_requests(
    payload: dict[str, object],
) -> None:
    response = await _post_decoupling(payload)

    assert response.status_code == 422
