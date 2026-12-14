"""Async Strava OAuth and activity-sync boundary.

This module intentionally uses the application's existing ``httpx`` transport
instead of ``stravalib``.  The library is synchronous and its rate limiter
sleeps in the request thread, while these FastAPI handlers require non-blocking
I/O and application-owned token rotation/persistence.  Keep that decision in
sync with ``docs/strava-integration-runbook.md``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from math import isfinite
from typing import Any, Protocol, cast
from urllib.parse import urlencode

import httpx
import jwt
from postgrest.exceptions import APIError as PostgRESTAPIError
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from backend.config import settings
from backend.models.strava import (
    STRAVA_REFRESH_THRESHOLD_SECONDS,
    StravaAuthorizationResponse,
    StravaConnectionCreate,
    StravaConnectionRecord,
    StravaConnectionStatus,
    StravaOAuthState,
    StravaRefreshResponse,
    StravaTokenResponse,
    StravaTokenRotation,
    has_required_activity_scope,
    normalize_strava_scopes,
)
from backend.models.training import Activity
from backend.repos.strava_repo import StravaRepository
from backend.services.activity_parse import (
    first_positive_int as _first_positive_int,
)
from backend.services.activity_parse import (
    optional_date as _optional_date,
)
from backend.services.activity_parse import (
    optional_datetime as _optional_datetime,
)
from backend.services.activity_parse import (
    optional_float as _optional_float,
)
from backend.services.activity_parse import (
    optional_int as _optional_int,
)
from backend.services.intervals import TokenCipher

logger = logging.getLogger(__name__)

STRAVA_AUTHORIZE_URL = "https://www.strava.com/oauth/authorize"
STRAVA_TOKEN_URL = "https://www.strava.com/oauth/token"
STRAVA_REVOKE_URL = "https://www.strava.com/oauth/revoke"
STRAVA_API_BASE = "https://www.strava.com/api/v3"
STRAVA_DEFAULT_SCOPE = "read,activity:read"
STRAVA_STATE_TYPE = "strava_oauth_state"
STRAVA_SYNC_MAX_DAYS = 90
STRAVA_SYNC_PER_PAGE = 20

# Strava sport_type → canonical sport. Keys are normalized (casefold, no spaces
# or underscores). Prefer sport_type over the deprecated `type` field.
_STRAVA_SPORT_MAP = {
    "ride": "cycling",
    "virtualride": "cycling",
    "ebikeride": "cycling",
    "emountainbikeride": "cycling",
    "mountainbikeride": "cycling",
    "gravelride": "cycling",
    "handcycle": "cycling",
    "velomobile": "cycling",
    "run": "running",
    "virtualrun": "running",
    "trailrun": "running",
    "swim": "swimming",
    "rowing": "rowing",
    "virtualrow": "rowing",
    "kayaking": "rowing",
    "canoeing": "rowing",
    "standuppaddling": "rowing",
    "hike": "hiking",
    "snowshoe": "hiking",
    "walk": "walking",
    "wheelchair": "walking",
    "weighttraining": "strength",
    "crossfit": "strength",
    "highintensityintervaltraining": "strength",
    "stairstepper": "strength",
    "elliptical": "strength",
    "workout": "general",
    "yoga": "yoga",
    "pilates": "yoga",
}

# Summary fields we retain for provenance. Deliberately excludes map/polyline,
# GPS coordinates, photos, segment efforts, social counts, and upload ids.
_STRAVA_PROVENANCE_FIELDS = (
    "id",
    "sport_type",
    "type",
    "start_date",
    "start_date_local",
    "moving_time",
    "elapsed_time",
    "distance",
    "total_elevation_gain",
    "average_heartrate",
    "max_heartrate",
    "average_watts",
    "weighted_average_watts",
    "average_cadence",
    "name",
    "device_name",
)


class StravaConfigurationError(RuntimeError):
    """Raised when the Strava integration is disabled or missing configuration."""


class StravaStateError(ValueError):
    """Raised when an OAuth state value is invalid, expired, or for another user."""


class StravaOAuthExchangeError(RuntimeError):
    """Raised when Strava rejects or malforms the token exchange."""


class StravaScopeError(RuntimeError):
    """Raised when the athlete did not grant the required activity read scope."""


class StravaNotConnectedError(RuntimeError):
    """Raised when an operation is requested without an active connection."""


class StravaReconnectRequiredError(RuntimeError):
    """Raised when Strava rejects the stored refresh token (invalid_grant/401)."""


class StravaSyncError(RuntimeError):
    """Raised when Strava activity sync cannot fetch or validate activities."""


class StravaRateLimitError(RuntimeError):
    """Raised when Strava returns 429; carries bounded retry guidance."""

    def __init__(self, message: str, *, retry_after_seconds: int | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


@dataclass(frozen=True)
class StravaAuthContext:
    connection: StravaConnectionRecord
    access_token: str


@dataclass(frozen=True)
class StravaDisconnectResult:
    status: StravaConnectionStatus
    deleted_activities: int = 0


class StravaConnectionRepository(Protocol):
    """Structural type documenting the repository surface the service needs."""

    def get_active_connection(self, user_id: str) -> StravaConnectionRecord | None: ...

    def replace_connection(self, connection: StravaConnectionCreate) -> StravaConnectionRecord: ...

    def rotate_tokens(
        self, *, connection_id: str, expected_expires_at: datetime, rotation: StravaTokenRotation
    ) -> StravaConnectionRecord | None: ...

    def touch_last_sync(self, connection_id: str) -> None: ...

    def mark_disconnect_pending(self, connection_id: str) -> StravaConnectionRecord | None: ...

    def mark_remotely_revoked(self, connection_id: str) -> None: ...

    def finish_disconnect(self, user_id: str, connection_id: str) -> int | None: ...


class StravaOAuthService:
    """Owns Strava OAuth URL construction, rotating-token refresh, sync, and revocation."""

    def __init__(
        self,
        repository: StravaConnectionRepository | None = None,
        *,
        http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self._repository = repository or cast(StravaConnectionRepository, StravaRepository())
        self._http_client_factory = http_client_factory or (lambda: httpx.AsyncClient(timeout=10.0))

    # ── Authorization ────────────────────────────────────────────

    def build_authorization_url(self, user_id: str) -> StravaAuthorizationResponse:
        self._require_enabled()
        state = self.create_state(user_id=user_id)
        query = urlencode(
            {
                "client_id": self._client_id(),
                "redirect_uri": self._redirect_uri(),
                "response_type": "code",
                "approval_prompt": "auto",
                "scope": STRAVA_DEFAULT_SCOPE,
                "state": state,
            }
        )
        return StravaAuthorizationResponse(redirect_url=f"{STRAVA_AUTHORIZE_URL}?{query}")

    def create_state(self, *, user_id: str, ttl_seconds: int = 10 * 60) -> str:
        now = datetime.now(UTC)
        return jwt.encode(
            {
                "typ": STRAVA_STATE_TYPE,
                "sub": user_id,
                "iat": now,
                "exp": now + timedelta(seconds=ttl_seconds),
            },
            settings.app_jwt_secret,
            algorithm="HS256",
        )

    def validate_state(self, state: str) -> StravaOAuthState:
        try:
            claims = jwt.decode(state, settings.app_jwt_secret, algorithms=["HS256"])
        except jwt.PyJWTError as exc:
            raise StravaStateError("Invalid Strava authorization state.") from exc
        if claims.get("typ") != STRAVA_STATE_TYPE:
            raise StravaStateError("Invalid Strava authorization state.")
        user_id = str(claims.get("sub", ""))
        if not user_id:
            raise StravaStateError("Invalid Strava authorization state.")
        return StravaOAuthState(user_id=user_id)

    # ── Callback / exchange ──────────────────────────────────────

    async def exchange_code_for_connection(
        self, *, code: str, scope: str | None, state: str
    ) -> StravaConnectionStatus:
        self._require_enabled()
        state_context = self.validate_state(state)
        # Strava reports the granted scope on the callback query, not the token body.
        scopes = normalize_strava_scopes(scope or "")
        if not has_required_activity_scope(scopes):
            raise StravaScopeError("Strava activity read scope was not granted.")
        token = await self._exchange_code(code)
        cipher = self._cipher()
        connection = await self._store_connection(
            StravaConnectionCreate(
                user_id=state_context.user_id,
                strava_athlete_id=token.athlete.id,
                strava_athlete_name=token.athlete.display_name,
                scopes=scopes,
                access_token_ciphertext=cipher.encrypt(token.access_token),
                refresh_token_ciphertext=cipher.encrypt(token.refresh_token),
                token_type=token.token_type,
                expires_at=token.expires_at_datetime,
                authorization_version=settings.strava_authorization_version or None,
            ),
        )
        logger.info("strava connection stored scopes=%s", scopes)
        return self._status_from_record(connection)

    async def _store_connection(self, payload: StravaConnectionCreate) -> StravaConnectionRecord:
        try:
            return await run_in_threadpool(self._repository.replace_connection, payload)
        except PostgRESTAPIError as exc:
            # The callback must redirect (not return JSON) when disconnect is pending.
            if exc.code == "PT409":
                raise StravaOAuthExchangeError("Finish disconnecting before reconnecting.") from exc
            raise

    # ── Status / auth resolution ─────────────────────────────────

    async def get_status(self, user_id: str) -> StravaConnectionStatus:
        # Status is a read-only probe: when the integration is disabled or
        # unconfigured, report "not connected" rather than raising, so the
        # profile renders a clean Connect affordance instead of an error banner
        # (mirrors Intervals' unconfigured behavior). Action endpoints still 503.
        if not self._is_enabled():
            return StravaConnectionStatus(connected=False)
        connection = await run_in_threadpool(self._repository.get_active_connection, user_id)
        return self._status_from_record(connection)

    async def record_sync(self, connection_id: str) -> None:
        """Best-effort stamp of the last successful sync on the connection which completed it."""
        await run_in_threadpool(self._repository.touch_last_sync, connection_id)

    async def resolve_auth(self, user_id: str) -> StravaAuthContext:
        self._require_enabled()
        connection = await run_in_threadpool(self._repository.get_active_connection, user_id)
        if connection is None:
            raise StravaNotConnectedError("Strava is not connected.")
        self._require_sync_allowed(connection)
        if not has_required_activity_scope(connection.scopes):
            raise StravaReconnectRequiredError("Reconnect Strava and grant activity read access.")
        access_token, connection = await self._ensure_fresh_token(connection)
        return StravaAuthContext(connection=connection, access_token=access_token)

    async def _ensure_fresh_token(
        self, connection: StravaConnectionRecord
    ) -> tuple[str, StravaConnectionRecord]:
        cipher = self._cipher()
        threshold = datetime.now(UTC) + timedelta(seconds=STRAVA_REFRESH_THRESHOLD_SECONDS)
        if connection.expires_at > threshold:
            return cipher.decrypt(connection.access_token_ciphertext), connection

        refresh_token = cipher.decrypt(connection.refresh_token_ciphertext)
        try:
            refreshed = await self._refresh_tokens(refresh_token)
        except StravaReconnectRequiredError:
            # Strava may reject an old token after a concurrent refresh saved a new pair.
            reloaded = await self._reload_rotation(connection)
            if reloaded.refresh_token_ciphertext == connection.refresh_token_ciphertext:
                raise
            return cipher.decrypt(reloaded.access_token_ciphertext), reloaded
        rotation = StravaTokenRotation(
            access_token_ciphertext=cipher.encrypt(refreshed.access_token),
            refresh_token_ciphertext=cipher.encrypt(refreshed.refresh_token),
            token_type=refreshed.token_type,
            expires_at=refreshed.expires_at_datetime,
        )
        rotated = await run_in_threadpool(
            self._repository.rotate_tokens,
            connection_id=connection.id,
            expected_expires_at=connection.expires_at,
            rotation=rotation,
        )
        if rotated is not None:
            return refreshed.access_token, rotated

        # A concurrent refresh already rotated the token; reload and use theirs so
        # we never race a stale-token write against a newer one.
        reloaded = await self._reload_rotation(connection)
        return cipher.decrypt(reloaded.access_token_ciphertext), reloaded

    async def _reload_rotation(self, connection: StravaConnectionRecord) -> StravaConnectionRecord:
        reloaded = await run_in_threadpool(
            self._repository.get_active_connection, connection.user_id
        )
        if reloaded is None or reloaded.id != connection.id:
            raise StravaReconnectRequiredError("Strava connection changed. Restart sync.")
        self._require_sync_allowed(reloaded)
        return reloaded

    # ── Activity fetch ───────────────────────────────────────────

    async def fetch_activity_page(
        self, auth: StravaAuthContext, *, after: datetime, before: datetime, page: int
    ) -> list[dict[str, Any] | None]:
        headers = {"Authorization": f"Bearer {auth.access_token}"}
        async with self._http_client_factory() as client:
            return await self._fetch_activity_page(
                client, headers, after=after, before=before, page=page
            )

    async def _fetch_activity_page(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        *,
        after: datetime,
        before: datetime,
        page: int,
    ) -> list[dict[str, Any] | None]:
        try:
            response = await client.get(
                f"{STRAVA_API_BASE}/athlete/activities",
                params={
                    "after": int(after.timestamp()),
                    "before": int(before.timestamp()),
                    "page": page,
                    "per_page": STRAVA_SYNC_PER_PAGE,
                },
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise StravaSyncError("Strava activities could not be fetched.") from exc

        self._log_rate_limit(response)
        if response.status_code == httpx.codes.TOO_MANY_REQUESTS:
            raise StravaRateLimitError(
                "Strava rate limit reached. Try again after the next reset.",
                retry_after_seconds=_seconds_to_next_quarter_hour(),
            )
        if response.status_code == httpx.codes.UNAUTHORIZED:
            raise StravaReconnectRequiredError("Strava rejected the access token.")
        try:
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise StravaSyncError("Strava activities could not be fetched.") from exc

        try:
            payload: object = response.json()
        except ValueError as exc:
            raise StravaSyncError("Strava returned an invalid activities response.") from exc
        if not isinstance(payload, list):
            raise StravaSyncError("Strava returned an invalid activities response.")
        if len(payload) > STRAVA_SYNC_PER_PAGE:
            raise StravaSyncError("Strava returned more activities than requested.")
        # Keep invalid entries in their original positions so continuation offsets stay stable.
        return [item if isinstance(item, dict) else None for item in payload]

    # ── Disconnect / revocation ──────────────────────────────────

    async def disconnect(self, user_id: str) -> StravaDisconnectResult:
        self._require_credentials()
        connection = await run_in_threadpool(self._repository.get_active_connection, user_id)
        if connection is None:
            return StravaDisconnectResult(status=StravaConnectionStatus(connected=False))

        # Use the current credentials returned by the pending transition: a token
        # rotation may have completed since we first read the connection.
        pending = await run_in_threadpool(self._repository.mark_disconnect_pending, connection.id)
        if pending is None:
            raise StravaReconnectRequiredError("Strava connection changed. Retry disconnect.")
        if pending.remote_revoked_at is None:
            access_token = self._cipher().decrypt(pending.access_token_ciphertext)
            try:
                await self._revoke(access_token)
            except StravaSyncError:
                logger.warning("strava remote revocation deferred user_id=%s", user_id)
                return StravaDisconnectResult(status=self._status_from_record(pending))
            # Remember upstream success before the purge. If the purge fails, a
            # retry must not depend on Strava accepting an already-revoked token.
            await run_in_threadpool(self._repository.mark_remotely_revoked, pending.id)

        deleted = await run_in_threadpool(self._repository.finish_disconnect, user_id, pending.id)
        if deleted is None:
            current = await run_in_threadpool(self._repository.get_active_connection, user_id)
            if current is not None:
                raise StravaReconnectRequiredError("Strava connection changed. Retry disconnect.")
        return StravaDisconnectResult(
            status=StravaConnectionStatus(connected=False), deleted_activities=deleted or 0
        )

    @staticmethod
    def _require_sync_allowed(connection: StravaConnectionRecord) -> None:
        if connection.disconnect_pending:
            raise StravaReconnectRequiredError("Strava disconnect is pending. Retry disconnect.")

    # ── HTTP helpers ─────────────────────────────────────────────

    async def _exchange_code(self, code: str) -> StravaTokenResponse:
        async with self._http_client_factory() as client:
            try:
                response = await client.post(
                    STRAVA_TOKEN_URL,
                    data={
                        "client_id": self._client_id(),
                        "client_secret": settings.strava_client_secret,
                        "code": code,
                        "grant_type": "authorization_code",
                    },
                )
                response.raise_for_status()
                return StravaTokenResponse.model_validate(response.json())
            except (httpx.HTTPError, ValidationError, ValueError) as exc:
                raise StravaOAuthExchangeError(
                    "Strava authorization could not be completed."
                ) from exc

    async def _refresh_tokens(self, refresh_token: str) -> StravaRefreshResponse:
        async with self._http_client_factory() as client:
            try:
                response = await client.post(
                    STRAVA_TOKEN_URL,
                    data={
                        "client_id": self._client_id(),
                        "client_secret": settings.strava_client_secret,
                        "grant_type": "refresh_token",
                        "refresh_token": refresh_token,
                    },
                )
            except httpx.HTTPError as exc:
                raise StravaSyncError("Strava token refresh failed.") from exc
            if response.status_code in (
                httpx.codes.BAD_REQUEST,
                httpx.codes.UNAUTHORIZED,
            ):
                # invalid_grant — the stored refresh token is dead; do not retry.
                raise StravaReconnectRequiredError("Strava refresh token was rejected.")
            try:
                response.raise_for_status()
                return StravaRefreshResponse.model_validate(response.json())
            except (httpx.HTTPError, ValidationError, ValueError) as exc:
                raise StravaSyncError("Strava token refresh failed.") from exc

    async def _revoke(self, access_token: str) -> None:
        async with self._http_client_factory() as client:
            try:
                response = await client.post(
                    STRAVA_REVOKE_URL,
                    auth=httpx.BasicAuth(self._client_id(), settings.strava_client_secret),
                    data={"token": access_token},
                )
            except httpx.HTTPError as exc:
                raise StravaSyncError("Strava revocation failed.") from exc
            if response.status_code == httpx.codes.OK:
                return
            raise StravaSyncError("Strava revocation failed.")

    # ── Rate-limit observability ─────────────────────────────────

    @staticmethod
    def _log_rate_limit(response: httpx.Response) -> None:
        usage = response.headers.get("X-RateLimit-Usage")
        limit = response.headers.get("X-RateLimit-Limit")
        read_usage = response.headers.get("X-ReadRateLimit-Usage")
        if usage or read_usage:
            logger.info(
                "strava rate limit usage=%s limit=%s read_usage=%s",
                usage,
                limit,
                read_usage,
            )

    # ── Config / cipher ──────────────────────────────────────────

    @staticmethod
    def _is_enabled() -> bool:
        return (
            settings.strava_integration_enabled
            and bool(settings.strava_client_id.strip())
            and bool(settings.strava_client_secret.strip())
            and bool(settings.strava_token_encryption_secret.strip())
        )

    def _require_enabled(self) -> None:
        if not settings.strava_integration_enabled:
            raise StravaConfigurationError("Strava integration is not enabled.")
        self._require_credentials()

    @staticmethod
    def _require_credentials() -> None:
        if (
            not settings.strava_client_id.strip()
            or not settings.strava_client_secret.strip()
            or not settings.strava_token_encryption_secret.strip()
        ):
            raise StravaConfigurationError("Strava integration is not configured yet.")

    @staticmethod
    def _client_id() -> str:
        return settings.strava_client_id.strip()

    @staticmethod
    def _cipher() -> TokenCipher:
        return TokenCipher(settings.strava_token_encryption_secret)

    def _redirect_uri(self) -> str:
        return f"{settings.base_url.rstrip('/')}/api/strava/callback"

    @staticmethod
    def _status_from_record(record: StravaConnectionRecord | None) -> StravaConnectionStatus:
        if record is None:
            return StravaConnectionStatus(connected=False)
        return StravaConnectionStatus(
            connected=True,
            disconnect_pending=record.disconnect_pending,
            connected_at=record.connected_at,
            last_sync_at=record.last_sync_at,
            strava_athlete_id=record.strava_athlete_id,
            strava_athlete_name=record.strava_athlete_name,
            scopes=record.scopes,
            authorization_version=record.authorization_version,
        )


def _seconds_to_next_quarter_hour(now: datetime | None = None) -> int:
    """Seconds until Strava's next 15-minute rate-limit reset (UTC)."""
    current = now or datetime.now(UTC)
    minutes_into_block = current.minute % 15
    reset = current.replace(second=0, microsecond=0) + timedelta(minutes=15 - minutes_into_block)
    return max(1, int((reset - current).total_seconds()))


# ── Activity mapping ─────────────────────────────────────────────


def map_strava_activity(user_id: str, athlete_id: int, item: dict[str, Any]) -> Activity | None:
    # The requested scope excludes Only Me; drop explicitly private summaries
    # here as well, before any of their data can reach persistence.
    if item.get("visibility") == "only_me":
        return None

    raw_id = item.get("id")
    if isinstance(raw_id, bool) or not isinstance(raw_id, int | str):
        return None
    activity_id = str(raw_id).strip()
    activity_date, started_at = _parse_activity_dates(item)
    if not (activity_id.isascii() and activity_id.isdecimal()) or activity_date is None:
        return None

    duration_seconds = _first_positive_int(item.get("moving_time"), item.get("elapsed_time"))
    try:
        return Activity(
            user_id=user_id,
            sport=_map_strava_sport(item),
            activity_date=activity_date,
            started_at=started_at,
            duration_seconds=duration_seconds,
            distance_meters=_optional_float(item.get("distance")),
            elevation_gain_meters=_optional_float(item.get("total_elevation_gain")),
            avg_hr_bpm=_optional_int(item.get("average_heartrate")),
            max_hr_bpm=_optional_int(item.get("max_heartrate")),
            avg_power_watts=_optional_int(item.get("average_watts")),
            normalized_power_watts=_optional_int(item.get("weighted_average_watts")),
            avg_cadence_rpm=_optional_int(item.get("average_cadence")),
            source="strava_sync",
            source_file_key=f"strava:{athlete_id}:{activity_id}",
            raw_extraction={"strava_summary": _provenance(item)},
        )
    except (TypeError, ValueError):
        logger.warning("skipping malformed Strava activity id=%s", activity_id)
        return None


def _provenance(item: dict[str, Any]) -> dict[str, Any]:
    return {
        field: value
        for field, value in item.items()
        if field in _STRAVA_PROVENANCE_FIELDS and (not isinstance(value, float) or isfinite(value))
    }


def _map_strava_sport(item: dict[str, Any]) -> str:
    raw = item.get("sport_type") or item.get("type")
    normalized = str(raw or "").strip().casefold().replace("_", "").replace(" ", "")
    return _STRAVA_SPORT_MAP.get(normalized, "general")


def _parse_activity_dates(item: dict[str, Any]) -> tuple[date | None, datetime | None]:
    local_value = item.get("start_date_local")
    absolute_value = item.get("start_date")
    activity_date = _optional_date(local_value) or _optional_date(absolute_value)
    started_at = _optional_datetime(absolute_value)
    return activity_date, started_at
