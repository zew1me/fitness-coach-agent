"""API tests for POST /api/engine/analyze-w-prime-balance (issue #250)."""

from __future__ import annotations

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

import api.index as api_index
from backend.models.auth import UserContext

ENDPOINT = "/api/engine/analyze-w-prime-balance"


async def _post_w_prime_balance(payload: dict[str, object]) -> httpx.Response:
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["profile:read"],
        client_id="test-client",
        grant_id="grant-1",
    )
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.post(ENDPOINT, json=payload)
    finally:
        api_index.app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_analyze_w_prime_balance_simulates_segments_with_explicit_nulls() -> None:
    response = await _post_w_prime_balance(
        {
            "cp_watts": 250,
            "w_prime_joules": 20_000,
            "segments": [
                {"duration_seconds": 120, "power_watts": 350, "label": "interval-1"},
                {"duration_seconds": 300, "power_watts": 100, "label": None},
            ],
            "power_stream": None,
            "sample_interval_seconds": None,
        }
    )

    assert response.status_code == 200
    body = response.json()
    assert body["cp_watts"] == 250
    assert body["w_prime_joules"] == 20_000
    assert [row["phase"] for row in body["segments"]] == ["depletion", "recovery"]
    assert body["segments"][0]["label"] == "interval-1"
    assert body["segments"][1]["label"] is None
    assert body["summary"]["feasible"] is True
    assert body["summary"]["exhausted"] is False
    assert body["summary"]["min_w_prime_joules"] == 8_000
    assert body["summary"]["total_duration_seconds"] == 420


@pytest.mark.asyncio
async def test_analyze_w_prime_balance_computes_compact_stream_summary() -> None:
    response = await _post_w_prime_balance(
        {
            "cp_watts": 250,
            "w_prime_joules": 20_000,
            "segments": None,
            "power_stream": [350.0] * 12 + [250.0] * 6 + [100.0] * 30,
            "sample_interval_seconds": 10.0,
        }
    )

    assert response.status_code == 200
    body = response.json()
    assert "segments" not in body
    assert body["sample_count"] == 48
    assert body["sample_interval_seconds"] == 10.0
    assert body["time_above_cp_seconds"] == 120.0
    assert body["time_below_cp_seconds"] == 300.0
    assert body["summary"]["min_w_prime_joules"] == 8_000
    assert body["summary"]["feasible"] is True


@pytest.mark.asyncio
async def test_analyze_w_prime_balance_stream_defaults_interval_when_null() -> None:
    response = await _post_w_prime_balance(
        {
            "cp_watts": 250,
            "w_prime_joules": 20_000,
            "power_stream": [300.0, 300.0, 150.0],
            "sample_interval_seconds": None,
        }
    )

    assert response.status_code == 200
    body = response.json()
    assert body["sample_interval_seconds"] == 1.0
    assert body["summary"]["total_duration_seconds"] == 3.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"cp_watts": 250, "w_prime_joules": 20_000},
        {"cp_watts": 250, "w_prime_joules": 20_000, "segments": [], "power_stream": None},
        {"cp_watts": 250, "w_prime_joules": 20_000, "segments": None, "power_stream": []},
        {
            "cp_watts": 250,
            "w_prime_joules": 20_000,
            "segments": [{"duration_seconds": 60, "power_watts": 300}],
            "power_stream": [300.0, 300.0],
        },
    ],
)
async def test_analyze_w_prime_balance_requires_exactly_one_input_mode(
    payload: dict[str, object],
) -> None:
    response = await _post_w_prime_balance(payload)

    assert response.status_code == 422
    assert "segments" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        # Outside engine physiological plausibility bounds (inside Pydantic range)
        {
            "cp_watts": 20,
            "w_prime_joules": 20_000,
            "segments": [{"duration_seconds": 60, "power_watts": 200}],
        },
        {
            "cp_watts": 800,
            "w_prime_joules": 20_000,
            "segments": [{"duration_seconds": 60, "power_watts": 200}],
        },
        {
            "cp_watts": 250,
            "w_prime_joules": 500,
            "segments": [{"duration_seconds": 60, "power_watts": 200}],
        },
        {
            "cp_watts": 250,
            "w_prime_joules": 100_000,
            "segments": [{"duration_seconds": 60, "power_watts": 200}],
        },
        # Outside Pydantic bounds
        {
            "cp_watts": 0,
            "w_prime_joules": 20_000,
            "segments": [{"duration_seconds": 60, "power_watts": 200}],
        },
        {
            "cp_watts": 250,
            "w_prime_joules": 20_000,
            "segments": [{"duration_seconds": 60, "power_watts": 3001}],
        },
        {
            "cp_watts": 250,
            "w_prime_joules": 20_000,
            "power_stream": [-10.0],
        },
        {
            "cp_watts": 250,
            "w_prime_joules": 20_000,
            "power_stream": [200.0],
            "sample_interval_seconds": 61.0,
        },
    ],
)
async def test_analyze_w_prime_balance_rejects_invalid_values_with_422(
    payload: dict[str, object],
) -> None:
    response = await _post_w_prime_balance(payload)

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_analyze_w_prime_balance_requires_auth() -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            ENDPOINT,
            json={
                "cp_watts": 250,
                "w_prime_joules": 20_000,
                "segments": [{"duration_seconds": 60, "power_watts": 300}],
            },
        )

    assert response.status_code == 401
