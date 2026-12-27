from __future__ import annotations

import asyncio
import hmac
import io
import logging
import os
import zipfile
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from hashlib import sha256
from http import HTTPStatus
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal, cast
from urllib.parse import urlencode
from uuid import UUID

import botocore.exceptions
import httpx
import sentry_sdk
from fastapi import (
    Cookie,
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import JSONResponse, RedirectResponse
from postgrest.exceptions import APIError as PostgRESTAPIError
from pydantic import BaseModel, Field, ValidationError, field_validator

from backend.config import settings
from backend.engine.banister import (
    DEFAULT_BASELINE_PERFORMANCE,
    DEFAULT_K_FATIGUE,
    DEFAULT_K_FITNESS,
    DEFAULT_PROJECTION_DAYS,
    DEFAULT_TAU_FATIGUE_DAYS,
    DEFAULT_TAU_FITNESS_DAYS,
    MAX_DAILY_TSS,
    MAX_K_FATIGUE,
    MAX_K_FITNESS,
    MAX_PROJECTION_DAYS,
    MAX_TAU_FATIGUE_DAYS,
    MAX_TAU_FITNESS_DAYS,
    MIN_TAU_FATIGUE_DAYS,
    MIN_TAU_FITNESS_DAYS,
    BanisterParams,
    DailyLoad,
    model_banister,
)
from backend.engine.gpx_parser import (
    MAX_SERIALIZED_FIT_LAPS,
    MAX_SERIALIZED_FIT_SETS,
    ParsedActivity,
    ParsedCourse,
    parse_fit,
    parse_gpx,
    parse_tcx,
    planned_fit_sport_candidate,
)
from backend.engine.hrv_baseline import (
    DEFAULT_BASELINE_WINDOW_DAYS,
    DEFAULT_ROLLING_WINDOW_DAYS,
    MAX_BASELINE_WINDOW_DAYS,
    MAX_RMSSD_MS,
    MAX_ROLLING_WINDOW_DAYS,
    MIN_BASELINE_WINDOW_DAYS,
    MIN_RMSSD_MS,
    MIN_ROLLING_WINDOW_DAYS,
    HrvBaselineConfig,
    HrvReading,
    analyze_hrv_baseline,
)
from backend.engine.periodization import PlanSkeleton
from backend.engine.sport import is_ambiguous_fit_sport, normalize_sport, supports_running_pace
from backend.logging_config import configure_logging
from backend.models.athlete import (
    AthleteProfile as _AthleteProfile,
)
from backend.models.athlete import (
    RecoveryLog,
    ScheduleAvailability,
    ScheduleDayAvailability,
    ScheduleOverride,
    SportThreshold,
    ThresholdRecalibrationCandidate,
)
from backend.models.auth import (
    BrowserSessionContext,
    BrowserSessionRequest,
    BrowserTokenResponse,
    DeviceAuthorizationRequest,
    OAuthAuthorizeRequest,
    OAuthDeviceCodeRecord,
    OAuthRevokeRequest,
    OAuthTokenRequest,
    UserContext,
    WhoAmIResponse,
)
from backend.models.chat import (
    ChatHistorySearchRequest,
    ChatModelState,
    ChatModelStateReplaceRequest,
    ChatPersistRequest,
    ChatTurnLeaseReleaseRequest,
    ChatTurnLeaseRequest,
)
from backend.models.notifications import (
    NotificationPreferences,
    validate_reminder_time,
    validate_time_zone,
)
from backend.models.storage import PresignUploadRequest
from backend.models.training import (
    Activity,
    DailyLoadSnapshot,
    Goal,
    PlanLoadPrescription,
    PlanWorkout,
    TrainingPlan,
)
from backend.repos.intervals_repo import IntervalsRepositoryNotConfiguredError
from backend.repos.notifications_repo import (
    NotificationsRepository,
    NotificationsRepositoryNotConfiguredError,
)
from backend.repos.oauth_repo_base import OAuthRepositoryNotConfiguredError
from backend.repos.supabase_repo import (
    ActivityUpdateConflictError,
    DuplicateActivityUploadError,
    ImageActivitySnapshot,
    RecordNotFoundError,
    RepositoryNotConfiguredError,
    SupabaseRepository,
    TrainingLoadUnavailableError,
    build_activity_summary_from_fields,
)
from backend.services.activity_text import (
    ActivityCorrection,
    ActivityDateCorrectionError,
    apply_activity_correction,
    has_image_tss,
    recompute_activity_load,
)
from backend.services.auth import (
    AuthService,
    OAuthConsentRequiredError,
    OAuthDeviceConfirmationMismatchError,
    OAuthDeviceFlowError,
    OAuthError,
    OAuthInvalidGrantError,
    OAuthInvalidUserCodeError,
    OAuthLoginRequiredError,
)
from backend.services.chat import ChatService, ChatUnavailableError
from backend.services.course import AthleteCourseContext, build_course_payload
from backend.services.fit_load import rescore_corrected_fit, score_uploaded_fit
from backend.services.goal_service import (
    GoalService,
    InvalidGoalPayloadError,
    UnknownGoalActionError,
)
from backend.services.image_activities import (
    SaveActivitiesFromImageRequest,
    activity_brief,
    build_image_activity,
    plan_image_rows,
    verified_image_object_key,
)
from backend.services.intervals import (
    IntervalsConfigurationError,
    IntervalsNotConnectedError,
    IntervalsOAuthExchangeError,
    IntervalsOAuthService,
    IntervalsStateError,
    IntervalsSyncError,
    map_intervals_activity,
)
from backend.services.load_rebuild import rebuild_load
from backend.services.plan_composer import PlanComposerPolicy, TrainingModel
from backend.services.r2 import R2Service
from backend.services.web_push import (
    VapidKeys,
    WebPushConfigurationError,
    is_allowed_push_endpoint,
    validate_receiver_keys,
)
from backend.services.workout_reminders import run_workout_reminders

ActivityPersistenceEndpoint = Literal[
    "process_uploaded_file",
    "save_activity_from_text",
    "process_uploaded_zip",
    "intervals_sync",
]

configure_logging(debug=settings.app_env == "development")

_sentry_dsn = os.environ.get("SENTRY_DSN")
if _sentry_dsn:
    sentry_sdk.init(
        dsn=_sentry_dsn,
        environment=settings.app_env,
        enable_logs=True,
        # Match the TS configs (1.0) so traces the browser propagates to /api/ continue
        # server-side instead of breaking at the backend boundary.
        traces_sample_rate=1.0,
    )
else:
    logging.getLogger(__name__).info("SENTRY_DSN is not set; server-side Sentry is disabled.")

logger = logging.getLogger(__name__)
MAX_CHAT_MESSAGE_PAGE_SIZE = 100


def _postgrest_http_status(exc: PostgRESTAPIError) -> int:
    """Map a PostgREST/Postgres error to the HTTP status a client should see.

    PostgREST surfaces the underlying Postgres SQLSTATE on ``APIError.code`` (a
    5-char string like ``"22P02"``; PostgREST's own faults instead use ``PGRSTxxx``).
    We branch on the SQLSTATE because the *same* exception type covers both "you
    sent bad data" and "the database is unreachable" — only the code distinguishes
    them. Origin story: a coach-sent non-UUID ``plan_workout_id`` reached Postgres,
    raised ``22P02``, and surfaced as a spurious 503 "service unavailable".

    Per-code decisions and rationale:

    - ``23505`` unique_violation → **409 Conflict**. The request was well-formed but
      collides with a row that already exists; "conflict" is the honest status, not
      "invalid" (422) and not "outage" (503).
    - ``23502`` not_null_violation → **503**. A missing NOT NULL column almost always
      means *server* code omitted a field, not that the client sent bad input — so a
      422 blaming the client would mislead. Treat it as an internal fault.
    - Any other class ``23`` (integrity constraint), e.g. ``23503`` foreign_key or
      ``23514`` check_violation → **422**. These reflect client-supplied values that
      violate a constraint (unknown FK id, out-of-range value).
    - Class ``22`` (data exception), e.g. ``22P02`` invalid uuid syntax or ``22007``
      invalid datetime → **422**. Malformed client input that Postgres could not parse.
    - Everything else — connectivity errors, PostgREST schema-cache misses
      (``PGRST205`` and friends), permission errors (``42501``), internal faults, or a
      missing/non-string code → **503**. Not attributable to client input.
    """
    code = getattr(exc, "code", None)
    if not isinstance(code, str):
        return 503
    if code == "23505":  # unique_violation → the row already exists
        return 409
    if code == "23502":  # not_null_violation → server omitted a column, not client input
        return 503
    if code[:2] in ("22", "23"):  # data exception / integrity violation from client input
        return 422
    return 503  # PGRSTxxx schema-cache, connectivity, permissions, internal faults


# Codes meaning the request named a function, column or table that the connected database
# (or PostgREST's schema cache) does not have. They stay 503, since nothing the client sent
# is wrong, but get their own log line: the usual cause is a deployment running ahead of
# its migrations, not an outage. In #703 a PR preview called `record_cycling_ftp` on the
# shared preview project before that PR's migrations had been applied there.
_SCHEMA_DRIFT_CODES = frozenset(
    {
        "PGRST202",  # function not in the schema cache (unknown name or argument names)
        "PGRST204",  # column not in the schema cache
        "PGRST205",  # table not in the schema cache
        "42703",  # undefined_column
        "42883",  # undefined_function
        "42P01",  # undefined_table
    }
)


async def log_startup() -> None:
    """Emit startup diagnostics so it is clear which optional features are active."""
    features = {
        "openai": bool(settings.openai_api_key),
        "r2_storage": all(
            [settings.r2_access_key_id, settings.r2_secret_access_key, settings.r2_bucket]
        ),
        "supabase": bool(settings.supabase_url and settings.supabase_service_role_key),
        "sentry": bool(_sentry_dsn),
        "web_push": _vapid_keys() is not None,
        "scheduled_reminders": bool(settings.cron_secret),
    }
    enabled = [k for k, v in features.items() if v]
    disabled = [k for k, v in features.items() if not v]
    logger.info(
        "startup env=%s features_enabled=%s features_disabled=%s",
        settings.app_env,
        enabled,
        disabled,
    )


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    await log_startup()
    async with AsyncExitStack() as shutdown:
        shutdown.push_async_callback(auth_service.aclose)
        shutdown.push_async_callback(intervals_service.aclose)
        shutdown.push_async_callback(r2_service.aclose)
        shutdown.push_async_callback(repo.aclose)
        shutdown.push_async_callback(notifications_repo.aclose)
        yield


app = FastAPI(title="Endurance Coaching Agent", lifespan=lifespan)

# Client-facing 4xx/5xx detail per status. Deliberately generic: the specific
# SQLSTATE and request path go to logs/Sentry (below), never to the client, so we
# don't leak DB internals. Shape mirrors FastAPI's default HTTPException body
# (``{"detail": ...}``) for a consistent envelope across the API.
_POSTGREST_STATUS_DETAIL = {
    409: "Conflicts with existing data.",
    422: "Invalid request.",
    503: "Service temporarily unavailable.",
}


@app.exception_handler(PostgRESTAPIError)
async def _handle_postgrest_error(request: Request, exc: PostgRESTAPIError) -> JSONResponse:
    """Centralized PostgREST → HTTP mapping for *every* endpoint.

    Any ``PostgRESTAPIError`` that a route handler does not catch locally lands here
    (see ``_postgrest_http_status`` for the per-SQLSTATE decisions). This is the
    single point that classifies DB errors, so individual endpoints no longer need
    to blanket-map them to 503 — and endpoints with no local try/except (which used
    to leak a raw 500) are now covered too.
    """
    status = _postgrest_http_status(exc)
    code = getattr(exc, "code", None)
    safe_path = request.url.path.encode("unicode_escape").decode("ascii")
    if status >= HTTPStatus.INTERNAL_SERVER_ERROR:
        # exc_info=exc so Sentry's logging integration still captures the outage:
        # returning a Response marks the exception "handled", so it won't be
        # auto-reported otherwise.
        logger.error(
            "PostgREST error path=%s code=%s -> %s%s",
            safe_path,
            code,
            status,
            (
                " (likely schema drift: check that this environment's project has applied "
                "every file in supabase/migrations; see docs/supabase-migration-history.md)"
                if code in _SCHEMA_DRIFT_CODES
                else ""
            ),
            exc_info=exc,
        )
    else:
        # Client fault (bad input / conflict): expected, not an incident — log at info.
        logger.info("PostgREST client-fault path=%s code=%s -> %s", safe_path, code, status)
    return JSONResponse(status_code=status, content={"detail": _POSTGREST_STATUS_DETAIL[status]})


@app.exception_handler(botocore.exceptions.ClientError)
async def _handle_s3_client_error(
    request: Request, exc: botocore.exceptions.ClientError
) -> JSONResponse:
    error_code = exc.response.get("Error", {}).get("Code", "")
    safe_path = request.url.path.encode("unicode_escape").decode("ascii")
    if error_code == "NoSuchKey":
        logger.warning("R2 NoSuchKey path=%s", safe_path, exc_info=exc)
        return JSONResponse(
            status_code=HTTPStatus.NOT_FOUND,
            content={
                # No retry instruction: the caller's coach tools are all disabled
                # for the remainder of the turn once one has run, so advising a
                # retry only strands the model against its turn limit.
                "detail": (
                    "Could not resolve the file reference in storage. "
                    "Do not retry this file; report it to the athlete."
                ),
            },
        )
    logger.error("R2 ClientError path=%s code=%s", safe_path, error_code, exc_info=exc)
    return JSONResponse(
        status_code=HTTPStatus.BAD_GATEWAY,
        content={"detail": "File storage is temporarily unavailable."},
    )


auth_service = AuthService()
# One Supabase async client per process: every consumer shares this repository, and the
# lifespan closes its HTTP pool.
repo = SupabaseRepository()
chat_service = ChatService(repo=repo)
goal_service = GoalService()
intervals_service = IntervalsOAuthService()
notifications_repo = NotificationsRepository()
r2_service = R2Service()


async def require_user_context(authorization: str | None = Header(default=None)) -> UserContext:
    if authorization is None or not authorization.startswith("Bearer "):
        resource = auth_service.protected_resource_metadata()["resource"]
        raise HTTPException(
            status_code=401,
            detail="Missing bearer token",
            headers={"WWW-Authenticate": f'Bearer resource_metadata="{resource}"'},
        )
    token = authorization.removeprefix("Bearer ").strip()
    try:
        return await auth_service.get_user_context_from_bearer(token)
    except OAuthRepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("bearer auth failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=401, detail="Invalid bearer token") from exc


def require_scope(scope: str) -> Callable[..., Awaitable[UserContext]]:
    """Like ``require_user_context``, but the token's grant must also carry ``scope``.

    An athlete can approve a narrower grant than the web coach's browser token (which
    holds every supported scope), so identity alone does not authorize a write.
    """

    async def dependency(
        user_context: UserContext = Depends(require_user_context),
    ) -> UserContext:
        if scope not in user_context.scopes:
            raise HTTPException(
                status_code=403,
                detail=f"This action requires the {scope} scope.",
                headers={"WWW-Authenticate": f'Bearer error="insufficient_scope", scope="{scope}"'},
            )
        return user_context

    return dependency


async def _run_chat_model_state_operation(
    operation: Callable[[], Awaitable[ChatModelState]],
    *,
    failure_log_message: str,
) -> Mapping[str, object]:
    try:
        state = await operation()
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    # PostgRESTAPIError is intentionally *not* caught here: it propagates to the
    # centralized _handle_postgrest_error handler, which classifies it by SQLSTATE.
    except httpx.HTTPError as exc:
        logger.exception(failure_log_message, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Chat session service unavailable") from exc
    return state.model_dump(mode="json")


# ── Health ────────────────────────────────────────────────────


@app.get("/health")
async def health() -> Mapping[str, str]:
    return {"status": "ok"}


# ── OAuth ───────────────────────────────────────────────────


@app.get("/.well-known/oauth-authorization-server")
async def oauth_authorization_server() -> Mapping[str, object]:
    return auth_service.authorization_metadata()


@app.get("/.well-known/oauth-protected-resource")
async def oauth_protected_resource() -> Mapping[str, object]:
    return auth_service.protected_resource_metadata()


# Each argument is an OAuth/PKCE query parameter (or the session cookie) that FastAPI
# binds by name; collapsing them would hide the public authorize contract.
@app.get("/api/oauth/authorize")
async def oauth_authorize(  # noqa: PLR0913
    client_id: str,
    redirect_uri: str,
    code_challenge: str | None = None,
    code_challenge_method: str | None = None,
    prompt: str | None = None,
    scope: str = "profile:read plans:write metrics:write",
    state: str | None = None,
    coach_browser_session: str | None = Cookie(default=None),
) -> RedirectResponse:
    request = OAuthAuthorizeRequest(
        client_id=client_id,
        redirect_uri=redirect_uri,
        scope=scope,
        state=state,
        code_challenge=code_challenge,
        code_challenge_method=code_challenge_method,
        prompt=prompt,
    )
    logger.info("oauth authorize client_id=%s scope=%s", client_id, scope)
    try:
        auth_service.parse_authorize_request(request)
        browser_session = auth_service.get_browser_session_from_cookie(coach_browser_session)
    except OAuthLoginRequiredError:
        logger.info("oauth authorize login required, redirecting client_id=%s", client_id)
        authorize_url = "/api/oauth/authorize?" + urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": code_challenge or "",
                "code_challenge_method": code_challenge_method or "",
                "scope": scope,
                "state": state or "",
                "prompt": prompt or "",
            }
        )
        return RedirectResponse(auth_service.build_login_redirect(authorize_url), status_code=302)
    except OAuthRepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except OAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        redirect_target = await auth_service.build_authorize_redirect(
            request=request, browser_session=browser_session
        )
    except OAuthConsentRequiredError:
        logger.info("oauth authorize consent required client_id=%s", client_id)
        return RedirectResponse(auth_service.build_consent_redirect(request), status_code=302)
    except OAuthRepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except OAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("oauth authorize approved, issuing code client_id=%s", client_id)
    return RedirectResponse(redirect_target, status_code=302)


@app.post("/api/oauth/token")
async def oauth_token(payload: OAuthTokenRequest) -> JSONResponse:
    try:
        bundle = await auth_service.exchange_token_request(payload)
    except OAuthRepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except OAuthDeviceFlowError as exc:
        # Polling answers authorization_pending every few seconds; keep that out of info logs.
        level = logging.DEBUG if exc.error in _DEVICE_POLL_WAIT_ERRORS else logging.INFO
        logger.log(
            level, "oauth device token poll client_id=%s error=%s", payload.client_id, exc.error
        )
        return _oauth_error_response(exc)
    except OAuthInvalidGrantError as exc:
        logger.warning("oauth token exchange failed: invalid grant client_id=%s", payload.client_id)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OAuthError as exc:
        logger.warning("oauth token exchange failed client_id=%s error=%s", payload.client_id, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("oauth token issued client_id=%s", payload.client_id)
    # RFC 6749 §5.1: responses carrying tokens must not be cached by any intermediary.
    return JSONResponse(
        bundle.model_dump(mode="json"),
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@app.post("/api/oauth/revoke")
async def oauth_revoke(payload: OAuthRevokeRequest) -> Mapping[str, bool]:
    try:
        revoked = await auth_service.revoke(payload)
    except OAuthRepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    logger.info("oauth revoke revoked=%s", revoked)
    return {"revoked": revoked}


def _set_browser_session_cookie(response: Response, browser_session: BrowserSessionContext) -> None:
    response.set_cookie(
        key=auth_service.browser_session_cookie_name,
        value=auth_service.create_browser_session_token(browser_session),
        httponly=True,
        max_age=auth_service.browser_session_max_age_seconds,
        path="/",
        samesite="lax",
        secure=settings.base_url.startswith("https://"),
    )


@app.post("/api/oauth/browser-session")
async def oauth_browser_session(
    payload: BrowserSessionRequest, response: Response
) -> Mapping[str, bool]:
    try:
        session = await auth_service.create_browser_session(payload.access_token)
    except OAuthRepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("browser session creation failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=401, detail="Unable to verify browser session.") from exc
    _set_browser_session_cookie(response, session)
    logger.info("browser session created user_id=%s", session.user_id)
    return {"ok": True}


_MAX_PUSH_ENDPOINT_LENGTH = 2048
_LOGOUT_PUSH_CLEANUP_TIMEOUT_SECONDS = 2.0


async def _remove_browser_push_subscription_on_logout(
    coach_browser_session: str | None,
    push_endpoint: str | None,
) -> None:
    """Best-effort delete of the current browser's push subscription on sign-out (#665).

    Catches PostgRESTAPIError locally (an intentional exception to AGENTS.md's centralized
    handler rule) and bounds the wait so sign-out always clears the session cookie and
    redirects even when reminder tables are unmigrated or Supabase is stalled/unavailable.
    """
    endpoint = (push_endpoint or "").strip()
    if (
        not coach_browser_session
        or not endpoint
        or len(endpoint) > _MAX_PUSH_ENDPOINT_LENGTH
        or not is_allowed_push_endpoint(endpoint)
    ):
        return
    try:
        browser_session = auth_service.get_browser_session_from_cookie(coach_browser_session)
    except OAuthLoginRequiredError:
        return
    try:
        await asyncio.wait_for(
            notifications_repo.delete_push_subscription_for_user_endpoint(
                browser_session.user_id, endpoint
            ),
            timeout=_LOGOUT_PUSH_CLEANUP_TIMEOUT_SECONDS,
        )
    except (
        NotificationsRepositoryNotConfiguredError,
        PostgRESTAPIError,
        httpx.HTTPError,
        TimeoutError,
    ) as exc:
        logger.warning(
            "logout push subscription cleanup skipped user_id=%s error_type=%s",
            browser_session.user_id,
            type(exc).__name__,
        )


@app.post("/api/oauth/browser-session/logout")
async def oauth_browser_session_logout(
    coach_browser_session: str | None = Cookie(default=None),
    push_endpoint: str | None = Form(default=None),
) -> Response:
    logger.info("browser session logout")
    await _remove_browser_push_subscription_on_logout(coach_browser_session, push_endpoint)
    response = RedirectResponse("/login?return_to=/", status_code=303)
    response.delete_cookie(
        key=auth_service.browser_session_cookie_name,
        httponly=True,
        path="/",
        samesite="lax",
        # Mirror _set_browser_session_cookie: base_url is the effective URL, so the
        # clearing cookie keeps its Secure attribute on Vercel where app_base_url is blank.
        secure=settings.base_url.startswith("https://"),
    )
    return response


@app.post("/api/oauth/browser-token")
async def oauth_browser_token(
    response: Response,
    coach_browser_session: str | None = Cookie(default=None),
) -> BrowserTokenResponse:
    """Issue a browser API token and renew the authenticated session cookie."""
    try:
        browser_session = auth_service.get_browser_session_from_cookie(coach_browser_session)
        token = await auth_service.create_browser_token(browser_session)
    except OAuthLoginRequiredError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except OAuthRepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    else:
        # Sliding renewal keeps an actively used browser signed in while the
        # 7-day cookie still provides an inactivity timeout.
        _set_browser_session_cookie(response, browser_session)
        logger.debug("browser token issued user_id=%s", browser_session.user_id)
        return token


# ── First-party CLI identity ──────────────────────────────────────


@app.get("/api/auth/whoami")
async def whoami(user_context: UserContext = Depends(require_user_context)) -> WhoAmIResponse:
    return WhoAmIResponse(
        user_id=user_context.user_id,
        client_id=user_context.client_id,
        scopes=user_context.scopes,
    )


# ── RFC 8628 device authorization (coach CLI) ─────────────────

_DEVICE_POLL_WAIT_ERRORS = frozenset({"authorization_pending", "slow_down"})


def _oauth_error_response(exc: OAuthDeviceFlowError) -> JSONResponse:
    """RFC 6749 §5.2 error body. Only the device flow uses it; other grants keep ``detail``."""
    return JSONResponse(
        status_code=400,
        content={"error": exc.error, "error_description": exc.description},
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/oauth/device/code")
async def oauth_device_code(payload: DeviceAuthorizationRequest) -> JSONResponse:
    """Start a device authorization for a first-party client (RFC 8628 §3.1-3.2)."""
    try:
        authorization = await auth_service.start_device_authorization(payload)
    except OAuthRepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except OAuthDeviceFlowError as exc:
        logger.info(
            "oauth device authorization rejected client_id=%s error=%s",
            payload.client_id,
            exc.error,
        )
        return _oauth_error_response(exc)
    # The body carries the device code, a bearer secret until it is consumed or expires.
    return JSONResponse(authorization.model_dump(), headers={"Cache-Control": "no-store"})


def _device_page(params: dict[str, str] | None = None) -> RedirectResponse:
    return RedirectResponse(auth_service.build_device_page_redirect(params), status_code=302)


def _invalid_device_code_page() -> RedirectResponse:
    return _device_page({"error": "invalid_code"})


def _device_confirm_page(normalized: str, record: OAuthDeviceCodeRecord) -> RedirectResponse:
    """Confirm step rendered from the stored request, never from caller-supplied values."""
    return _device_page(
        {
            "step": "confirm",
            "user_code": auth_service.format_user_code(normalized),
            "client_id": record.client_id,
            "scope": " ".join(record.scopes),
        }
    )


@app.get("/api/oauth/device")
async def oauth_device_verification(
    user_code: str | None = None,
    coach_browser_session: str | None = Cookie(default=None),
) -> RedirectResponse:
    """Browser entry point for a user code: log in if needed, then show the confirm step.

    Only redirects; nothing changes state on GET. A malformed code is rejected before the
    session check because it never touches the database, while lookups of well-formed codes
    require a signed-in athlete so anonymous browsers cannot probe for pending codes.
    """
    if not user_code:
        return _device_page()
    normalized = auth_service.normalize_user_code(user_code)
    if normalized is None:
        return _invalid_device_code_page()
    try:
        browser_session = auth_service.get_browser_session_from_cookie(coach_browser_session)
    except OAuthLoginRequiredError:
        logger.info("oauth device verification login required")
        return RedirectResponse(
            auth_service.build_device_login_redirect(normalized), status_code=302
        )
    try:
        record = await auth_service.get_pending_device_code(normalized)
    except OAuthRepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except OAuthInvalidUserCodeError:
        logger.info("oauth device verification invalid code user_id=%s", browser_session.user_id)
        return _invalid_device_code_page()
    logger.info(
        "oauth device verification confirm user_id=%s client_id=%s",
        browser_session.user_id,
        record.client_id,
    )
    return _device_confirm_page(normalized, record)


@app.post("/api/oauth/device/decision")
async def oauth_device_decision(
    user_code: str = Form(default=""),
    decision: str = Form(default=""),
    client_id: str = Form(default=""),
    scope: str = Form(default=""),
    coach_browser_session: str | None = Cookie(default=None),
) -> RedirectResponse:
    """Approve or deny a pending device authorization.

    ``client_id`` and ``scope`` echo what the confirm page displayed. Approval is bound to
    them: a mismatch (for example a crafted link that understates the requested scopes)
    approves nothing and re-renders the confirm step from the stored request.

    CSRF posture matches /api/oauth/authorize/decision: the session cookie is SameSite=Lax,
    so a cross-site form POST arrives without it and is bounced to login.
    """
    normalized = auth_service.normalize_user_code(user_code)
    if normalized is None:
        return _invalid_device_code_page()
    try:
        browser_session = auth_service.get_browser_session_from_cookie(coach_browser_session)
    except OAuthLoginRequiredError:
        logger.info("oauth device decision login required")
        return RedirectResponse(
            auth_service.build_device_login_redirect(normalized), status_code=302
        )
    approve = decision == "approve"
    try:
        if approve:
            await auth_service.approve_device_code(
                user_code=normalized,
                browser_session=browser_session,
                shown_client_id=client_id,
                shown_scope=scope,
            )
        else:
            await auth_service.deny_device_code(
                user_code=normalized, browser_session=browser_session
            )
    except OAuthRepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except OAuthDeviceConfirmationMismatchError as exc:
        return _device_confirm_page(normalized, exc.record)
    except OAuthInvalidUserCodeError:
        logger.info("oauth device decision invalid code user_id=%s", browser_session.user_id)
        return _invalid_device_code_page()
    return _device_page({"status": "approved" if approve else "denied"})


# ── Intervals.icu OAuth ───────────────────────────────────────


@app.post("/api/intervals/authorize")
async def intervals_authorize(
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    try:
        response = intervals_service.build_authorization_url(user_context.user_id)
    except IntervalsConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return response.model_dump(mode="json")


@app.get("/api/intervals/callback")
async def intervals_callback(
    code: str | None = None,
    error: str | None = None,
    state: str | None = None,
) -> RedirectResponse:
    profile_base_url = f"{settings.base_url.rstrip('/')}/profile"
    profile_error_url = f"{profile_base_url}?intervals=error"
    if error is not None:
        logger.info("intervals callback denied error=%s", error)
        return RedirectResponse(profile_error_url, status_code=302)
    if not code or not state:
        logger.warning("intervals callback missing required parameters")
        return RedirectResponse(profile_error_url, status_code=302)

    try:
        await intervals_service.exchange_code_for_connection(code=code, state=state)
    except (
        IntervalsConfigurationError,
        IntervalsOAuthExchangeError,
        IntervalsRepositoryNotConfiguredError,
        IntervalsStateError,
    ) as exc:
        logger.warning("intervals callback failed error_type=%s", type(exc).__name__)
        return RedirectResponse(profile_error_url, status_code=302)

    logger.info("intervals callback completed")
    return RedirectResponse(f"{profile_base_url}?intervals=connected", status_code=302)


@app.get("/api/intervals/status")
async def intervals_status(
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    try:
        status = await intervals_service.get_status(user_context.user_id)
    except IntervalsRepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return status.model_dump(mode="json")


@app.delete("/api/intervals/connection")
async def intervals_disconnect(
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    try:
        status = await intervals_service.disconnect(user_context.user_id)
    except IntervalsRepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return status.model_dump(mode="json")


class IntervalsSyncRequest(BaseModel):
    days: int = Field(default=14, ge=1, le=90)


# Kept in one handler so the auth-error -> HTTP status mapping and the sync loop's
# duplicate/invalid counters read top to bottom; splitting it would scatter that contract.
@app.post("/api/intervals/sync")
async def intervals_sync(  # noqa: C901
    payload: IntervalsSyncRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    user_id = user_context.user_id
    try:
        auth = await intervals_service.resolve_auth(user_id)
    except IntervalsNotConnectedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (
        IntervalsConfigurationError,
        IntervalsOAuthExchangeError,
        IntervalsRepositoryNotConfiguredError,
    ) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    newest = datetime.now(UTC).date()
    oldest = newest - timedelta(days=payload.days - 1)
    try:
        items = await intervals_service.fetch_recent_activities(
            auth,
            oldest=oldest,
            newest=newest,
        )
    except IntervalsSyncError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    existing_keys = await _activity_repo_call(
        repo.list_synced_intervals_keys(user_id),
        detail="Failed to load synced Intervals activities.",
        log_message=f"list_synced_intervals_keys failed for user_id={user_id}",
    )
    synced_activities: list[object] = []
    skipped_duplicates = 0
    skipped_invalid = 0
    for item in items:
        activity = map_intervals_activity(user_id, item)
        if activity is None:
            skipped_invalid += 1
            continue
        if activity.source_file_key in existing_keys:
            skipped_duplicates += 1
            continue
        persisted_activity = await _activity_repo_call(
            repo.create_intervals_activity(activity),
            detail="Failed to save activity.",
            log_message=f"create_intervals_activity failed for user_id={user_id}",
        )
        if persisted_activity is None:
            # Another overlapping sync inserted it after the initial key lookup.
            skipped_duplicates += 1
            continue
        persisted = await _finalize_persisted_activity(
            user_id,
            persisted_activity,
            calling_endpoint="intervals_sync",
        )
        synced_activities.append(persisted["activity"])
        if activity.source_file_key is not None:
            existing_keys.add(activity.source_file_key)

    return {
        "synced": len(synced_activities),
        "skipped_duplicates": skipped_duplicates,
        "skipped_invalid": skipped_invalid,
        "activities": synced_activities,
    }


# Each argument is a consent-form field (or the session cookie) that FastAPI binds
# by name; it mirrors oauth_authorize so both ends of the flow stay symmetrical.
@app.post("/api/oauth/authorize/decision")
async def oauth_authorize_decision(  # noqa: PLR0913
    client_id: str = Form(...),
    redirect_uri: str = Form(...),
    scope: str = Form(...),
    code_challenge: str = Form(...),
    code_challenge_method: str = Form(...),
    state: str = Form(default=""),
    decision: str = Form(...),
    coach_browser_session: str | None = Cookie(default=None),
) -> RedirectResponse:
    request = OAuthAuthorizeRequest(
        client_id=client_id,
        redirect_uri=redirect_uri,
        scope=scope,
        state=state or None,
        code_challenge=code_challenge,
        code_challenge_method=code_challenge_method,
    )
    try:
        browser_session = auth_service.get_browser_session_from_cookie(coach_browser_session)
    except OAuthLoginRequiredError:
        logger.info("oauth consent decision: session expired client_id=%s", client_id)
        return RedirectResponse(
            auth_service.build_login_redirect(auth_service.build_consent_redirect(request)),
            status_code=302,
        )
    if decision != "approve":
        logger.info(
            "oauth consent denied client_id=%s user_id=%s", client_id, browser_session.user_id
        )
        denial_redirect = (
            f"{redirect_uri}?error=access_denied&state={state}"
            if state
            else f"{redirect_uri}?error=access_denied"
        )
        return RedirectResponse(denial_redirect, status_code=302)
    try:
        redirect_target = await auth_service.approve_consent(
            request=request, browser_session=browser_session
        )
    except OAuthRepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except OAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info(
        "oauth consent approved client_id=%s user_id=%s", client_id, browser_session.user_id
    )
    return RedirectResponse(redirect_target, status_code=302)


# ── Notifications: morning workout reminders (#665) ───────────


@lru_cache(maxsize=4)
def _load_vapid_keys(public_key: str, private_key: str, subject: str) -> VapidKeys | None:
    try:
        return VapidKeys.from_config(
            public_key=public_key, private_key=private_key, subject=subject
        )
    except WebPushConfigurationError as exc:
        if public_key or private_key:
            # Set but unusable: say why once (the message never includes key material).
            logger.warning("web push disabled: %s", exc)
        return None


def _vapid_keys() -> VapidKeys | None:
    """The configured VAPID key pair, or ``None`` when Web Push is not set up."""
    return _load_vapid_keys(
        settings.web_push_vapid_public_key,
        settings.web_push_vapid_private_key,
        settings.web_push_vapid_subject,
    )


def _reminders_available_keys() -> VapidKeys | None:
    """VAPID keys when both Web Push and the scheduled runner secret are configured."""
    if not settings.cron_secret:
        return None
    return _vapid_keys()


class NotificationPreferencesUpdate(BaseModel):
    """Partial update: omitted fields keep their stored value."""

    workout_reminders_enabled: bool | None = None
    workout_reminder_time: time | None = None
    time_zone: str | None = None

    @field_validator("workout_reminder_time")
    @classmethod
    def _minute_precision(cls, value: time | None) -> time | None:
        return None if value is None else validate_reminder_time(value)

    @field_validator("time_zone")
    @classmethod
    def _known_time_zone(cls, value: str | None) -> str | None:
        return None if value is None else validate_time_zone(value)


class PushSubscriptionKeys(BaseModel):
    p256dh: str = Field(min_length=80, max_length=100)
    auth: str = Field(min_length=16, max_length=32)


class PushSubscriptionRegistration(BaseModel):
    """The browser's ``PushSubscription.toJSON()``, plus its current time zone."""

    endpoint: str = Field(min_length=9, max_length=2048)
    keys: PushSubscriptionKeys
    time_zone: str | None = None

    @field_validator("endpoint")
    @classmethod
    def _known_push_service(cls, value: str) -> str:
        if not is_allowed_push_endpoint(value):
            raise ValueError("endpoint must belong to a supported browser push service.")
        return value

    @field_validator("time_zone")
    @classmethod
    def _known_time_zone(cls, value: str | None) -> str | None:
        return None if value is None else validate_time_zone(value)


def _notification_preferences_payload(
    preferences: NotificationPreferences, *, push_subscription_count: int
) -> dict[str, object]:
    keys = _reminders_available_keys()
    return {
        "workout_reminders_enabled": preferences.workout_reminders_enabled,
        "workout_reminder_time": preferences.workout_reminder_time.strftime("%H:%M"),
        "time_zone": preferences.time_zone,
        "push_available": keys is not None,
        # Public by design: browsers need it to subscribe. The private key never leaves here.
        "vapid_public_key": keys.public_key if keys is not None else None,
        "push_subscription_count": push_subscription_count,
    }


async def _notifications_call[T](operation: Awaitable[T]) -> T:
    try:
        return await operation
    except NotificationsRepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    # PostgRESTAPIError propagates to the centralized handler.
    except httpx.HTTPError as exc:
        logger.warning("notifications storage unavailable error_type=%s", type(exc).__name__)
        raise HTTPException(
            status_code=503, detail="Notification settings are temporarily unavailable."
        ) from exc


@app.get("/api/notifications/preferences")
async def get_notification_preferences(
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    preferences, count = await _notifications_call(
        asyncio.gather(
            notifications_repo.get_preferences(user_context.user_id),
            notifications_repo.count_push_subscriptions(user_context.user_id),
        )
    )
    return _notification_preferences_payload(preferences, push_subscription_count=count)


async def _enable_workout_reminders(
    user_id: str, fields: dict[str, object]
) -> NotificationPreferences:
    status, saved = await _notifications_call(notifications_repo.enable_reminders(user_id, fields))
    if status == "no_subscription":
        raise HTTPException(
            status_code=409,
            detail="Allow notifications in this browser before turning on workout reminders.",
        )
    if status == "missing_zone":
        raise HTTPException(
            status_code=422, detail="time_zone is required to turn on workout reminders."
        )
    if saved is None:
        raise RuntimeError("Reminder opt-in returned no preferences.")
    return saved


@app.put("/api/notifications/preferences")
async def update_notification_preferences(
    payload: NotificationPreferencesUpdate,
    user_context: UserContext = Depends(require_scope("profile:write")),
) -> Mapping[str, object]:
    user_id = user_context.user_id
    current, count = await _notifications_call(
        asyncio.gather(
            notifications_repo.get_preferences(user_id),
            notifications_repo.count_push_subscriptions(user_id),
        )
    )
    fields = payload.model_dump(mode="json", exclude_none=True)
    if payload.workout_reminders_enabled:
        if _reminders_available_keys() is None:
            raise HTTPException(
                status_code=503, detail="Workout reminders are not available right now."
            )
        time_zone = payload.time_zone or current.time_zone
        if time_zone is None:
            raise HTTPException(
                status_code=422, detail="time_zone is required to turn on workout reminders."
            )
        if count == 0:
            # Reminders are delivered to a registered browser, so there must be one. The
            # settings UI registers the browser first; any other caller gets told to.
            raise HTTPException(
                status_code=409,
                detail="Allow notifications in this browser before turning on workout reminders.",
            )
    if fields:
        await _notifications_call(notifications_repo.ensure_athlete_profile(user_id))
    if payload.workout_reminders_enabled:
        updated = await _enable_workout_reminders(user_id, fields)
    elif fields:
        updated = await _notifications_call(notifications_repo.upsert_preferences(user_id, fields))
    else:
        updated = current
    logger.info(
        "notification preferences updated user_id=%s reminders_enabled=%s",
        user_id,
        updated.workout_reminders_enabled,
    )
    return _notification_preferences_payload(updated, push_subscription_count=count)


@app.post("/api/notifications/push-subscriptions")
async def register_push_subscription(
    payload: PushSubscriptionRegistration,
    user_context: UserContext = Depends(require_scope("profile:write")),
    _: UserContext = Depends(require_scope("plans:read")),
) -> Mapping[str, object]:
    user_id = user_context.user_id
    try:
        validate_receiver_keys(payload.keys.p256dh, payload.keys.auth)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid push subscription keys.") from exc
    await _notifications_call(notifications_repo.ensure_athlete_profile(user_id))
    await _notifications_call(
        notifications_repo.upsert_push_subscription(
            user_id, payload.endpoint, payload.keys.p256dh, payload.keys.auth
        )
    )
    if payload.time_zone is not None:
        # The browser registering now is the athlete's best current clock; keep it fresh.
        await _notifications_call(
            notifications_repo.upsert_preferences(user_id, {"time_zone": payload.time_zone})
        )
    logger.info("push subscription registered user_id=%s", user_id)
    return {"registered": True}


@app.api_route("/api/notifications/workout-reminders/run", methods=["GET", "POST"])
async def run_scheduled_workout_reminders(
    authorization: str | None = Header(default=None),
) -> Mapping[str, object]:
    """Called by the Vercel schedule in vercel.json; see docs/workout-reminders.md."""
    secret = settings.cron_secret
    if not secret:
        # No secret means no way to authenticate the scheduler, so do nothing. 200 keeps an
        # unconfigured deployment from raising a Sentry issue on every scheduled run.
        logger.warning("workout reminders skipped: CRON_SECRET is not configured")
        return {"status": "disabled"}
    presented = (authorization or "").encode()
    if not hmac.compare_digest(presented, f"Bearer {secret}".encode()):
        raise HTTPException(status_code=401, detail="Unauthorized")
    keys = _vapid_keys()
    if keys is None:
        logger.warning("workout reminders skipped: Web Push VAPID keys are not configured")
        return {"status": "disabled"}
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
        summary = await _notifications_call(
            run_workout_reminders(
                notifications_repo, keys=keys, client=client, now=datetime.now(UTC)
            )
        )
    result = asdict(summary)
    logger.info("workout reminders run %s", result)
    return {"status": "ok", **result}


# ── Chat ──────────────────────────────────────────────────────


@app.get("/api/chat/thread")
async def get_chat_thread(
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    try:
        bootstrap = await chat_service.bootstrap_thread(user_context.user_id)
    except ChatUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return bootstrap.model_dump(mode="json")


@app.post("/api/chat/messages")
async def persist_chat_message(
    payload: ChatPersistRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    try:
        message = await chat_service.persist_message(
            user_context.user_id,
            role=payload.role,
            parts=payload.parts,
            metadata=payload.metadata,
            attachments=payload.attachments,
            message_id=str(payload.id) if payload.id is not None else None,
        )
    except ChatUnavailableError as exc:
        logger.exception("chat unavailable user_id=%s", user_context.user_id)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RepositoryNotConfiguredError as exc:
        logger.exception("repository not configured")
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    logger.info(
        "chat message saved user_id=%s role=%s message_id=%s parts=%d attachments=%d",
        user_context.user_id,
        payload.role,
        message.id,
        len(payload.parts),
        len(payload.attachments),
    )
    return message.model_dump(mode="json")


@app.get("/api/chat/messages")
async def list_chat_messages(
    limit: int = 50,
    before: str | None = None,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    if limit < 1 or limit > MAX_CHAT_MESSAGE_PAGE_SIZE:
        raise HTTPException(
            status_code=422,
            detail=f"limit must be between 1 and {MAX_CHAT_MESSAGE_PAGE_SIZE}",
        )
    try:
        page = await chat_service.list_messages(user_context.user_id, limit=limit, before=before)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPError as exc:  # PostgREST → centralized _handle_postgrest_error
        logger.exception("chat messages list failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Chat session service unavailable") from exc
    return page.model_dump(mode="json")


# Legacy compaction provenance (#687) needs the athlete's messages from ONE snapshot to
# judge whether a text is unique, which cursor pages read at different moments cannot give.
@app.get("/api/chat/messages/user-snapshot")
async def get_chat_user_message_snapshot(
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    try:
        snapshot = await chat_service.user_message_snapshot(user_context.user_id)
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPError as exc:  # PostgREST → centralized _handle_postgrest_error
        logger.exception("chat user message snapshot failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Chat session service unavailable") from exc
    if not snapshot.complete:
        logger.info("chat user message snapshot incomplete user_id=%s", user_context.user_id)
    return snapshot.model_dump(mode="json")


@app.post("/api/engine/search-chat-history")
async def search_chat_history(
    payload: ChatHistorySearchRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    """Read-only, parameterized search over the authenticated athlete's own chat history (#637)."""
    try:
        result = await chat_service.search_messages(user_context.user_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPError as exc:  # PostgREST → centralized _handle_postgrest_error
        logger.exception("chat history search failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Chat history search unavailable") from exc
    logger.debug(
        "chat history search user_id=%s persona=%s returned=%d has_more=%s scan_truncated=%s",
        user_context.user_id,
        result.persona,
        result.returned_count,
        result.has_more,
        result.scan_truncated,
    )
    return result.model_dump(mode="json")


@app.get("/api/chat/model-state")
async def get_chat_model_state(
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    try:
        state = await chat_service.get_model_state(user_context.user_id)
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPError as exc:  # PostgREST → centralized _handle_postgrest_error
        logger.exception("chat model state get failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Chat session service unavailable") from exc
    return state.model_dump(mode="json")


@app.put("/api/chat/model-state")
async def replace_chat_model_state(
    payload: ChatModelStateReplaceRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    return await _run_chat_model_state_operation(
        lambda: chat_service.replace_model_state(user_context.user_id, payload),
        failure_log_message="chat model state replace failed error_type=%s",
    )


@app.get("/api/chat/model-state/lease")
async def get_chat_turn_lease_status(
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    try:
        status = await chat_service.get_turn_lease_status(user_context.user_id)
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPError as exc:  # PostgREST → centralized _handle_postgrest_error
        logger.exception("chat lease status get failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Chat session service unavailable") from exc
    return status.model_dump(mode="json")


@app.post("/api/chat/model-state/lease")
async def acquire_chat_turn_lease(
    payload: ChatTurnLeaseRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    return await _run_chat_model_state_operation(
        lambda: chat_service.acquire_turn_lease(
            user_context.user_id, payload.lease_id, ttl_seconds=payload.ttl_seconds
        ),
        failure_log_message="chat lease acquire failed error_type=%s",
    )


@app.patch("/api/chat/model-state/lease")
async def renew_chat_turn_lease(
    payload: ChatTurnLeaseRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    return await _run_chat_model_state_operation(
        lambda: chat_service.renew_turn_lease(
            user_context.user_id, payload.lease_id, ttl_seconds=payload.ttl_seconds
        ),
        failure_log_message="chat lease renew failed error_type=%s",
    )


@app.delete("/api/chat/model-state/lease")
async def release_chat_turn_lease(
    payload: ChatTurnLeaseReleaseRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    return await _run_chat_model_state_operation(
        lambda: chat_service.release_turn_lease(user_context.user_id, payload.lease_id),
        failure_log_message="chat lease release failed error_type=%s",
    )


_ALLOWED_UPLOAD_TYPES: frozenset[str] = frozenset(
    {
        # Images — sent to the model as input_image via the Responses API
        "image/gif",
        "image/jpeg",
        "image/png",
        "image/webp",
        # Activity files — parsed server-side or described as text for the coach
        "application/gpx+xml",
        "application/vnd.garmin.fit",
        "application/vnd.garmin.tcx+xml",
        # Zip archives — unpacked server-side; contained activities/images are processed
        # and everything else is discarded (see /api/engine/process-uploaded-zip).
        "application/zip",
        "application/x-zip-compressed",
    }
)


def _check_upload_content_type(content_type: str) -> None:
    if content_type not in _ALLOWED_UPLOAD_TYPES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Uploading {content_type} files is not supported. "
                "Supported types: images (GIF, JPEG, PNG, WebP), "
                "activity files (.gpx, .fit, .tcx), and .zip archives of those."
            ),
        )


@app.post("/api/chat/attachments/presign")
async def presign_chat_upload(
    payload: PresignUploadRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    _check_upload_content_type(payload.content_type)
    try:
        upload_intent = r2_service.create_upload_intent(
            user_id=user_context.user_id, request=payload
        )
    except Exception as exc:
        logger.exception("chat presign failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Storage service unavailable") from exc
    logger.info(
        "chat attachment upload intent issued user_id=%s content_type=%s",
        user_context.user_id,
        payload.content_type,
    )
    return upload_intent.model_dump(mode="json")


@app.post("/api/chat/attachments/upload")
async def upload_chat_attachment(
    object_key: str = Form(...),
    file: UploadFile = File(...),
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    """Upload a file directly to R2 storage via backend proxy."""
    expected_prefix = f"users/{user_context.user_id}/"
    if not object_key.startswith(expected_prefix):
        raise HTTPException(
            status_code=403, detail="object_key does not belong to authenticated user"
        )
    upload_result = await r2_service.upload_file(
        user_id=user_context.user_id,
        object_key=object_key,
        body=await file.read(),
        content_type=file.content_type or "application/octet-stream",
    )
    logger.info(
        "chat attachment uploaded user_id=%s content_type=%s object_key_suffix=...%s",
        user_context.user_id,
        file.content_type,
        object_key[-12:],
    )
    return upload_result.model_dump(mode="json")


# Guards the calendar endpoint against unbounded scans; the UI window is
# ~15 weeks (42 days back + 8 weeks ahead), so this leaves generous headroom.
_CALENDAR_MAX_RANGE_DAYS = 200


def _scope_planned_workouts_to_active_plan(
    planned: list[PlanWorkout],
    active_plan_id: str | None,
    today: date,
) -> list[PlanWorkout]:
    """Drop stale future scheduled workouts belonging to superseded plans.

    Enforces the "one active plan is the source of truth" invariant at read
    time so the calendar no longer depends solely on the generate-time
    ``delete_future_scheduled_workouts`` cleanup side-effect (issue #315). The
    exclusion predicate is the exact read-time mirror of that cleanup primitive:
    a workout is dropped only when it is *future* (``workout_date >= today``),
    ``status == 'scheduled'``, unmatched (``actual_activity_id is None``), and
    owned by a *non-active* plan.

    Every other row is explicitly retained — active-plan rows of any status, and
    any non-active-plan rows that are past-dated, completed/skipped/modified, or
    matched — so historical and past-dated "unconfirmed" (still-scheduled)
    workouts from superseded plans remain visible.

    When there is no active plan (``active_plan_id is None``) the exclusion is
    skipped entirely and the planned list is returned unchanged, so we never
    hide legitimate rows for an athlete who has no active plan.
    """
    if active_plan_id is None:
        return planned
    return [
        workout
        for workout in planned
        if not (
            workout.plan_id != active_plan_id
            and workout.status == "scheduled"
            and workout.actual_activity_id is None
            and workout.workout_date >= today
        )
    ]


@app.get("/api/calendar")
async def get_calendar(
    start: date,
    end: date,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    """Planned workouts and recorded activities for the agenda/calendar view."""
    if start > end:
        raise HTTPException(status_code=400, detail="start must be on or before end")
    if (end - start).days > _CALENDAR_MAX_RANGE_DAYS:
        raise HTTPException(
            status_code=400,
            detail=f"date range too large; maximum is {_CALENDAR_MAX_RANGE_DAYS} days",
        )

    today = datetime.now(UTC).date()
    planned, activities, active_plan = await asyncio.gather(
        repo.list_plan_workouts_between(user_context.user_id, start=start, end=end),
        repo.list_activities_between(user_context.user_id, start=start, end=end),
        repo.get_active_plan(user_context.user_id),
    )
    # Scope planned reads to the active plan so superseded plans with lingering
    # future scheduled rows never double-show alongside the active timeline.
    planned = _scope_planned_workouts_to_active_plan(
        planned, active_plan.id if active_plan else None, today
    )
    logger.debug(
        "calendar user_id=%s start=%s end=%s planned=%d activities=%d",
        user_context.user_id,
        start,
        end,
        len(planned),
        len(activities),
    )
    # Map each active-plan week to its fueling focus (issue #53) so the calendar can
    # show a per-week nutrition line. Focus lives on the plan's phases jsonb, not on
    # the workout rows, and only applies to workouts belonging to the active plan.
    focus_by_week = _nutrition_focus_by_week(active_plan)
    active_plan_id = active_plan.id if active_plan else None
    planned_payload: list[dict[str, object]] = []
    for workout in planned:
        dumped = workout.model_dump(mode="json")
        if workout.plan_id == active_plan_id:
            dumped["nutrition_focus"] = focus_by_week.get(workout.week_number, "")
        planned_payload.append(dumped)

    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "active_plan_id": active_plan_id,
        "planned_workouts": planned_payload,
        # The calendar never shows per-lap/per-set detail; keep a 200-day range bounded.
        "activities": [
            _without_fit_structure(activity.model_dump(mode="json")) for activity in activities
        ],
    }


# Per-activity FIT laps/sets are capped (MAX_SERIALIZED_FIT_LAPS/SETS) but can still reach
# ~180 KB, so a response carrying many activities (a 100-row list read, a 20-member zip)
# could exceed Vercel's 4.5 MB response limit and flood the coach's context. Such responses
# keep that detail only for the first few activities carrying it; counts and the scalar
# interval summary stay in `activity_summary` for every row (#623).
_MAX_ACTIVITIES_WITH_FIT_STRUCTURE = 3
_FIT_STRUCTURE_DETAIL_KEYS = ("laps", "sets")
_FIT_STRUCTURE_NOTE = (
    f"Per-lap and per-set detail is included only for the first "
    f"{_MAX_ACTIVITIES_WITH_FIT_STRUCTURE} activities that carry it; activities marked "
    "fit_structure_omitted keep lap/set counts and the interval summary in "
    "activity_summary.session. Filtering get_recent_activities by sport can help when newer "
    "activities are from other sports, but neither sport nor limit can target a specific "
    "older activity."
)


def _without_fit_structure(dumped: dict[str, object]) -> dict[str, object]:
    """Drop bulky FIT lap/set arrays from a serialized activity, marking what was omitted.

    The marker sits beside ``raw_extraction`` so the stored evidence shape is not mixed
    with response-only metadata.
    """
    raw_extraction = dumped.get("raw_extraction")
    if not isinstance(raw_extraction, dict):
        return dumped
    omitted = [key for key in _FIT_STRUCTURE_DETAIL_KEYS if key in raw_extraction]
    if not omitted:
        return dumped
    trimmed = {
        key: value for key, value in raw_extraction.items() if key not in _FIT_STRUCTURE_DETAIL_KEYS
    }
    return {**dumped, "raw_extraction": trimmed, "fit_structure_omitted": omitted}


def _bound_fit_structure(activities: list[dict[str, object]]) -> list[dict[str, object]]:
    """Keep FIT lap/set detail on the first few activities carrying it; trim the rest."""
    detailed = 0
    bounded: list[dict[str, object]] = []
    for dumped in activities:
        if detailed < _MAX_ACTIVITIES_WITH_FIT_STRUCTURE:
            raw_extraction = dumped.get("raw_extraction")
            if isinstance(raw_extraction, dict) and any(
                key in raw_extraction for key in _FIT_STRUCTURE_DETAIL_KEYS
            ):
                detailed += 1
            bounded.append(dumped)
        else:
            bounded.append(_without_fit_structure(dumped))
    return bounded


def _bound_zip_fit_structure(processed: list[dict[str, object]]) -> bool:
    """Apply the FIT detail bound to a zip's saved activities in place; True if any trimmed."""
    positions = [
        index
        for index, entry in enumerate(processed)
        if entry.get("kind") == "activity" and isinstance(entry.get("activity"), dict)
    ]
    originals = [cast(dict[str, object], processed[index]["activity"]) for index in positions]
    bounded = _bound_fit_structure(originals)
    for index, dumped in zip(positions, bounded, strict=True):
        processed[index] = {**processed[index], "activity": dumped}
    return any("fit_structure_omitted" in dumped for dumped in bounded)


def _nutrition_focus_by_week(plan: TrainingPlan | None) -> dict[int, str]:
    """Build a ``week_number → nutrition_focus`` map from a plan's phases jsonb."""
    if plan is None:
        return {}
    mapping: dict[int, str] = {}
    for phase in plan.phases:
        focus = str(phase.get("nutrition_focus", "") or "")
        if not focus:
            continue
        try:
            start_week = int(phase["start_week"])
            end_week = int(phase["end_week"])
        except (KeyError, TypeError, ValueError):
            continue
        for week in range(start_week, end_week + 1):
            mapping[week] = focus
    return mapping


# ── Engine endpoints ──────────────────────────────────────────


class CalculateZonesRequest(BaseModel):
    sport: str
    ftp_watts: int | None = None
    lt1_power_watts: int | None = None
    lt2_pace_sec_km: int | None = None
    lt1_pace_sec_km: int | None = None
    max_hr: int | None = None
    lt2_hr: int | None = None
    lt1_hr: int | None = None


@app.post("/api/engine/calculate-zones")
async def calculate_zones(
    payload: CalculateZonesRequest,
    _: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    from backend.engine.zones import compute_zones

    logger.info("calculate zones sport=%s", payload.sport)
    zones = compute_zones(
        payload.sport,
        ftp_watts=payload.ftp_watts,
        lt1_power_watts=payload.lt1_power_watts,
        lt2_pace_sec_km=payload.lt2_pace_sec_km,
        lt1_pace_sec_km=payload.lt1_pace_sec_km,
        max_hr=payload.max_hr,
        lt2_hr=payload.lt2_hr,
        lt1_hr=payload.lt1_hr,
    )
    return {"zones": [z.to_dict() for z in zones]}


class ComputeTSSRequest(BaseModel):
    duration_seconds: int
    sport: str = "general"
    normalized_power: int | None = None
    ftp: int | None = None
    avg_pace_sec_km: int | None = None
    threshold_pace_sec_km: int | None = None
    avg_hr: int | None = None
    resting_hr: int | None = None
    max_hr: int | None = None
    biological_sex: str = "not_specified"
    rpe: int | None = None


@app.post("/api/engine/compute-tss")
async def compute_tss_endpoint(
    payload: ComputeTSSRequest,
    _: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    from backend.engine.tss import compute_tss

    if payload.normalized_power:
        method = "power"
    elif payload.avg_pace_sec_km:
        method = "pace"
    elif payload.avg_hr:
        method = "hr"
    else:
        method = "rpe"
    logger.debug(
        "compute tss sport=%s method=%s duration_s=%d",
        payload.sport,
        method,
        payload.duration_seconds,
    )
    tss = compute_tss(
        payload.duration_seconds,
        sport=payload.sport,
        normalized_power=payload.normalized_power,
        ftp=payload.ftp,
        avg_pace_sec_km=payload.avg_pace_sec_km,
        threshold_pace_sec_km=payload.threshold_pace_sec_km,
        avg_hr=payload.avg_hr,
        resting_hr=payload.resting_hr,
        max_hr=payload.max_hr,
        biological_sex=payload.biological_sex,
        rpe=payload.rpe,
    )
    return {"tss": round(tss, 1)}


class MaxEffortInput(BaseModel):
    duration_seconds: int
    # The ceiling also keeps non-finite and overflowing values out of the fit arithmetic.
    power_watts: float = Field(gt=0, le=3000)


class EstimateThresholdsRequest(BaseModel):
    sport: str
    # Running
    race_time_seconds: int | None = None
    race_distance_meters: int | None = None
    # Cycling
    test_power_watts: int | None = None
    test_duration_minutes: int | None = None
    efforts: list[MaxEffortInput] | None = None


@app.post("/api/engine/estimate-thresholds")
async def estimate_thresholds_endpoint(
    payload: EstimateThresholdsRequest,
    _: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    """Estimate thresholds from a critical power fit, a race result or a single cycling test."""
    from backend.engine.critical_power import MaxEffort, fit_critical_power
    from backend.engine.thresholds import estimate_cycling_thresholds, estimate_running_thresholds

    logger.info("estimate thresholds sport=%s", payload.sport)
    # Several efforts beat a single test. A failed fit is reported, not replaced by the
    # single-test path, so the coach can tell the athlete why those efforts did not work.
    if payload.sport == "cycling" and payload.efforts:
        try:
            fit = fit_critical_power(
                [
                    MaxEffort(effort.duration_seconds, effort.power_watts)
                    for effort in payload.efforts
                ]
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"sport": "cycling", **asdict(fit)}

    if payload.sport == "running" and payload.race_time_seconds:
        result = estimate_running_thresholds(
            payload.race_time_seconds,
            payload.race_distance_meters or 5000,
        )
        return {
            "sport": "running",
            "vdot": result.vdot,
            "lt2_pace_sec_km": result.lt2_pace_sec_km,
            "lt1_pace_sec_km": result.lt1_pace_sec_km,
            "easy_pace_sec_km": result.easy_pace_sec_km,
        }

    if payload.sport == "cycling" and payload.test_power_watts and payload.test_duration_minutes:
        result = estimate_cycling_thresholds(
            payload.test_power_watts,
            payload.test_duration_minutes,
        )
        return {
            "sport": "cycling",
            "ftp_watts": result.ftp_watts,
            "lt1_watts": result.lt1_watts,
        }

    raise HTTPException(status_code=400, detail="Insufficient data for threshold estimation.")


_BANISTER_MAX_REPO_LOOKBACK_DAYS = 365
_BANISTER_LOOKBACK_TAU_MULTIPLIER = 4


class BanisterDailyLoadInput(BaseModel):
    load_date: date
    tss: float = Field(ge=0, le=MAX_DAILY_TSS)


class ModelBanisterRequest(BaseModel):
    daily_loads: list[BanisterDailyLoadInput] | None = None
    planned_loads: list[BanisterDailyLoadInput] | None = None
    as_of_date: date | None = None
    sport: str | None = None
    tau_fitness_days: float | None = Field(
        default=None, ge=MIN_TAU_FITNESS_DAYS, le=MAX_TAU_FITNESS_DAYS
    )
    tau_fatigue_days: float | None = Field(
        default=None, ge=MIN_TAU_FATIGUE_DAYS, le=MAX_TAU_FATIGUE_DAYS
    )
    k_fitness: float | None = Field(default=None, gt=0, le=MAX_K_FITNESS)
    k_fatigue: float | None = Field(default=None, gt=0, le=MAX_K_FATIGUE)
    baseline_performance: float | None = None
    projection_days: int | None = Field(default=None, ge=0, le=MAX_PROJECTION_DAYS)


def _resolve_banister_params(payload: ModelBanisterRequest) -> BanisterParams:
    return BanisterParams(
        tau_fitness_days=(
            payload.tau_fitness_days
            if payload.tau_fitness_days is not None
            else DEFAULT_TAU_FITNESS_DAYS
        ),
        tau_fatigue_days=(
            payload.tau_fatigue_days
            if payload.tau_fatigue_days is not None
            else DEFAULT_TAU_FATIGUE_DAYS
        ),
        k_fitness=payload.k_fitness if payload.k_fitness is not None else DEFAULT_K_FITNESS,
        k_fatigue=payload.k_fatigue if payload.k_fatigue is not None else DEFAULT_K_FATIGUE,
        baseline_performance=(
            payload.baseline_performance
            if payload.baseline_performance is not None
            else DEFAULT_BASELINE_PERFORMANCE
        ),
    )


async def _resolve_banister_loads(
    payload: ModelBanisterRequest,
    user_id: str,
    params: BanisterParams,
) -> tuple[list[DailyLoad], date | None]:
    if payload.daily_loads is not None:
        return [
            DailyLoad(item.load_date, item.tss) for item in payload.daily_loads
        ], payload.as_of_date

    as_of = payload.as_of_date or date.today()
    lookback_days = min(
        _BANISTER_MAX_REPO_LOOKBACK_DAYS,
        round(params.tau_fitness_days * _BANISTER_LOOKBACK_TAU_MULTIPLIER),
    )
    if lookback_days > (as_of - date.min).days:
        raise HTTPException(
            status_code=422,
            detail=f"as_of_date is too early for the {lookback_days}-day training load lookback.",
        )
    since = as_of - timedelta(days=lookback_days)
    sport = normalize_sport(payload.sport)
    try:
        daily_tss = await repo.get_daily_activity_tss(
            user_id, since=since, through=as_of, sport=sport
        )
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPError as exc:  # PostgREST errors use the centralized SQLSTATE handler.
        logger.exception("banister load input read unavailable user_id=%s", user_id)
        raise HTTPException(status_code=503, detail="Unable to read training load inputs.") from exc

    if not daily_tss:
        raise HTTPException(
            status_code=422,
            detail="No recorded training load found in the lookback window to model Banister "
            "performance.",
        )
    return [DailyLoad(load_date=day, tss=tss) for day, tss in daily_tss.items()], as_of


@app.post("/api/engine/model-banister")
async def model_banister_endpoint(
    payload: ModelBanisterRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    """Model fitness, fatigue, performance and taper timing with the Banister recurrence."""
    params = _resolve_banister_params(payload)
    try:
        params.validate()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    projection_days = (
        payload.projection_days if payload.projection_days is not None else DEFAULT_PROJECTION_DAYS
    )
    loads, as_of = await _resolve_banister_loads(payload, user_context.user_id, params)
    planned = [DailyLoad(item.load_date, item.tss) for item in (payload.planned_loads or ())]
    try:
        analysis = model_banister(
            loads,
            as_of,
            params,
            planned_loads=planned,
            projection_days=projection_days,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return analysis.to_dict()


class PowerSegmentInput(BaseModel):
    duration_seconds: float = Field(gt=0)
    power_watts: float = Field(ge=0, le=3000)
    label: str | None = None


class AnalyzeWPrimeBalanceRequest(BaseModel):
    # Wider request ceilings than the engine's physiological plausibility bounds so values
    # outside realistic CP/W' ranges get the engine's athlete-readable 422 message.
    cp_watts: float = Field(gt=0, le=3000)
    w_prime_joules: float = Field(gt=0, le=200_000)
    segments: list[PowerSegmentInput] | None = None
    power_stream: list[float] | None = None
    sample_interval_seconds: float | None = Field(default=None, gt=0, le=60)


@app.post("/api/engine/analyze-w-prime-balance")
async def analyze_w_prime_balance_endpoint(
    payload: AnalyzeWPrimeBalanceRequest,
    _: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    """Simulate Skiba W' balance over workout segments or a uniformly sampled power stream."""
    from backend.engine.w_prime_balance import (
        DEFAULT_SAMPLE_INTERVAL_SECONDS,
        PowerSegment,
        compute_w_prime_stream,
        simulate_w_prime_segments,
    )

    has_segments = bool(payload.segments)
    has_stream = bool(payload.power_stream)
    if has_segments == has_stream:
        raise HTTPException(
            status_code=422,
            detail="Provide either non-empty segments or power_stream, not both.",
        )

    logger.info(
        "analyze w_prime_balance mode=%s cp_watts=%s",
        "segments" if has_segments else "stream",
        payload.cp_watts,
    )
    try:
        if payload.segments:
            simulation = simulate_w_prime_segments(
                [
                    PowerSegment(
                        duration_seconds=segment.duration_seconds,
                        power_watts=segment.power_watts,
                        label=segment.label,
                    )
                    for segment in payload.segments
                ],
                payload.cp_watts,
                payload.w_prime_joules,
            )
            return simulation.to_dict()

        interval = (
            DEFAULT_SAMPLE_INTERVAL_SECONDS
            if payload.sample_interval_seconds is None
            else payload.sample_interval_seconds
        )
        analysis = compute_w_prime_stream(
            payload.power_stream or [],
            payload.cp_watts,
            payload.w_prime_joules,
            sample_interval_seconds=interval,
        )
        return analysis.to_dict()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


_HRV_LOOKBACK_BUFFER_DAYS = 7
_HRV_LIMIT_BUFFER_DAYS = 14


class HrvReadingInput(BaseModel):
    log_date: date
    # Ceiling matches backend.engine.hrv_baseline.MAX_RMSSD_MS and rejects non-finite values.
    rmssd_ms: float = Field(gt=0, le=MAX_RMSSD_MS)


class AnalyzeHrvBaselineRequest(BaseModel):
    readings: list[HrvReadingInput] | None = None
    as_of_date: date | None = None
    baseline_window_days: int | None = Field(
        default=None, ge=MIN_BASELINE_WINDOW_DAYS, le=MAX_BASELINE_WINDOW_DAYS
    )
    rolling_window_days: int | None = Field(
        default=None, ge=MIN_ROLLING_WINDOW_DAYS, le=MAX_ROLLING_WINDOW_DAYS
    )


@app.post("/api/engine/analyze-hrv-baseline")
async def analyze_hrv_baseline_endpoint(
    payload: AnalyzeHrvBaselineRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    """Compute personal ln(RMSSD) baseline z-scores, SWC bounds, and time-aware EWMAs."""
    baseline_days = payload.baseline_window_days or DEFAULT_BASELINE_WINDOW_DAYS
    rolling_days = payload.rolling_window_days or DEFAULT_ROLLING_WINDOW_DAYS

    if payload.readings:
        readings = [HrvReading(item.log_date, item.rmssd_ms) for item in payload.readings]
    else:
        limit = baseline_days + rolling_days + _HRV_LIMIT_BUFFER_DAYS
        # Bound both ends only when the caller targets an explicit historical as_of_date;
        # when omitted, limiting valid HRV rows without a today-based floor preserves the full
        # baseline window even after a multi-week logging gap or for UTC+ local dates.
        since = (
            payload.as_of_date
            - timedelta(days=baseline_days + rolling_days + _HRV_LOOKBACK_BUFFER_DAYS)
            if payload.as_of_date is not None
            else None
        )
        logs = await repo.list_recovery_logs(
            user_context.user_id,
            since=since,
            through=payload.as_of_date,
            hrv_ms_range=(MIN_RMSSD_MS, MAX_RMSSD_MS),
            limit=limit,
        )
        readings = [HrvReading(log.log_date, log.hrv_ms) for log in logs if log.hrv_ms is not None]

    if not readings:
        raise HTTPException(
            status_code=422,
            detail=(
                "No HRV readings found to analyze. Log daily RMSSD values or provide "
                "readings directly."
            ),
        )

    config = HrvBaselineConfig(
        as_of_date=payload.as_of_date,
        baseline_window_days=baseline_days,
        rolling_window_days=rolling_days,
    )
    try:
        analysis = analyze_hrv_baseline(readings, config)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return analysis.to_dict()


class HalfSummaryInput(BaseModel):
    avg_power_watts: float = Field(gt=0, le=2000)
    avg_hr_bpm: float = Field(ge=30, le=240)


class PowerHrSegmentInput(BaseModel):
    duration_seconds: float = Field(gt=0, le=86400)
    avg_power_watts: float = Field(gt=0, le=2000)
    avg_hr_bpm: float = Field(ge=30, le=240)


class DecouplingSessionInput(BaseModel):
    avg_power_watts: float = Field(gt=0, le=2000)
    decoupling_pct: float = Field(gt=-100, le=500)
    duration_seconds: float = Field(gt=0, le=86400)


class AnalyzeAerobicDecouplingRequest(BaseModel):
    first_half: HalfSummaryInput | None = None
    second_half: HalfSummaryInput | None = None
    total_duration_seconds: float | None = Field(default=None, gt=0, le=86400)
    segments: list[PowerHrSegmentInput] | None = None
    sessions: list[DecouplingSessionInput] | None = None


def _validate_aerobic_decoupling_request(payload: AnalyzeAerobicDecouplingRequest) -> None:
    if (payload.first_half is None) != (payload.second_half is None):
        raise HTTPException(
            status_code=422,
            detail="Provide both first_half and second_half together.",
        )
    has_halves = payload.first_half is not None and payload.second_half is not None
    has_segments = bool(payload.segments)
    has_sessions = bool(payload.sessions)
    if has_halves and has_segments:
        raise HTTPException(
            status_code=422,
            detail="Provide either first_half/second_half or segments, not both.",
        )
    if not (has_halves or has_segments or has_sessions):
        raise HTTPException(
            status_code=422,
            detail="Provide first_half and second_half, segments, or sessions.",
        )


@app.post("/api/engine/analyze-aerobic-decoupling")
async def analyze_aerobic_decoupling_endpoint(
    payload: AnalyzeAerobicDecouplingRequest,
    _: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    """Compute session aerobic decoupling, HR-power slope, and multi-session LT1 estimate."""
    from backend.engine.aerobic_decoupling import (
        DecouplingSession,
        HalfSummary,
        PowerHrSegment,
        analyze_half_decoupling,
        analyze_segment_decoupling,
        estimate_lt1_from_decoupling,
    )

    _validate_aerobic_decoupling_request(payload)

    session_decoupling: dict[str, object] | None = None
    hr_power_regression: dict[str, object] | None = None
    lt1_estimate: dict[str, object] | None = None

    try:
        if payload.first_half is not None and payload.second_half is not None:
            decoupling = analyze_half_decoupling(
                HalfSummary(payload.first_half.avg_power_watts, payload.first_half.avg_hr_bpm),
                HalfSummary(payload.second_half.avg_power_watts, payload.second_half.avg_hr_bpm),
                total_duration_seconds=payload.total_duration_seconds,
            )
            session_decoupling = decoupling.to_dict()
        elif payload.segments:
            segment_analysis = analyze_segment_decoupling(
                [
                    PowerHrSegment(s.duration_seconds, s.avg_power_watts, s.avg_hr_bpm)
                    for s in payload.segments
                ]
            )
            session_decoupling = segment_analysis.session_decoupling.to_dict()
            if segment_analysis.hr_power_regression is not None:
                hr_power_regression = segment_analysis.hr_power_regression.to_dict()

        if payload.sessions:
            lt1 = estimate_lt1_from_decoupling(
                [
                    DecouplingSession(s.avg_power_watts, s.decoupling_pct, s.duration_seconds)
                    for s in payload.sessions
                ]
            )
            lt1_estimate = lt1.to_dict()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {
        "session_decoupling": session_decoupling,
        "hr_power_regression": hr_power_regression,
        "lt1_estimate": lt1_estimate,
    }


class RecalibrateThresholdsRequest(BaseModel):
    pass


class ManualThresholdInput(BaseModel):
    lt1_power_watts: int | None = None
    lt1_pace_sec_per_km: int | None = None
    lt1_hr_bpm: int | None = None
    lt2_power_watts: int | None = None
    lt2_pace_sec_per_km: int | None = None
    lt2_hr_bpm: int | None = None
    css_sec_per_100: int | None = None


class RecalibrationCandidateDecisionRequest(BaseModel):
    candidate_id: str
    decision: Literal["accept_candidate", "keep_current", "manual_threshold"]
    manual_threshold: ManualThresholdInput | None = None


@app.post("/api/engine/recalibrate-thresholds")
async def recalibrate_thresholds_endpoint(
    payload: RecalibrateThresholdsRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    """Re-estimate thresholds from recent athlete-owned performance evidence.

    Persists a candidate only when the evaluation returns status
    "recalibrated"; every other status (insufficient_evidence,
    already_user_confirmed, no_change) is a non-mutating response.
    """
    from backend.services.recalibration import (
        ESTIMABLE_SPORTS,
        RECALIBRATION_LOOKBACK_DAYS,
        evaluate_all,
        recalibration_cadence_gate,
    )

    user_id = user_context.user_id
    since = date.today() - timedelta(days=RECALIBRATION_LOOKBACK_DAYS)

    current_thresholds = await _activity_repo_call(
        repo.get_active_thresholds(user_id),
        detail="Failed to load thresholds.",
        log_message=f"get_active_thresholds failed for user_id={user_id}",
    )
    current_by_sport = {}
    for threshold in current_thresholds:
        current_by_sport.setdefault(threshold.sport, threshold)

    activities_by_sport = {}
    for sport in ESTIMABLE_SPORTS:
        activities_by_sport[sport] = await _activity_repo_call(
            repo.list_activities(user_id, sport=sport, since=since, limit=200),
            detail="Failed to load activities.",
            log_message=f"list_activities failed for user_id={user_id} sport={sport}",
        )

    results = evaluate_all(activities_by_sport, current_by_sport, user_id)
    response_results: list[dict[str, object]] = []
    for result in results:
        if result.status == "recalibrated" and result.candidate is not None:
            candidate_confidence = cast(
                Literal["low", "medium", "high"], result.confidence or "low"
            )
            latest_candidate = await _activity_repo_call(
                repo.get_latest_recalibration_candidate(user_id, result.sport),
                detail="Failed to load recalibration candidate history.",
                log_message=(
                    "get_latest_recalibration_candidate failed for "
                    f"user_id={user_id} sport={result.sport}"
                ),
            )
            next_eligible_date = recalibration_cadence_gate(
                candidate_confidence,
                latest_candidate.generated_at.date() if latest_candidate else None,
            )
            if next_eligible_date is not None:
                logger.info(
                    "threshold recalibration cadence gated user_id=%s sport=%s confidence=%s "
                    "next_eligible_date=%s",
                    user_id,
                    result.sport,
                    result.confidence,
                    next_eligible_date,
                )
                response_results.append(
                    {
                        "sport": result.sport,
                        "status": "cadence_gated",
                        "confidence": result.confidence,
                        "explanation": result.explanation,
                        "evidence_activity_id": result.evidence_activity_id,
                        "next_eligible_date": next_eligible_date.isoformat(),
                    }
                )
                continue

            candidate = await _activity_repo_call(
                repo.create_recalibration_candidate(
                    ThresholdRecalibrationCandidate(
                        user_id=user_id,
                        sport=result.sport,
                        confidence=candidate_confidence,
                        evidence_activity_id=result.evidence_activity_id,
                        evidence_reason=result.evidence_reason,
                        explanation=result.explanation,
                        candidate_threshold=result.candidate,
                    )
                ),
                detail="Failed to queue recalibration candidate.",
                log_message=(
                    f"create_recalibration_candidate failed for user_id={user_id} "
                    f"sport={result.sport}"
                ),
            )
            logger.info(
                "threshold recalibration candidate queued user_id=%s sport=%s confidence=%s "
                "candidate_id=%s",
                user_id,
                result.sport,
                result.confidence,
                candidate.id,
            )
            response_results.append(
                {
                    "sport": result.sport,
                    "status": "candidate_queued",
                    "confidence": result.confidence,
                    "explanation": result.explanation,
                    "evidence_activity_id": result.evidence_activity_id,
                    "candidate_id": candidate.id,
                }
            )
        else:
            logger.info(
                "threshold recalibration skipped user_id=%s sport=%s status=%s",
                user_id,
                result.sport,
                result.status,
            )
            response_results.append(
                {
                    "sport": result.sport,
                    "status": result.status,
                    "confidence": result.confidence,
                    "explanation": result.explanation,
                    "evidence_activity_id": result.evidence_activity_id,
                }
            )

    return {"results": response_results}


def _manual_threshold_from_candidate(
    candidate: ThresholdRecalibrationCandidate,
    manual_threshold: ManualThresholdInput,
    *,
    today: date,
) -> SportThreshold:
    from backend.engine.zones import compute_zones

    updates = manual_threshold.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=400, detail="manual_threshold must include a value.")

    threshold = candidate.candidate_threshold.model_copy(
        update={
            **updates,
            "confidence": "high",
            "effective_from": today,
            "estimation_method": "manual",
            "estimation_source": f"manual_threshold_decision:{candidate.id}",
            "id": None,
            "source": "user",
            "superseded_at": None,
            "user_id": candidate.user_id,
            "sport": candidate.sport,
        }
    )
    threshold.zones = [
        z.to_dict()
        for z in compute_zones(
            threshold.sport,
            ftp_watts=threshold.lt2_power_watts,
            lt1_power_watts=threshold.lt1_power_watts,
            lt2_pace_sec_km=threshold.lt2_pace_sec_per_km,
            lt1_pace_sec_km=threshold.lt1_pace_sec_per_km,
            max_hr=None,
            lt2_hr=threshold.lt2_hr_bpm,
            lt1_hr=threshold.lt1_hr_bpm,
        )
    ]
    return threshold


@app.post("/api/engine/recalibration-candidate-decision")
async def decide_recalibration_candidate(
    payload: RecalibrationCandidateDecisionRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    user_id = user_context.user_id
    candidate = await _activity_repo_call(
        repo.get_recalibration_candidate(user_id, payload.candidate_id),
        detail="Failed to load recalibration candidate.",
        log_message=(
            f"get_recalibration_candidate failed for user_id={user_id} "
            f"candidate_id={payload.candidate_id}"
        ),
    )
    if candidate is None:
        raise HTTPException(status_code=404, detail="Recalibration candidate not found.")
    if candidate.status != "pending":
        raise HTTPException(status_code=409, detail="Recalibration candidate is already decided.")

    threshold: SportThreshold | None = None
    if payload.decision == "accept_candidate":
        threshold = candidate.candidate_threshold.model_copy(
            update={"id": None, "superseded_at": None, "user_id": user_id}
        )
        status = "accepted"
    elif payload.decision == "keep_current":
        status = "kept_current"
    else:
        if payload.manual_threshold is None:
            raise HTTPException(status_code=400, detail="manual_threshold is required.")
        threshold = _manual_threshold_from_candidate(
            candidate,
            payload.manual_threshold,
            today=date.today(),
        )
        status = "manual_entered"

    try:
        decided, saved_threshold = await _activity_repo_call(
            repo.decide_recalibration_candidate(
                user_id=user_id,
                candidate_id=payload.candidate_id,
                status=status,
                threshold=threshold,
            ),
            detail="Failed to apply recalibration candidate decision.",
            log_message=(
                f"decide_recalibration_candidate failed for user_id={user_id} "
                f"candidate_id={payload.candidate_id}"
            ),
        )
    except RecordNotFoundError as exc:
        # We just confirmed status == "pending" above, so a missing row here means
        # a concurrent request already decided this candidate first.
        raise HTTPException(
            status_code=409, detail="Recalibration candidate is already decided."
        ) from exc
    logger.info(
        "threshold recalibration candidate decided user_id=%s candidate_id=%s status=%s",
        user_id,
        payload.candidate_id,
        status,
    )
    return {
        "candidate": decided.model_dump(mode="json"),
        "threshold": saved_threshold.model_dump(mode="json") if saved_threshold else None,
    }


class RecordCyclingFtpRequest(BaseModel):
    ftp_watts: int = Field(strict=True, ge=1, le=1500)
    effective_from: date


@app.post("/api/engine/record-cycling-ftp")
async def record_cycling_ftp_endpoint(
    payload: RecordCyclingFtpRequest,
    user_context: UserContext = Depends(require_user_context),
) -> SportThreshold:
    # This is an athlete-local date. Some browser timezones are already a day ahead of UTC.
    if payload.effective_from > datetime.now(UTC).date() + timedelta(days=1):
        raise HTTPException(status_code=422, detail="FTP effective date must not be in the future.")
    saved = await repo.record_cycling_ftp(
        user_context.user_id, payload.ftp_watts, payload.effective_from
    )
    if saved is None:
        raise HTTPException(
            status_code=409, detail="This FTP predates the active cycling threshold."
        )
    return saved


class RecomputeLoadRequest(BaseModel):
    since: date | None = None
    sport: str | None = None


@app.post("/api/engine/recompute-load")
async def recompute_load_endpoint(
    payload: RecomputeLoadRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    user_id = user_context.user_id
    today = date.today()
    since = payload.since or today
    if since > today:
        raise HTTPException(status_code=422, detail="Load rebuild start must not be in the future.")

    try:
        work = await repo.request_load_rebuild(user_id, payload.sport, since)
        result = await rebuild_load(repo, user_id, work, today, automatic=False)
    except httpx.HTTPError as exc:  # PostgREST errors use the centralized SQLSTATE handler.
        logger.exception("load rebuild unavailable user_id=%s", user_id)
        raise HTTPException(status_code=503, detail="Unable to rebuild training load.") from exc
    if not result.published:
        raise HTTPException(status_code=409, detail="Training load inputs changed; retry rebuild.")
    return result.to_response()


class AnalyzeScreenshotRequest(BaseModel):
    image_url: str


class ProcessUploadedFileRequest(BaseModel):
    content_type: str
    filename: str
    object_key: str
    public_url: str | None = None


@app.post("/api/engine/analyze-screenshot")
async def analyze_screenshot_endpoint(
    payload: AnalyzeScreenshotRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    from backend.services.screenshot import analyze_screenshot

    result = await analyze_screenshot(payload.image_url)
    return {
        "screenshot_type": result.screenshot_type,
        "data": result.data,
        "raw_response": result.raw_response,
        "image_object_key": verified_image_object_key(
            user_context.user_id,
            r2_service.resolve_object_key(object_key="", public_url=payload.image_url),
        ),
    }


ActivityFileFormat = Literal["gpx", "fit", "tcx"]
ActivityUploadSource = Literal["gpx_upload", "fit_upload", "tcx_upload"]


def _resolve_activity_file_format(filename: str, content_type: str) -> ActivityFileFormat:
    suffix = Path(filename).suffix.lower()
    if content_type == "application/gpx+xml" or suffix == ".gpx":
        return "gpx"
    if content_type == "application/vnd.garmin.fit" or suffix == ".fit":
        return "fit"
    if content_type == "application/vnd.garmin.tcx+xml" or suffix == ".tcx":
        return "tcx"
    raise HTTPException(status_code=415, detail="Unsupported activity file type.")


def _activity_source_for_format(file_format: ActivityFileFormat) -> ActivityUploadSource:
    match file_format:
        case "gpx":
            return "gpx_upload"
        case "fit":
            return "fit_upload"
        case "tcx":
            return "tcx_upload"


def _parse_uploaded_activity_file(
    file_format: ActivityFileFormat, file_bytes: bytes
) -> ParsedActivity | ParsedCourse:
    match file_format:
        case "gpx":
            parser = parse_gpx
        case "fit":
            parser = parse_fit
        case "tcx":
            parser = parse_tcx

    with NamedTemporaryFile(suffix=f".{file_format}") as tmp:
        tmp.write(file_bytes)
        tmp.flush()
        return parser(tmp.name)


def _attach_fit_structure_to_raw_extraction(
    raw_extraction: dict[str, object], parsed: ParsedActivity
) -> None:
    """Attach bounded FIT lap, strength set, and interval structure payloads when present.

    Laps and sets are capped at ``MAX_SERIALIZED_FIT_LAPS`` / ``MAX_SERIALIZED_FIT_SETS``
    entries to keep JSONB storage and coach tool responses bounded; total counts and a
    truncation flag are recorded whenever a cap is hit.
    """
    if parsed.laps:
        raw_extraction["laps"] = [lap.to_dict() for lap in parsed.laps[:MAX_SERIALIZED_FIT_LAPS]]
        if len(parsed.laps) > MAX_SERIALIZED_FIT_LAPS:
            raw_extraction["laps_total_count"] = len(parsed.laps)
            raw_extraction["laps_truncated"] = True
    if parsed.sets:
        # Garmin interleaves a `rest` set between working sets; count them apart so the
        # summary never reports rests as sets the athlete lifted.
        rest_sets = sum(1 for fit_set in parsed.sets if fit_set.set_type == "rest")
        raw_extraction["working_set_count"] = len(parsed.sets) - rest_sets
        raw_extraction["rest_set_count"] = rest_sets
        raw_extraction["sets"] = [
            fit_set.to_dict() for fit_set in parsed.sets[:MAX_SERIALIZED_FIT_SETS]
        ]
        if len(parsed.sets) > MAX_SERIALIZED_FIT_SETS:
            raw_extraction["sets_total_count"] = len(parsed.sets)
            raw_extraction["sets_truncated"] = True
    if parsed.interval_summary is not None:
        raw_extraction["interval_summary"] = parsed.interval_summary


_MIN_FIT_RUNNING_PACE_SEC_KM = 60
_MAX_FIT_RUNNING_PACE_SEC_KM = 3600


def _fit_running_pace(parsed: ParsedActivity) -> int | None:
    # Skating and skiing share the running load bucket but not its pace threshold.
    if not supports_running_pace(parsed.declared_sport):
        return None
    duration, distance = parsed.duration_seconds, parsed.distance_meters
    if not duration or distance is None or distance < 1:
        return None
    pace = duration * 1000 / distance
    # Reject corrupt/trivial distances rather than treating them as running efforts.
    if _MIN_FIT_RUNNING_PACE_SEC_KM <= pace <= _MAX_FIT_RUNNING_PACE_SEC_KM:
        return round(pace)
    return None


# The keyword-only arguments keep the two upload call sites explicit.
def _build_uploaded_activity_or_course(  # noqa: PLR0913
    *,
    user_id: str,
    filename: str,
    content_type: str,
    object_key: str,
    public_url: str | None,
    file_bytes: bytes,
) -> Activity | ParsedCourse:
    """Parse an upload into an activity or an unpersisted course."""
    file_format = _resolve_activity_file_format(filename, content_type)
    parsed = _parse_uploaded_activity_file(file_format, file_bytes)
    if isinstance(parsed, ParsedCourse):
        logger.info(
            "course parsed user_id=%s sport=%s distance_m=%.0f gain_m=%.0f",
            user_id,
            parsed.sport,
            parsed.profile.distance_meters,
            parsed.profile.elevation_gain_meters,
        )
        return parsed

    raw_extraction: dict[str, object] = {
        "activity_date_source": (
            "fit_local_timestamp"
            if parsed.utc_offset_seconds is not None and parsed.started_at is not None
            else "utc_fallback"
        ),
        "content_type": content_type,
        "declared_sport": parsed.declared_sport,
        "device_profile_name": parsed.device_profile_name,
        "filename": filename,
        "hrv": parsed.hrv_summary,
        "public_url": public_url,
        "rr_interval_count": len(parsed.rr_intervals_ms or []),
        "sport_confidence": parsed.sport_confidence,
        "sport_source": parsed.sport_source,
        "sub_sport": parsed.sub_sport,
        "utc_offset_seconds": parsed.utc_offset_seconds,
    }
    if parsed.sport_candidates:
        raw_extraction["sport_candidates"] = list(parsed.sport_candidates)
    _attach_fit_structure_to_raw_extraction(raw_extraction, parsed)
    if file_format == "fit":
        raw_extraction["fit_session_count"] = parsed.fit_session_count
        if parsed.normalized_power_source is not None:
            raw_extraction["normalized_power_source"] = parsed.normalized_power_source

    activity = Activity(
        user_id=user_id,
        sport=parsed.sport,
        activity_date=parsed.activity_date,
        started_at=parsed.started_at,
        duration_seconds=parsed.duration_seconds,
        distance_meters=parsed.distance_meters,
        elevation_gain_meters=parsed.elevation_gain_meters,
        avg_hr_bpm=parsed.avg_hr_bpm,
        max_hr_bpm=parsed.max_hr_bpm,
        avg_power_watts=parsed.avg_power_watts,
        normalized_power_watts=parsed.normalized_power_watts,
        avg_pace_sec_per_km=_fit_running_pace(parsed) if file_format == "fit" else None,
        avg_cadence_rpm=parsed.avg_cadence_rpm,
        source=_activity_source_for_format(file_format),
        source_file_key=object_key,
        raw_extraction=raw_extraction,
    )
    activity = activity.model_copy(
        update={"activity_summary": build_activity_summary_from_fields(activity)}
    )
    logger.info(
        "activity parsed user_id=%s sport=%s date=%s distance_m=%.0f",
        user_id,
        parsed.sport,
        parsed.activity_date,
        parsed.distance_meters or 0,
    )
    return activity


@app.post("/api/engine/process-uploaded-file")
async def process_uploaded_file_endpoint(
    payload: ProcessUploadedFileRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    logger.info(
        "processing uploaded file user_id=%s filename_suffix=%s content_type=%s",
        user_context.user_id,
        Path(payload.filename).suffix.lower()[:16] or "none",
        payload.content_type,
    )
    object_key = r2_service.resolve_object_key(
        object_key=payload.object_key,
        public_url=payload.public_url,
    )
    file_bytes = await r2_service.download_file_bytes(
        user_id=user_context.user_id,
        object_key=object_key,
    )
    parsed = _build_uploaded_activity_or_course(
        user_id=user_context.user_id,
        filename=payload.filename,
        content_type=payload.content_type,
        object_key=object_key,
        public_url=payload.public_url,
        file_bytes=file_bytes,
    )
    if isinstance(parsed, ParsedCourse):
        return await _build_course_response(
            user_context.user_id,
            parsed,
            object_key=object_key,
            public_url=payload.public_url,
        )
    try:
        result = dict(
            await _persist_extracted_activity(
                user_context.user_id,
                parsed,
                calling_endpoint="process_uploaded_file",
                content_hash=sha256(file_bytes).hexdigest(),
            )
        )
    except DuplicateActivityUploadError as exc:
        raise HTTPException(status_code=409, detail=_duplicate_upload_detail(exc)) from exc
    if rebuild := await _refresh_uploaded_load(user_context.user_id, [result]):
        result["load_rebuild"] = rebuild
    return result


def _scored_activity_date(result: Mapping[str, object]) -> date | None:
    activity = result.get("activity")
    if not isinstance(activity, dict):
        return None
    fields = cast(dict[str, object], activity)
    day = fields.get("activity_date")
    return (
        date.fromisoformat(day) if fields.get("tss") is not None and isinstance(day, str) else None
    )


async def _refresh_uploaded_load(user_id: str, results: list[dict[str, object]]) -> str | None:
    latest = max(
        (day for entry in results if (day := _scored_activity_date(entry)) is not None),
        default=None,
    )
    if latest is None:
        return None
    today = datetime.now(UTC).date()
    complete = await repo.refresh_training_load(user_id, today)
    return "updated" if complete and latest <= today else "pending"


def _duplicate_upload_detail(exc: DuplicateActivityUploadError) -> dict[str, str]:
    return {"code": "duplicate_activity", "activity_id": exc.activity_id, "message": str(exc)}


async def _build_course_response(
    user_id: str,
    course: ParsedCourse,
    *,
    object_key: str,
    public_url: str | None,
) -> Mapping[str, object]:
    """Analyze a course and return it. Deliberately writes nothing.

    The athlete has not done this route, so there is no activity to save and no
    plan workout to match. The coach gets the terrain and, where the athlete's
    thresholds allow it, a pacing estimate.
    """
    athlete = await _athlete_context_for_course(user_id)
    logger.info("course analyzed user_id=%s sport=%s", user_id, course.sport)
    return build_course_payload(
        course,
        athlete=athlete,
        source_file_key=object_key,
        public_url=public_url,
    )


# Infrastructure faults worth degrading over rather than failing the upload. A missing
# profile row is deliberately *not* here: absence is normal for a new athlete and is
# handled as missing data, not as a fault.
_COURSE_CONTEXT_FAULTS = (PostgRESTAPIError, httpx.HTTPError, RepositoryNotConfiguredError)


async def _athlete_context_for_course(user_id: str) -> AthleteCourseContext:
    """Fetch the athlete's profile and thresholds, tolerating their absence.

    These only sharpen the estimate — the terrain is useful without them. A DB
    problem here is caught rather than propagated (unlike the usual contract in
    AGENTS.md, which lets ``PostgRESTAPIError`` reach the centralized handler)
    because failing the whole upload over a missing FTP would be a worse answer
    than returning distance and vertical with a note explaining the gap.

    The two fetches are independent on purpose. Sharing one ``try`` meant a new
    athlete with no ``athlete_profiles`` row never reached the threshold query at
    all, and it also let ``RecordNotFoundError`` — a ``LookupError``, caught by
    none of the DB fault classes and by no registered exception handler — escape as
    a 500, losing the very upload this function exists to protect.

    ``lookup_failed`` reports whether a *fault* occurred, so the coach can tell the
    athlete "we couldn't read your profile just now" instead of wrongly insisting
    they never supplied an FTP.
    """
    lookup_failed = False

    profile: _AthleteProfile | None = None
    try:
        profile = await repo.get_athlete_profile(user_id)
    except RecordNotFoundError:
        # Normal for an athlete who hasn't onboarded yet — not a fault.
        logger.info("course analysis: no athlete profile user_id=%s", user_id)
    except _COURSE_CONTEXT_FAULTS:
        # error, not warning: a RepositoryNotConfiguredError here is a permanent
        # deployment fault that would silently degrade every course upload.
        lookup_failed = True
        logger.error("course analysis: profile fetch failed user_id=%s", user_id, exc_info=True)

    thresholds: list[SportThreshold] = []
    try:
        thresholds = await repo.get_active_thresholds(user_id)
    except _COURSE_CONTEXT_FAULTS:
        lookup_failed = True
        logger.error("course analysis: threshold fetch failed user_id=%s", user_id, exc_info=True)

    return AthleteCourseContext(profile=profile, thresholds=thresholds, lookup_failed=lookup_failed)


# Activity/image members inside an uploaded .zip are processed; every other member is
# discarded. See /api/engine/process-uploaded-zip.
_ACTIVITY_SUFFIX_TO_CONTENT_TYPE: Mapping[str, str] = {
    ".fit": "application/vnd.garmin.fit",
    ".gpx": "application/gpx+xml",
    ".tcx": "application/vnd.garmin.tcx+xml",
}
# Suffixes that route a zip member to image handling. The content type comes from the
# member's bytes (`_sniff_image_content_type`), never from this suffix.
_IMAGE_SUFFIXES = frozenset({".gif", ".jpeg", ".jpg", ".png", ".webp"})
# Decompression guards. `zipfile` never returns more than a member's declared
# `file_size`, but an unbounded `archive.read()` inflates the whole compressed stream
# before truncating to it, so a forged small size would not bound memory. Members are
# therefore read in fixed-size chunks (`_read_zip_member_bounded`), which caps each
# decompress call's output and makes the declared size a real bound on what is
# inflated (plus at most one chunk of overshoot, which the budget also charges). The
# per-member cap bounds one read; the archive-wide budget bounds their sum, which the
# member-count cap alone would let reach 20 x 25 MB = 500 MB (#351).
_ZIP_MEMBER_MAX_BYTES = 25 * 1024 * 1024
_ZIP_MAX_PROCESSED_MEMBERS = 20
_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
_ZIP_READ_CHUNK_BYTES = 1024 * 1024
# Only codecs whose chunked reads bound decompressor output on every supported Python.
# Before 3.13, bzip2/LZMA members inflate a whole compressed chunk per call, so they are
# declined; real activity exports and archivers use deflate (or store).
_ZIP_BOUNDED_COMPRESSION_TYPES = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})


@dataclass(frozen=True)
class _ZipMemberResult:
    """Outcome of examining one archive member."""

    entry: dict[str, object] | None = None
    counts_as_skipped: bool = False
    # True when this member was a processable candidate we actually read and
    # attempted to parse/upload (success *or* failure). Used to bound total work:
    # the per-archive cap counts attempts, not just successes, so an archive full
    # of corrupt members cannot make us read every one of them.
    counts_as_attempt: bool = False


@dataclass(frozen=True)
class _ZipWorkUsed:
    """Work already spent on an archive, checked against the caps before each read."""

    attempts: int = 0
    decompressed_bytes: int = 0


def _read_zip_member_bounded(archive: zipfile.ZipFile, member: zipfile.ZipInfo) -> bytes:
    """Inflate one member in fixed-size chunks so memory tracks its declared size."""
    chunks: list[bytes] = []
    with archive.open(member) as stream:
        while chunk := stream.read(_ZIP_READ_CHUNK_BYTES):
            chunks.append(chunk)
    return b"".join(chunks)


def _zip_member_inflation_bound(member: zipfile.ZipInfo) -> int:
    """Most bytes a bounded read of ``member`` can make the decompressor emit.

    Output stops once the declared size is reached, but the final capped decompress
    call can overshoot it by up to one chunk before truncation, so charge that too.
    """
    return member.file_size + _ZIP_READ_CHUNK_BYTES


# Signatures of the image formats a zip member may carry (#351). A member's suffix only
# says it *claims* to be an image; these leading bytes decide whether it is one, so a
# renamed HTML/SVG/archive is never re-uploaded to the public R2 bucket under an image
# content type nor sent to the paid vision model.
_IMAGE_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def _sniff_image_content_type(data: bytes) -> str | None:
    """Content type of ``data`` from its leading bytes, or None if it is no supported image."""
    for signature, content_type in _IMAGE_SIGNATURES:
        if data.startswith(signature):
            return content_type
    # WebP is a RIFF container; RIFF alone also covers WAV/AVI, so check the form type.
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _is_zip_junk_member(name: str, basename: str) -> bool:
    """OS/archiver noise (macOS ``__MACOSX``/AppleDouble, ``.DS_Store``) — never useful."""
    return name.startswith("__MACOSX/") or basename == ".DS_Store" or basename.startswith("._")


def _empty_zip_result(skipped_count: int = 0) -> dict[str, object]:
    return {
        "processed": [],
        "skipped_count": skipped_count,
        "status": "no_processable_files",
        "detail": ("I couldn't find any activity files or images I can read inside that zip."),
    }


async def _zip_activity_entry(
    *, user_id: str, filename: str, content_type: str, zip_object_key: str, member_bytes: bytes
) -> dict[str, object] | None:
    try:
        parsed = _build_uploaded_activity_or_course(
            user_id=user_id,
            filename=filename,
            content_type=content_type,
            # Every persisted member shares the archive's key as its source_file_key —
            # we store only the uploaded zip, not per-member extracts.
            object_key=zip_object_key,
            public_url=None,
            file_bytes=member_bytes,
        )
    except Exception:  # best-effort per member; a bad file must not abort the whole zip
        logger.exception("failed to parse activity from zip member user_id=%s", user_id)
        return None

    if isinstance(parsed, ParsedCourse):
        # A course inside an archive is still a course: analyze it, save nothing.
        try:
            return dict(
                await _build_course_response(
                    user_id, parsed, object_key=zip_object_key, public_url=None
                )
            )
        except Exception:  # best-effort per member, same as the activity path below
            logger.exception("failed to analyze course from zip member user_id=%s", user_id)
            return None

    activity = parsed
    try:
        # Persist like the single-file path so zip activities reach the calendar and
        # compliance instead of being surfaced and dropped.
        persisted = await _persist_extracted_activity(
            user_id,
            activity,
            calling_endpoint="process_uploaded_zip",
            content_hash=sha256(member_bytes).hexdigest(),
        )
    except DuplicateActivityUploadError as exc:
        return {
            "kind": "duplicate_activity",
            "status": "duplicate",
            **_duplicate_upload_detail(exc),
        }
    except Exception:  # best-effort per member; a failed save must not abort the whole zip
        # Catch broadly (not just HTTPException): _persist_extracted_activity lets a raw
        # PostgRESTAPIError propagate to the global handler, which would 500 the whole
        # archive instead of skipping this one member.
        logger.exception("failed to persist activity from zip member user_id=%s", user_id)
        return None
    # `kind` already comes from _finalize_persisted_activity.
    return dict(persisted)


async def _best_effort_delete_r2_object(*, user_id: str, object_key: str) -> None:
    """Delete an R2 object without letting a delete failure mask the caller's error."""
    try:
        await r2_service.delete_file(user_id=user_id, object_key=object_key)
    except Exception:
        logger.exception(
            "failed to clean up orphaned r2 object user_id=%s object_key=%s",
            user_id,
            object_key,
        )


async def _zip_image_entry(
    *, user_id: str, filename: str, member_bytes: bytes
) -> dict[str, object] | None:
    from backend.services.screenshot import analyze_screenshot

    # The suffix only routed this member here; its bytes say whether it is an image and
    # which kind. A JPEG named .png is kept as image/jpeg, and non-image bytes are
    # skipped before any upload or vision call.
    content_type = _sniff_image_content_type(member_bytes)
    if content_type is None:
        logger.warning("zip image member is not a supported image user_id=%s", user_id)
        return None
    object_key = r2_service.build_object_key(
        user_id=user_id, filename=filename, purpose="chat-attachment"
    )
    try:
        uploaded = await r2_service.upload_file(
            user_id=user_id,
            object_key=object_key,
            body=member_bytes,
            content_type=content_type,
        )
    except Exception:  # best-effort per member; a failed upload must not abort the whole zip
        logger.exception("failed to re-upload zip image member user_id=%s", user_id)
        return None
    if uploaded.public_url is None:
        logger.warning("zip image member has no public url (R2 base unset) user_id=%s", user_id)
        await _best_effort_delete_r2_object(user_id=user_id, object_key=object_key)
        return None
    try:
        result = await analyze_screenshot(uploaded.public_url)
    except Exception as exc:  # best-effort per member; a flaky image must not abort the zip
        # Analysis is driven by user-uploaded images, so occasional failures are expected
        # and shouldn't clutter the error log — record at info. Emit a single grouped
        # Sentry signal (tag + fixed fingerprint) so a *spike* is still detectable as an
        # outlier without one issue per failure.
        logger.info("zip image analysis failed user_id=%s: %r", user_id, exc)
        with sentry_sdk.new_scope() as scope:
            scope.set_tag("error.category", "zip_image_analysis_failed")
            scope.fingerprint = ["zip-image-analysis-failed"]
            scope.set_extra("exception", repr(exc))
            sentry_sdk.capture_message("zip image member analysis failed", level="warning")
        await _best_effort_delete_r2_object(user_id=user_id, object_key=object_key)
        return None
    return {
        "kind": "image_analysis",
        "screenshot_type": result.screenshot_type,
        "data": result.data,
        "public_url": uploaded.public_url,
        "object_key": object_key,
    }


async def _process_zip_member(
    *,
    archive: zipfile.ZipFile,
    member: zipfile.ZipInfo,
    user_id: str,
    zip_object_key: str,
    used: _ZipWorkUsed,
) -> _ZipMemberResult:
    """Filter, read, and convert one member without aborting the archive."""
    if member.is_dir():
        return _ZipMemberResult()

    member_path = Path(member.filename)
    filename = member_path.name
    suffix = member_path.suffix.lower()
    activity_content_type = _ACTIVITY_SUFFIX_TO_CONTENT_TYPE.get(suffix)

    # Cheap rejects — junk, unknown type, oversized, or a codec whose decompression we
    # cannot bound. We never read these, so they cost nothing and must not consume the
    # work budget.
    is_unprocessable = (
        _is_zip_junk_member(member.filename, filename)
        or (activity_content_type is None and suffix not in _IMAGE_SUFFIXES)
        or member.file_size > _ZIP_MEMBER_MAX_BYTES
        or member.compress_type not in _ZIP_BOUNDED_COMPRESSION_TYPES
    )
    if is_unprocessable:
        return _ZipMemberResult(counts_as_skipped=True)

    # This member is a processable candidate; reading + parsing/uploading it is the
    # expensive work the cap exists to bound. Enforce the cap here (before any read)
    # so declining an over-budget member costs nothing and does not count as an
    # attempt. Counting only successes would let a corrupt-heavy archive read every
    # member — the cap must count attempts.
    if used.attempts >= _ZIP_MAX_PROCESSED_MEMBERS:
        return _ZipMemberResult(counts_as_skipped=True)
    # Same for the archive-wide decompression budget: decline before inflating. A
    # smaller later member may still fit, so this skips the member, not the archive.
    charge = _zip_member_inflation_bound(member)
    if used.decompressed_bytes + charge > _ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES:
        logger.warning(
            "zip member exceeds decompression budget user_id=%s used=%d member=%d",
            user_id,
            used.decompressed_bytes,
            charge,
        )
        return _ZipMemberResult(counts_as_skipped=True)

    try:
        member_bytes = _read_zip_member_bounded(archive, member)
    except Exception:  # a corrupt member must not abort the whole zip
        logger.warning("failed to read zip member user_id=%s", user_id)
        return _ZipMemberResult(counts_as_skipped=True, counts_as_attempt=True)

    if activity_content_type is not None:
        entry = await _zip_activity_entry(
            user_id=user_id,
            filename=filename,
            content_type=activity_content_type,
            zip_object_key=zip_object_key,
            member_bytes=member_bytes,
        )
    else:
        # Filtering above guarantees that a non-activity member has an image suffix;
        # _zip_image_entry decides from its bytes whether it really is an image.
        entry = await _zip_image_entry(
            user_id=user_id, filename=filename, member_bytes=member_bytes
        )

    return _ZipMemberResult(entry=entry, counts_as_skipped=entry is None, counts_as_attempt=True)


@app.post("/api/engine/process-uploaded-zip")
async def process_uploaded_zip_endpoint(
    payload: ProcessUploadedFileRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    user_id = user_context.user_id
    logger.info("processing uploaded zip user_id=%s content_type=%s", user_id, payload.content_type)
    # Resolve the key from public_url like the single-file path: the coach reliably
    # transcribes public_url but corrupts the opaque object_key, which would otherwise
    # fail the per-user scope/download check.
    object_key = r2_service.resolve_object_key(
        object_key=payload.object_key, public_url=payload.public_url
    )
    file_bytes = await r2_service.download_file_bytes(user_id=user_id, object_key=object_key)

    try:
        archive = zipfile.ZipFile(io.BytesIO(file_bytes))
    except zipfile.BadZipFile:
        logger.warning("uploaded zip is not a valid archive user_id=%s", user_id)
        return _empty_zip_result()

    processed: list[dict[str, object]] = []
    skipped_count = 0
    used = _ZipWorkUsed()
    with archive:
        for member in archive.infolist():
            result = await _process_zip_member(
                archive=archive,
                member=member,
                user_id=user_id,
                zip_object_key=object_key,
                used=used,
            )
            # Charge every member we tried to read with the most its bounded read can
            # inflate, including reads that later failed (e.g. a forged size whose CRC
            # check fails), so total decompressor output stays within the budget.
            if result.counts_as_attempt:
                used = _ZipWorkUsed(
                    attempts=used.attempts + 1,
                    decompressed_bytes=used.decompressed_bytes
                    + _zip_member_inflation_bound(member),
                )
            skipped_count += int(result.counts_as_skipped)
            if result.entry is not None:
                processed.append(result.entry)

    if not processed:
        return _empty_zip_result(skipped_count)

    logger.info(
        "uploaded zip processed user_id=%s processed=%d skipped=%d",
        user_id,
        len(processed),
        skipped_count,
    )
    response: dict[str, object] = {
        "processed": processed,
        "skipped_count": skipped_count,
        "status": "ok",
    }
    if rebuild := await _refresh_uploaded_load(user_id, processed):
        response["load_rebuild"] = rebuild
    if _bound_zip_fit_structure(processed):
        response["fit_structure_note"] = _FIT_STRUCTURE_NOTE
    return response


def _build_fitness_metrics(
    profile: _AthleteProfile, thresholds: list[SportThreshold]
) -> dict[str, object]:
    """Assemble ThresholdValue objects from profile + active sport thresholds."""
    metrics: dict[str, object] = {}

    max_hr_tv = profile.max_hr_threshold_value()
    if max_hr_tv:
        metrics["max_hr"] = max_hr_tv.model_dump(mode="json")

    weight_tv = profile.weight_threshold_value()
    if weight_tv:
        metrics["weight"] = weight_tv.model_dump(mode="json")

    metrics["best_times"] = [bt.model_dump(mode="json") for bt in profile.best_times]

    for t in thresholds:
        if t.sport == "cycling" and t.lt2_power_watts is not None:
            metrics["cycling_ftp"] = t.as_threshold_value(t.lt2_power_watts, "W").model_dump(
                mode="json"
            )
        if t.sport == "running" and t.lt2_pace_sec_per_km is not None:
            metrics["run_threshold_pace"] = t.as_threshold_value(
                t.lt2_pace_sec_per_km, "sec/km"
            ).model_dump(mode="json")
        if t.sport == "swimming" and t.css_sec_per_100 is not None:
            metrics["swim_css"] = t.as_threshold_value(t.css_sec_per_100, "sec/100m").model_dump(
                mode="json"
            )

    return metrics


# Activities read to learn the athlete's own TSS-per-hour density. 42 days matches
# the CTL window; the limit bounds the read for very high-volume athletes.
_LOAD_DENSITY_LOOKBACK_DAYS = 42
_LOAD_DENSITY_ACTIVITY_LIMIT = 60
# Weekly hours assumed when the athlete has stated none (the long-standing default).
_DEFAULT_WEEKLY_HOURS = 6.0
# Weeks of guide targets surfaced to the coach: two 3:1 blocks, so a coach asked for a
# 6-8 week plan sees the pattern repeat instead of treating week 4 as the end.
_SUMMARY_PROGRESSION_WEEKS = 8
# Plan weeks graded against the ramp. Workout dates are unbounded (an exact plan caps
# only its entry count), so the weekly grade must not grow with the date span; a year
# covers any realistic build.
_LOAD_CHECK_MAX_WEEKS = 52
# Exact schedules may pack the entire request quota into one week. Read one
# extra row to detect truncation rather than grading a partial schedule.
_MAX_EXPLICIT_PLAN_WORKOUTS = 366
_LOAD_CHECK_ROW_LIMIT = _MAX_EXPLICIT_PLAN_WORKOUTS + 1
# Sports and workout types that legitimately carry no endurance TSS target.
_UNSCORED_OK_SPORTS = frozenset({"strength", "yoga", "mobility"})
_UNSCORED_OK_WORKOUT_TYPES = frozenset({"rest", "strength", "mobility"})


def _expects_tss(sport: str, workout_type: str) -> bool:
    from backend.engine.sport import canonical_sport

    return (
        workout_type not in _UNSCORED_OK_WORKOUT_TYPES
        and canonical_sport(sport) not in _UNSCORED_OK_SPORTS
    )


@dataclass(frozen=True)
class _LoadInputs:
    """Athlete facts the Load Calibration ramp needs (issue #631)."""

    current_ctl: float
    has_load: bool
    target_ctl: float | None
    available_hours: float
    tss_per_hour: float | None


async def _load_density(user_id: str) -> float | None:
    from backend.engine.load_progression import observed_tss_per_hour

    cutoff = datetime.now(UTC).date() - timedelta(days=_LOAD_DENSITY_LOOKBACK_DAYS)
    try:
        samples = await repo.list_activity_load_samples(
            user_id, since=cutoff, limit=_LOAD_DENSITY_ACTIVITY_LIMIT
        )
    except PostgRESTAPIError as exc:
        # Density is optional: connection/pool outages use the default, unlike
        # unexpected API errors which must reach the shared handler.
        if exc.code not in {"PGRST000", "PGRST001", "PGRST002", "PGRST003"}:
            raise
        logger.warning("load density unavailable user_id=%s; using default", user_id, exc_info=True)
        return None
    except httpx.HTTPError:
        logger.warning("load density unavailable user_id=%s; using default", user_id, exc_info=True)
        return None
    return observed_tss_per_hour(samples)


def _load_inputs(
    *,
    profile: _AthleteProfile,
    schedule: ScheduleAvailability | None,
    latest_load: DailyLoadSnapshot | None,
    target_ctl: float | None,
    tss_per_hour: float | None,
) -> _LoadInputs:
    from backend.engine.load_progression import effective_weekly_hours

    hours = effective_weekly_hours(
        profile.weekly_available_hours, schedule.weekly_pattern if schedule else None
    )
    return _LoadInputs(
        current_ctl=latest_load.ctl if latest_load else 0.0,
        has_load=latest_load is not None,
        target_ctl=target_ctl,
        available_hours=hours if hours is not None else _DEFAULT_WEEKLY_HOURS,
        tss_per_hour=tss_per_hour,
    )


async def _summary_load_progression(
    inputs: _LoadInputs, active_plan: TrainingPlan | None, goals: list[Goal], snapshot_date: date
) -> dict[str, object]:
    """Ramp guidance for the coach: band, maintenance, availability, next block."""
    from backend.engine.load_progression import plan_load_progression

    result = plan_load_progression(
        current_ctl=inputs.current_ctl,
        target_ctl=inputs.target_ctl,
        available_hours=inputs.available_hours,
        weeks=_SUMMARY_PROGRESSION_WEEKS,
        tss_per_hour=inputs.tss_per_hour,
    ).to_dict()
    if active_plan is not None:
        check = await _active_plan_load_check(active_plan, inputs, goals, snapshot_date)
        if check is not None:
            result["active_plan_load_check"] = check
    return result


def _has_complete_load_window(
    workouts: list[PlanLoadPrescription], start: date, end: date, *, composed: bool
) -> bool:
    if not workouts or len(workouts) >= _LOAD_CHECK_ROW_LIMIT:
        return False
    expected_days = (end - start).days + 1
    return not composed or (
        len(workouts) == expected_days and len({w.workout_date for w in workouts}) == expected_days
    )


async def _optional_plan_prescriptions(
    plan_id: str, start: date, end: date
) -> list[PlanLoadPrescription] | None:
    try:
        # The active plan has already been scoped to this athlete. Read only the
        # prescriptions inside the forecast, not whole workouts or phase targets.
        return await repo.list_plan_load_prescriptions(
            plan_id, start=start, end=end, limit=_LOAD_CHECK_ROW_LIMIT
        )
    except PostgRESTAPIError as exc:
        # This read only provides an optional grade: preserve the summary during
        # connection/pool outages while propagating unexpected API errors.
        if exc.code not in {"PGRST000", "PGRST001", "PGRST002", "PGRST003"}:
            raise
        logger.warning("active plan load check unavailable plan_id=%s", plan_id, exc_info=True)
        return None
    except httpx.HTTPError:
        logger.warning("active plan load check unavailable plan_id=%s", plan_id, exc_info=True)
        return None


async def _baseline_has_unaccounted_activity(user_id: str, start: date, end: date) -> bool:
    if start > end:
        return False
    try:
        return await repo.has_activities_between(user_id, start=start, end=end)
    except PostgRESTAPIError as exc:
        # The forecast is optional and must fail closed if this guard is unavailable.
        # Unexpected API errors retain the shared error contract.
        if exc.code not in {"PGRST000", "PGRST001", "PGRST002", "PGRST003"}:
            raise
        logger.warning("activity baseline check unavailable user_id=%s", user_id, exc_info=True)
        return True
    except httpx.HTTPError:
        logger.warning("activity baseline check unavailable user_id=%s", user_id, exc_info=True)
        return True


async def _active_plan_load_check(
    plan: TrainingPlan, inputs: _LoadInputs, goals: list[Goal], snapshot_date: date
) -> dict[str, object] | None:
    from backend.engine.load_progression import DAYS_PER_WEEK, assess_planned_weeks

    # Project only from an observed baseline that adjoins the forecast window. A gap
    # (a stale snapshot, or a plan starting later) has unknown load and decay, so it
    # would be guessed rather than projected. A snapshot already includes its own day.
    start = max(date.today(), plan.start_date, snapshot_date + timedelta(days=1))
    generation = plan.generation_context or {}
    composed = generation.get("plan_mode") != "explicit" and "training_model" in generation
    # Composed skeletons have an exclusive end day and emit a row for each day,
    # including rest. Exact plans can legitimately have gaps.
    plan_last_day = plan.end_date - timedelta(days=int(composed))
    if plan.id is None or start > plan_last_day or start != snapshot_date + timedelta(days=1):
        return None
    plan_start = plan.start_date
    first_week, first_day = divmod((start - plan_start).days, DAYS_PER_WEEK)
    horizon_end = plan_start + timedelta(
        days=(first_week + _LOAD_CHECK_MAX_WEEKS) * DAYS_PER_WEEK - 1
    )
    forecast_end = min(plan_last_day, horizon_end)
    if await _baseline_has_unaccounted_activity(
        plan.user_id, start, min(date.today(), forecast_end)
    ):
        return None
    workouts = await _optional_plan_prescriptions(plan.id, start, forecast_end)
    if workouts is None:
        return None
    # Adjust replaces rows in separate requests. Don't grade the gap between
    # delete and insert as rest or publish a grade after a partial failure.
    empty_exact_horizon = not workouts and not composed and plan_last_day > forecast_end
    if not empty_exact_horizon and not _has_complete_load_window(
        workouts, start, forecast_end, composed=composed
    ):
        return None
    # If the plan crosses the horizon, include the intervening days as the
    # projection did before the database read itself was bounded.
    end = forecast_end if plan_last_day > forecast_end else max(w.workout_date for w in workouts)
    # Work completed after the snapshot carries load the baseline does not include yet
    # (resolving a workout does not recompute CTL, and an athlete-confirmed one may
    # have no activity). Counting it as zero would project a drop; wait for the
    # snapshot to cover it. Only the graded horizon matters; skipped workouts really
    # are zero load.
    if any(w.status == "completed" or w.actual_activity_id is not None for w in workouts):
        return None
    last_week, last_day = divmod((end - plan_start).days, DAYS_PER_WEEK)
    weekly = [0.0] * (last_week - first_week + 1)
    week_days = [DAYS_PER_WEEK] * len(weekly)
    week_days[0] -= first_day
    week_days[-1] -= DAYS_PER_WEEK - 1 - last_day
    unscored = 0
    for workout in workouts:
        if workout.status != "scheduled" or workout.actual_activity_id is not None:
            continue
        week = (workout.workout_date - plan_start).days // DAYS_PER_WEEK - first_week
        weekly[week] += workout.target_tss or 0.0
        unscored += int(
            workout.target_tss is None and _expects_tss(workout.sport, workout.workout_type)
        )
    target_ctl = next((g.target_ctl for g in goals if g.id == plan.target_goal_id), None)
    return assess_planned_weeks(
        weekly,
        current_ctl=inputs.current_ctl,
        target_ctl=target_ctl,
        available_hours=inputs.available_hours,
        tss_per_hour=inputs.tss_per_hour,
        unscored_sessions=unscored,
        week_days=week_days,
    )


def _explicit_plan_load_check(
    entries: list[ExplicitPlanWorkoutRequest], *, start: date, inputs: _LoadInputs
) -> dict[str, object] | None:
    """Grade a hand-written plan's weekly TSS against the ramp band (same-turn feedback)."""
    from backend.engine.load_progression import DAYS_PER_WEEK, assess_planned_weeks

    if not inputs.has_load or not entries:
        return None
    # The plan ends on its last workout, so its final week may be shorter than seven
    # days; grade it the same way the active-plan check grades the saved plan, and
    # stop at the same horizon.
    horizon_end = start + timedelta(days=_LOAD_CHECK_MAX_WEEKS * DAYS_PER_WEEK - 1)
    end = min(max(e.workout_date for e in entries), horizon_end)
    last_week, last_day = divmod((end - start).days, DAYS_PER_WEEK)
    totals = [0.0] * (last_week + 1)
    week_days = [DAYS_PER_WEEK] * last_week + [last_day + 1]
    unscored = 0
    for entry in (e for e in entries if e.workout_date <= end):
        if entry.target_tss is not None:
            totals[(entry.workout_date - start).days // DAYS_PER_WEEK] += entry.target_tss
        elif _expects_tss(entry.sport, entry.workout_type):
            unscored += 1
    return assess_planned_weeks(
        totals,
        current_ctl=inputs.current_ctl,
        target_ctl=inputs.target_ctl,
        available_hours=inputs.available_hours,
        tss_per_hour=inputs.tss_per_hour,
        unscored_sessions=unscored,
        week_days=week_days,
    )


_SUMMARY_RECENT_RECOVERY_LIMIT = 7
_SUMMARY_HRV_LOOKBACK_LIMIT = 35


@app.post("/api/engine/get-athlete-summary")
async def get_athlete_summary(
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    from backend.engine.thresholds import estimate_ctl_ceiling

    user_id = user_context.user_id
    try:
        profile = await repo.get_athlete_profile(user_id)
    except RecordNotFoundError:
        logger.info("athlete summary: no profile yet user_id=%s (onboarding stub)", user_id)
        profile = _AthleteProfile(user_id=user_id, coaching_state="onboarding")

    thresholds = await repo.get_active_thresholds(user_id)
    goals = await repo.list_active_goals(user_id)
    try:
        latest_load = await repo.get_latest_load(user_id)
    except TrainingLoadUnavailableError:
        # The rest of the athlete context is still usable; leave current load unset.
        latest_load = None
    # Recovery values for captured events must be read after the event snapshot.
    data_changes = await repo.get_coach_data_changes(user_id)
    recovery_logs = await repo.list_recovery_logs(user_id, limit=_SUMMARY_HRV_LOOKBACK_LIMIT)
    recent_recovery = recovery_logs[:_SUMMARY_RECENT_RECOVERY_LIMIT]
    hrv_history = [
        {"log_date": r.log_date.isoformat(), "hrv_ms": r.hrv_ms}
        for r in recovery_logs
        if r.hrv_ms is not None
    ]
    schedule = await repo.get_schedule(user_id)
    active_plan = await repo.get_active_plan(user_id)

    age = profile.age
    ctl_ceiling = estimate_ctl_ceiling(age, profile.biological_sex or "not_specified")
    load_progression = None
    if latest_load is not None:
        # Finished goals (#701) supply no CTL target, whether for the summary ramp or for
        # grading the active plan; the response's `goals` field keeps them all.
        current_goals = _goals_not_past(goals)
        load_inputs = _load_inputs(
            profile=profile,
            schedule=schedule,
            latest_load=latest_load,
            target_ctl=next(
                (g.target_ctl for g in current_goals if g.target_ctl is not None), None
            ),
            tss_per_hour=await _load_density(user_id),
        )
        load_progression = await _summary_load_progression(
            load_inputs, active_plan, current_goals, latest_load.snapshot_date
        )

    logger.debug(
        "athlete summary assembled user_id=%s state=%s thresholds=%d goals=%d has_load=%s",
        user_id,
        profile.coaching_state,
        len(thresholds),
        len(goals),
        latest_load is not None,
    )
    return {
        "profile": profile.model_dump(mode="json"),
        "computed_age": age,
        "thresholds": [t.model_dump(mode="json") for t in thresholds],
        "fitness_metrics": _build_fitness_metrics(profile, thresholds),
        "goals": [g.model_dump(mode="json") for g in goals],
        "current_load": latest_load.model_dump(mode="json") if latest_load else None,
        "load_progression": load_progression,
        "recent_recovery": [r.model_dump(mode="json") for r in recent_recovery],
        "hrv_history": hrv_history,
        "data_changes": data_changes,
        "schedule": schedule.model_dump(mode="json") if schedule else None,
        "active_plan": active_plan.model_dump(mode="json") if active_plan else None,
        "ctl_ceiling_guidance": {
            "age_bracket": ctl_ceiling.age_bracket,
            "elite_ctl": ctl_ceiling.elite_ctl,
            "committed_amateur_ctl": ctl_ceiling.committed_amateur_ctl,
            "recreational_ctl": ctl_ceiling.recreational_ctl,
            "recovery_week_frequency": ctl_ceiling.recovery_week_frequency,
            "notes": ctl_ceiling.notes,
        },
    }


class UpdateAthleteProfileRequest(BaseModel):
    fields: dict[str, object]


@app.post("/api/engine/update-athlete-profile")
async def update_athlete_profile(
    payload: UpdateAthleteProfileRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    logger.info(
        "profile update user_id=%s fields=%s",
        user_context.user_id,
        list(payload.fields.keys()),
    )
    try:
        profile = await repo.update_athlete_profile_fields(user_context.user_id, payload.fields)
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("profile update unavailable user_id=%s", user_context.user_id)
        raise HTTPException(status_code=503, detail="Unable to update athlete profile.") from exc
    return profile.model_dump(mode="json")


class GetRecentActivitiesRequest(BaseModel):
    sport: str | None = None
    activity_date: date | None = None
    limit: int = 20


class UpdateGoalsRequest(BaseModel):
    action: str
    goal: dict[str, object] | None = None
    goal_id: str | None = None


@app.post("/api/engine/update-goals")
async def update_goals_endpoint(
    payload: UpdateGoalsRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    if payload.action in ("update", "complete", "abandon") and not payload.goal_id:
        raise HTTPException(
            status_code=400,
            detail="goal_id required for update/complete/abandon",
        )
    try:
        result = await goal_service.apply_action(
            user_context.user_id,
            payload.action,
            payload.goal or {},
            payload.goal_id,
            repo=repo,
        )
    except InvalidGoalPayloadError as exc:
        raise HTTPException(status_code=422, detail=exc.errors) from exc
    except UnknownGoalActionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RecordNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("update_goals failed user_id=%s", user_context.user_id)
        raise HTTPException(status_code=503, detail="Unable to update goals.") from exc
    return result.model_dump(mode="json")


class UpdateScheduleRequest(BaseModel):
    # Merge semantics (issue #232):
    #   weekly_pattern — full replacement of the recurring weekday template.
    #   overrides      — per-date upsert (on_conflict=user_id,override_date).
    # Typed per-day validation (max_hours in [0, 24]) rejects bad input as 422.
    weekly_pattern: dict[str, ScheduleDayAvailability] | None = None
    overrides: list[dict[str, object]] | None = None


@app.post("/api/engine/update-schedule")
async def update_schedule_endpoint(
    payload: UpdateScheduleRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    user_id = user_context.user_id
    updated: list[str] = []
    try:
        if payload.weekly_pattern is not None:
            # weekly_pattern is a full replacement of the recurring weekday template.
            weekly_pattern = {
                day: entry.model_dump(mode="json") for day, entry in payload.weekly_pattern.items()
            }
            schedule = ScheduleAvailability(user_id=user_id, weekly_pattern=weekly_pattern)
            await repo.upsert_schedule(schedule)
            updated.append("weekly_pattern")
        if payload.overrides:
            # Each override upserts on (user_id, override_date).
            for ov in payload.overrides:
                override = ScheduleOverride.model_validate({"user_id": user_id, **ov})
                await repo.upsert_schedule_override(override)
            updated.append("overrides")
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc
    except Exception as exc:
        logger.exception("update_schedule failed user_id=%s", user_id)
        raise HTTPException(status_code=503, detail="Unable to update schedule.") from exc
    return {"updated": updated}


class SaveRecoveryDataRequest(BaseModel):
    entries: list[dict[str, object]] = Field(min_length=1)


def _recovery_log_from_entry(entry: Mapping[str, object], user_id: str) -> RecoveryLog:
    # user_id is always derived from the bearer token; never trust the client payload.
    fields = {key: value for key, value in entry.items() if key != "user_id"}
    # The coach tool sends source=null when it has no provenance to report. Drop it so it
    # stays out of model_fields_set: a new row then takes the column default ('manual') and
    # a partial update never overwrites the provenance already stored on that day's row.
    if fields.get("source") is None:
        fields.pop("source", None)
    if fields.get("log_date") is None:
        fields["log_date"] = datetime.now(UTC).date().isoformat()
    fields["user_id"] = user_id
    return RecoveryLog.model_validate(fields)


@app.post("/api/engine/save-recovery-data")
async def save_recovery_data_endpoint(
    payload: SaveRecoveryDataRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    user_id = user_context.user_id
    # Validate every entry up front so a malformed entry never leaves earlier
    # entries partially persisted with a 422 that implies nothing was saved.
    try:
        logs = [_recovery_log_from_entry(entry, user_id) for entry in payload.entries]
    except ValidationError as exc:
        # Validator ValueErrors land in ctx as exception objects, which FastAPI cannot
        # JSON-encode; without include_context=False a bad source would surface as a 500.
        raise HTTPException(
            status_code=422, detail=exc.errors(include_context=False, include_url=False)
        ) from exc

    saved: list[Mapping[str, object]] = []
    try:
        for log in logs:
            persisted = await repo.upsert_recovery_log(log)
            saved.append(persisted.model_dump(mode="json"))
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("save_recovery_data failed user_id=%s", user_id)
        raise HTTPException(status_code=503, detail="Unable to save recovery data.") from exc
    logger.info("save_recovery_data user_id=%s count=%d", user_id, len(saved))
    return {"saved": saved, "count": len(saved)}


@app.post("/api/engine/get-recent-activities")
async def get_recent_activities(
    payload: GetRecentActivitiesRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    date_filter = {"activity_date": payload.activity_date} if payload.activity_date else {}
    activities = await repo.list_activities(
        user_context.user_id,
        sport=payload.sport,
        limit=min(max(payload.limit, 1), 100),
        **date_filter,
    )
    logger.debug(
        "recent activities user_id=%s sport=%s count=%d",
        user_context.user_id,
        payload.sport,
        len(activities),
    )
    items = _bound_fit_structure([activity.model_dump(mode="json") for activity in activities])
    response: dict[str, object] = {"activities": items}
    if any("fit_structure_omitted" in item for item in items):
        response["fit_structure_note"] = _FIT_STRUCTURE_NOTE
    return response


class SaveActivityFromTextRequest(BaseModel):
    text: str = Field(min_length=1)
    activity_id: str | None = None


async def _activity_repo_call(awaitable, *, detail: str, log_message: str):
    try:
        return await awaitable
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPError as exc:  # PostgREST → centralized _handle_postgrest_error
        logger.exception("%s error_type=%s", log_message, type(exc).__name__)
        raise HTTPException(status_code=503, detail=detail) from exc


async def _load_activity_profile_and_thresholds(
    user_id: str,
) -> tuple[_AthleteProfile, list[SportThreshold]]:
    try:
        profile = await _activity_repo_call(
            repo.get_athlete_profile(user_id),
            detail="Failed to load athlete profile.",
            log_message=f"get_athlete_profile failed for user_id={user_id}",
        )
    except RecordNotFoundError:
        profile = _AthleteProfile(user_id=user_id)
    thresholds = await _activity_repo_call(
        repo.get_active_thresholds(user_id),
        detail="Failed to load athlete thresholds.",
        log_message=f"get_active_thresholds failed for user_id={user_id}",
    )
    return profile, thresholds


async def _best_effort_rematch_corrected_activity(
    updated: Activity, *, date_changed: bool = False, check_date: bool = False
) -> tuple[Activity, dict[str, object] | None]:
    from backend.services.compliance import MATCH_MAX_DAY_OFFSET, sports_compatible_for_matching

    user_id = updated.user_id
    rematch_candidate = updated
    if workout_id := updated.planned_workout_id:
        try:
            if not date_changed:
                workout = await repo.get_plan_workout(user_id, workout_id)
                date_offset = abs((workout.workout_date - updated.activity_date).days)
                if sports_compatible_for_matching(workout, updated) and (
                    not check_date or date_offset <= MATCH_MAX_DAY_OFFSET
                ):
                    return updated, None
            rematch_candidate = await repo.unlink_plan_workout_from_activity(
                user_id=user_id,
                workout_id=workout_id,
                activity_id=updated.id or "",
                expected_activity_updated_at=updated.updated_at,
            )
        except Exception:
            logger.exception(
                "activity correction could not reconcile old plan workout "
                "user_id=%s activity_id=%s plan_workout_id=%s",
                user_id,
                updated.id,
                workout_id,
            )
            # The atomic RPC did not confirm an unlink, so do not try to attach another workout.
            return updated, None
    try:
        matched = await _try_match_activity_to_plan(user_id, rematch_candidate, guard_revision=True)
    except Exception:
        # _try_match_activity_to_plan is already best-effort. Keep this boundary defensive so a
        # substituted implementation cannot turn a successful activity save into an error.
        logger.exception(
            "activity correction failed to re-match plan workout user_id=%s activity_id=%s",
            user_id,
            rematch_candidate.id,
        )
        return rematch_candidate, None
    if matched is not None:
        rematch_candidate = rematch_candidate.model_copy(
            update={"planned_workout_id": matched["plan_workout_id"]}
        )
    return rematch_candidate, matched


async def _get_activity_for_update(user_id: str, activity_id: str) -> Activity:
    try:
        return await _activity_repo_call(
            repo.get_activity(user_id, activity_id),
            detail="Failed to load activity.",
            log_message=f"get_activity failed for user_id={user_id} activity_id={activity_id}",
        )
    except RecordNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Activity not found.") from exc


async def _persist_activity_correction(
    existing: Activity, updated: Activity, *, recheck_match: Literal["sport", "date"] | None = None
) -> tuple[Activity, dict[str, object] | None]:
    user_id, activity_id = existing.user_id, existing.id
    date_changed = updated.activity_date != existing.activity_date
    sport_changed = updated.sport != existing.sport
    try:
        activity = await _activity_repo_call(
            repo.update_activity(updated),
            detail="Failed to update activity.",
            log_message=f"update_activity failed for user_id={user_id} activity_id={activity_id}",
        )
    except RecordNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Activity not found.") from exc
    except ActivityUpdateConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        logger.exception(
            "update_activity failed for user_id=%s activity_id=%s", user_id, activity_id
        )
        raise HTTPException(status_code=503, detail="Failed to update activity.") from exc
    if date_changed or sport_changed or recheck_match:
        return await _best_effort_rematch_corrected_activity(
            activity, date_changed=date_changed, check_date=recheck_match == "date"
        )
    return activity, None


def _activity_correction_response(
    activity: Activity, matched: dict[str, object] | None
) -> dict[str, object]:
    response: dict[str, object] = {
        "activity": activity.model_dump(mode="json"),
        "status": "updated",
    }
    if matched is not None:
        response["matched_plan_workout"] = matched
    return response


async def _update_activity_from_text(
    user_id: str, activity_id: str, text: str
) -> Mapping[str, object]:
    from backend.services.activity_text import (
        ActivityTextExtractionUnavailable,
        merge_activity_text_update,
    )

    existing = await _get_activity_for_update(user_id, activity_id)
    profile, thresholds = await _load_activity_profile_and_thresholds(user_id)
    try:
        result = await merge_activity_text_update(
            existing, text, profile=profile, thresholds=thresholds
        )
    except ActivityTextExtractionUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    activity, matched = await _persist_activity_correction(existing, result.activity)
    return {
        **_activity_correction_response(activity, matched),
        "rejected_updates": result.rejected_updates,
    }


class UpdateActivityRequest(ActivityCorrection):
    activity_id: UUID


@app.post("/api/engine/update-activity")
async def update_activity_endpoint(
    payload: UpdateActivityRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    existing = await _get_activity_for_update(user_context.user_id, str(payload.activity_id))
    try:
        updated, changed_fields = apply_activity_correction(existing, payload)
    except ActivityDateCorrectionError as exc:
        raise HTTPException(
            status_code=422, detail={"field": "activity_date", "reason": str(exc)}
        ) from exc
    matched = None
    recheck_match: Literal["sport", "date"] | None = None
    if payload.activity_date is not None:
        recheck_match = "date"
    elif payload.sport is not None:
        recheck_match = "sport"
    if changed_fields:
        # A FIT date selects a historical threshold; non-FIT date-only edits just move
        # the existing load to the right day (including a provider's imported TSS).
        if "sport" in changed_fields or (
            "activity_date" in changed_fields and updated.source == "fit_upload"
        ):
            await _rescore_corrected_activity(updated)
        updated, matched = await _persist_activity_correction(
            existing, updated, recheck_match=recheck_match
        )
    elif recheck_match:
        # The correction and the link use separate transactions. An equivalent retry can
        # finish a failed unlink or match without rewriting the activity or a valid link.
        updated, matched = await _best_effort_rematch_corrected_activity(
            updated, check_date=recheck_match == "date"
        )
    return {**_activity_correction_response(updated, matched), "changed_fields": changed_fields}


async def _rescore_corrected_activity(activity: Activity) -> None:
    if activity.source == "fit_upload":
        try:
            await rescore_corrected_fit(repo, activity, datetime.now(UTC))
        except TrainingLoadUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return
    has_intervals_tss = activity.source == "intervals_sync" and activity.tss is not None
    if has_intervals_tss or has_image_tss(activity):
        # Move the supplied score to the corrected sport rather than replacing the
        # Intervals full-stream score or the value read from the screenshot with an estimate.
        return
    profile, thresholds = await _load_activity_profile_and_thresholds(activity.user_id)
    recompute_activity_load(activity, profile, thresholds)


@app.post("/api/engine/save-activity-from-text")
async def save_activity_from_text(
    payload: SaveActivityFromTextRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    from backend.services.activity_text import (
        ActivityTextExtractionUnavailable,
        build_activity_from_text,
    )

    if not payload.text.strip():
        raise HTTPException(status_code=422, detail="Activity text must not be empty.")

    if payload.activity_id is not None:
        activity_id = payload.activity_id.strip()
        if not activity_id:
            raise HTTPException(status_code=422, detail="Activity id must not be empty.")
        return await _update_activity_from_text(user_context.user_id, activity_id, payload.text)

    profile, thresholds = await _load_activity_profile_and_thresholds(user_context.user_id)
    try:
        result = await build_activity_from_text(
            payload.text,
            user_id=user_context.user_id,
            profile=profile,
            thresholds=thresholds,
        )
    except ActivityTextExtractionUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if result.activity is None:
        logger.info(
            "save_activity_from_text user_id=%s status=needs_clarification missing=%s",
            user_context.user_id,
            result.missing,
        )
        return {
            "missing": result.missing,
            "raw_extraction": result.raw_extraction,
            "status": "needs_clarification",
        }
    return await _persist_extracted_activity(
        user_context.user_id, result.activity, calling_endpoint="save_activity_from_text"
    )


def _image_object_key(user_id: str, image_url: str | None) -> str | None:
    if not image_url:
        return None
    return verified_image_object_key(
        user_id, r2_service.resolve_object_key(object_key=image_url, public_url=image_url)
    )


def _prepare_image_rows(
    payload: SaveActivitiesFromImageRequest,
    existing: list[Activity],
    *,
    user_id: str,
    image_object_key: str | None,
    load_inputs: tuple[_AthleteProfile, list[SportThreshold]],
) -> tuple[list[dict[str, object]], list[tuple[dict[str, object], Activity]]]:
    """One result per row, plus the activities to write with the result each one fills in.

    Every activity is built before the first write, so an unexpected build error fails the
    call while nothing is saved, instead of hiding rows that were already written.
    """
    decisions = plan_image_rows(
        payload.activities,
        existing,
        today=datetime.now(UTC).date(),
        image_object_key=image_object_key,
    )
    results: list[dict[str, object]] = []
    to_save: list[tuple[dict[str, object], Activity]] = []
    for index, (row, decision) in enumerate(zip(payload.activities, decisions, strict=True)):
        result: dict[str, object] = {"index": index}
        results.append(result)
        if decision.status == "invalid":
            result.update(status="invalid", reason=decision.reason)
            continue
        if decision.status == "needs_confirmation":
            result.update(
                status=decision.status,
                reason=decision.reason,
                confirmation_token=decision.confirmation_token,
                possible_existing_activities=[
                    activity_brief(a) for a in decision.possible_existing
                ],
                possible_existing_activity=(
                    activity_brief(decision.existing) if decision.existing is not None else None
                ),
            )
            continue
        if decision.existing is not None:
            result.update(status="duplicate", existing_activity=activity_brief(decision.existing))
            continue
        activity = build_image_activity(
            row,
            user_id=user_id,
            source_app=payload.source_app,
            image_object_key=image_object_key,
        )
        if row.tss is None:
            recompute_activity_load(activity, *load_inputs)
        to_save.append((result, activity))
    return results, to_save


async def _commit_image_rows(
    payload: SaveActivitiesFromImageRequest, user_id: str, image_object_key: str | None
) -> tuple[list[dict[str, object]], list[tuple[dict[str, object], Activity]]]:
    dates = [row.activity_date for row in payload.activities]
    window = (min(dates), max(dates))
    snapshot = await _activity_repo_call(
        repo.save_image_activity_batch(user_id, window=window, image_key=image_object_key),
        detail="Failed to load activities.",
        log_message=f"image duplicate candidates failed for user_id={user_id}",
    )
    load_inputs = await _load_activity_profile_and_thresholds(user_id)
    # Replan when a concurrent save changes the candidates. The database checks our
    # decision's snapshot under the same lock and transaction as the inserts.
    for _ in range(3):
        results, to_save = _prepare_image_rows(
            payload,
            snapshot.candidates,
            user_id=user_id,
            image_object_key=image_object_key,
            load_inputs=load_inputs,
        )
        if not to_save:
            return results, []
        outcome = await _activity_repo_call(
            repo.save_image_activity_batch(
                user_id,
                window=window,
                image_key=image_object_key,
                expected_snapshot=snapshot.token,
                activities=[activity for _, activity in to_save],
            ),
            detail="Could not confirm the image save.",
            log_message=f"image batch save failed for user_id={user_id}",
        )
        if isinstance(outcome, ImageActivitySnapshot):
            snapshot = outcome
            continue
        saved = []
        for (result, _), created in zip(to_save, outcome, strict=True):
            if created is None:
                result["status"] = "failed"
            else:
                result.update(status="saved", activity=activity_brief(created))
                saved.append((result, created))
        return results, saved
    raise HTTPException(status_code=503, detail="The activity log changed; retry the image save.")


@app.post("/api/engine/save-activities-from-image")
async def save_activities_from_image(
    payload: SaveActivitiesFromImageRequest,
    user_context: UserContext = Depends(require_scope("metrics:write")),
) -> Mapping[str, object]:
    """Save workouts the coach read from an athlete's image, one result per row (#700)."""
    user_id = user_context.user_id
    image_object_key = _image_object_key(user_id, payload.image_url)
    results, saved_rows = await _commit_image_rows(payload, user_id, image_object_key)
    for result, created in saved_rows:
        # Recording metrics does not grant permission to change a training plan.
        if "plans:write" not in user_context.scopes:
            continue
        # Best-effort, as on the other write paths: get-compliance-summary matches again at
        # read time under the same revision guard, so a retry that finds this row as a
        # duplicate leaves no match behind.
        matched = await _try_match_activity_to_plan(user_id, created, guard_revision=True)
        # A write-only grant must not receive plan identifiers or titles.
        if matched is not None and "plans:read" in user_context.scopes:
            result["matched_plan_workout"] = matched
    counts = Counter(str(result["status"]) for result in results)
    logger.info("save_activities_from_image user_id=%s counts=%s", user_id, dict(counts))
    response: dict[str, object] = {
        "status": "processed",
        "saved_count": counts["saved"],
        "duplicate_count": counts["duplicate"],
        "needs_confirmation_count": counts["needs_confirmation"],
        "invalid_count": counts["invalid"],
        "failed_count": counts["failed"],
        "image_reference_saved": image_object_key is not None and counts["saved"] > 0,
        "results": results,
    }
    saved = [result for result in results if result["status"] == "saved"]
    try:
        rebuild = await _refresh_uploaded_load(user_id, saved)
    except Exception:  # the rows are committed, so a refresh fault must not hide them
        # The activities trigger has already queued the rebuild for the next load read.
        logger.exception("save_activities_from_image load refresh failed user_id=%s", user_id)
        rebuild = "pending"
    if rebuild:
        response["load_rebuild"] = rebuild
    return response


async def _add_planned_fit_sport_hint(activity: Activity) -> None:
    raw = activity.raw_extraction
    if (
        not raw
        or raw.get("fit_session_count") != 1
        or raw.get("sport_confidence") != "low"
        or raw.get("sport_candidates")
        or activity.started_at is None
        or not is_ambiguous_fit_sport(activity.declared_sport, raw.get("sub_sport"))
    ):
        return
    day = activity.activity_date
    try:
        plan = await repo.get_active_plan(activity.user_id)
        if plan is None or plan.id is None or not plan.start_date <= day <= plan.end_date:
            return
        workouts = await repo.list_plan_workouts_between(activity.user_id, start=day, end=day)
    except (httpx.HTTPError, PostgRESTAPIError, RepositoryNotConfiguredError):
        # Optional contextual evidence, never a prerequisite for saving the recording.
        logger.exception("FIT sport hint unavailable user_id=%s", activity.user_id)
        return
    if candidate := planned_fit_sport_candidate(day, (w for w in workouts if w.plan_id == plan.id)):
        raw["sport_candidates"] = [candidate]


async def _persist_extracted_activity(
    user_id: str,
    extracted: Activity,
    *,
    calling_endpoint: ActivityPersistenceEndpoint,
    content_hash: str | None = None,
) -> Mapping[str, object]:
    if extracted.source == "fit_upload":
        await _add_planned_fit_sport_hint(extracted)
        extracted = await score_uploaded_fit(repo, extracted, datetime.now(UTC))
    try:
        activity = await _activity_repo_call(
            repo.create_activity(extracted, content_hash=content_hash),
            detail="Failed to save activity.",
            log_message=f"create_activity failed for user_id={user_id}",
        )
    except RuntimeError as exc:
        logger.exception("create_activity failed for user_id=%s", user_id)
        raise HTTPException(status_code=503, detail="Failed to save activity.") from exc
    return await _finalize_persisted_activity(user_id, activity, calling_endpoint=calling_endpoint)


async def _finalize_persisted_activity(
    user_id: str,
    activity: Activity,
    *,
    calling_endpoint: ActivityPersistenceEndpoint,
) -> Mapping[str, object]:
    logger.info("%s user_id=%s status=saved", calling_endpoint, user_id)
    matched = await _try_match_activity_to_plan(user_id, activity)
    response: dict[str, object] = {
        # Pairs with kind: "course" so the coach can tell a saved workout from an
        # analyzed route without inspecting which keys happen to be present.
        "kind": "activity",
        "activity": activity.model_dump(mode="json"),
        "status": "saved",
    }
    if matched is not None:
        response["matched_plan_workout"] = matched
    return response


TrainingModelRequest = Literal["auto", "longevity", "performance", "recovery_return"]
WorkoutTypeRequest = Literal[
    "recovery",
    "endurance",
    "tempo",
    "sweet_spot",
    "threshold",
    "vo2max",
    "anaerobic",
    "sprint",
    "race",
    "strength",
    "mobility",
    "rest",
    "long_run",
    "long_ride",
    "brick",
    "interval",
    "fartlek",
    "hill_repeats",
]


class ExplicitPlanWorkoutRequest(BaseModel):
    description: str | None
    phase_name: str | None
    sport: str = Field(min_length=1)
    # Zero is a real prescription (a rest day is 0 minutes), mirroring target_tss.
    target_distance_meters: float | None = Field(ge=0)
    target_duration_minutes: int | None = Field(ge=0)
    target_tss: float | None = Field(ge=0)
    title: str = Field(min_length=1)
    workout_date: date
    workout_type: WorkoutTypeRequest


class GeneratePlanStructureRequest(BaseModel):
    goal_id: str | None = None
    title: str | None = Field(default=None, min_length=1)
    training_model: TrainingModelRequest = "auto"
    workouts: list[ExplicitPlanWorkoutRequest] | None = Field(
        default=None, min_length=1, max_length=_MAX_EXPLICIT_PLAN_WORKOUTS
    )


_WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _build_explicit_plan_workouts(
    entries: list[ExplicitPlanWorkoutRequest],
    *,
    user_id: str,
    plan_id: str,
    start_date: date,
) -> list[PlanWorkout]:
    return [
        PlanWorkout(
            plan_id=plan_id,
            user_id=user_id,
            workout_date=entry.workout_date,
            day_of_week=entry.workout_date.weekday(),
            week_number=((entry.workout_date - start_date).days // 7) + 1,
            phase_name=entry.phase_name,
            sport=entry.sport,
            title=entry.title,
            description=entry.description,
            workout_type=entry.workout_type,
            target_duration_minutes=entry.target_duration_minutes,
            target_distance_meters=entry.target_distance_meters,
            target_tss=entry.target_tss,
            status="scheduled",
        )
        for entry in sorted(entries, key=lambda item: item.workout_date)
    ]


def _build_explicit_training_plan(
    payload: GeneratePlanStructureRequest,
    *,
    user_id: str,
    target_goal: Goal | None,
) -> tuple[TrainingPlan, str, int]:
    entries = payload.workouts
    if entries is None:  # pragma: no cover - guarded by the endpoint branch
        raise ValueError("Explicit plan workouts are required.")

    ordered_entries = sorted(entries, key=lambda item: item.workout_date)
    plan_start = ordered_entries[0].workout_date
    plan_end = ordered_entries[-1].workout_date
    total_weeks = ((plan_end - plan_start).days // 7) + 1
    duration_minutes = [entry.target_duration_minutes for entry in ordered_entries]
    tss_targets = [entry.target_tss for entry in ordered_entries]
    plan = TrainingPlan(
        user_id=user_id,
        title=payload.title
        or (f"Plan: {target_goal.title}" if target_goal else "Custom training plan"),
        plan_type=(
            "full_cycle"
            if target_goal and target_goal.target_date
            else "mesocycle"
            if total_weeks > 1
            else "weekly"
        ),
        status="active",
        start_date=plan_start,
        end_date=plan_end,
        target_goal_id=target_goal.id if target_goal else None,
        phases=[],
        # Explicit plans prescribe every workout verbatim, so there is no
        # generated training model behind them — omit the vestigial
        # training_model/source metadata that only applies to composed plans.
        generation_context={"plan_mode": "explicit"},
        weekly_tss_target=(
            round(sum(value for value in tss_targets if value is not None) / total_weeks, 1)
            if all(value is not None for value in tss_targets)
            else None
        ),
        weekly_hours_target=(
            round(
                sum(value for value in duration_minutes if value is not None) / 60 / total_weeks,
                1,
            )
            if all(value is not None for value in duration_minutes)
            else None
        ),
    )
    plan_sport = (target_goal.sport if target_goal else None) or ordered_entries[0].sport
    return plan, plan_sport, total_weeks


async def _persist_training_plan_with_workouts(
    *,
    user_id: str,
    plan: TrainingPlan,
    prepare_workouts: Callable[[str], Awaitable[list[PlanWorkout]]],
) -> tuple[TrainingPlan, list[PlanWorkout]]:
    persisted_plan = None
    prior_plan = None
    try:
        # Capture the plan being superseded *before* the insert so we can clean up
        # its future scheduled workouts and leave one coherent calendar timeline.
        prior_plan = await repo.get_active_plan(user_id)
        persisted_plan = await repo.create_training_plan(plan)
        workouts = await prepare_workouts(persisted_plan.id or "")
        persisted_workouts = await repo.create_plan_workouts(workouts)
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    # PostgRESTAPIError stays caught locally (not delegated to _handle_postgrest_error):
    # this is a server-composed write, and the block runs compensating cleanup (supersede
    # the partial plan below) that must happen on any persistence failure. A mid-write
    # integrity error here is a server-side fault -> 503, not a client 422.
    except (PostgRESTAPIError, httpx.HTTPError, RuntimeError, ValueError) as exc:
        logger.exception("generate_plan: persistence failed user_id=%s", user_id)
        if persisted_plan is not None and persisted_plan.id:
            # Don't leave a workout-less plan active (create_training_plan
            # already superseded the previous one). Best-effort cleanup.
            try:
                await repo.update_training_plan_status(user_id, persisted_plan.id, "superseded")
            except Exception:
                logger.exception(
                    "generate_plan: failed to supersede partial plan user_id=%s plan_id=%s",
                    user_id,
                    persisted_plan.id,
                )
        raise HTTPException(status_code=503, detail="Failed to persist training plan.") from exc

    # The new plan and its workouts are durably persisted at this point. Cleaning up
    # the superseded plan's future scheduled workouts is strictly best-effort and must
    # run *outside* the compensation-guarded block above: the calendar read already
    # scopes to the active plan at read time (`_scope_planned_workouts_to_active_plan`,
    # #315), so leftover future rows are already hidden. A cleanup failure here is
    # benign and must never supersede the plan we just committed (which would leave the
    # athlete with no active plan and a misleading 503).
    if prior_plan is not None and prior_plan.id:
        try:
            _ = await repo.delete_future_scheduled_workouts(user_id, prior_plan.id, plan.start_date)
        except (PostgRESTAPIError, httpx.HTTPError, RuntimeError, ValueError):
            logger.exception(
                "generate_plan: superseded-plan cleanup failed (read-time scoping still hides "
                "the stale rows) user_id=%s prior_plan_id=%s",
                user_id,
                prior_plan.id,
            )

    return persisted_plan, persisted_workouts


async def _load_for_plan_generation(user_id: str, *, required: bool) -> DailyLoadSnapshot | None:
    """Read current training load for plan generation.

    Generated plans fail with 503 when load refresh is unavailable instead of
    falling back to zero CTL; exact plans save verbatim and skip load_check.
    """
    try:
        return await repo.get_latest_load(user_id)
    except TrainingLoadUnavailableError as exc:
        if required:
            raise HTTPException(
                status_code=503,
                detail="Current training load is unavailable. Try again shortly.",
            ) from exc
        return None


async def _load_plan_schedule(user_id: str) -> ScheduleAvailability | None:
    try:
        return await repo.get_schedule(user_id)
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        logger.exception("generate_plan: failed to load schedule user_id=%s", user_id)
        raise HTTPException(status_code=503, detail="Failed to persist training plan.") from exc


async def _exact_plan_baseline_is_clear(
    user_id: str, entries: list[ExplicitPlanWorkoutRequest]
) -> bool:
    from backend.engine.load_progression import DAYS_PER_WEEK

    start = min(entry.workout_date for entry in entries)
    # Actual activity after the snapshot is absent from this prescription-only
    # projection. Check only the portion of the plan that can be graded.
    end = min(
        date.today(),
        max(entry.workout_date for entry in entries),
        start + timedelta(days=_LOAD_CHECK_MAX_WEEKS * DAYS_PER_WEEK - 1),
    )
    return not await _baseline_has_unaccounted_activity(user_id, start, end)


async def _schedule_for_exact_plan_grade(
    user_id: str,
) -> tuple[ScheduleAvailability | None, bool]:
    """Schedule for grading an exact plan, and whether grading can proceed.

    Exact plans save the submitted workouts verbatim; the schedule only feeds the
    load_check. An unavailable database skips the grade instead of failing the save.
    """
    try:
        return await repo.get_schedule(user_id), True
    except PostgRESTAPIError as exc:
        # A grade-only read can tolerate PostgREST connection and pool outages.
        # Leave other SQL/API errors to the shared handler; don't hide bad data.
        if exc.code not in {"PGRST000", "PGRST001", "PGRST002", "PGRST003"}:
            raise
        logger.warning("generate_plan: schedule unavailable user_id=%s", user_id, exc_info=True)
    except httpx.HTTPError:
        logger.warning("generate_plan: schedule unavailable user_id=%s", user_id, exc_info=True)
    return None, False


async def _load_plan_overrides(user_id: str, *, start: date, end: date) -> list[ScheduleOverride]:
    try:
        return await repo.list_schedule_overrides_between(user_id, start=start, end=end)
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        logger.exception("generate_plan: failed to load schedule overrides user_id=%s", user_id)
        raise HTTPException(status_code=503, detail="Failed to persist training plan.") from exc


def _composer_policy(
    training_model: str, tss_per_hour: object, *, weekly_hours: float | None = None
) -> PlanComposerPolicy:
    """Composer policy for a plan; a stored ramp density sizes session durations (#631)."""
    model = cast(
        TrainingModel,
        training_model
        if training_model in ("performance", "longevity", "recovery_return")
        else "performance",
    )
    if isinstance(tss_per_hour, int | float) and tss_per_hour > 0:
        return PlanComposerPolicy(
            training_model=model, easy_tss_per_hour=float(tss_per_hour), weekly_hours=weekly_hours
        )
    return PlanComposerPolicy(training_model=model, weekly_hours=weekly_hours)


def _select_training_model(
    requested: TrainingModelRequest, target_goal: Goal | None
) -> tuple[Literal["longevity", "performance", "recovery_return"], str]:
    if requested != "auto":
        return requested, "explicit"
    if target_goal is not None and target_goal.goal_type in {"event", "mountain", "improvement"}:
        return "performance", "auto"
    return "longevity", "auto"


# Keyword-only request-scoped facts (athlete, goal, model choice, load inputs) that
# the endpoint already holds separately; a bundle type would only rename them.
def _build_composed_training_plan(  # noqa: PLR0913
    *,
    user_id: str,
    profile: _AthleteProfile,
    target_goal: Goal | None,
    training_model: str,
    training_model_source: str,
    load_inputs: _LoadInputs,
) -> tuple[TrainingPlan, str, PlanSkeleton]:
    """Build the skeleton and plan row for a generated (non-explicit) plan.

    Performance plans ramp CTL toward the goal within the Load Calibration band
    (#631); longevity and recovery-return plans keep their gentle fixed ramps.
    """
    from backend.engine.load_progression import build_weeks_per_block
    from backend.engine.periodization import EventTooSoonError, build_plan_skeleton
    from backend.services.nutrition_focus import derive_nutrition_focus

    try:
        skeleton = build_plan_skeleton(
            current_ctl=load_inputs.current_ctl,
            target_date=target_goal.target_date if target_goal else None,
            available_hours_per_week=load_inputs.available_hours,
            goal_type=target_goal.goal_type if target_goal else "maintenance",
            # Block shape follows usual load, not age (#610 decision 14): 3:1, or 2:1 for
            # very low load. The legacy interval includes the reduced week.
            recovery_week_frequency=build_weeks_per_block(load_inputs.current_ctl) + 1,
            goal_directed=training_model == "performance",
            target_ctl=load_inputs.target_ctl,
            tss_per_hour=load_inputs.tss_per_hour,
        )
    except EventTooSoonError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    # Tag each phase with deterministic, athlete-tailored fueling guidance so the
    # plan itself carries nutrition context (issue #53). Stored on the phases
    # jsonb → surfaced to the coach and calendar without a schema change.
    for phase in skeleton.phases:
        phase.nutrition_focus = derive_nutrition_focus(phase.focus, profile.dietary_restrictions)
    plan_sport = (
        (target_goal.sport if target_goal else None)
        or (profile.primary_sports[0] if profile.primary_sports else None)
        or "cycling"
    )
    generation_context: dict[str, object] = {
        "training_model": training_model,
        "training_model_source": training_model_source,
    }
    if skeleton.load_progression is not None:
        progression = skeleton.load_progression.to_dict()
        if len(skeleton.load_progression.weeks) < skeleton.total_weeks:
            # Event phases include the taper, but the ramp models loading weeks only.
            progression["ends_before_taper"] = True
        generation_context["load_progression"] = progression
        # Keep the composition input independent of the rounded ramp display.
        generation_context["composer_tss_per_hour"] = skeleton.load_progression.tss_per_hour
    plan = TrainingPlan(
        user_id=user_id,
        title=(f"Plan: {target_goal.title}" if target_goal else "Rolling training plan"),
        plan_type="full_cycle" if target_goal and target_goal.target_date else "weekly",
        status="active",
        start_date=skeleton.start_date,
        end_date=skeleton.end_date,
        target_goal_id=target_goal.id if target_goal else None,
        phases=[p.to_dict() for p in skeleton.phases],
        generation_context=generation_context,
        weekly_tss_target=round(skeleton.starting_weekly_tss, 1),
        weekly_hours_target=load_inputs.available_hours,
    )
    return plan, plan_sport, skeleton


def _scheduled_plan_response(
    workouts: list[PlanWorkout], total_weeks: int, *, explicit: bool
) -> dict[str, object]:
    if explicit:
        return {
            "scheduled_workouts": [
                {
                    "workout_date": workout.workout_date.isoformat(),
                    "day_name": _WEEKDAY_NAMES[workout.day_of_week],
                    "sport": workout.sport,
                    "title": workout.title,
                }
                for workout in sorted(workouts, key=lambda item: item.workout_date)
            ]
        }
    # Phase/ramp targets express intent; this is what actually fit the schedule.
    scheduled_tss = [0.0] * total_weeks
    for workout in workouts:
        scheduled_tss[workout.week_number - 1] += workout.target_tss or 0.0
    return {"scheduled_weekly_tss": [round(tss, 1) for tss in scheduled_tss]}


def _goals_not_past(goals: list[Goal]) -> list[Goal]:
    """Drop goals whose target date is before today (UTC); undated goals never expire."""
    today = datetime.now(UTC).date()
    return [g for g in goals if g.target_date is None or g.target_date >= today]


def _resolve_plan_target_goal(
    payload: GeneratePlanStructureRequest, active_goals: list[Goal], *, user_id: str
) -> Goal | None:
    """Pick the goal a generated plan targets, never one whose date already passed (#701).

    A goal whose date passed is finished even when nobody marked it completed, so it
    must neither be chosen by default nor steer a new plan's sport and phases.
    """
    goals = _goals_not_past(active_goals)
    if payload.goal_id:
        if target_goal := next((g for g in goals if g.id == payload.goal_id), None):
            return target_goal
        if finished := next((g for g in active_goals if g.id == payload.goal_id), None):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Goal '{finished.title}' target date has passed ({finished.target_date}). "
                    "Mark it complete or abandoned with update_goals, then plan toward a "
                    "current goal or omit goal_id."
                ),
            )
        if payload.workouts is not None:
            raise HTTPException(
                status_code=404,
                detail="goal_id does not match an active goal for this athlete.",
            )
        logger.warning(
            "generate_plan: goal_id not found; no target goal user_id=%s goal_id=%s",
            user_id,
            payload.goal_id,
        )
        return None
    return goals[0] if goals and payload.workouts is None else None


# Goal resolution and the explicit-vs-composed workout branches share request-scoped
# state; splitting them would thread that state through several helpers for no gain.
@app.post("/api/engine/generate-plan-structure")
async def generate_plan_structure(  # noqa: C901
    payload: GeneratePlanStructureRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    from backend.engine.thresholds import estimate_ctl_ceiling

    user_id = user_context.user_id
    profile = await repo.get_athlete_profile(user_id)
    target_goal = _resolve_plan_target_goal(
        payload, await repo.list_active_goals(user_id), user_id=user_id
    )

    training_model, training_model_source = _select_training_model(
        payload.training_model, target_goal
    )

    explicit_entries = payload.workouts
    latest_load = await _load_for_plan_generation(user_id, required=explicit_entries is None)
    # An exact plan starts at its earliest workout. Only grade from the preceding
    # day's CTL: earlier snapshots leave unknown load, and later ones overlap the plan.
    grade_explicit = (
        explicit_entries is not None
        and latest_load is not None
        and min(entry.workout_date for entry in explicit_entries) - latest_load.snapshot_date
        == timedelta(days=1)
    )
    schedule: ScheduleAvailability | None = None
    if explicit_entries is None:
        schedule = await _load_plan_schedule(user_id)
    elif grade_explicit:
        grade_explicit = await _exact_plan_baseline_is_clear(user_id, explicit_entries)
        if grade_explicit:
            schedule, grade_explicit = await _schedule_for_exact_plan_grade(user_id)
    needs_density = training_model == "performance" if explicit_entries is None else grade_explicit
    load_inputs = _load_inputs(
        profile=profile,
        schedule=schedule,
        latest_load=latest_load,
        target_ctl=target_goal.target_ctl if target_goal else None,
        tss_per_hour=await _load_density(user_id) if needs_density else None,
    )
    ceiling = estimate_ctl_ceiling(profile.age, profile.biological_sex or "not_specified")

    load_check: dict[str, object] | None = None
    if explicit_entries is not None:
        plan, plan_sport, total_weeks = _build_explicit_training_plan(
            payload,
            user_id=user_id,
            target_goal=target_goal,
        )
        skeleton = None
        if grade_explicit:
            load_check = _explicit_plan_load_check(
                explicit_entries, start=plan.start_date, inputs=load_inputs
            )
    else:
        plan, plan_sport, skeleton = _build_composed_training_plan(
            user_id=user_id,
            profile=profile,
            target_goal=target_goal,
            training_model=training_model,
            training_model_source=training_model_source,
            load_inputs=load_inputs,
        )
        total_weeks = skeleton.total_weeks

    overrides: list[ScheduleOverride] = []
    if explicit_entries is None:
        overrides = await _load_plan_overrides(user_id, start=plan.start_date, end=plan.end_date)
    composer_density = (
        skeleton.load_progression.tss_per_hour
        if skeleton is not None and skeleton.load_progression is not None
        else None
    )

    async def prepare_workouts(plan_id: str) -> list[PlanWorkout]:
        if explicit_entries is not None:
            return _build_explicit_plan_workouts(
                explicit_entries,
                user_id=user_id,
                plan_id=plan_id,
                start_date=plan.start_date,
            )

        from backend.services.plan_composer import compose_plan_workouts

        assert skeleton is not None
        return compose_plan_workouts(
            skeleton,
            user_id=user_id,
            plan_id=plan_id,
            sport=plan_sport,
            weekly_pattern=schedule.weekly_pattern if schedule else None,
            overrides=overrides,
            policy=_composer_policy(
                training_model, composer_density, weekly_hours=load_inputs.available_hours
            ),
        )

    persisted_plan, persisted_workouts = await _persist_training_plan_with_workouts(
        user_id=user_id,
        plan=plan,
        prepare_workouts=prepare_workouts,
    )

    response: dict[str, object] = {
        "plan_mode": "explicit" if explicit_entries is not None else "generated",
        "plan_id": persisted_plan.id,
        "sport": plan_sport,
        # Explicit plans have no generated training model; suppress the field so
        # the coach doesn't mislabel a bespoke schedule as a generic model.
        "training_model": None if explicit_entries is not None else training_model,
        "workouts_created": len(persisted_workouts),
        "total_weeks": total_weeks,
        "start_date": plan.start_date.isoformat(),
        "end_date": plan.end_date.isoformat(),
        "starting_weekly_tss": (
            round(plan.weekly_tss_target) if plan.weekly_tss_target is not None else None
        ),
        "phases": [{**p, "target_weekly_tss": round(p["target_weekly_tss"])} for p in plan.phases],
        "target_goal": target_goal.model_dump(mode="json") if target_goal else None,
        "ctl_ceiling": {
            "age_bracket": ceiling.age_bracket,
            "committed_amateur_ctl": ceiling.committed_amateur_ctl,
        },
        "load_progression": (plan.generation_context or {}).get("load_progression"),
    }
    if load_check is not None:
        response["load_check"] = load_check
    response.update(
        _scheduled_plan_response(
            persisted_workouts, total_weeks, explicit=explicit_entries is not None
        )
    )

    logger.info(
        "plan generated user_id=%s plan_id=%s mode=%s weeks=%d workouts=%d goal_type=%s",
        user_id,
        persisted_plan.id,
        response["plan_mode"],
        response["total_weeks"],
        len(persisted_workouts),
        target_goal.goal_type if target_goal else "maintenance",
    )
    return response


class AdjustPlanRequest(BaseModel):
    plan_id: str = Field(min_length=1)
    reason: str = Field(min_length=1)


def _rebuild_skeleton(plan: TrainingPlan):
    """Reconstruct a PlanSkeleton from a persisted plan's stored ``phases``.

    Recomposing from the plan's *own* skeleton (rather than a fresh one) keeps the
    periodization ramp continuous across an adjust, so future weeks stay faithful
    to the original build.
    """
    from backend.engine.periodization import PhasePlan, PlanSkeleton

    phases = [
        PhasePlan(
            name=str(p["name"]),
            start_week=int(p["start_week"]),
            end_week=int(p["end_week"]),
            focus=str(p["focus"]),
            target_weekly_tss=float(p["target_weekly_tss"]),
            z1_z2_pct=int(p["z1_z2_pct"]),
            max_hiit_per_week=int(p["max_hiit_per_week"]),
            description=str(p.get("description", "")),
            # Preserve fueling guidance across an adjust; older plans lack the key.
            nutrition_focus=str(p.get("nutrition_focus", "")),
        )
        for p in plan.phases
    ]
    total_weeks = max((phase.end_week for phase in phases), default=0)
    return PlanSkeleton(
        phases=phases,
        total_weeks=total_weeks,
        start_date=plan.start_date,
        end_date=plan.end_date,
        starting_weekly_tss=plan.weekly_tss_target or 0.0,
    )


@app.post("/api/engine/adjust-plan")
async def adjust_plan(
    payload: AdjustPlanRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    """Edit the active plan's *future scheduled* workouts in place (feedback loop).

    Unlike full generation, adjust never spawns a new plan: it recomposes only the
    remaining weeks on the same ``plan_id``, preserving completed/matched history
    (and therefore compliance %) untouched.
    """
    from backend.services.plan_composer import compose_plan_workouts

    user_id = user_context.user_id
    today = datetime.now(UTC).date()
    from_date = today + timedelta(days=1)

    plan = await repo.get_active_plan(user_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="No active training plan to adjust.")
    if plan.id != payload.plan_id:
        raise HTTPException(
            status_code=409,
            detail="plan_id does not match the athlete's active plan.",
        )
    if (plan.generation_context or {}).get("plan_mode") == "explicit":
        raise HTTPException(
            status_code=409,
            detail=(
                "Exact-workout plans cannot be formula-adjusted. Regenerate the plan with the "
                "complete revised workout schedule."
            ),
        )
    # plan.id == payload.plan_id (a validated non-empty str); use it downstream.
    plan_id = payload.plan_id

    try:
        # Sport lives on the workouts, not the plan; read it from surviving history.
        existing = await repo.list_plan_workouts(plan_id)
        plan_sport = existing[0].sport if existing else "cycling"
        # Future completed/matched workouts are history — never double-book a
        # recomposed session onto their dates. Derive this from the rows we already
        # fetched (no second query), so it is known *before* the destructive delete.
        surviving_dates = {
            w.workout_date
            for w in existing
            if w.workout_date >= from_date
            and (w.actual_activity_id is not None or w.status != "scheduled")
        }

        skeleton = _rebuild_skeleton(plan)
        schedule = await repo.get_schedule(user_id)
        # Composition fits whole plan weeks, including the elapsed days that are
        # filtered out afterward. Their dated caps must still enter that budget.
        elapsed_days = max(0, (from_date - plan.start_date).days)
        override_start = plan.start_date + timedelta(days=(elapsed_days // 7) * 7)
        overrides = await repo.list_schedule_overrides_between(
            user_id, start=override_start, end=plan.end_date
        )
        stored_context = plan.generation_context or {}
        density = stored_context.get("composer_tss_per_hour")
        stored_progression = stored_context.get("load_progression")
        if density is None and isinstance(stored_progression, dict):
            # Earlier plans persisted only the rounded ramp display.
            density = stored_progression.get("tss_per_hour")
        policy = _composer_policy(
            str(stored_context.get("training_model", "performance")),
            density,
            weekly_hours=plan.weekly_hours_target,
        )

        # Compose the replacement rows (pure computation) *before* deleting anything,
        # so a recomposition failure can never leave the plan with its future wiped.
        # delete and re-insert both target this plan_id, so insert-before-delete would
        # clobber the new rows; keep them adjacent to minimise the non-atomic window.
        recomposed = compose_plan_workouts(
            skeleton,
            user_id=user_id,
            plan_id=plan_id,
            sport=plan_sport,
            weekly_pattern=schedule.weekly_pattern if schedule else None,
            overrides=overrides,
            policy=policy,
            from_date=from_date,
        )
        to_insert = [w for w in recomposed if w.workout_date not in surviving_dates]
        deleted = await repo.delete_future_scheduled_workouts(user_id, plan_id, from_date)
        inserted = await repo.create_plan_workouts(to_insert)

        # Append an audit entry to generation_context so adjusts are traceable.
        context = dict(plan.generation_context or {})
        adjustments = list(context.get("adjustments", []))
        adjustments.append({"reason": payload.reason, "at": datetime.now(UTC).isoformat()})
        context["adjustments"] = adjustments
        await repo.update_training_plan_generation_context(user_id, plan_id, context)
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    # PostgRESTAPIError stays caught locally (not delegated to _handle_postgrest_error):
    # a failure mid-recompose of this server-composed write is a server-side fault → 503,
    # not a client 422, and it is grouped with RuntimeError/ValueError from composition.
    except (PostgRESTAPIError, httpx.HTTPError, RuntimeError, ValueError) as exc:
        logger.exception("adjust_plan: persistence failed user_id=%s plan_id=%s", user_id, plan_id)
        raise HTTPException(status_code=503, detail="Failed to adjust training plan.") from exc

    logger.info(
        "plan adjusted user_id=%s plan_id=%s deleted=%d inserted=%d reason=%r",
        user_id,
        plan_id,
        deleted,
        len(inserted),
        payload.reason,
    )
    return {
        "plan_id": plan_id,
        "status": "adjusted",
        "workouts_removed": deleted,
        "workouts_created": len(inserted),
        "from_date": from_date.isoformat(),
    }


async def _persist_workout_match(
    user_id: str,
    workout: PlanWorkout,
    activity: Activity,
    *,
    expected_revision: datetime | None = None,
) -> None:
    """Link a confident plan↔activity match on both sides."""
    revision_filter = (
        {"expected_activity_updated_at": expected_revision} if expected_revision else {}
    )
    await repo.match_plan_workout_to_activity(
        user_id=user_id,
        workout_id=workout.id or "",
        activity_id=activity.id or "",
        completion_source="auto_matched",
        **revision_filter,
    )


async def _try_match_activity_to_plan(
    user_id: str, activity: Activity, *, guard_revision: bool = False
) -> dict[str, object] | None:
    """Write-time glue: opportunistically match a just-saved activity.

    Best-effort by design — a matching failure must never fail the save that
    triggered it, so errors are logged and swallowed.
    """
    from backend.services.compliance import MATCH_MAX_DAY_OFFSET, match_activities_to_workouts

    try:
        window = timedelta(days=MATCH_MAX_DAY_OFFSET)
        planned = await repo.list_plan_workouts_between(
            user_id,
            start=activity.activity_date - window,
            end=activity.activity_date + window,
        )
        matches = match_activities_to_workouts(planned, [activity], today=datetime.now(UTC).date())
        if not matches:
            return None
        match = matches[0]
        await _persist_workout_match(
            user_id,
            match.workout,
            activity,
            # The DB guarantees a revision on each persisted activity. In the guarded RPC
            # it must still match under lock, not just when the application read this row.
            expected_revision=activity.updated_at if guard_revision else None,
        )
        logger.info(
            "activity auto-matched user_id=%s activity_id=%s plan_workout_id=%s",
            user_id,
            activity.id,
            match.workout.id,
        )
        return {
            "plan_workout_id": match.workout.id,
            "workout_date": match.workout.workout_date.isoformat(),
            "title": match.workout.title,
        }
    except Exception:
        logger.exception("post-save plan matching failed user_id=%s", user_id)
        return None


@app.post("/api/engine/get-compliance-summary")
async def get_compliance_summary(
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    """Read-time reconciliation + planned-versus-done summary for the coach."""
    from backend.services.compliance import (
        MATCH_MAX_DAY_OFFSET,
        build_compliance_summary,
        compliance_window,
        match_activities_to_workouts,
    )

    user_id = user_context.user_id
    today = datetime.now(UTC).date()

    try:
        plan = await repo.get_active_plan(user_id)
        if plan is None:
            return {
                "status": "no_active_plan",
                "message": "No active training plan; generate one to track compliance.",
            }

        start, _ = compliance_window(plan.start_date, today)
        match_margin = timedelta(days=MATCH_MAX_DAY_OFFSET)
        planned, activities = await asyncio.gather(
            repo.list_plan_workouts_between(user_id, start=start, end=today + match_margin),
            repo.list_activities_between(
                user_id, start=start - match_margin, end=today + match_margin
            ),
        )

        matches = match_activities_to_workouts(planned, activities, today=today)
        persisted_matches = []
        for match in matches:
            try:
                await _persist_workout_match(
                    user_id,
                    match.workout,
                    match.activity,
                    # Recheck under lock that the workout is still open and the activity
                    # unchanged, so a skip or correction made after this read is never
                    # replaced by an automatic completion.
                    expected_revision=match.activity.updated_at,
                )
            except (RecordNotFoundError, RuntimeError, PostgRESTAPIError) as exc:
                # Caught locally rather than by the shared PostgREST handler only for the
                # guarded RPC's 40001 (the workout or activity changed since this read);
                # any other SQLSTATE still propagates to it.
                if isinstance(exc, PostgRESTAPIError) and exc.code != "40001":
                    raise
                # A stale match (e.g. the workout or activity was deleted/reassigned/resolved
                # since the match was computed) must not abort the whole summary —
                # skip it and reconcile it again on the next read.
                logger.exception(
                    "get_compliance_summary: skipping stale match user_id=%s "
                    "plan_workout_id=%s activity_id=%s",
                    user_id,
                    match.workout.id,
                    match.activity.id,
                )
                continue
            persisted_matches.append(match)

        # Reflect the persisted matches in memory so the summary is built from
        # post-reconciliation state without a second round-trip.
        workout_to_activity = {m.workout.id: m.activity.id for m in persisted_matches}
        activity_to_workout = {m.activity.id: m.workout.id for m in persisted_matches}
        planned = [
            w.model_copy(
                update={
                    "status": "completed",
                    "actual_activity_id": workout_to_activity[w.id],
                    "completion_source": "auto_matched",
                }
            )
            if w.id in workout_to_activity
            else w
            for w in planned
        ]
        activities = [
            a.model_copy(update={"planned_workout_id": activity_to_workout[a.id]})
            if a.id in activity_to_workout
            else a
            for a in activities
        ]
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPError as exc:  # PostgREST → centralized _handle_postgrest_error
        logger.exception("get_compliance_summary failed user_id=%s", user_id)
        raise HTTPException(status_code=503, detail="Failed to load compliance data.") from exc

    summary = build_compliance_summary(plan, planned, activities, today=today)
    logger.info(
        "compliance summary user_id=%s plan_id=%s matches=%d pct=%s unconfirmed=%d",
        user_id,
        plan.id,
        len(persisted_matches),
        summary["compliance_pct"],
        summary["totals"]["unconfirmed"],
    )
    return summary


class FindPlanWorkoutRequest(BaseModel):
    """Look up planned workouts on/around a date to obtain a concrete id."""

    workout_date: date
    sport: str | None = None


@app.post("/api/engine/find-plan-workout")
async def find_plan_workout(
    payload: FindPlanWorkoutRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    """Resolve a loose date/sport description to concrete plan-workout ids.

    Gives the coach a reliable way to obtain a real ``plan_workout_id`` before
    calling resolve_plan_workout, instead of guessing one.
    """
    user_id = user_context.user_id
    window = timedelta(days=1)
    try:
        workouts = await repo.list_plan_workouts_between(
            user_id,
            start=payload.workout_date - window,
            end=payload.workout_date + window,
        )
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPError as exc:  # PostgREST → centralized _handle_postgrest_error
        logger.exception("find_plan_workout failed user_id=%s", user_id)
        raise HTTPException(status_code=503, detail="Failed to look up plan workouts.") from exc

    # Case-insensitive sport match: the coach supplies ``payload.sport`` loosely
    # (e.g. "Running"), while stored ``w.sport`` is canonical lowercase.
    sport = payload.sport.strip().casefold() if payload.sport else None
    candidates = [w for w in workouts if sport is None or ((w.sport or "").casefold() == sport)]
    # Closest to the requested date first so the coach's top candidate is the
    # most likely match.
    candidates.sort(
        key=lambda w: (abs((w.workout_date - payload.workout_date).days), w.workout_date)
    )
    return {
        "candidates": [
            {
                "plan_workout_id": w.id,
                "workout_date": w.workout_date.isoformat(),
                "sport": w.sport,
                "title": w.title,
                "workout_type": w.workout_type,
                "status": w.status,
                "target_duration_minutes": w.target_duration_minutes,
            }
            for w in candidates
        ]
    }


class ResolvePlanWorkoutRequest(BaseModel):
    """Explicit athlete/coach resolution of a planned workout."""

    plan_workout_id: str = Field(min_length=1)
    outcome: Literal["completed", "skipped"]
    activity_id: str | None = None
    source: Literal["athlete", "coach"] = "coach"

    @field_validator("plan_workout_id")
    @classmethod
    def _require_uuid(cls, value: str) -> str:
        # Reject fabricated/placeholder ids at the boundary (422) rather than letting
        # a non-UUID reach Postgres and surface as a confusing 503. Callers must resolve
        # a real id first (find_plan_workout / compliance summary).
        try:
            return str(UUID(value))
        except ValueError as exc:
            raise ValueError("plan_workout_id must be a valid UUID") from exc


async def _apply_workout_resolution(
    user_id: str, workout: PlanWorkout, payload: ResolvePlanWorkoutRequest
) -> PlanWorkout:
    if payload.outcome == "completed" and payload.activity_id:
        await repo.get_activity(user_id, payload.activity_id)
    return await repo.resolve_plan_workout_atomic(
        user_id=user_id,
        workout_id=workout.id or payload.plan_workout_id,
        outcome=payload.outcome,
        activity_id=payload.activity_id,
        source=payload.source,
    )


@app.post("/api/engine/resolve-plan-workout")
async def resolve_plan_workout(
    payload: ResolvePlanWorkoutRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    user_id = user_context.user_id
    try:
        workout = await repo.get_plan_workout(user_id, payload.plan_workout_id)
        updated = await _apply_workout_resolution(user_id, workout, payload)
    except RecordNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RepositoryNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    # PostgRESTAPIError propagates to the centralized _handle_postgrest_error handler,
    # which maps a client-fault SQLSTATE (e.g. 22P02 from a non-UUID id) to 422 and a
    # genuine outage to 503 — the behavior this endpoint's boundary validator and the
    # original 503 investigation established, now shared across every endpoint.
    except httpx.HTTPError as exc:
        logger.exception(
            "resolve_plan_workout failed user_id=%s workout_id=%s",
            user_id,
            payload.plan_workout_id,
        )
        raise HTTPException(status_code=503, detail="Failed to resolve plan workout.") from exc

    logger.info(
        "plan workout resolved user_id=%s workout_id=%s outcome=%s source=%s",
        user_id,
        payload.plan_workout_id,
        payload.outcome,
        payload.source,
    )
    return {"workout": updated.model_dump(mode="json")}


class ConfirmThresholdRequest(BaseModel):
    """Promote an estimated/file-derived sport threshold to user-confirmed."""

    sport: str  # cycling | running | swimming | ...


@app.post("/api/engine/confirm-threshold")
async def confirm_threshold(
    payload: ConfirmThresholdRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    """Mark the active sport threshold as user-confirmed.

    Sets estimation_method=manual, confidence=high, source=user.
    """
    user_id = user_context.user_id
    await repo.confirm_active_threshold(user_id, payload.sport)
    logger.info("threshold confirmed user_id=%s sport=%s", user_id, payload.sport)

    thresholds = await repo.get_active_thresholds(user_id)
    confirmed = next((t for t in thresholds if t.sport == payload.sport), None)
    return confirmed.model_dump(mode="json") if confirmed else {}


class ConfirmProfileMetricRequest(BaseModel):
    """Promote a profile-level estimated metric (max_hr, weight) to user-confirmed."""

    metric: str  # "max_hr" | "weight"


@app.post("/api/engine/confirm-profile-metric")
async def confirm_profile_metric(
    payload: ConfirmProfileMetricRequest,
    user_context: UserContext = Depends(require_user_context),
) -> Mapping[str, object]:
    allowed_metrics = {"max_hr", "weight"}
    if payload.metric not in allowed_metrics:
        raise HTTPException(status_code=400, detail=f"metric must be one of {allowed_metrics}")

    source_field = f"{payload.metric}_source"
    profile = await repo.update_athlete_profile_fields(user_context.user_id, {source_field: "user"})
    logger.info(
        "profile metric confirmed user_id=%s metric=%s", user_context.user_id, payload.metric
    )
    return profile.model_dump(mode="json")


@app.post("/api/mcp")
async def mcp_endpoint(_: UserContext = Depends(require_user_context)) -> Mapping[str, str]:
    return {"status": "ok", "message": "MCP tool surface will be exposed here."}
