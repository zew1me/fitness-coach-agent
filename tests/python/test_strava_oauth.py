"""Service-level tests for Strava OAuth, rotating-token refresh, and revocation."""

import asyncio
from datetime import UTC, datetime, timedelta
from threading import Event
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import httpx
import pytest

from backend.models.strava import (
    StravaConnectionCreate,
    StravaConnectionRecord,
    StravaTokenRotation,
)
from backend.services.strava import (
    StravaConfigurationError,
    StravaOAuthService,
    StravaReconnectRequiredError,
    StravaScopeError,
    StravaStateError,
    TokenCipher,
)


class InMemoryStravaRepository:
    def __init__(self) -> None:
        self.rows: list[StravaConnectionRecord] = []

    def get_active_connection(self, user_id: str) -> StravaConnectionRecord | None:
        for row in reversed(self.rows):
            if row.user_id == user_id and row.revoked_at is None:
                return row
        return None

    def replace_connection(self, connection: StravaConnectionCreate) -> StravaConnectionRecord:
        now = datetime.now(UTC)
        for row in self.rows:
            if row.user_id == connection.user_id and row.revoked_at is None:
                row.revoked_at = now
        row = StravaConnectionRecord(
            id=str(uuid4()),
            user_id=connection.user_id,
            strava_athlete_id=connection.strava_athlete_id,
            strava_athlete_name=connection.strava_athlete_name,
            scopes=connection.scopes,
            access_token_ciphertext=connection.access_token_ciphertext,
            refresh_token_ciphertext=connection.refresh_token_ciphertext,
            token_type=connection.token_type,
            expires_at=connection.expires_at,
            authorization_version=connection.authorization_version,
            connected_at=now,
            updated_at=now,
        )
        self.rows.append(row)
        return row

    def rotate_tokens(
        self, *, connection_id: str, expected_expires_at: datetime, rotation: StravaTokenRotation
    ) -> StravaConnectionRecord | None:
        for row in self.rows:
            if (
                row.id == connection_id
                and row.revoked_at is None
                and not row.disconnect_pending
                and row.expires_at == expected_expires_at
            ):
                row.access_token_ciphertext = rotation.access_token_ciphertext
                row.refresh_token_ciphertext = rotation.refresh_token_ciphertext
                row.token_type = rotation.token_type
                row.expires_at = rotation.expires_at
                return row
        return None

    def touch_last_sync(self, connection_id: str) -> None:
        for row in self.rows:
            if row.id == connection_id and row.revoked_at is None and not row.disconnect_pending:
                row.last_sync_at = datetime.now(UTC)

    def mark_disconnect_pending(self, connection_id: str) -> StravaConnectionRecord | None:
        for row in self.rows:
            if row.id == connection_id and row.revoked_at is None:
                row.disconnect_pending = True
                return row
        return None

    def mark_remotely_revoked(self, connection_id: str) -> None:
        for row in self.rows:
            if row.id == connection_id and row.revoked_at is None:
                row.remote_revoked_at = datetime.now(UTC)

    def finish_disconnect(self, user_id: str, connection_id: str) -> int | None:
        row = self.get_active_connection(user_id)
        if row is None or row.id != connection_id or not row.remote_revoked_at:
            return None
        row.revoked_at = datetime.now(UTC)
        row.disconnect_pending = False
        return 2


@pytest.fixture
def configured_strava(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("backend.services.strava.settings.app_base_url", "https://coach.nigels.dev")
    monkeypatch.setattr(
        "backend.services.strava.settings.app_jwt_secret",
        "test-jwt-secret-with-at-least-thirty-two-bytes",
    )
    monkeypatch.setattr("backend.services.strava.settings.strava_integration_enabled", True)
    monkeypatch.setattr("backend.services.strava.settings.strava_client_id", "strava-123")
    monkeypatch.setattr("backend.services.strava.settings.strava_client_secret", "strava-secret")
    monkeypatch.setattr(
        "backend.services.strava.settings.strava_token_encryption_secret", "strava-enc-secret"
    )
    monkeypatch.setattr(
        "backend.services.strava.settings.strava_authorization_version", "2026-07-21"
    )
    monkeypatch.delenv("VERCEL_URL", raising=False)


pytestmark = pytest.mark.usefixtures("configured_strava")


def _service(
    repo: InMemoryStravaRepository | None = None,
    *,
    transport: httpx.MockTransport | None = None,
) -> StravaOAuthService:
    return StravaOAuthService(
        repository=repo or InMemoryStravaRepository(),
        http_client_factory=(
            (lambda: httpx.AsyncClient(transport=transport)) if transport is not None else None
        ),
    )


def _seed_connection(
    repo: InMemoryStravaRepository, *, expires_at: datetime, refresh: str = "refresh-1"
) -> StravaConnectionRecord:
    cipher = TokenCipher("strava-enc-secret")
    return repo.replace_connection(
        StravaConnectionCreate(
            user_id="coach-user-1",
            strava_athlete_id=135168,
            strava_athlete_name="Nigel",
            scopes=["read", "activity:read"],
            access_token_ciphertext=cipher.encrypt("access-1"),
            refresh_token_ciphertext=cipher.encrypt(refresh),
            token_type="Bearer",
            expires_at=expires_at,
        )
    )


def test_authorization_url_has_form_params_and_signed_state() -> None:
    service = _service()

    response = service.build_authorization_url(user_id="coach-user-1")
    url = urlparse(response.redirect_url)
    query = parse_qs(url.query)

    assert url.netloc == "www.strava.com"
    assert url.path == "/oauth/authorize"
    assert query["response_type"] == ["code"]
    assert query["client_id"] == ["strava-123"]
    assert query["redirect_uri"] == ["https://coach.nigels.dev/api/strava/callback"]
    assert query["scope"] == ["read,activity:read"]
    assert service.validate_state(query["state"][0]).user_id == "coach-user-1"


def test_authorization_url_raises_when_integration_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("backend.services.strava.settings.strava_integration_enabled", False)
    with pytest.raises(StravaConfigurationError):
        _service().build_authorization_url(user_id="coach-user-1")


@pytest.mark.asyncio
async def test_status_reports_disconnected_when_integration_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Flag-off is the landing posture: status must read as a clean "not
    # connected" (no repo call, no error) rather than raising a 503.
    monkeypatch.setattr("backend.services.strava.settings.strava_integration_enabled", False)

    class ExplodingRepo(InMemoryStravaRepository):
        def get_active_connection(self, user_id: str) -> StravaConnectionRecord | None:
            raise AssertionError("must not touch the repo while disabled")

    service = _service(ExplodingRepo())
    status = await service.get_status("coach-user-1")
    assert status.connected is False


@pytest.mark.asyncio
async def test_status_offloads_synchronous_repository_read() -> None:
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = Event()

    class BlockingRepository(InMemoryStravaRepository):
        def get_active_connection(self, user_id: str) -> StravaConnectionRecord | None:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5), "event loop did not release the repository read"
            return super().get_active_connection(user_id)

    service = _service(BlockingRepository())

    async def heartbeat() -> None:
        await asyncio.wait_for(entered.wait(), timeout=5)
        release.set()

    try:
        status, _ = await asyncio.gather(service.get_status("coach-user-1"), heartbeat())
    finally:
        release.set()
    assert status.connected is False


def test_state_validation_rejects_expired() -> None:
    service = _service()
    expired = service.create_state(user_id="coach-user-1", ttl_seconds=-1)
    with pytest.raises(StravaStateError):
        service.validate_state(expired)


def test_token_cipher_uses_strava_secret_and_round_trips() -> None:
    cipher = TokenCipher("strava-enc-secret")
    ciphertext = cipher.encrypt("strava-access-token")
    assert "strava-access-token" not in ciphertext
    assert cipher.decrypt(ciphertext) == "strava-access-token"


@pytest.mark.asyncio
async def test_exchange_stores_encrypted_access_and_refresh() -> None:
    repo = InMemoryStravaRepository()
    token_bodies: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token_bodies.append(parse_qs(request.content.decode()))
        return httpx.Response(
            200,
            json={
                "token_type": "Bearer",
                "access_token": "strava-access",
                "refresh_token": "strava-refresh",
                "expires_at": int((datetime.now(UTC) + timedelta(hours=6)).timestamp()),
                "athlete": {"id": 135168, "firstname": "Nigel", "lastname": "S"},
            },
        )

    service = _service(repo, transport=httpx.MockTransport(handler))
    state = service.create_state(user_id="coach-user-1")

    status = await service.exchange_code_for_connection(
        code="strava-code", scope="read,activity:read", state=state
    )

    assert token_bodies[0]["grant_type"] == ["authorization_code"]
    assert token_bodies[0]["code"] == ["strava-code"]
    assert status.connected is True
    assert status.strava_athlete_id == 135168
    assert status.strava_athlete_name == "Nigel S"
    assert status.authorization_version == "2026-07-21"
    dumped = repo.rows[0].model_dump_json()
    assert "strava-access" not in dumped
    assert "strava-refresh" not in dumped


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["read", "", None])
async def test_exchange_rejects_missing_activity_scope(scope: str | None) -> None:
    repo = InMemoryStravaRepository()

    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("must not exchange a code without the required grant")

    service = _service(repo, transport=httpx.MockTransport(handler))
    state = service.create_state(user_id="coach-user-1")

    with pytest.raises(StravaScopeError):
        await service.exchange_code_for_connection(code="c", scope=scope, state=state)
    assert repo.rows == []


@pytest.mark.asyncio
async def test_resolve_auth_requires_reconnect_for_legacy_scope() -> None:
    repo = InMemoryStravaRepository()
    connection = _seed_connection(repo, expires_at=datetime.now(UTC) + timedelta(hours=5))
    repo.rows[0] = connection.model_copy(update={"scopes": ["read"]})

    with pytest.raises(StravaReconnectRequiredError, match="grant activity read access"):
        await _service(repo).resolve_auth("coach-user-1")


@pytest.mark.asyncio
async def test_resolve_auth_refreshes_when_token_near_expiry() -> None:
    repo = InMemoryStravaRepository()
    seeded = _seed_connection(repo, expires_at=datetime.now(UTC) + timedelta(minutes=30))
    new_expiry = int((datetime.now(UTC) + timedelta(hours=6)).timestamp())
    refresh_bodies: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        refresh_bodies.append(parse_qs(request.content.decode()))
        return httpx.Response(
            200,
            json={
                "token_type": "Bearer",
                "access_token": "rotated-access",
                "refresh_token": "rotated-refresh",
                "expires_at": new_expiry,
            },
        )

    service = _service(repo, transport=httpx.MockTransport(handler))
    auth = await service.resolve_auth("coach-user-1")

    assert refresh_bodies[0]["grant_type"] == ["refresh_token"]
    assert auth.access_token == "rotated-access"
    # The rotated refresh token is authoritative and persisted encrypted.
    cipher = TokenCipher("strava-enc-secret")
    assert cipher.decrypt(repo.rows[0].refresh_token_ciphertext) == "rotated-refresh"
    assert repo.rows[0].id == seeded.id


@pytest.mark.asyncio
async def test_resolve_auth_uses_stored_token_when_fresh() -> None:
    repo = InMemoryStravaRepository()
    _seed_connection(repo, expires_at=datetime.now(UTC) + timedelta(hours=5))

    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("must not refresh a still-fresh token")

    service = _service(repo, transport=httpx.MockTransport(handler))
    auth = await service.resolve_auth("coach-user-1")
    assert auth.access_token == "access-1"


@pytest.mark.asyncio
async def test_refresh_rejection_marks_reconnect_required() -> None:
    repo = InMemoryStravaRepository()
    _seed_connection(repo, expires_at=datetime.now(UTC) - timedelta(minutes=5))

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"message": "Bad Request", "errors": []})

    service = _service(repo, transport=httpx.MockTransport(handler))
    with pytest.raises(StravaReconnectRequiredError):
        await service.resolve_auth("coach-user-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [200, 400])
async def test_refresh_never_adopts_a_replacement_connection(status_code: int) -> None:
    repo = InMemoryStravaRepository()
    _seed_connection(repo, expires_at=datetime.now(UTC) - timedelta(minutes=1))
    expiry = datetime.now(UTC) + timedelta(hours=5)

    def handler(_request: httpx.Request) -> httpx.Response:
        _seed_connection(repo, expires_at=expiry, refresh="replacement-refresh")
        return httpx.Response(
            status_code,
            json={
                "access_token": "access",
                "refresh_token": "refresh",
                "expires_at": int(expiry.timestamp()),
            },
        )

    service = _service(repo, transport=httpx.MockTransport(handler))
    with pytest.raises(StravaReconnectRequiredError, match="connection changed"):
        await service.resolve_auth("coach-user-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [200, 400])
async def test_refresh_recovers_concurrent_rotation_on_same_connection(status_code: int) -> None:
    repo = InMemoryStravaRepository()
    seeded = _seed_connection(repo, expires_at=datetime.now(UTC) - timedelta(minutes=1))
    expiry = datetime.now(UTC) + timedelta(hours=5)
    cipher = TokenCipher("strava-enc-secret")

    def handler(_request: httpx.Request) -> httpx.Response:
        repo.rows[0] = seeded.model_copy(
            update={
                "access_token_ciphertext": cipher.encrypt("winning-access"),
                "refresh_token_ciphertext": cipher.encrypt("winning-refresh"),
                "expires_at": expiry,
            }
        )
        return httpx.Response(
            status_code,
            json={
                "access_token": "stale-access",
                "refresh_token": "stale-refresh",
                "expires_at": int(expiry.timestamp()),
            },
        )

    service = _service(repo, transport=httpx.MockTransport(handler))
    auth = await service.resolve_auth("coach-user-1")
    assert auth.connection.id == seeded.id
    assert auth.access_token == "winning-access"


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_disconnect_revokes_remote_and_local(
    enabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("backend.services.strava.settings.strava_integration_enabled", enabled)
    repo = InMemoryStravaRepository()
    _seed_connection(repo, expires_at=datetime.now(UTC) + timedelta(hours=5))
    revoke_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        revoke_requests.append(request)
        return httpx.Response(200)

    service = _service(repo, transport=httpx.MockTransport(handler))
    result = await service.disconnect("coach-user-1")

    assert result.deleted_activities == 2
    assert result.status.connected is False
    assert revoke_requests and str(revoke_requests[0].url).endswith("/oauth/revoke")
    assert revoke_requests[0].headers["authorization"] == "Basic c3RyYXZhLTEyMzpzdHJhdmEtc2VjcmV0"
    assert revoke_requests[0].headers["content-type"] == "application/x-www-form-urlencoded"
    assert parse_qs(revoke_requests[0].content.decode()) == {"token": ["access-1"]}
    assert repo.get_active_connection("coach-user-1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_code", [httpx.codes.UNAUTHORIZED, httpx.codes.INTERNAL_SERVER_ERROR]
)
async def test_disconnect_pending_when_remote_revocation_fails(status_code: int) -> None:
    repo = InMemoryStravaRepository()
    _seed_connection(repo, expires_at=datetime.now(UTC) + timedelta(hours=5))

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code)

    service = _service(repo, transport=httpx.MockTransport(handler))
    result = await service.disconnect("coach-user-1")

    assert result.deleted_activities == 0
    assert result.status.disconnect_pending is True
    # Credentials retained so a retry can still revoke.
    assert repo.get_active_connection("coach-user-1") is not None

    assert (await service.get_status("coach-user-1")).disconnect_pending
    with pytest.raises(StravaReconnectRequiredError, match="disconnect is pending"):
        await service.resolve_auth("coach-user-1")


@pytest.mark.asyncio
async def test_failed_purge_can_retry_without_revoking_twice() -> None:
    class FailingPurgeRepository(InMemoryStravaRepository):
        attempts = 0

        def finish_disconnect(self, user_id: str, connection_id: str) -> int | None:
            self.attempts += 1
            if self.attempts == 1:
                raise RuntimeError("temporary purge failure")
            return super().finish_disconnect(user_id, connection_id)

    repo = FailingPurgeRepository()
    _seed_connection(repo, expires_at=datetime.now(UTC) + timedelta(hours=5))
    revocations = []

    def handler(request: httpx.Request) -> httpx.Response:
        revocations.append(request)
        return httpx.Response(200)

    service = _service(repo, transport=httpx.MockTransport(handler))
    with pytest.raises(RuntimeError, match="temporary purge failure"):
        await service.disconnect("coach-user-1")
    assert (await service.get_status("coach-user-1")).disconnect_pending
    result = await service.disconnect("coach-user-1")
    assert result.deleted_activities == 2
    assert not result.status.connected
    assert len(revocations) == 1
