from __future__ import annotations

import math
from datetime import date, timedelta

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

import api.index as api_index
from backend.models.athlete import RecoveryLog
from backend.models.auth import UserContext

AS_OF = date(2026, 3, 31)
WOBBLE = (-1.0, 1.0, -0.5, 0.5)


def _reading_dicts(acute_ms: float = 60.0) -> list[dict[str, str | float]]:
    baseline: list[dict[str, str | float]] = [
        {
            "log_date": (AS_OF - timedelta(days=offset)).isoformat(),
            "rmssd_ms": round(60.0 * math.exp(0.1 * WOBBLE[offset % 4]), 3),
        }
        for offset in range(7, 35)
    ]
    acute: list[dict[str, str | float]] = [
        {"log_date": (AS_OF - timedelta(days=offset)).isoformat(), "rmssd_ms": acute_ms}
        for offset in range(7)
    ]
    return [*baseline, *acute]


async def _post_hrv_baseline(payload: dict[str, object]) -> httpx.Response:
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["profile:read"],
        client_id="test-client",
        grant_id="grant-1",
    )
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.post("/api/engine/analyze-hrv-baseline", json=payload)
    finally:
        api_index.app.dependency_overrides.clear()


class _FakeRecoveryRepo:
    def __init__(self, logs: list[RecoveryLog]) -> None:
        self._logs = logs
        self.calls: list[dict[str, object]] = []

    async def list_recovery_logs(
        self, user_id: str, *, since: date | None = None, limit: int = 14
    ) -> list[RecoveryLog]:
        self.calls.append({"user_id": user_id, "since": since, "limit": limit})
        return list(self._logs)


@pytest.mark.asyncio
async def test_analyze_hrv_baseline_with_explicit_readings() -> None:
    response = await _post_hrv_baseline(
        {
            "readings": _reading_dicts(acute_ms=42.0),
            "as_of_date": AS_OF.isoformat(),
            "baseline_window_days": 28,
            "rolling_window_days": 7,
        }
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["as_of_date"] == AS_OF.isoformat()
    assert body["autonomic_state"] == "suppressed"
    assert body["baseline_established"] is True
    assert body["rolling_z_score"] < -1.5
    assert body["ewma_short_rmssd_ms"] > 0
    assert body["ewma_baseline_rmssd_ms"] > 0
    assert body["ewma_z_score"] is not None
    assert body["swc_lower_rmssd_ms"] < body["swc_upper_rmssd_ms"]


@pytest.mark.asyncio
async def test_analyze_hrv_baseline_accepts_explicit_null_defaults() -> None:
    response = await _post_hrv_baseline(
        {
            "readings": _reading_dicts(acute_ms=60.0),
            "as_of_date": None,
            "baseline_window_days": None,
            "rolling_window_days": None,
        }
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["as_of_date"] == AS_OF.isoformat()
    assert body["autonomic_state"] == "normal"
    assert body["baseline_count"] == 28
    assert body["rolling_count"] == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("readings", [None, []])
async def test_analyze_hrv_baseline_falls_back_to_stored_recovery_logs(
    monkeypatch: pytest.MonkeyPatch,
    readings: list[dict[str, object]] | None,
) -> None:
    logs = [
        RecoveryLog(
            user_id="athlete-1",
            log_date=date.fromisoformat(str(item["log_date"])),
            hrv_ms=float(str(item["rmssd_ms"])),
        )
        for item in _reading_dicts(acute_ms=60.0)
    ]
    # Include a recovery row without HRV to verify it is ignored cleanly.
    logs.append(RecoveryLog(user_id="athlete-1", log_date=AS_OF - timedelta(days=1), hrv_ms=None))
    fake_repo = _FakeRecoveryRepo(logs)
    monkeypatch.setattr(api_index, "repo", fake_repo)

    response = await _post_hrv_baseline(
        {
            "readings": readings,
            "as_of_date": AS_OF.isoformat(),
            "baseline_window_days": None,
            "rolling_window_days": None,
        }
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["autonomic_state"] == "normal"
    assert fake_repo.calls == [
        {
            "user_id": "athlete-1",
            "since": AS_OF - timedelta(days=28 + 7 + 7),
            "limit": 28 + 7 + 14,
        }
    ]


@pytest.mark.asyncio
async def test_analyze_hrv_baseline_all_nulls_uses_stored_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logs = [
        RecoveryLog(
            user_id="athlete-1",
            log_date=date.fromisoformat(str(item["log_date"])),
            hrv_ms=float(str(item["rmssd_ms"])),
        )
        for item in _reading_dicts(acute_ms=60.0)
    ]
    fake_repo = _FakeRecoveryRepo(logs)
    monkeypatch.setattr(api_index, "repo", fake_repo)

    response = await _post_hrv_baseline(
        {
            "readings": None,
            "as_of_date": None,
            "baseline_window_days": None,
            "rolling_window_days": None,
        }
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ready"
    assert len(fake_repo.calls) == 1
    assert fake_repo.calls[0]["limit"] == 28 + 7 + 14


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored_logs",
    [
        [],
        [RecoveryLog(user_id="athlete-1", log_date=AS_OF, hrv_ms=None)],
    ],
)
async def test_analyze_hrv_baseline_returns_422_when_no_hrv_data_exists(
    monkeypatch: pytest.MonkeyPatch,
    stored_logs: list[RecoveryLog],
) -> None:
    monkeypatch.setattr(api_index, "repo", _FakeRecoveryRepo(stored_logs))

    response = await _post_hrv_baseline({"readings": None, "as_of_date": AS_OF.isoformat()})

    assert response.status_code == 422
    assert "HRV" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {
            "readings": [{"log_date": (AS_OF + timedelta(days=1)).isoformat(), "rmssd_ms": 60.0}],
            "as_of_date": AS_OF.isoformat(),
        },
        {
            "readings": [{"log_date": AS_OF.isoformat(), "rmssd_ms": 0.5}],
            "as_of_date": AS_OF.isoformat(),
        },
    ],
)
async def test_analyze_hrv_baseline_returns_422_for_engine_value_error(
    payload: dict[str, object],
) -> None:
    response = await _post_hrv_baseline(payload)

    assert response.status_code == 422
    assert "No valid HRV readings" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"readings": [{"log_date": AS_OF.isoformat(), "rmssd_ms": 0}]},
        {"readings": [{"log_date": AS_OF.isoformat(), "rmssd_ms": -10}]},
        {"readings": [{"log_date": AS_OF.isoformat(), "rmssd_ms": 501}]},
        {"readings": _reading_dicts(), "baseline_window_days": 13},
        {"readings": _reading_dicts(), "baseline_window_days": 91},
        {"readings": _reading_dicts(), "rolling_window_days": 2},
        {"readings": _reading_dicts(), "rolling_window_days": 15},
    ],
)
async def test_analyze_hrv_baseline_rejects_out_of_range_inputs(
    payload: dict[str, object],
) -> None:
    response = await _post_hrv_baseline(payload)

    assert response.status_code == 422
