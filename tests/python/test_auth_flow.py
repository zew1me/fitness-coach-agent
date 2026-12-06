"""
Auth flow contract tests — browser-session + browser-token endpoints.

Run this suite specifically:
    uv run pytest tests/python/test_auth_flow.py -v
"""

import asyncio
from collections.abc import AsyncGenerator
from typing import Any, cast
from unittest.mock import AsyncMock

import jwt
import pytest
from httpx import ASGITransport, AsyncClient

import api.index as api_index
from backend.models.auth import BrowserSessionContext, BrowserTokenResponse
from tests.python.test_api import (
    FakeAuthService,
    InMemoryOAuthRepository,
    browser_session_cookie_header,
)


class AuthFlowFakeService(FakeAuthService):
    """Raises ValueError for bad tokens, matching what the real Supabase HTTP call raises."""

    async def create_browser_session(self, supabase_access_token: str) -> BrowserSessionContext:
        if supabase_access_token != "supabase-access-token":
            raise ValueError("Supabase rejected the access token.")
        return BrowserSessionContext(user_id="athlete-1", email="athlete@example.com")


@pytest.fixture
async def auth_client() -> AsyncGenerator[tuple[AsyncClient, AuthFlowFakeService], None]:
    fake_service = AuthFlowFakeService(oauth_repo=cast(Any, InMemoryOAuthRepository()))
    original = api_index.auth_service
    api_index.auth_service = fake_service
    transport = ASGITransport(app=api_index.app)
    try:
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client, fake_service
    finally:
        api_index.auth_service = original


@pytest.mark.asyncio
async def test_browser_session_sets_httponly_cookie(
    auth_client: tuple[AsyncClient, AuthFlowFakeService],
) -> None:
    client, _ = auth_client
    response = await client.post(
        "/api/oauth/browser-session",
        json={"access_token": "supabase-access-token"},
    )
    assert response.status_code == 200
    assert "HttpOnly" in response.headers["set-cookie"]


@pytest.mark.asyncio
async def test_browser_session_lasts_seven_days(
    auth_client: tuple[AsyncClient, AuthFlowFakeService],
) -> None:
    """Issue #215: an idle athlete stays signed in for 7 days on the same browser."""
    client, _ = auth_client
    seven_days = 7 * 24 * 60 * 60
    response = await client.post(
        "/api/oauth/browser-session",
        json={"access_token": "supabase-access-token"},
    )
    assert response.status_code == 200
    set_cookie = response.headers["set-cookie"]
    assert f"Max-Age={seven_days}" in set_cookie
    cookie = set_cookie.split("coach_browser_session=")[1].split(";", 1)[0]
    claims = jwt.decode(cookie, api_index.settings.app_jwt_secret, algorithms=["HS256"])
    assert claims["exp"] - claims["iat"] == seven_days


@pytest.mark.asyncio
async def test_browser_session_cookie_has_correct_name(
    auth_client: tuple[AsyncClient, AuthFlowFakeService],
) -> None:
    client, _ = auth_client
    response = await client.post(
        "/api/oauth/browser-session",
        json={"access_token": "supabase-access-token"},
    )
    assert response.status_code == 200
    assert "coach_browser_session=" in response.headers["set-cookie"]


@pytest.mark.asyncio
async def test_browser_session_invalid_token_returns_401(
    auth_client: tuple[AsyncClient, AuthFlowFakeService],
) -> None:
    client, _ = auth_client
    response = await client.post(
        "/api/oauth/browser-session",
        json={"access_token": "bad-token"},
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_browser_session_missing_body_returns_422(
    auth_client: tuple[AsyncClient, AuthFlowFakeService],
) -> None:
    client, _ = auth_client
    response = await client.post("/api/oauth/browser-session", json={})
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_otp_login_round_trip(
    auth_client: tuple[AsyncClient, AuthFlowFakeService],
) -> None:
    """Full contract: browser-session sets cookie → browser-token reads it → user confirmed."""
    client, _ = auth_client

    session_response = await client.post(
        "/api/oauth/browser-session",
        json={"access_token": "supabase-access-token"},
    )
    assert session_response.status_code == 200

    cookie_header = session_response.headers["set-cookie"]
    cookie_value = cookie_header.split("coach_browser_session=")[1].split(";")[0]

    token_response = await client.post(
        "/api/oauth/browser-token",
        headers=browser_session_cookie_header(cookie_value),
    )
    assert token_response.status_code == 200
    payload = BrowserTokenResponse.model_validate(token_response.json())
    assert payload.user_id == "athlete-1"
    assert len(payload.scopes) > 0


@pytest.mark.asyncio
async def test_browser_token_awaits_repository_without_blocking_other_requests(
    auth_client: tuple[AsyncClient, AuthFlowFakeService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, service = auth_client
    browser_session = BrowserSessionContext(user_id="athlete-1", email="athlete@example.com")
    cookie = service.create_browser_session_token(browser_session)
    entered = asyncio.Event()
    release = asyncio.Event()
    original = service._oauth_repo.upsert_grant

    async def slow_upsert(**kwargs: Any) -> Any:
        entered.set()
        await release.wait()
        return await original(**kwargs)

    upsert = AsyncMock(side_effect=slow_upsert)
    monkeypatch.setattr(service._oauth_repo, "upsert_grant", upsert)

    def forbidden_offload(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("OAuth must await async persistence, not use a thread bridge")

    monkeypatch.setattr(asyncio, "to_thread", forbidden_offload)
    pending = asyncio.create_task(
        client.post("/api/oauth/browser-token", headers=browser_session_cookie_header(cookie))
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        health = await asyncio.wait_for(client.get("/health"), timeout=1)
        assert health.status_code == 200
        assert not pending.done()
    finally:
        release.set()
        response = await pending

    assert response.status_code == 200
    upsert.assert_awaited_once_with(
        user_id=browser_session.user_id,
        client_id=api_index.settings.base_url,
        redirect_uri=api_index.settings.base_url,
        scopes=sorted(service._supported_scopes),
    )


@pytest.mark.asyncio
async def test_browser_token_renews_the_browser_session_cookie(
    auth_client: tuple[AsyncClient, AuthFlowFakeService],
) -> None:
    client, service = auth_client
    browser_session = BrowserSessionContext(user_id="athlete-1", email="athlete@example.com")
    cookie = service.create_browser_session_token(browser_session)

    response = await client.post(
        "/api/oauth/browser-token",
        headers=browser_session_cookie_header(cookie),
    )

    assert response.status_code == 200
    set_cookie = response.headers["set-cookie"]
    assert "coach_browser_session=" in set_cookie
    assert f"Max-Age={service.browser_session_max_age_seconds}" in set_cookie
    assert "HttpOnly" in set_cookie
    renewed_cookie = set_cookie.split("coach_browser_session=")[1].split(";", 1)[0]
    assert service.get_browser_session_from_cookie(renewed_cookie) == browser_session


@pytest.mark.asyncio
async def test_browser_token_with_garbage_cookie_returns_401(
    auth_client: tuple[AsyncClient, AuthFlowFakeService],
) -> None:
    client, _ = auth_client
    response = await client.post(
        "/api/oauth/browser-token",
        headers=browser_session_cookie_header("not-a-valid-jwt"),
    )
    assert response.status_code == 401
    assert "set-cookie" not in response.headers


@pytest.mark.asyncio
async def test_browser_session_logout_clears_cookie(
    auth_client: tuple[AsyncClient, AuthFlowFakeService],
) -> None:
    client, _ = auth_client
    response = await client.post("/api/oauth/browser-session/logout", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login?return_to=/"
    cookie_header = response.headers["set-cookie"]
    assert "coach_browser_session=" in cookie_header
    assert "Max-Age=0" in cookie_header


@pytest.mark.asyncio
async def test_browser_session_cookies_are_secure_on_vercel_without_app_base_url(
    auth_client: tuple[AsyncClient, AuthFlowFakeService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issuance and clearing must both derive Secure from the effective base URL.

    On Vercel APP_BASE_URL is blank and settings.base_url falls back to VERCEL_URL, so
    reading app_base_url directly would emit a non-Secure cookie over HTTPS.
    """
    client, _ = auth_client
    monkeypatch.setattr(api_index.settings, "app_base_url", "")
    monkeypatch.setenv("VERCEL_URL", "fitness-coach-agent.vercel.app")

    issued = await client.post(
        "/api/oauth/browser-session",
        json={"access_token": "supabase-access-token"},
    )
    assert issued.status_code == 200
    assert "Secure" in issued.headers["set-cookie"]

    cleared = await client.post("/api/oauth/browser-session/logout", follow_redirects=False)
    assert cleared.status_code == 303
    assert "Secure" in cleared.headers["set-cookie"]
