"""Tests for the centralized PostgREST error handling.

`_postgrest_http_status` classifies a Postgres SQLSTATE (surfaced on
``APIError.code``) into the HTTP status a client should see, and the global
``@app.exception_handler(PostgRESTAPIError)`` applies it to *every* endpoint —
including ones with no local try/except (which previously surfaced a raw 500).
"""

import logging
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import Request
from httpx import ASGITransport, AsyncClient
from postgrest.exceptions import APIError as PostgRESTAPIError

import api.index as api_index
from backend.models.auth import UserContext


def _api_error(code: str | None) -> PostgRESTAPIError:
    return PostgRESTAPIError({"message": "boom", "code": code, "hint": None, "details": None})


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("22P02", 422),  # invalid_text_representation (bad uuid) → client fault
        ("22007", 422),  # invalid_datetime_format → client fault
        ("23505", 409),  # unique_violation → conflict
        ("23502", 503),  # not_null_violation → server omitted a column, not client input
        ("23503", 422),  # foreign_key_violation → other class 23 → client fault
        ("23514", 422),  # check_violation → other class 23 → client fault
        ("PGRST205", 503),  # schema-cache miss → outage
        ("PGRST202", 503),  # RPC missing from the schema cache (#703) → not client input
        ("42703", 503),  # undefined_column (#703) → not client input
        ("42501", 503),  # insufficient_privilege → not a client-input fault
        (None, 503),  # missing code → treat as outage
    ],
)
def test_postgrest_http_status_mapping(code: str | None, expected: int) -> None:
    assert api_index._postgrest_http_status(_api_error(code)) == expected


def test_postgrest_http_status_non_string_code_is_503() -> None:
    exc = _api_error("22P02")
    # Defensive: a non-str code must not blow up on code[:2]. object.__setattr__
    # bypasses the str-typed attribute so we can exercise the guard.
    object.__setattr__(exc, "code", 22)
    assert api_index._postgrest_http_status(exc) == 503


@pytest.mark.parametrize(("code", "level"), [("22P02", logging.INFO), ("PGRST205", logging.ERROR)])
async def test_postgrest_handler_escapes_control_characters_in_logged_path(
    code: str, level: int, caplog: pytest.LogCaptureFixture
) -> None:
    request = cast(
        Request,
        cast(object, SimpleNamespace(url=SimpleNamespace(path="/chat\r\nforged"))),
    )

    with caplog.at_level(level, logger=api_index.logger.name):
        await api_index._handle_postgrest_error(request, _api_error(code))

    assert "/chat\\r\\nforged" in caplog.text
    assert "/chat\r\nforged" not in caplog.text


def _api_error_with_message(code: str, message: str) -> PostgRESTAPIError:
    return PostgRESTAPIError({"message": message, "code": code, "hint": None, "details": None})


# The two errors from #703, as PostgREST reported them while a preview deployment ran
# ahead of its migrations.
_MISSING_RPC = _api_error_with_message(
    "PGRST202",
    "Could not find the function public.record_cycling_ftp(p_effective_from, p_ftp_watts, "
    "p_user_id) in the schema cache",
)
_MISSING_COLUMN = _api_error_with_message(
    "42703", "column load_rebuild_pending.generation does not exist"
)


@pytest.mark.parametrize("exc", [_MISSING_RPC, _MISSING_COLUMN], ids=["rpc", "column"])
async def test_postgrest_handler_names_schema_drift_as_the_likely_cause(
    exc: PostgRESTAPIError, caplog: pytest.LogCaptureFixture
) -> None:
    request = cast(Request, cast(object, SimpleNamespace(url=SimpleNamespace(path="/api/x"))))

    with caplog.at_level(logging.ERROR, logger=api_index.logger.name):
        response = await api_index._handle_postgrest_error(request, exc)

    assert response.status_code == 503
    assert "schema drift" in caplog.text
    assert "supabase/migrations" in caplog.text


@pytest.mark.parametrize("code", ["PGRST000", "42501", None])
async def test_postgrest_handler_does_not_call_other_outages_schema_drift(
    code: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    request = cast(Request, cast(object, SimpleNamespace(url=SimpleNamespace(path="/api/x"))))

    with caplog.at_level(logging.ERROR, logger=api_index.logger.name):
        response = await api_index._handle_postgrest_error(request, _api_error(code))

    assert response.status_code == 503
    assert "PostgREST error path=/api/x" in caplog.text
    assert "schema drift" not in caplog.text


class _RaisingQuery:
    """Fluent PostgREST query stub whose terminal .execute() raises."""

    def __init__(self, exc: PostgRESTAPIError) -> None:
        self._exc = exc

    def __getattr__(self, _name: str) -> Any:
        # .table(...).update(...).eq(...).is_(...) all chain back to self.
        return lambda *_a, **_k: self

    async def execute(self) -> Any:
        raise self._exc


class _RaisingClient:
    def __init__(self, exc: PostgRESTAPIError) -> None:
        self._query = _RaisingQuery(exc)

    def table(self, _name: str) -> _RaisingQuery:
        return self._query


@pytest.fixture
def as_user():
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["plans:write"],
        client_id="test-client",
        grant_id="grant-1",
    )
    yield
    api_index.app.dependency_overrides.clear()


async def _post_confirm_threshold() -> Any:
    transport = ASGITransport(app=api_index.app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.post("/api/engine/confirm-threshold", json={"sport": "cycling"})


@pytest.mark.usefixtures("as_user")
class TestUnwrappedEndpointCoveredByHandler:
    """confirm_threshold has no local try/except; the global handler now covers it."""

    async def test_client_fault_maps_to_422_not_500(self, monkeypatch) -> None:
        monkeypatch.setattr(
            api_index.repo, "_require_client", lambda: _RaisingClient(_api_error("22P02"))
        )
        response = await _post_confirm_threshold()
        assert response.status_code == 422
        assert response.json() == {"detail": "Invalid request."}

    async def test_unique_violation_maps_to_409(self, monkeypatch) -> None:
        monkeypatch.setattr(
            api_index.repo, "_require_client", lambda: _RaisingClient(_api_error("23505"))
        )
        response = await _post_confirm_threshold()
        assert response.status_code == 409

    async def test_outage_maps_to_503(self, monkeypatch) -> None:
        monkeypatch.setattr(
            api_index.repo, "_require_client", lambda: _RaisingClient(_api_error("PGRST205"))
        )
        response = await _post_confirm_threshold()
        assert response.status_code == 503


@pytest.mark.usefixtures("as_user")
async def test_record_cycling_ftp_reports_missing_rpc_as_unavailable_without_leaking_it(
    monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#703: the RPC is absent from the connected database, so nothing can be saved.

    The athlete gets a generic 503, never the SQL detail, and the log says why.
    """
    calls: list[tuple[str, dict[str, object]]] = []

    class _MissingRpcClient:
        def table(self, name: str) -> Any:
            raise AssertionError(f"unexpected table read: {name}")

        def rpc(self, name: str, params: dict[str, object]) -> _RaisingQuery:
            calls.append((name, params))
            return _RaisingQuery(_MISSING_RPC)

    monkeypatch.setattr(api_index.repo, "_require_client", _MissingRpcClient)
    transport = ASGITransport(app=api_index.app, raise_app_exceptions=False)

    with caplog.at_level(logging.ERROR, logger=api_index.logger.name):
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/record-cycling-ftp",
                json={"ftp_watts": 235, "effective_from": "2026-12-13"},
            )

    assert response.status_code == 503
    assert response.json() == {"detail": "Service temporarily unavailable."}
    assert calls == [
        (
            "record_cycling_ftp",
            {"p_user_id": "athlete-1", "p_ftp_watts": 235, "p_effective_from": "2026-12-13"},
        )
    ]
    assert "path=/api/engine/record-cycling-ftp code=PGRST202" in caplog.text
    assert "schema drift" in caplog.text
