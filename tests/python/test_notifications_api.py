"""Workout reminder settings, push registration and the scheduled run endpoint (#665)."""

import asyncio
import os
from datetime import datetime
from http.cookies import SimpleCookie
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from httpx import ASGITransport, AsyncClient
from postgrest.exceptions import APIError as PostgRESTAPIError

import api.index as api_index
from backend.models.auth import BrowserSessionContext, UserContext
from backend.models.notifications import NotificationPreferences
from backend.repos.notifications_repo import NotificationsRepositoryNotConfiguredError
from backend.services.auth import OAuthLoginRequiredError
from backend.services.web_push import VapidKeys, b64url_encode
from backend.services.workout_reminders import ReminderRunSummary

ENDPOINT = "https://fcm.googleapis.com/fcm/send/device-token"
CRON_SECRET = "s3cret-cron-value-0123456789"


def _user_context() -> UserContext:
    return UserContext(
        user_id="athlete-1",
        scopes=["profile:read", "profile:write", "plans:read"],
        client_id="test-client",
        grant_id="grant-1",
    )


def _key_material() -> tuple[str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    public = b64url_encode(
        key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    )
    private = b64url_encode(key.private_numbers().private_value.to_bytes(32, "big"))
    return public, private


class NotificationsRepo:
    def __init__(self, preferences: NotificationPreferences | None = None, subscriptions: int = 0):
        self.preferences = preferences or NotificationPreferences(user_id="athlete-1")
        self.subscriptions = subscriptions
        self.upserts: list[tuple[str, dict[str, Any]]] = []
        self.registered: list[tuple[str, str, str, str]] = []
        self.deleted_endpoints: list[tuple[str, str]] = []
        self.ensured_profiles: list[str] = []

    async def ensure_athlete_profile(self, user_id: str) -> None:
        self.ensured_profiles.append(user_id)

    async def get_preferences(self, user_id: str) -> NotificationPreferences:
        assert user_id == self.preferences.user_id
        return self.preferences

    async def count_push_subscriptions(self, user_id: str) -> int:
        assert user_id == "athlete-1"
        return self.subscriptions

    async def upsert_preferences(
        self, user_id: str, fields: dict[str, Any]
    ) -> NotificationPreferences:
        self.upserts.append((user_id, fields))
        self.preferences = NotificationPreferences.model_validate(
            {**self.preferences.model_dump(mode="json"), **fields}
        )
        return self.preferences

    async def enable_reminders(
        self, user_id: str, fields: dict[str, Any]
    ) -> tuple[str, NotificationPreferences | None]:
        if self.subscriptions == 0:
            return "no_subscription", None
        if not fields.get("time_zone") and not self.preferences.time_zone:
            return "missing_zone", None
        return "enabled", await self.upsert_preferences(user_id, fields)

    async def upsert_push_subscription(
        self, user_id: str, endpoint: str, p256dh: str, auth: str
    ) -> None:
        self.registered.append((user_id, endpoint, p256dh, auth))
        self.subscriptions += 1

    async def delete_push_subscription_for_user_endpoint(self, user_id: str, endpoint: str) -> None:
        self.deleted_endpoints.append((user_id, endpoint))
        self.subscriptions = max(0, self.subscriptions - 1)


@pytest.fixture()
def vapid(monkeypatch: pytest.MonkeyPatch) -> str:
    public, private = _key_material()
    monkeypatch.setattr(api_index.settings, "web_push_vapid_public_key", public)
    monkeypatch.setattr(api_index.settings, "web_push_vapid_private_key", private)
    monkeypatch.setattr(api_index.settings, "web_push_vapid_subject", "mailto:coach@example.test")
    monkeypatch.setattr(api_index.settings, "cron_secret", CRON_SECRET)
    return public


@pytest.fixture()
def no_vapid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_index.settings, "web_push_vapid_public_key", "")
    monkeypatch.setattr(api_index.settings, "web_push_vapid_private_key", "")
    monkeypatch.setattr(api_index.settings, "web_push_vapid_subject", "")


@pytest.fixture()
def signed_in() -> None:
    api_index.app.dependency_overrides[api_index.require_user_context] = _user_context


async def _call(
    method: str,
    path: str,
    *,
    cookies: dict[str, str] | None = None,
    **kwargs: Any,
) -> httpx.Response:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(
        transport=transport, base_url="http://testserver", cookies=cookies
    ) as client:
        return await client.request(method, path, **kwargs)


@pytest.mark.parametrize(
    ("method", "path", "body", "scopes", "missing_scope"),
    [
        (
            "PUT",
            "/api/notifications/preferences",
            {"workout_reminders_enabled": False},
            ["profile:read"],
            "profile:write",
        ),
        (
            "POST",
            "/api/notifications/push-subscriptions",
            {"endpoint": ENDPOINT, "keys": {"p256dh": "key", "auth": "key"}},
            ["profile:read"],
            "profile:write",
        ),
        (
            "POST",
            "/api/notifications/push-subscriptions",
            {"endpoint": ENDPOINT, "keys": {"p256dh": "key", "auth": "key"}},
            ["profile:write"],
            "plans:read",
        ),
    ],
)
async def test_notification_writes_require_authorized_scopes(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    body: dict[str, Any],
    scopes: list[str],
    missing_scope: str,
) -> None:
    repo = NotificationsRepo()
    monkeypatch.setattr(api_index, "notifications_repo", repo)
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1", scopes=scopes
    )
    try:
        response = await _call(method, path, json=body)
    finally:
        api_index.app.dependency_overrides.pop(api_index.require_user_context, None)
    assert response.status_code == 403
    assert f'scope="{missing_scope}"' in response.headers["www-authenticate"]
    assert not repo.registered and not repo.upserts and not repo.ensured_profiles


# ── Preferences ──────────────────────────────────────────────


@pytest.mark.usefixtures("signed_in")
async def test_defaults_are_off_at_seven_with_the_public_key(
    monkeypatch: pytest.MonkeyPatch, vapid: str
) -> None:
    monkeypatch.setattr(api_index, "notifications_repo", NotificationsRepo())

    response = await _call("GET", "/api/notifications/preferences")

    assert response.status_code == 200
    assert response.json() == {
        "workout_reminders_enabled": False,
        "workout_reminder_time": "07:00",
        "time_zone": None,
        "push_available": True,
        "vapid_public_key": vapid,
        "push_subscription_count": 0,
    }


@pytest.mark.usefixtures("signed_in", "no_vapid")
async def test_push_is_reported_unavailable_without_vapid_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_index, "notifications_repo", NotificationsRepo())

    body = (await _call("GET", "/api/notifications/preferences")).json()

    assert body["push_available"] is False
    assert body["vapid_public_key"] is None


@pytest.mark.usefixtures("signed_in", "vapid")
async def test_push_is_reported_unavailable_and_enable_refused_without_cron_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_index.settings, "cron_secret", "")
    repo = NotificationsRepo(
        NotificationPreferences(
            user_id="athlete-1", workout_reminders_enabled=True, time_zone="UTC"
        ),
        subscriptions=1,
    )
    monkeypatch.setattr(api_index, "notifications_repo", repo)

    body = (await _call("GET", "/api/notifications/preferences")).json()
    assert body["push_available"] is False
    assert body["vapid_public_key"] is None

    enable_response = await _call(
        "PUT",
        "/api/notifications/preferences",
        json={"workout_reminders_enabled": True, "time_zone": "UTC"},
    )
    assert enable_response.status_code == 503
    assert repo.upserts == []

    # Opting out still works even when CRON_SECRET is missing.
    disable_response = await _call(
        "PUT",
        "/api/notifications/preferences",
        json={"workout_reminders_enabled": False},
    )
    assert disable_response.status_code == 200
    assert disable_response.json()["workout_reminders_enabled"] is False


async def test_preferences_require_sign_in() -> None:
    response = await _call("GET", "/api/notifications/preferences")
    assert response.status_code == 401


@pytest.mark.usefixtures("signed_in", "vapid")
async def test_enabling_saves_time_and_zone_for_this_athlete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = NotificationsRepo(subscriptions=1)
    monkeypatch.setattr(api_index, "notifications_repo", repo)

    response = await _call(
        "PUT",
        "/api/notifications/preferences",
        json={
            "workout_reminders_enabled": True,
            "workout_reminder_time": "06:45:30",
            "time_zone": "Europe/Berlin",
        },
    )

    assert response.status_code == 200
    assert repo.upserts == [
        (
            "athlete-1",
            {
                "workout_reminders_enabled": True,
                "workout_reminder_time": "06:45:00",
                "time_zone": "Europe/Berlin",
            },
        )
    ]
    body = response.json()
    assert body["workout_reminders_enabled"] is True
    assert body["workout_reminder_time"] == "06:45"
    assert body["time_zone"] == "Europe/Berlin"


@pytest.mark.usefixtures("signed_in", "vapid")
async def test_enabling_without_zone_preserves_a_concurrently_refreshed_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ConcurrentRegistrationRepo(NotificationsRepo):
        async def enable_reminders(
            self, user_id: str, fields: dict[str, Any]
        ) -> tuple[str, NotificationPreferences | None]:
            self.preferences = self.preferences.model_copy(update={"time_zone": "Europe/Paris"})
            return await super().enable_reminders(user_id, fields)

    repo = ConcurrentRegistrationRepo(
        NotificationPreferences(user_id="athlete-1", time_zone="Asia/Tokyo"), subscriptions=1
    )
    monkeypatch.setattr(api_index, "notifications_repo", repo)
    response = await _call(
        "PUT", "/api/notifications/preferences", json={"workout_reminders_enabled": True}
    )
    assert response.status_code == 200
    assert response.json()["time_zone"] == "Europe/Paris"
    assert repo.upserts == [("athlete-1", {"workout_reminders_enabled": True})]


@pytest.mark.usefixtures("signed_in", "vapid")
async def test_enabling_without_a_registered_browser_is_a_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = NotificationsRepo(subscriptions=0)
    monkeypatch.setattr(api_index, "notifications_repo", repo)

    response = await _call(
        "PUT",
        "/api/notifications/preferences",
        json={"workout_reminders_enabled": True, "time_zone": "UTC"},
    )

    assert response.status_code == 409
    assert "Allow notifications" in response.json()["detail"]
    assert repo.upserts == []


@pytest.mark.usefixtures("signed_in", "vapid")
async def test_enabling_rechecks_browser_at_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    class TransferredRepo(NotificationsRepo):
        async def enable_reminders(
            self, user_id: str, fields: dict[str, Any]
        ) -> tuple[str, NotificationPreferences | None]:
            self.subscriptions = 0  # transfer happened after the earlier count
            return await super().enable_reminders(user_id, fields)

    repo = TransferredRepo(subscriptions=1)
    monkeypatch.setattr(api_index, "notifications_repo", repo)
    response = await _call(
        "PUT",
        "/api/notifications/preferences",
        json={"workout_reminders_enabled": True, "time_zone": "UTC"},
    )
    assert response.status_code == 409
    assert repo.upserts == []


@pytest.mark.usefixtures("signed_in", "vapid")
async def test_enabling_needs_a_time_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = NotificationsRepo(subscriptions=1)
    monkeypatch.setattr(api_index, "notifications_repo", repo)

    response = await _call(
        "PUT", "/api/notifications/preferences", json={"workout_reminders_enabled": True}
    )

    assert response.status_code == 422
    assert repo.upserts == []


@pytest.mark.usefixtures("signed_in", "no_vapid")
async def test_enabling_is_refused_when_push_is_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = NotificationsRepo(subscriptions=1)
    monkeypatch.setattr(api_index, "notifications_repo", repo)

    response = await _call(
        "PUT",
        "/api/notifications/preferences",
        json={"workout_reminders_enabled": True, "time_zone": "UTC"},
    )

    assert response.status_code == 503
    assert repo.upserts == []


@pytest.mark.usefixtures("signed_in", "no_vapid")
async def test_opting_out_always_works(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = NotificationsRepo(
        NotificationPreferences(
            user_id="athlete-1", workout_reminders_enabled=True, time_zone="UTC"
        ),
        subscriptions=0,
    )
    monkeypatch.setattr(api_index, "notifications_repo", repo)

    response = await _call(
        "PUT", "/api/notifications/preferences", json={"workout_reminders_enabled": False}
    )

    assert response.status_code == 200
    assert response.json()["workout_reminders_enabled"] is False
    assert repo.upserts == [("athlete-1", {"workout_reminders_enabled": False})]


@pytest.mark.usefixtures("signed_in", "vapid")
@pytest.mark.parametrize(
    "body",
    [
        {"time_zone": "Mars/Olympus_Mons"},
        {"time_zone": "x" * 65},
        {"workout_reminder_time": "25:00"},
        {"workout_reminder_time": "21:15"},
        {"workout_reminder_time": "07:00+02:00"},
    ],
)
async def test_invalid_zone_or_time_is_rejected(
    monkeypatch: pytest.MonkeyPatch, body: dict[str, str]
) -> None:
    repo = NotificationsRepo(subscriptions=1)
    monkeypatch.setattr(api_index, "notifications_repo", repo)

    response = await _call("PUT", "/api/notifications/preferences", json=body)

    assert response.status_code == 422
    assert repo.upserts == []


# ── Push subscription registration ───────────────────────────


def _subscription(endpoint: str = ENDPOINT) -> dict[str, Any]:
    public, _ = _key_material()
    return {
        "endpoint": endpoint,
        "keys": {"p256dh": public, "auth": b64url_encode(os.urandom(16))},
        "time_zone": "America/Denver",
    }


@pytest.mark.usefixtures("signed_in")
async def test_registering_a_browser_stores_it_for_the_signed_in_athlete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = NotificationsRepo()
    monkeypatch.setattr(api_index, "notifications_repo", repo)
    subscription = _subscription()

    response = await _call("POST", "/api/notifications/push-subscriptions", json=subscription)

    assert response.status_code == 200
    assert response.json() == {"registered": True}
    assert repo.registered == [
        (
            "athlete-1",
            ENDPOINT,
            subscription["keys"]["p256dh"],
            subscription["keys"]["auth"],
        )
    ]
    assert repo.upserts == [("athlete-1", {"time_zone": "America/Denver"})]
    # An onboarding athlete may have no profile row yet; the reminder tables reference it.
    assert repo.ensured_profiles == ["athlete-1"]


@pytest.mark.usefixtures("signed_in")
@pytest.mark.parametrize(
    "endpoint",
    ["https://internal.example.test/hook", "http://fcm.googleapis.com/fcm/send/x"],
)
async def test_unknown_push_services_are_rejected(
    monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    repo = NotificationsRepo()
    monkeypatch.setattr(api_index, "notifications_repo", repo)

    response = await _call(
        "POST", "/api/notifications/push-subscriptions", json=_subscription(endpoint)
    )

    assert response.status_code == 422
    assert repo.registered == []


@pytest.mark.usefixtures("signed_in")
async def test_malformed_receiver_keys_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = NotificationsRepo()
    monkeypatch.setattr(api_index, "notifications_repo", repo)
    subscription = _subscription()
    subscription["keys"]["p256dh"] = b64url_encode(b"\x04" + b"\x00" * 64)

    response = await _call("POST", "/api/notifications/push-subscriptions", json=subscription)

    assert response.status_code == 422
    assert repo.registered == []


# ── Scheduled run ────────────────────────────────────────────


@pytest.fixture()
def recorded_runs(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    runs: list[datetime] = []

    async def fake_run(
        _store: object, *, keys: VapidKeys, client: httpx.AsyncClient, now: datetime
    ) -> ReminderRunSummary:
        assert isinstance(keys, VapidKeys)
        assert isinstance(client, httpx.AsyncClient)
        runs.append(now)
        return ReminderRunSummary(considered=3, due=2, sent=1, nothing_scheduled=1)

    monkeypatch.setattr(api_index, "run_workout_reminders", fake_run)
    return runs


@pytest.mark.usefixtures("vapid")
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_scheduler_with_the_cron_secret_runs_reminders(
    monkeypatch: pytest.MonkeyPatch, recorded_runs: list[datetime], method: str
) -> None:
    monkeypatch.setattr(api_index.settings, "cron_secret", CRON_SECRET)

    response = await _call(
        method,
        "/api/notifications/workout-reminders/run",
        headers={"Authorization": f"Bearer {CRON_SECRET}"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["sent"] == 1
    assert body["nothing_scheduled"] == 1
    assert len(recorded_runs) == 1


@pytest.mark.usefixtures("vapid")
@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": CRON_SECRET}],
    ids=["missing", "wrong", "not-bearer"],
)
async def test_scheduler_endpoint_rejects_other_callers(
    monkeypatch: pytest.MonkeyPatch, recorded_runs: list[datetime], headers: dict[str, str]
) -> None:
    monkeypatch.setattr(api_index.settings, "cron_secret", CRON_SECRET)

    response = await _call("POST", "/api/notifications/workout-reminders/run", headers=headers)

    assert response.status_code == 401
    assert recorded_runs == []


@pytest.mark.usefixtures("vapid")
async def test_scheduler_does_nothing_without_a_cron_secret(
    monkeypatch: pytest.MonkeyPatch, recorded_runs: list[datetime]
) -> None:
    monkeypatch.setattr(api_index.settings, "cron_secret", "")

    response = await _call(
        "POST",
        "/api/notifications/workout-reminders/run",
        headers={"Authorization": "Bearer "},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "disabled"}
    assert recorded_runs == []


@pytest.mark.usefixtures("no_vapid")
async def test_scheduler_does_nothing_without_vapid_keys(
    monkeypatch: pytest.MonkeyPatch, recorded_runs: list[datetime]
) -> None:
    monkeypatch.setattr(api_index.settings, "cron_secret", CRON_SECRET)

    response = await _call(
        "POST",
        "/api/notifications/workout-reminders/run",
        headers={"Authorization": f"Bearer {CRON_SECRET}"},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "disabled"}
    assert recorded_runs == []


# ── Sign-out browser push cleanup ────────────────────────────


async def test_logout_deletes_current_browser_push_subscription_for_signed_in_athlete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = NotificationsRepo(subscriptions=1)
    monkeypatch.setattr(api_index, "notifications_repo", repo)
    monkeypatch.setattr(
        api_index.auth_service,
        "get_browser_session_from_cookie",
        lambda raw: BrowserSessionContext(user_id="athlete-1", email="athlete@example.com")
        if raw == "valid-cookie"
        else (_ for _ in ()).throw(OAuthLoginRequiredError("expired")),
    )

    response = await _call(
        "POST",
        "/api/oauth/browser-session/logout",
        cookies={api_index.auth_service.browser_session_cookie_name: "valid-cookie"},
        data={"push_endpoint": ENDPOINT},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert repo.deleted_endpoints == [("athlete-1", ENDPOINT)]


@pytest.mark.parametrize(
    ("cookie", "endpoint"),
    [
        (None, ENDPOINT),
        ("invalid-cookie", ENDPOINT),
        ("valid-cookie", ""),
        ("valid-cookie", "https://evil.example/push/123"),
    ],
)
async def test_logout_ignores_unauthenticated_or_invalid_push_endpoints(
    monkeypatch: pytest.MonkeyPatch,
    cookie: str | None,
    endpoint: str,
) -> None:
    repo = NotificationsRepo(subscriptions=1)
    monkeypatch.setattr(api_index, "notifications_repo", repo)
    monkeypatch.setattr(
        api_index.auth_service,
        "get_browser_session_from_cookie",
        lambda raw: BrowserSessionContext(user_id="athlete-1", email="athlete@example.com")
        if raw == "valid-cookie"
        else (_ for _ in ()).throw(OAuthLoginRequiredError("expired")),
    )

    cookies = {api_index.auth_service.browser_session_cookie_name: cookie} if cookie else {}
    response = await _call(
        "POST",
        "/api/oauth/browser-session/logout",
        cookies=cookies,
        data={"push_endpoint": endpoint},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert repo.deleted_endpoints == []


@pytest.mark.parametrize(
    "exc",
    [
        NotificationsRepositoryNotConfiguredError("unconfigured"),
        PostgRESTAPIError({"code": "42P01", "message": "relation does not exist"}),
    ],
)
async def test_logout_still_clears_cookie_when_push_cleanup_fails(
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
) -> None:
    class FailingDeleteRepo(NotificationsRepo):
        async def delete_push_subscription_for_user_endpoint(
            self, user_id: str, endpoint: str
        ) -> None:
            raise exc

    monkeypatch.setattr(api_index, "notifications_repo", FailingDeleteRepo())
    monkeypatch.setattr(
        api_index.auth_service,
        "get_browser_session_from_cookie",
        lambda _raw: BrowserSessionContext(user_id="athlete-1", email="athlete@example.com"),
    )

    response = await _call(
        "POST",
        "/api/oauth/browser-session/logout",
        cookies={api_index.auth_service.browser_session_cookie_name: "valid-cookie"},
        data={"push_endpoint": ENDPOINT},
        follow_redirects=False,
    )

    assert response.status_code == 303
    cookie_name = api_index.auth_service.browser_session_cookie_name
    parsed = SimpleCookie()
    for header_value in response.headers.get_list("set-cookie"):
        parsed.load(header_value)
    assert cookie_name in parsed
    morsel = parsed[cookie_name]
    assert morsel.value == ""
    assert morsel["max-age"] == "0"
    assert morsel["path"] == "/"


async def test_logout_still_clears_cookie_when_push_cleanup_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class HangingDeleteRepo(NotificationsRepo):
        async def delete_push_subscription_for_user_endpoint(
            self, user_id: str, endpoint: str
        ) -> None:
            await asyncio.sleep(5.0)

    monkeypatch.setattr(api_index, "_LOGOUT_PUSH_CLEANUP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(api_index, "notifications_repo", HangingDeleteRepo())
    monkeypatch.setattr(
        api_index.auth_service,
        "get_browser_session_from_cookie",
        lambda _raw: BrowserSessionContext(user_id="athlete-1", email="athlete@example.com"),
    )

    response = await _call(
        "POST",
        "/api/oauth/browser-session/logout",
        cookies={api_index.auth_service.browser_session_cookie_name: "valid-cookie"},
        data={"push_endpoint": ENDPOINT},
        follow_redirects=False,
    )

    assert response.status_code == 303
    cookie_name = api_index.auth_service.browser_session_cookie_name
    parsed = SimpleCookie()
    for header_value in response.headers.get_list("set-cookie"):
        parsed.load(header_value)
    assert cookie_name in parsed
    morsel = parsed[cookie_name]
    assert morsel.value == ""
    assert morsel["max-age"] == "0"
    assert morsel["path"] == "/"
