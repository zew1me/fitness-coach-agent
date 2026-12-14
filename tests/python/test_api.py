import base64
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from typing import Any, Literal, TypedDict, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import botocore.exceptions
import httpx
import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient, HTTPError
from postgrest.exceptions import APIError as PostgRESTAPIError

import api.index as api_index
from backend.models.athlete import (
    AthleteProfile,
    RecoveryLog,
    ScheduleAvailability,
    ScheduleOverride,
    SportThreshold,
)
from backend.models.auth import (
    BrowserSessionContext,
    BrowserTokenResponse,
    OAuthRevokeRequest,
    OAuthTokenRequest,
    UserContext,
)
from backend.models.chat import ChatModelState, ChatModelStateReplaceRequest, ChatTurnLeaseStatus
from backend.models.training import (
    Activity,
    DailyLoadSnapshot,
    Goal,
    PendingLoadRebuild,
    PlanWorkout,
    TrainingPlan,
)
from backend.repos.oauth_repo import OAuthRepositoryNotConfiguredError
from backend.repos.supabase_repo import (
    RecordNotFoundError,
    RepositoryNotConfiguredError,
    TrainingLoadUnavailableError,
)
from backend.services.auth import AuthService


def browser_session_cookie_header(cookie_value: str) -> dict[str, str]:
    """Send the browser-session cookie on one request only.

    httpx deprecates per-request ``cookies=`` (issue #260). An explicit ``Cookie`` header keeps
    the same one-request scope without touching the client's cookie jar, which the stdlib jar
    leaves alone whenever a request already carries its own ``Cookie`` header.
    """
    return {"Cookie": f"coach_browser_session={cookie_value}"}


class GrantRecord(TypedDict):
    id: str
    user_id: str
    client_id: str
    redirect_uri: str
    scopes: list[str]
    created_at: datetime
    updated_at: datetime
    revoked_at: datetime | None


class AuthorizationCodeRecord(TypedDict):
    id: str
    grant_id: str
    user_id: str
    client_id: str
    redirect_uri: str
    scopes: list[str]
    code_challenge: str
    code_challenge_method: str
    expires_at: datetime
    consumed_at: datetime | None
    created_at: datetime


class RefreshTokenRecord(TypedDict):
    id: str
    grant_id: str
    user_id: str
    client_id: str
    scopes: list[str]
    expires_at: datetime
    revoked_at: datetime | None
    created_at: datetime
    rotated_from_id: str | None


class EngineRepository:
    async def get_coach_data_changes(self, user_id: str) -> dict[str, object]:
        return {"event_ids": [], "summaries": [], "has_more": False}

    async def get_athlete_profile(self, user_id: str) -> AthleteProfile:
        return AthleteProfile(
            user_id=user_id,
            display_name="Athlete One",
            birth_date=datetime.fromisoformat("1990-04-01T00:00:00+00:00").date(),
            biological_sex="not_specified",
            primary_sports=["running", "cycling"],
            weekly_available_hours=7.5,
            coaching_state="active",
        )

    async def get_active_thresholds(self, user_id: str) -> list[SportThreshold]:
        return [
            SportThreshold(
                id="threshold-1",
                user_id=user_id,
                sport="cycling",
                lt2_power_watts=250,
                lt1_power_watts=188,
                confidence="medium",
            )
        ]

    async def list_active_goals(self, user_id: str) -> list[Goal]:
        return [
            Goal(
                id="goal-1",
                user_id=user_id,
                goal_type="event",
                sport="running",
                title="Hill climb race",
                target_date=date.today() + timedelta(weeks=4),
                course_distance_meters=14_000,
                course_elevation_gain_meters=700,
                priority=1,
            )
        ]

    async def get_latest_load(
        self, user_id: str, sport: str | None = None
    ) -> DailyLoadSnapshot | None:
        return DailyLoadSnapshot(
            user_id=user_id,
            snapshot_date=datetime.fromisoformat("2026-04-01T00:00:00+00:00").date(),
            sport=sport,
            daily_tss=60,
            ctl=42,
            atl=50,
            tsb=-8,
        )

    async def list_recovery_logs(self, user_id: str, *, limit: int = 14) -> list[RecoveryLog]:
        return [
            RecoveryLog(
                id="recovery-1",
                user_id=user_id,
                log_date=datetime.fromisoformat("2026-04-01T00:00:00+00:00").date(),
                sleep_score=82,
                hrv_ms=55,
            )
        ][:limit]

    async def get_schedule(self, user_id: str) -> ScheduleAvailability:
        return ScheduleAvailability(
            id="schedule-1",
            user_id=user_id,
            weekly_pattern={"monday": {"available": True, "max_hours": 1.0}},
        )

    async def get_active_plan(self, user_id: str):
        return None

    async def list_activities(
        self,
        user_id: str,
        *,
        sport=None,
        since=None,
        limit: int = 50,
        exclude_sources=None,
    ):
        return []

    async def list_activity_load_samples(
        self, user_id: str, *, since, limit: int = 60, exclude_sources=()
    ):
        return []

    async def create_activity(
        self, activity: Activity, *, content_hash: str | None = None
    ) -> Activity:
        return activity.model_copy(update={"id": "activity-1"})

    async def list_plan_workouts_between(self, user_id: str, *, start, end) -> list[PlanWorkout]:
        return []

    async def list_schedule_overrides_between(self, user_id: str, *, start, end):
        return []

    async def delete_future_scheduled_workouts(self, user_id: str, plan_id: str, from_date) -> int:
        return 0

    async def create_training_plan(self, plan: TrainingPlan) -> TrainingPlan:
        return plan.model_copy(update={"id": "plan-1"})

    async def create_plan_workouts(self, workouts: list[PlanWorkout]) -> list[PlanWorkout]:
        return [
            w.model_copy(update={"id": f"workout-{i}"}) for i, w in enumerate(workouts, start=1)
        ]

    async def get_activities_by_ids(self, user_id: str, activity_ids: list[str]) -> list[Activity]:
        return [await self.get_activity(user_id, activity_id) for activity_id in activity_ids]

    async def get_activity(self, user_id: str, activity_id: str) -> Activity:
        return Activity(
            id=activity_id,
            user_id=user_id,
            sport="cycling",
            activity_date=datetime.fromisoformat("2026-06-13T00:00:00+00:00").date(),
            source="fit_upload",
            activity_summary={
                "schema": "activity_summary_v1",
                "session": {"sport": "cycling"},
                "fueling": {},
                "subjective": {},
                "data_quality": {"source": "fit_upload"},
            },
            raw_extraction={"filename": "race.fit"},
        )

    async def update_activity(self, activity: Activity) -> Activity:
        return activity

    async def unlink_plan_workout_from_activity(
        self,
        *,
        user_id: str,
        workout_id: str,
        activity_id: str,
    ) -> Activity:
        activity = await self.get_activity(user_id, activity_id)
        return activity.model_copy(update={"planned_workout_id": None})

    async def match_plan_workout_to_activity(
        self,
        *,
        user_id: str,
        workout_id: str,
        activity_id: str,
        completion_source: Literal["auto_matched", "athlete_confirmed", "coach_confirmed"],
    ) -> PlanWorkout:
        return PlanWorkout(
            id=workout_id,
            plan_id="plan-1",
            user_id=user_id,
            workout_date=datetime.fromisoformat("2026-06-13T00:00:00+00:00").date(),
            day_of_week=5,
            week_number=1,
            sport="cycling",
            title="Matched ride",
            workout_type="endurance",
            status="completed",
            actual_activity_id=activity_id,
            completion_source=completion_source,
        )

    async def resolve_plan_workout_atomic(
        self,
        *,
        user_id: str,
        workout_id: str,
        outcome: str,
        activity_id: str | None,
        source: Literal["athlete", "coach"],
    ) -> PlanWorkout:
        return PlanWorkout(
            id=workout_id,
            plan_id="plan-1",
            user_id=user_id,
            workout_date=datetime.fromisoformat("2026-06-13T00:00:00+00:00").date(),
            day_of_week=5,
            week_number=1,
            sport="cycling",
            title="Resolved ride",
            workout_type="endurance",
            status=outcome,
            actual_activity_id=activity_id,
            completion_source=cast(
                Literal["athlete_confirmed", "coach_confirmed"], f"{source}_confirmed"
            ),
        )

    async def upsert_load_snapshots(self, user_id: str, snapshots: list[dict], sport=None) -> None:
        self.snapshots = snapshots


_DEPENDENCY_OVERRIDE_MISSING = object()


def _override_require_user_context(user_context: UserContext):
    previous = api_index.app.dependency_overrides.get(
        api_index.require_user_context,
        _DEPENDENCY_OVERRIDE_MISSING,
    )
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: user_context

    def restore() -> None:
        if previous is _DEPENDENCY_OVERRIDE_MISSING:
            api_index.app.dependency_overrides.pop(api_index.require_user_context, None)
        else:
            api_index.app.dependency_overrides[api_index.require_user_context] = cast(
                Callable[..., Any],
                previous,
            )

    return restore


class InMemoryOAuthRepository:
    def __init__(self) -> None:
        self.grants: dict[str, GrantRecord] = {}
        self.codes: dict[str, AuthorizationCodeRecord] = {}
        self.refresh_tokens: dict[str, RefreshTokenRecord] = {}

    async def get_active_grant(self, *, user_id: str, client_id: str, redirect_uri: str):
        for grant in self.grants.values():
            if (
                grant["user_id"] == user_id
                and grant["client_id"] == client_id
                and grant["redirect_uri"] == redirect_uri
                and grant["revoked_at"] is None
            ):
                return type("Grant", (), grant)()
        return None

    async def get_grant_by_id(self, grant_id: str):
        grant = self.grants.get(grant_id)
        if grant is None:
            return None
        return type("Grant", (), grant)()

    async def upsert_grant(
        self, *, user_id: str, client_id: str, redirect_uri: str, scopes: list[str]
    ):
        existing = await self.get_active_grant(
            user_id=user_id, client_id=client_id, redirect_uri=redirect_uri
        )
        now = datetime.now().astimezone()
        if existing is None:
            grant_id = f"grant-{len(self.grants) + 1}"
            self.grants[grant_id] = {
                "id": grant_id,
                "user_id": user_id,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scopes": scopes,
                "created_at": now,
                "updated_at": now,
                "revoked_at": None,
            }
            return type("Grant", (), self.grants[grant_id])()

        current = self.grants[existing.id]
        current["scopes"] = sorted(set(current["scopes"]).union(scopes))
        current["updated_at"] = now
        return type("Grant", (), current)()

    async def create_authorization_code(
        self,
        *,
        grant_id: str,
        user_id: str,
        client_id: str,
        redirect_uri: str,
        scopes: list[str],
        code_challenge: str,
        code_challenge_method: str,
    ) -> str:
        code = f"code-{len(self.codes) + 1}"
        self.codes[code] = {
            "id": code,
            "grant_id": grant_id,
            "user_id": user_id,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scopes": scopes,
            "code_challenge": code_challenge,
            "code_challenge_method": code_challenge_method,
            "expires_at": datetime.max.replace(tzinfo=UTC),
            "consumed_at": None,
            "created_at": datetime.now(UTC),
        }
        return code

    async def get_authorization_code(self, raw_code: str):
        code = self.codes.get(raw_code)
        if code is None:
            return None
        return type("AuthorizationCode", (), code)()

    async def consume_authorization_code(self, raw_code: str):
        code = self.codes.get(raw_code)
        if code is None:
            raise ValueError("Invalid authorization code.")
        if code["consumed_at"] is not None:
            raise ValueError("Authorization code is no longer valid.")
        code["consumed_at"] = datetime.now().astimezone()
        return type("AuthorizationCode", (), code)()

    async def create_refresh_token(
        self,
        *,
        grant_id: str,
        user_id: str,
        client_id: str,
        scopes: list[str],
        rotated_from_id: str | None = None,
    ) -> str:
        token = f"refresh-{len(self.refresh_tokens) + 1}"
        self.refresh_tokens[token] = {
            "id": token,
            "grant_id": grant_id,
            "user_id": user_id,
            "client_id": client_id,
            "scopes": scopes,
            "expires_at": datetime.max.replace(tzinfo=UTC),
            "revoked_at": None,
            "created_at": datetime.now(UTC),
            "rotated_from_id": rotated_from_id,
        }
        return token

    async def get_refresh_token(self, raw_token: str):
        token = self.refresh_tokens.get(raw_token)
        if token is None:
            return None
        return type("RefreshToken", (), token)()

    async def rotate_refresh_token(self, raw_token: str):
        current = self.refresh_tokens.get(raw_token)
        if current is None:
            raise ValueError("Invalid refresh token.")
        current["revoked_at"] = datetime.now().astimezone()
        replacement = await self.create_refresh_token(
            grant_id=current["grant_id"],
            user_id=current["user_id"],
            client_id=current["client_id"],
            scopes=current["scopes"],
            rotated_from_id=current["id"],
        )
        return type("RefreshToken", (), current)(), replacement

    async def revoke_refresh_token(self, raw_token: str) -> bool:
        current = self.refresh_tokens.get(raw_token)
        if current is None or current["revoked_at"] is not None:
            return False
        current["revoked_at"] = datetime.now().astimezone()
        return True

    async def revoke_grant(self, grant_id: str) -> bool:
        grant = self.grants.get(grant_id)
        if grant is None:
            return False
        grant["revoked_at"] = datetime.now().astimezone()
        return True


class ModelStateChatService:
    def __init__(self) -> None:
        now = datetime(2026, 6, 20, tzinfo=UTC)
        self.state = ChatModelState(
            created_at=now,
            thread_id="thread-1",
            updated_at=now,
            user_id="athlete-1",
            version=2,
        )

    async def get_model_state(self, user_id: str) -> ChatModelState:
        assert user_id == "athlete-1"
        return self.state

    async def get_turn_lease_status(self, user_id: str) -> ChatTurnLeaseStatus:
        assert user_id == "athlete-1"
        return ChatTurnLeaseStatus(
            in_flight=self.state.lease_id is not None,
            expires_at=(datetime(2026, 7, 10, tzinfo=UTC) if self.state.lease_id else None),
        )

    async def replace_model_state(
        self, user_id: str, replacement: ChatModelStateReplaceRequest
    ) -> ChatModelState:
        assert user_id == "athlete-1"
        if replacement.lease_id != self.state.lease_id:
            raise ValueError("Chat turn lease is no longer owned by this request.")
        if replacement.expected_version != self.state.version:
            raise ValueError("Chat model state version conflict.")
        self.state = self.state.model_copy(
            update={
                "items": replacement.items,
                "coaching_memory": replacement.coaching_memory,
                "compaction_metadata": replacement.compaction_metadata,
                "version": self.state.version + 1,
            }
        )
        return self.state

    async def acquire_turn_lease(
        self, user_id: str, lease_id: str, *, ttl_seconds: int
    ) -> ChatModelState:
        assert user_id == "athlete-1"
        assert ttl_seconds == 60
        self.state = self.state.model_copy(
            update={"lease_id": lease_id, "version": self.state.version + 1}
        )
        return self.state

    async def renew_turn_lease(
        self, user_id: str, lease_id: str, *, ttl_seconds: int
    ) -> ChatModelState:
        assert user_id == "athlete-1"
        assert lease_id == self.state.lease_id
        assert ttl_seconds == 60
        self.state = self.state.model_copy(
            update={"lease_expires_at": datetime(2026, 7, 10, tzinfo=UTC)}
        )
        return self.state

    async def release_turn_lease(self, user_id: str, lease_id: str) -> ChatModelState:
        assert user_id == "athlete-1"
        assert lease_id == self.state.lease_id
        self.state = self.state.model_copy(update={"lease_id": None})
        return self.state


class FakeAuthService(AuthService):
    async def create_browser_session(self, supabase_access_token: str) -> BrowserSessionContext:
        if supabase_access_token != "supabase-access-token":
            raise OAuthRepositoryNotConfiguredError("Unable to verify browser session.")
        return BrowserSessionContext(user_id="athlete-1", email="athlete@example.com")


async def test_protected_profile_requires_bearer_token() -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/engine/get-athlete-summary")

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_chat_attachments_presign_requires_bearer_token() -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/chat/attachments/presign",
            json={
                "filename": "garage-test.txt",
                "content_type": "text/plain",
                "content_length": 1,
                "purpose": "chat-attachment",
            },
        )

    assert response.status_code == 401
    assert response.json()["detail"] == "Missing bearer token"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type",
    [
        "application/pdf",
        "text/plain",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ],
)
async def test_chat_attachments_presign_rejects_unsupported_type(content_type: str) -> None:
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["profile:read"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/chat/attachments/presign",
                json={
                    "filename": "file",
                    "content_type": content_type,
                    "content_length": 1024,
                    "purpose": "chat-attachment",
                },
            )
    finally:
        restore_override()

    assert response.status_code == 400
    assert content_type in response.json()["detail"]


_ZIP_TEST_USER = UserContext(
    user_id="athlete-1",
    scopes=["profile:read"],
    client_id="test-client",
    grant_id="grant-1",
)

_SAMPLE_GPX = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">
  <trk><trkseg>
    <trkpt lat="37.0" lon="-122.0"><ele>10</ele><time>2026-04-19T10:00:00Z</time></trkpt>
    <trkpt lat="37.0" lon="-122.001"><ele>12</ele><time>2026-04-19T10:01:00Z</time></trkpt>
  </trkseg></trk>
</gpx>"""

_SAMPLE_TCX = b"""<?xml version="1.0" encoding="UTF-8"?>
<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">
  <Activities>
    <Activity Sport="Running">
      <Id>2026-04-19T10:00:00Z</Id>
      <Lap StartTime="2026-04-19T10:00:00Z">
        <TotalTimeSeconds>60</TotalTimeSeconds>
        <DistanceMeters>200</DistanceMeters>
      </Lap>
    </Activity>
  </Activities>
</TrainingCenterDatabase>"""


# Leading bytes of each supported image format; zip image members are classified by
# these signatures, not by their filename suffix (#351).
_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
_JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 16
_GIF_BYTES = b"GIF89a" + b"\x00" * 16
_WEBP_BYTES = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 16


def _make_zip(members: dict[str, bytes]) -> bytes:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


async def _post_process_zip(zip_bytes: bytes, monkeypatch) -> dict[str, Any]:
    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        return zip_bytes

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)
    # Zip activities persist like the single-file path, so create_activity must resolve;
    # EngineRepository stubs it (id "activity-1") and returns no plannable matches.
    monkeypatch.setattr(api_index, "repo", EngineRepository())
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/process-uploaded-zip",
                json={
                    "content_type": "application/zip",
                    "filename": "export.zip",
                    "object_key": "users/athlete-1/chat-attachment/2024/01/01/export.zip",
                    "public_url": "https://cdn.example.com/export.zip",
                },
            )
    finally:
        restore_override()
    assert response.status_code == 200
    return response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", ["application/zip", "application/x-zip-compressed"])
async def test_chat_attachments_presign_accepts_zip(content_type: str, monkeypatch) -> None:
    from backend.models.storage import PresignUploadResponse

    def mock_create_upload_intent(*, user_id: str, request) -> PresignUploadResponse:
        return PresignUploadResponse(
            object_key="users/athlete-1/chat-attachment/2024/01/01/export.zip",
            public_url="https://cdn.example.com/export.zip",
            headers={"Content-Type": content_type},
        )

    monkeypatch.setattr("api.index.r2_service.create_upload_intent", mock_create_upload_intent)
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/chat/attachments/presign",
                json={
                    "filename": "export.zip",
                    "content_type": content_type,
                    "content_length": 1024,
                    "purpose": "chat-attachment",
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    assert response.json()["object_key"].endswith("export.zip")


@pytest.mark.asyncio
async def test_chat_attachments_presign_returns_proxy_intent_without_storage_url(
    monkeypatch,
) -> None:
    # Issue #98: the response carries only the reserved object key; the browser then
    # posts the bytes to /api/chat/attachments/upload. No R2-signed URL is exposed.
    from aiobotocore.client import AioBaseClient

    from backend.services.r2 import R2Service

    class ForbiddenClient:
        def __getattr__(self, name: str):
            raise AssertionError(f"presign must not call the R2 client ({name})")

    monkeypatch.setattr(
        "api.index.r2_service", R2Service(client=cast(AioBaseClient, ForbiddenClient()))
    )
    monkeypatch.setattr("backend.services.r2.settings.r2_access_key_id", "access-key")
    monkeypatch.setattr("backend.services.r2.settings.r2_secret_access_key", "secret-key")
    monkeypatch.setattr("backend.services.r2.settings.r2_bucket", "bucket")
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/chat/attachments/presign",
                json={
                    "filename": "morning-run.gpx",
                    "content_type": "application/gpx+xml",
                    "content_length": 2048,
                    "purpose": "chat-attachment",
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    body = response.json()
    assert body["upload_url"] == ""
    assert body["method"] == "POST"
    assert body["object_key"].startswith(f"users/{_ZIP_TEST_USER.user_id}/chat-attachment/")


@pytest.mark.asyncio
async def test_generic_presign_upload_endpoint_is_removed() -> None:
    # Issue #98: the browser-direct presigned upload endpoint had no caller and is gone.
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/files/presign-upload",
                json={
                    "filename": "run.gpx",
                    "content_type": "application/gpx+xml",
                    "content_length": 10,
                    "purpose": "chat-attachment",
                },
            )
    finally:
        restore_override()

    assert response.status_code in {404, 405}


@pytest.mark.asyncio
async def test_process_uploaded_zip_parses_single_gpx_ignoring_junk(monkeypatch) -> None:
    zip_bytes = _make_zip(
        {
            "activities/run.gpx": _SAMPLE_GPX,
            "__MACOSX/activities/._run.gpx": b"apple double junk",
            ".DS_Store": b"finder junk",
            "notes.txt": b"discard me",
        }
    )

    body = await _post_process_zip(zip_bytes, monkeypatch)

    assert body["status"] == "ok"
    assert len(body["processed"]) == 1
    entry = body["processed"][0]
    assert entry["kind"] == "activity"
    # Persisted like the single-file path: saved to the log, not merely surfaced.
    assert entry["status"] == "saved"
    assert entry["activity"]["id"] == "activity-1"
    assert entry["activity"]["sport"] == "running"
    assert entry["activity"]["source"] == "gpx_upload"
    # __MACOSX junk, .DS_Store, and notes.txt are all discarded.
    assert body["skipped_count"] == 3


@pytest.mark.asyncio
async def test_process_uploaded_zip_processes_multiple_activities(monkeypatch) -> None:
    zip_bytes = _make_zip({"run1.gpx": _SAMPLE_GPX, "run2.gpx": _SAMPLE_GPX})

    body = await _post_process_zip(zip_bytes, monkeypatch)

    assert body["status"] == "ok"
    assert len(body["processed"]) == 2
    assert all(entry["kind"] == "activity" for entry in body["processed"])
    assert body["skipped_count"] == 0


@pytest.mark.asyncio
async def test_process_uploaded_zip_persists_each_activity(monkeypatch) -> None:
    created: list[Activity] = []
    hashes: list[str | None] = []

    class RecordingRepo(EngineRepository):
        async def create_activity(
            self, activity: Activity, *, content_hash: str | None = None
        ) -> Activity:
            created.append(activity)
            hashes.append(content_hash)
            return activity.model_copy(update={"id": f"activity-{len(created)}"})

    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        return _make_zip({"run1.gpx": _SAMPLE_GPX, "run2.tcx": _SAMPLE_TCX})

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)
    monkeypatch.setattr(api_index, "repo", RecordingRepo())
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/process-uploaded-zip",
                json={
                    "content_type": "application/zip",
                    "filename": "export.zip",
                    "object_key": "users/athlete-1/chat-attachment/2024/01/01/export.zip",
                    "public_url": "https://cdn.example.com/export.zip",
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    body = response.json()
    assert len(created) == 2
    assert hashes == [sha256(data).hexdigest() for data in (_SAMPLE_GPX, _SAMPLE_TCX)]
    assert {e["activity"]["id"] for e in body["processed"]} == {"activity-1", "activity-2"}
    assert all(e["status"] == "saved" for e in body["processed"])


@pytest.mark.asyncio
@pytest.mark.parametrize("zip_member", [False, True])
async def test_activity_file_replay_reports_existing_id(monkeypatch, zip_member: bool) -> None:
    filename, data, content_type = "renamed.gpx", _SAMPLE_GPX, "application/gpx+xml"
    if zip_member:
        filename, data, content_type = (
            "export.zip",
            _make_zip({filename: data}),
            "application/zip",
        )
    object_key = f"users/athlete-1/chat-attachment/2024/01/01/{filename}"

    async def download_file(*, user_id: str, object_key: str) -> bytes:
        return data

    async def reject_replay(activity: Activity, *, content_hash: str | None = None) -> Activity:
        assert activity.user_id == _ZIP_TEST_USER.user_id
        assert content_hash == sha256(_SAMPLE_GPX).hexdigest()
        raise api_index.DuplicateActivityUploadError("existing-activity")

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", download_file)
    repo = EngineRepository()
    monkeypatch.setattr(repo, "create_activity", reject_replay)
    monkeypatch.setattr(api_index, "repo", repo)
    match = AsyncMock()
    monkeypatch.setattr(api_index, "_try_match_activity_to_plan", match)
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=api_index.app), base_url="http://testserver"
        ) as client:
            response = await client.post(
                "/api/engine/"
                + ("process-uploaded-zip" if zip_member else "process-uploaded-file"),
                json={"content_type": content_type, "filename": filename, "object_key": object_key},
            )
    finally:
        restore_override()

    match.assert_not_called()
    detail = {
        "code": "duplicate_activity",
        "activity_id": "existing-activity",
        "message": "This activity file was already imported.",
    }
    if zip_member:
        assert response.status_code == 200
        assert response.json() == {
            "processed": [{"kind": "duplicate_activity", "status": "duplicate", **detail}],
            "skipped_count": 0,
            "status": "ok",
        }
    else:
        assert response.status_code == 409
        assert response.json() == {"detail": detail}


@pytest.mark.asyncio
async def test_process_uploaded_zip_isolates_persist_failure_per_member(monkeypatch) -> None:
    # A create_activity failure for one member must not abort a valid sibling: the
    # failing member is skipped best-effort while the other still saves.
    class FlakyRepo(EngineRepository):
        def __init__(self) -> None:
            self.calls = 0

        async def create_activity(
            self, activity: Activity, *, content_hash: str | None = None
        ) -> Activity:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("write conflict")
            return activity.model_copy(update={"id": "activity-2"})

    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        return _make_zip({"run1.gpx": _SAMPLE_GPX, "run2.gpx": _SAMPLE_GPX})

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)
    monkeypatch.setattr(api_index, "repo", FlakyRepo())
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/process-uploaded-zip",
                json={
                    "content_type": "application/zip",
                    "filename": "export.zip",
                    "object_key": "users/athlete-1/chat-attachment/2024/01/01/export.zip",
                    "public_url": "https://cdn.example.com/export.zip",
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert len(body["processed"]) == 1
    assert body["processed"][0]["activity"]["id"] == "activity-2"
    assert body["skipped_count"] == 1


@pytest.mark.asyncio
async def test_process_uploaded_zip_isolates_postgrest_persist_failure(monkeypatch) -> None:
    # A raw PostgRESTAPIError from persistence must not abort the archive. It is not an
    # HTTPException, so it would otherwise propagate to the global handler and 500 the
    # whole zip; the per-member catch must swallow it and skip only that member.
    class PostgrestFailingRepo(EngineRepository):
        def __init__(self) -> None:
            self.calls = 0

        async def create_activity(
            self, activity: Activity, *, content_hash: str | None = None
        ) -> Activity:
            self.calls += 1
            if self.calls == 1:
                raise PostgRESTAPIError(
                    {
                        "message": "deadlock detected",
                        "code": "40P01",
                        "hint": None,
                        "details": None,
                    }
                )
            return activity.model_copy(update={"id": "activity-2"})

    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        return _make_zip({"run1.gpx": _SAMPLE_GPX, "run2.gpx": _SAMPLE_GPX})

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)
    monkeypatch.setattr(api_index, "repo", PostgrestFailingRepo())
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/process-uploaded-zip",
                json={
                    "content_type": "application/zip",
                    "filename": "export.zip",
                    "object_key": "users/athlete-1/chat-attachment/2024/01/01/export.zip",
                    "public_url": "https://cdn.example.com/export.zip",
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert len(body["processed"]) == 1
    assert body["processed"][0]["activity"]["id"] == "activity-2"
    assert body["skipped_count"] == 1


@pytest.mark.asyncio
async def test_analyze_screenshot_endpoint_returns_the_service_result(monkeypatch) -> None:
    """The route itself had no coverage — only the zip path exercised the service."""
    from backend.models.screenshot import ExtractionResult

    seen: dict[str, str] = {}

    async def mock_analyze_screenshot(image_url: str) -> ExtractionResult:
        seen["image_url"] = image_url
        return ExtractionResult(
            screenshot_type="training_load_chart",
            data={"series": [{"date": "2026-04-20", "metric": "ctl", "value": 42}]},
            raw_response='{"series": []}',
        )

    monkeypatch.setattr("backend.services.screenshot.analyze_screenshot", mock_analyze_screenshot)
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/analyze-screenshot",
                json={"image_url": "https://cdn.example.com/chart.png"},
            )
    finally:
        restore_override()

    assert response.status_code == 200
    body = response.json()
    assert seen["image_url"] == "https://cdn.example.com/chart.png"
    assert body["screenshot_type"] == "training_load_chart"
    assert body["data"]["series"][0]["metric"] == "ctl"
    assert body["raw_response"] == '{"series": []}'


@pytest.mark.asyncio
async def test_analyze_screenshot_endpoint_requires_an_image_url() -> None:
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post("/api/engine/analyze-screenshot", json={})
    finally:
        restore_override()

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_analyze_screenshot_endpoint_rejects_an_anonymous_caller() -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/analyze-screenshot",
            json={"image_url": "https://cdn.example.com/chart.png"},
        )

    assert response.status_code in {401, 403}


@pytest.mark.asyncio
async def test_process_uploaded_zip_processes_activity_and_image(monkeypatch) -> None:
    from backend.models.screenshot import ExtractionResult
    from backend.models.storage import PresignUploadResponse

    async def mock_upload_file(**kwargs) -> PresignUploadResponse:
        return PresignUploadResponse(
            upload_url="",
            object_key="users/athlete-1/chat-attachment/2024/01/01/shot.png",
            public_url="https://cdn.example.com/shot.png",
            headers={"Content-Type": "image/png"},
            method="POST",
        )

    async def mock_analyze_screenshot(image_url: str) -> ExtractionResult:
        return ExtractionResult(
            screenshot_type="activity_single",
            data={"distance_km": 10},
            raw_response="{}",
        )

    monkeypatch.setattr("api.index.r2_service.upload_file", mock_upload_file)
    monkeypatch.setattr("backend.services.screenshot.analyze_screenshot", mock_analyze_screenshot)

    zip_bytes = _make_zip({"run.gpx": _SAMPLE_GPX, "shot.png": _PNG_BYTES, "readme.md": b"discard"})

    body = await _post_process_zip(zip_bytes, monkeypatch)

    assert body["status"] == "ok"
    kinds = sorted(entry["kind"] for entry in body["processed"])
    assert kinds == ["activity", "image_analysis"]
    image_entry = next(e for e in body["processed"] if e["kind"] == "image_analysis")
    assert image_entry["screenshot_type"] == "activity_single"
    assert image_entry["public_url"] == "https://cdn.example.com/shot.png"
    assert body["skipped_count"] == 1


@pytest.mark.asyncio
async def test_process_uploaded_zip_no_processable_when_only_unknown(monkeypatch) -> None:
    zip_bytes = _make_zip({"notes.txt": b"nothing here", "data.csv": b"a,b,c"})

    body = await _post_process_zip(zip_bytes, monkeypatch)

    assert body["status"] == "no_processable_files"
    assert body["processed"] == []
    assert body["skipped_count"] == 2
    assert "zip" in body["detail"].lower()


@pytest.mark.asyncio
async def test_process_uploaded_zip_no_processable_when_empty(monkeypatch) -> None:
    body = await _post_process_zip(_make_zip({}), monkeypatch)

    assert body["status"] == "no_processable_files"
    assert body["processed"] == []
    assert body["skipped_count"] == 0


@pytest.mark.asyncio
async def test_process_uploaded_zip_skips_oversized_member(monkeypatch) -> None:
    monkeypatch.setattr("api.index._ZIP_MEMBER_MAX_BYTES", 8)
    zip_bytes = _make_zip({"run.gpx": _SAMPLE_GPX})

    body = await _post_process_zip(zip_bytes, monkeypatch)

    assert body["status"] == "no_processable_files"
    assert body["skipped_count"] == 1


@pytest.mark.asyncio
async def test_process_uploaded_zip_resolves_mangled_object_key(monkeypatch) -> None:
    # The coach can corrupt the opaque object_key while transcribing public_url
    # correctly; the zip endpoint must resolve from public_url like the single-file
    # path (else a valid upload 500s on the scope/download check). The resolved key
    # is also what gets stamped as each activity's source_file_key.
    correct_key = "users/athlete-1/chat-attachment/2026/07/08/export.zip"
    mangled_key = "users/athlete-1/chat-attachment/deadbeef.zip"
    monkeypatch.setattr("backend.services.r2.settings.r2_public_base_url", "https://pub-abc.r2.dev")

    downloaded_keys: list[str] = []

    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        downloaded_keys.append(object_key)
        return _make_zip({"run.gpx": _SAMPLE_GPX})

    created: list[Activity] = []

    class RecordingRepo(EngineRepository):
        async def create_activity(
            self, activity: Activity, *, content_hash: str | None = None
        ) -> Activity:
            created.append(activity)
            return activity.model_copy(update={"id": "activity-1"})

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)
    monkeypatch.setattr(api_index, "repo", RecordingRepo())
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/process-uploaded-zip",
                json={
                    "content_type": "application/zip",
                    "filename": "export.zip",
                    "object_key": mangled_key,
                    "public_url": f"https://pub-abc.r2.dev/{correct_key}",
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    assert downloaded_keys == [correct_key]
    assert len(created) == 1
    assert created[0].source_file_key == correct_key


@pytest.mark.asyncio
async def test_process_uploaded_zip_handles_corrupt_archive(monkeypatch) -> None:
    body = await _post_process_zip(b"this is definitely not a zip file", monkeypatch)

    assert body["status"] == "no_processable_files"
    assert body["processed"] == []


@pytest.mark.asyncio
async def test_process_uploaded_zip_parses_tcx_member(monkeypatch) -> None:
    body = await _post_process_zip(_make_zip({"ride.tcx": _SAMPLE_TCX}), monkeypatch)

    assert body["status"] == "ok"
    assert len(body["processed"]) == 1
    entry = body["processed"][0]
    assert entry["kind"] == "activity"
    assert entry["activity"]["source"] == "tcx_upload"


@pytest.mark.asyncio
async def test_process_uploaded_zip_skips_unparseable_activity_without_aborting(
    monkeypatch,
) -> None:
    # A member with an activity suffix but garbage bytes must be skipped best-effort,
    # while a valid sibling activity still processes.
    zip_bytes = _make_zip({"good.gpx": _SAMPLE_GPX, "broken.gpx": b"not valid gpx at all"})

    body = await _post_process_zip(zip_bytes, monkeypatch)

    assert body["status"] == "ok"
    assert len(body["processed"]) == 1
    assert body["skipped_count"] == 1


@pytest.mark.asyncio
async def test_process_uploaded_zip_respects_processed_member_cap(monkeypatch) -> None:
    monkeypatch.setattr("api.index._ZIP_MAX_PROCESSED_MEMBERS", 1)
    zip_bytes = _make_zip({"run1.gpx": _SAMPLE_GPX, "run2.gpx": _SAMPLE_GPX})

    body = await _post_process_zip(zip_bytes, monkeypatch)

    assert body["status"] == "ok"
    assert len(body["processed"]) == 1
    assert body["skipped_count"] == 1


@pytest.mark.asyncio
async def test_process_uploaded_zip_cap_counts_failed_member_attempts(monkeypatch) -> None:
    # The work cap counts *attempts*, not successes: an archive of corrupt members
    # (which never land in `processed`) must not make us read/parse every one, or the
    # cap could be bypassed by uploading many unparseable files.
    monkeypatch.setattr("api.index._ZIP_MAX_PROCESSED_MEMBERS", 2)

    attempts = 0

    async def counting_entry(**_kwargs) -> None:
        nonlocal attempts
        attempts += 1

    monkeypatch.setattr(api_index, "_zip_activity_entry", counting_entry)

    zip_bytes = _make_zip({f"broken{i}.gpx": b"not valid gpx at all" for i in range(5)})

    body = await _post_process_zip(zip_bytes, monkeypatch)

    assert body["status"] == "no_processable_files"
    assert body["processed"] == []
    # Only the first two members were read/attempted; the cap declined the remaining
    # three before touching them, even though none succeeded.
    assert attempts == 2
    assert body["skipped_count"] == 5


@pytest.mark.asyncio
async def test_process_uploaded_zip_enforces_archive_wide_decompression_budget(
    monkeypatch,
) -> None:
    # Each member is under the per-member cap and the member-count cap, but their
    # combined inflated size is not: the archive-wide budget must stop reading once
    # it would be exceeded, before the over-budget member is ever inflated (#351).
    chunk = 4096
    monkeypatch.setattr("api.index._ZIP_READ_CHUNK_BYTES", chunk)
    # Each attempt is charged its declared size plus one chunk of possible overshoot.
    member_charge = len(_SAMPLE_GPX) + chunk
    monkeypatch.setattr("api.index._ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES", 2 * member_charge)

    attempts = 0

    async def counting_entry(**_kwargs) -> None:
        nonlocal attempts
        attempts += 1

    monkeypatch.setattr(api_index, "_zip_activity_entry", counting_entry)

    zip_bytes = _make_zip({f"run{i}.gpx": _SAMPLE_GPX for i in range(5)})

    body = await _post_process_zip(zip_bytes, monkeypatch)

    # Two members fit the budget exactly; the other three are declined unread. Failed
    # parses still charge the budget, so corrupt members cannot bypass it either.
    assert attempts == 2
    assert body["status"] == "no_processable_files"
    assert body["skipped_count"] == 5


@pytest.mark.asyncio
async def test_process_uploaded_zip_budget_admits_smaller_later_member(monkeypatch) -> None:
    # The budget declines a member, not the whole archive: once a large member does
    # not fit, a smaller later one that still fits is processed.
    big = _SAMPLE_GPX + b"<!--" + b"x" * len(_SAMPLE_GPX) + b"-->"
    chunk = 4096
    monkeypatch.setattr("api.index._ZIP_READ_CHUNK_BYTES", chunk)
    monkeypatch.setattr(
        "api.index._ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES",
        (len(_SAMPLE_GPX) + chunk) + (len(big) + chunk) - 1,
    )
    zip_bytes = _make_zip({"a.gpx": _SAMPLE_GPX, "b.gpx": big, "c.gpx": _SAMPLE_GPX})

    body = await _post_process_zip(zip_bytes, monkeypatch)

    assert body["status"] == "ok"
    # a.gpx fits; b.gpx would exceed the budget; c.gpx (smaller) still fits.
    assert len(body["processed"]) == 2
    assert body["skipped_count"] == 1


def _zip_with_understated_size(payload: bytes, declared: int, count: int = 1) -> bytes:
    """Deflate ``count`` copies of ``payload`` into a zip whose headers claim ``declared``."""
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for i in range(count):
            archive.writestr(f"bomb{i}.gpx", payload)
    raw = bytearray(buffer.getvalue())
    size = declared.to_bytes(4, "little")
    # Rewrite the uncompressed-size field of every local header (offset 22) and
    # central directory record (offset 24).
    for signature, offset in ((b"PK\x03\x04", 22), (b"PK\x01\x02", 24)):
        at = raw.find(signature)
        while at != -1:
            raw[at + offset : at + offset + 4] = size
            at = raw.find(signature, at + 4)
    return bytes(raw)


def _count_decompressor_output(monkeypatch) -> list[int]:
    """Count bytes zipfile's decompressors emit, before any truncation to file_size.

    Returns a one-element list holding the running total; callers may reset it.
    """
    import zipfile

    total = [0]
    # `_get_decompressor` is CPython's private codec factory, absent from typeshed's
    # stub; looked up via the module dict so it is wrapped as the runtime defines it.
    real_get_decompressor = vars(zipfile)["_get_decompressor"]

    class Counting:
        def __init__(self, inner) -> None:
            self._inner = inner

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        def decompress(self, data: bytes, *args) -> bytes:
            out = self._inner.decompress(data, *args)
            total[0] += len(out)
            return out

        def flush(self, *args) -> bytes:
            out = self._inner.flush(*args)
            total[0] += len(out)
            return out

    monkeypatch.setattr(
        "zipfile._get_decompressor",
        lambda compress_type: Counting(real_get_decompressor(compress_type)),
    )
    return total


@pytest.mark.asyncio
async def test_process_uploaded_zip_budget_bounds_lying_size_header(monkeypatch) -> None:
    # A zip bomb can understate a member's uncompressed size in its header. An
    # unbounded archive.read() inflates the whole stream before truncating to that
    # size, so the bounded reader must cap what the *decompressor* emits, not merely
    # what it returns; otherwise the budget would charge 64 bytes for megabytes.
    import io
    import zipfile

    payload = b"0" * (8 * 1024 * 1024)
    declared = 64
    chunk = 64 * 1024
    raw = _zip_with_understated_size(payload, declared)
    monkeypatch.setattr("api.index._ZIP_READ_CHUNK_BYTES", chunk)
    inflated = _count_decompressor_output(monkeypatch)

    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        member = archive.infolist()[0]
        assert member.file_size == declared

        # The hazard: an unbounded read inflates the full payload before the CRC fails.
        with pytest.raises(zipfile.BadZipFile):
            archive.read(member)
        assert inflated[0] >= len(payload)

        # The bounded reader stops after one capped decompress call.
        inflated[0] = 0
        with pytest.raises(zipfile.BadZipFile):
            api_index._read_zip_member_bounded(archive, member)
        assert inflated[0] <= chunk

    # End to end, the lying member is skipped best-effort without aborting the archive.
    inflated[0] = 0
    body = await _post_process_zip(raw, monkeypatch)
    assert body["status"] == "no_processable_files"
    assert body["skipped_count"] == 1
    assert inflated[0] <= chunk


@pytest.mark.asyncio
async def test_process_uploaded_zip_budget_bounds_aggregate_forged_inflation(
    monkeypatch,
) -> None:
    # Each bounded read of a forged member can overshoot its declared size by up to
    # one chunk before truncation. The budget charges that overshoot, so the total the
    # decompressor emits across many forged members stays within the archive budget.
    declared = 64
    chunk = 64 * 1024
    budget = 3 * (declared + chunk)
    monkeypatch.setattr("api.index._ZIP_READ_CHUNK_BYTES", chunk)
    monkeypatch.setattr("api.index._ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES", budget)
    inflated = _count_decompressor_output(monkeypatch)

    forged = _zip_with_understated_size(b"0" * (2 * 1024 * 1024), declared, count=10)
    body = await _post_process_zip(forged, monkeypatch)

    assert body["status"] == "no_processable_files"
    assert body["skipped_count"] == 10
    # Three forged members fit the budget. Charging only the 64 declared bytes would
    # admit all ten, inflating ~10 chunks against a 3-chunk budget.
    assert 0 < inflated[0] <= budget


@pytest.mark.asyncio
async def test_process_uploaded_zip_declines_unboundable_codec_unread(monkeypatch) -> None:
    # bzip2/LZMA chunked reads do not bound decompressor output before Python 3.13,
    # so such members are declined before any read and cost no work budget.
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("run.gpx", _SAMPLE_GPX, compress_type=zipfile.ZIP_BZIP2)
        archive.writestr("ride.gpx", _SAMPLE_GPX, compress_type=zipfile.ZIP_DEFLATED)

    read_types: list[int] = []

    def recording_reader(archive: zipfile.ZipFile, member: zipfile.ZipInfo) -> bytes:
        read_types.append(member.compress_type)
        return archive.read(member)

    monkeypatch.setattr(api_index, "_read_zip_member_bounded", recording_reader)

    body = await _post_process_zip(buffer.getvalue(), monkeypatch)

    # Asserted here, not in the reader: an assertion raised inside the reader would be
    # swallowed by _process_zip_member's best-effort read handler and still pass.
    assert read_types == [zipfile.ZIP_DEFLATED]
    assert body["status"] == "ok"
    assert len(body["processed"]) == 1
    assert body["skipped_count"] == 1


@pytest.mark.asyncio
async def test_process_uploaded_zip_skips_directory_entries_without_counting(
    monkeypatch,
) -> None:
    # Explicit directory entries (as real macOS/Windows archives carry) are skipped
    # and must not inflate skipped_count.
    zip_bytes = _make_zip({"activities/": b"", "activities/run.gpx": _SAMPLE_GPX})

    body = await _post_process_zip(zip_bytes, monkeypatch)

    assert body["status"] == "ok"
    assert len(body["processed"]) == 1
    assert body["skipped_count"] == 0


@pytest.mark.asyncio
async def test_process_zip_member_counts_read_failure_as_skipped(monkeypatch) -> None:
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(_make_zip({"run.gpx": _SAMPLE_GPX}))) as archive:
        member = archive.infolist()[0]

        def fail_to_read_member(_archive: zipfile.ZipFile, _member: zipfile.ZipInfo) -> bytes:
            raise zipfile.BadZipFile("corrupt member")

        monkeypatch.setattr(api_index, "_read_zip_member_bounded", fail_to_read_member)
        result = await api_index._process_zip_member(
            archive=archive,
            member=member,
            user_id=_ZIP_TEST_USER.user_id,
            zip_object_key="users/athlete-1/chat-attachment/2024/01/01/export.zip",
            used=api_index._ZipWorkUsed(),
        )

    assert result.entry is None
    assert result.counts_as_skipped is True
    # A read failure is still a processable candidate we attempted, so it must
    # consume the work budget — otherwise a corrupt-heavy archive bypasses the cap.
    assert result.counts_as_attempt is True


@pytest.mark.asyncio
async def test_process_uploaded_zip_skips_image_when_reupload_has_no_public_url(
    monkeypatch,
) -> None:
    from backend.models.storage import PresignUploadResponse

    async def mock_upload_file(**kwargs) -> PresignUploadResponse:
        # R2 public base URL unset → no fetchable URL for the vision model.
        return PresignUploadResponse(
            upload_url="",
            object_key="users/athlete-1/chat-attachment/2024/01/01/shot.png",
            public_url=None,
            headers={"Content-Type": "image/png"},
            method="POST",
        )

    monkeypatch.setattr("api.index.r2_service.upload_file", mock_upload_file)

    body = await _post_process_zip(_make_zip({"shot.png": _PNG_BYTES}), monkeypatch)

    assert body["status"] == "no_processable_files"
    assert body["skipped_count"] == 1


@pytest.mark.asyncio
async def test_process_uploaded_zip_skips_image_when_reupload_raises(monkeypatch) -> None:
    async def mock_upload_file(**kwargs):
        raise RuntimeError("R2 unavailable")

    monkeypatch.setattr("api.index.r2_service.upload_file", mock_upload_file)

    # A failed image upload must not abort a valid sibling activity.
    zip_bytes = _make_zip({"run.gpx": _SAMPLE_GPX, "shot.png": _PNG_BYTES})
    body = await _post_process_zip(zip_bytes, monkeypatch)

    assert body["status"] == "ok"
    assert len(body["processed"]) == 1
    assert body["processed"][0]["kind"] == "activity"
    assert body["skipped_count"] == 1


@pytest.mark.asyncio
async def test_process_uploaded_zip_skips_image_when_analysis_raises(monkeypatch) -> None:
    from backend.models.storage import PresignUploadResponse

    async def mock_upload_file(**kwargs) -> PresignUploadResponse:
        return PresignUploadResponse(
            upload_url="",
            object_key="users/athlete-1/chat-attachment/2024/01/01/shot.png",
            public_url="https://cdn.example.com/shot.png",
            headers={"Content-Type": "image/png"},
            method="POST",
        )

    async def mock_analyze_screenshot(image_url: str):
        raise RuntimeError("vision model rate limited")

    monkeypatch.setattr("api.index.r2_service.upload_file", mock_upload_file)
    monkeypatch.setattr("backend.services.screenshot.analyze_screenshot", mock_analyze_screenshot)

    # A flaky vision call on one image must not abort a valid sibling activity.
    zip_bytes = _make_zip({"run.gpx": _SAMPLE_GPX, "shot.png": _PNG_BYTES})
    body = await _post_process_zip(zip_bytes, monkeypatch)

    assert body["status"] == "ok"
    assert len(body["processed"]) == 1
    assert body["processed"][0]["kind"] == "activity"
    assert body["skipped_count"] == 1


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (_PNG_BYTES, "image/png"),
        (_JPEG_BYTES, "image/jpeg"),
        (b"GIF87a" + b"\x00" * 8, "image/gif"),
        (_GIF_BYTES, "image/gif"),
        (_WEBP_BYTES, "image/webp"),
        # RIFF alone is also WAV/AVI; only the WEBP form type is an image.
        (b"RIFF\x10\x00\x00\x00WAVEfmt " + b"\x00" * 8, None),
        (b"<html><script>alert(1)</script></html>", None),
        (b'<svg xmlns="http://www.w3.org/2000/svg"></svg>', None),
        (b"PK\x03\x04 nested archive", None),
        (b"", None),
    ],
)
def test_sniff_image_content_type_reads_signature_not_name(
    data: bytes, expected: str | None
) -> None:
    assert api_index._sniff_image_content_type(data) == expected


@pytest.mark.asyncio
async def test_process_uploaded_zip_skips_image_member_whose_bytes_are_not_an_image(
    monkeypatch,
) -> None:
    calls: list[str] = []

    async def forbidden_upload_file(**kwargs):
        calls.append("upload_file")
        raise AssertionError("a non-image member must not be re-uploaded to R2")

    async def forbidden_analyze_screenshot(image_url: str):
        calls.append("analyze_screenshot")
        raise AssertionError("a non-image member must not reach the vision model")

    monkeypatch.setattr("api.index.r2_service.upload_file", forbidden_upload_file)
    monkeypatch.setattr(
        "backend.services.screenshot.analyze_screenshot", forbidden_analyze_screenshot
    )

    # An HTML page renamed to .png: the suffix alone used to route it to R2 (served
    # publicly as image/png) and to a paid vision call.
    zip_bytes = _make_zip(
        {"run.gpx": _SAMPLE_GPX, "shot.png": b"<html><script>alert(1)</script></html>"}
    )
    body = await _post_process_zip(zip_bytes, monkeypatch)

    assert calls == []
    assert body["status"] == "ok"
    assert [entry["kind"] for entry in body["processed"]] == ["activity"]
    assert body["skipped_count"] == 1


@pytest.mark.asyncio
async def test_process_uploaded_zip_stores_image_with_its_sniffed_content_type(
    monkeypatch,
) -> None:
    from backend.models.screenshot import ExtractionResult
    from backend.models.storage import PresignUploadResponse

    uploaded_types: list[str] = []

    async def mock_upload_file(**kwargs) -> PresignUploadResponse:
        uploaded_types.append(kwargs["content_type"])
        return PresignUploadResponse(
            upload_url="",
            object_key="users/athlete-1/chat-attachment/2024/01/01/photo.png",
            public_url="https://cdn.example.com/photo.png",
            headers={"Content-Type": kwargs["content_type"]},
            method="POST",
        )

    async def mock_analyze_screenshot(image_url: str) -> ExtractionResult:
        return ExtractionResult(screenshot_type="unknown", data={}, raw_response="{}")

    monkeypatch.setattr("api.index.r2_service.upload_file", mock_upload_file)
    monkeypatch.setattr("backend.services.screenshot.analyze_screenshot", mock_analyze_screenshot)

    # A JPEG saved with a .png name is still a real image: keep it, but label it
    # by what its bytes are.
    body = await _post_process_zip(_make_zip({"photo.png": _JPEG_BYTES}), monkeypatch)

    assert body["status"] == "ok"
    assert [entry["kind"] for entry in body["processed"]] == ["image_analysis"]
    assert uploaded_types == ["image/jpeg"]


def test_check_upload_content_type_rejects_message_mentions_zip_archives() -> None:
    with pytest.raises(HTTPException) as exc_info:
        api_index._check_upload_content_type("application/pdf")

    assert exc_info.value.status_code == 400
    assert ".zip archives of those" in exc_info.value.detail
    assert "application/pdf" in exc_info.value.detail


def test_check_upload_content_type_accepts_zip_variants() -> None:
    # Must not raise for either zip content type accepted by the presign endpoint.
    api_index._check_upload_content_type("application/zip")
    api_index._check_upload_content_type("application/x-zip-compressed")


def test_is_zip_junk_member_detects_macosx_ds_store_and_appledouble() -> None:
    assert api_index._is_zip_junk_member("__MACOSX/activities/._run.gpx", "._run.gpx")
    assert api_index._is_zip_junk_member(".DS_Store", ".DS_Store")
    assert api_index._is_zip_junk_member("activities/._run.gpx", "._run.gpx")
    assert not api_index._is_zip_junk_member("activities/run.gpx", "run.gpx")


@pytest.mark.asyncio
async def test_process_uploaded_zip_skips_appledouble_disguised_activity_file(
    monkeypatch,
) -> None:
    # An AppleDouble sidecar file (macOS metadata for "run.gpx") carries the same
    # .gpx suffix but must be discarded as junk rather than parsed as a broken
    # activity.
    zip_bytes = _make_zip(
        {"activities/run.gpx": _SAMPLE_GPX, "activities/._run.gpx": b"apple double junk"}
    )

    body = await _post_process_zip(zip_bytes, monkeypatch)

    assert body["status"] == "ok"
    assert len(body["processed"]) == 1
    assert body["processed"][0]["kind"] == "activity"
    assert body["skipped_count"] == 1


@pytest.mark.asyncio
async def test_process_uploaded_zip_matches_extension_case_insensitively(
    monkeypatch,
) -> None:
    body = await _post_process_zip(_make_zip({"RUN.GPX": _SAMPLE_GPX}), monkeypatch)

    assert body["status"] == "ok"
    assert len(body["processed"]) == 1
    assert body["processed"][0]["kind"] == "activity"
    assert body["skipped_count"] == 0


@pytest.mark.asyncio
async def test_process_uploaded_zip_activity_member_omits_public_url_and_stamps_zip_key(
    monkeypatch,
) -> None:
    # Zip activity members are re-derived server-side, not fetched from a public
    # URL, and every member shares the archive's own object key as its
    # source_file_key rather than a per-member key.
    body = await _post_process_zip(_make_zip({"run.gpx": _SAMPLE_GPX}), monkeypatch)

    activity = body["processed"][0]["activity"]
    assert activity["raw_extraction"]["public_url"] is None
    assert activity["source_file_key"] == "users/athlete-1/chat-attachment/2024/01/01/export.zip"


@pytest.mark.asyncio
async def test_chat_attachments_upload_requires_bearer_token() -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/chat/attachments/upload")

    assert response.status_code == 401
    assert response.json()["detail"] == "Missing bearer token"


@pytest.mark.asyncio
async def test_chat_attachments_upload_validates_object_key_scope(
    auth_service_fixture, monkeypatch
) -> None:
    # Mock R2 service to avoid actual S3 calls
    from backend.models.storage import PresignUploadResponse

    async def mock_upload_file(**kwargs):
        return PresignUploadResponse(
            upload_url="",
            object_key="users/athlete-1/chat-attachment/2024/01/01/file.png",
            public_url="https://cdn.example.com/file.png",
            headers={"Content-Type": "image/png"},
            method="POST",
        )

    monkeypatch.setattr("api.index.r2_service.upload_file", mock_upload_file)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # First set up browser session
        session_response = await client.post(
            "/api/oauth/browser-session",
            json={"access_token": "supabase-access-token"},
        )
        assert session_response.status_code == 200

        cookie_header = session_response.headers["set-cookie"]
        cookie_value = cookie_header.split("coach_browser_session=")[1].split(";")[0]

        # Then get a valid token
        token_response = await client.post(
            "/api/oauth/browser-token",
            headers=browser_session_cookie_header(cookie_value),
        )
        token_body = token_response.json()

        # Try to upload with object_key that doesn't belong to the authenticated user
        response = await client.post(
            "/api/chat/attachments/upload",
            data={"object_key": "users/different-user/chat-attachment/2024/01/01/file.png"},
            files={"file": ("test.png", b"fake image data", "image/png")},
            headers={"Authorization": f"Bearer {token_body['access_token']}"},
        )

    assert response.status_code == 403
    assert "does not belong to authenticated user" in response.json()["detail"]


@pytest.mark.asyncio
async def test_chat_attachments_upload_success(auth_service_fixture, monkeypatch) -> None:
    from backend.models.storage import PresignUploadResponse

    object_key = "users/athlete-1/chat-attachment/2024/01/01/file.png"
    public_url = "https://cdn.example.com/file.png"
    upload_calls: list[dict[str, object]] = []

    async def mock_upload_file(**kwargs):
        upload_calls.append(kwargs)
        return PresignUploadResponse(
            upload_url="",
            object_key=object_key,
            public_url=public_url,
            headers={"Content-Type": "image/png"},
            method="POST",
        )

    monkeypatch.setattr("api.index.r2_service.upload_file", mock_upload_file)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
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
        token_body = token_response.json()

        response = await client.post(
            "/api/chat/attachments/upload",
            data={"object_key": object_key},
            files={"file": ("file.png", b"fake image data", "image/png")},
            headers={"Authorization": f"Bearer {token_body['access_token']}"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["object_key"] == object_key
    assert body["public_url"] == public_url
    # The proxy hands R2 the uploaded bytes, not the request's sync file handle (#554).
    assert upload_calls == [
        {
            "user_id": "athlete-1",
            "object_key": object_key,
            "body": b"fake image data",
            "content_type": "image/png",
        }
    ]


@pytest.mark.parametrize(
    ("filename", "content_type", "expected"),
    [
        ("activity", "application/gpx+xml", "gpx"),
        ("activity", "application/vnd.garmin.fit", "fit"),
        ("activity", "application/vnd.garmin.tcx+xml", "tcx"),
        ("activity.GPX", "application/octet-stream", "gpx"),
    ],
)
def test_resolve_activity_file_format(filename: str, content_type: str, expected: str) -> None:
    assert api_index._resolve_activity_file_format(filename, content_type) == expected


def test_resolve_activity_file_format_rejects_unknown_type() -> None:
    with pytest.raises(HTTPException) as exc_info:
        api_index._resolve_activity_file_format("activity", "application/octet-stream")

    assert exc_info.value.status_code == 415
    assert exc_info.value.detail == "Unsupported activity file type."


def test_build_uploaded_activity_preserves_source_date_and_classification_details(
    monkeypatch,
) -> None:
    from backend.engine.gpx_parser import ParsedActivity

    parsed = ParsedActivity(
        sport="cycling",
        activity_date=datetime(2026, 7, 5, tzinfo=UTC).date(),
        started_at=datetime(2026, 7, 6, 3, 31, 48, tzinfo=UTC),
        utc_offset_seconds=-25200,
        declared_sport="e_biking",
        sub_sport="road",
        device_profile_name="Road",
    )
    captured: dict[str, str] = {}

    def mock_parse(file_format: str, _file_bytes: bytes) -> ParsedActivity:
        captured["file_format"] = file_format
        return parsed

    monkeypatch.setattr(api_index, "_parse_uploaded_activity_file", mock_parse)

    activity = api_index._build_uploaded_activity_or_course(
        user_id="athlete-1",
        filename="ride",
        content_type="application/vnd.garmin.fit",
        object_key="users/athlete-1/ride.fit",
        public_url="https://cdn.example.com/ride.fit",
        file_bytes=b"fit bytes",
    )

    assert isinstance(activity, Activity)
    assert activity.source == "fit_upload"
    assert captured == {"file_format": "fit"}
    assert activity.raw_extraction is not None
    assert activity.raw_extraction["utc_offset_seconds"] == -25200
    assert activity.raw_extraction["activity_date_source"] == "fit_local_timestamp"
    assert activity.raw_extraction["declared_sport"] == "e_biking"
    assert activity.raw_extraction["sub_sport"] == "road"
    assert activity.raw_extraction["device_profile_name"] == "Road"
    assert activity.activity_summary["session"]["declared_sport"] == "e_biking"
    assert activity.activity_summary["session"]["sub_sport"] == "road"
    assert activity.activity_summary["session"]["device_profile_name"] == "Road"


@pytest.mark.parametrize(
    ("declared_sport", "expected_status"),
    [("Inline Skating", "insufficient_evidence"), ("Running", "recalibrated")],
)
def test_gpx_upload_keeps_running_bucket_separate_from_race_evidence(
    declared_sport: str, expected_status: str
) -> None:
    from backend.services.recalibration import evaluate_recalibration

    gpx = f"""<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">
  <trk><type>{declared_sport}</type><trkseg>
    <trkpt lat="0" lon="0"><time>2026-07-04T10:00:00Z</time></trkpt>
    <trkpt lat="0" lon="0.09"><time>2026-07-04T10:25:00Z</time></trkpt>
  </trkseg></trk>
</gpx>""".encode()
    activity = api_index._build_uploaded_activity_or_course(
        user_id="athlete-1",
        filename="race.gpx",
        content_type="application/gpx+xml",
        object_key="users/athlete-1/race.gpx",
        public_url=None,
        file_bytes=gpx,
    )
    assert isinstance(activity, Activity)
    assert activity.sport == "running"
    threshold = SportThreshold(
        user_id=activity.user_id, sport="running", lt2_pace_sec_per_km=300, source="estimated"
    )
    result = evaluate_recalibration(
        "running", [activity], threshold, activity.user_id, today=activity.activity_date
    )
    assert result.status == expected_status
    assert activity.raw_extraction is not None
    assert activity.raw_extraction["declared_sport"] == declared_sport
    assert activity.activity_summary["session"]["declared_sport"] == declared_sport


@pytest.mark.asyncio
async def test_process_uploaded_file_parses_gpx_from_authenticated_object(
    auth_service_fixture, monkeypatch, caplog
) -> None:
    object_key = "users/athlete-1/chat-attachment/2024/01/01/run.gpx"
    sensitive_filename = "Secret Race Notes\nInjected.gpx"
    captured: dict[str, str] = {}

    monkeypatch.setattr(api_index, "repo", EngineRepository())

    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        captured["user_id"] = user_id
        captured["object_key"] = object_key
        return b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">
  <trk><trkseg>
    <trkpt lat="37.0" lon="-122.0"><ele>10</ele><time>2026-04-19T10:00:00Z</time></trkpt>
    <trkpt lat="37.0" lon="-122.001"><ele>12</ele><time>2026-04-19T10:01:00Z</time></trkpt>
  </trkseg></trk>
</gpx>"""

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)
    caplog.set_level(logging.INFO, logger="api.index")

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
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
        token_body = token_response.json()

        response = await client.post(
            "/api/engine/process-uploaded-file",
            json={
                "content_type": "application/gpx+xml",
                "filename": sensitive_filename,
                "object_key": object_key,
                "public_url": "https://cdn.example.com/run.gpx",
                "user_id": "payload-user-is-ignored",
            },
            headers={"Authorization": f"Bearer {token_body['access_token']}"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["activity"]["sport"] == "running"
    assert body["activity"]["source_file_key"] == object_key
    assert body["activity"]["source"] == "gpx_upload"
    assert body["activity"]["summary_schema_version"] == 1
    assert body["activity"]["activity_summary"]["schema"] == "activity_summary_v1"
    assert body["activity"]["activity_summary"]["session"]["sport"] == "running"
    assert body["activity"]["activity_summary"]["data_quality"]["has_gps"] is True
    assert body["activity"]["raw_extraction"]["activity_date_source"] == "utc_fallback"
    assert body["activity"]["raw_extraction"]["utc_offset_seconds"] is None
    assert captured == {"user_id": "athlete-1", "object_key": object_key}
    assert sensitive_filename not in caplog.text
    assert "filename_suffix=.gpx" in caplog.text


@pytest.mark.asyncio
async def test_process_uploaded_file_recovers_key_from_public_url(
    auth_service_fixture, monkeypatch
) -> None:
    # Regression for issue #325: the coach reliably transcribes the distinctive
    # public_url but corrupts the long opaque object_key (splicing the user-UUID
    # head onto the file-UUID tail). The endpoint must derive the authoritative
    # key from public_url so both the R2 download and stored source_file_key are
    # correct — otherwise every future re-read of the activity 403s.
    correct_key = "users/athlete-1/chat-attachment/2024/01/01/run.gpx"
    mangled_key = "users/athlete-1/6679c232edad.gpx"
    captured: dict[str, str] = {}

    monkeypatch.setattr(api_index, "repo", EngineRepository())
    monkeypatch.setattr("backend.services.r2.settings.r2_public_base_url", "https://pub-abc.r2.dev")

    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        captured["object_key"] = object_key
        return b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">
  <trk><trkseg>
    <trkpt lat="37.0" lon="-122.0"><ele>10</ele><time>2026-04-19T10:00:00Z</time></trkpt>
    <trkpt lat="37.0" lon="-122.001"><ele>12</ele><time>2026-04-19T10:01:00Z</time></trkpt>
  </trkseg></trk>
</gpx>"""

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        session_response = await client.post(
            "/api/oauth/browser-session",
            json={"access_token": "supabase-access-token"},
        )
        cookie_header = session_response.headers["set-cookie"]
        cookie_value = cookie_header.split("coach_browser_session=")[1].split(";")[0]
        token_response = await client.post(
            "/api/oauth/browser-token",
            headers=browser_session_cookie_header(cookie_value),
        )
        token_body = token_response.json()

        response = await client.post(
            "/api/engine/process-uploaded-file",
            json={
                "content_type": "application/gpx+xml",
                "filename": "run.gpx",
                "object_key": mangled_key,
                "public_url": f"https://pub-abc.r2.dev/{correct_key}",
            },
            headers={"Authorization": f"Bearer {token_body['access_token']}"},
        )

    assert response.status_code == 200
    body = response.json()
    # The download used the recovered key, not the mangled one the model sent.
    assert captured["object_key"] == correct_key
    assert body["activity"]["source_file_key"] == correct_key


@pytest.mark.asyncio
async def test_process_uploaded_file_persists_activity(auth_service_fixture, monkeypatch) -> None:
    object_key = "users/athlete-1/chat-attachment/2024/01/01/run.gpx"

    class ActivityRepository(EngineRepository):
        def __init__(self) -> None:
            self.created_activity: Activity | None = None

        async def create_activity(
            self, activity: Activity, *, content_hash: str | None = None
        ) -> Activity:
            self.created_activity = activity
            return activity.model_copy(update={"id": "activity-1"})

    activity_repo = ActivityRepository()
    monkeypatch.setattr(api_index, "repo", activity_repo)

    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        return b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">
  <trk><trkseg>
    <trkpt lat="37.0" lon="-122.0"><ele>10</ele><time>2026-04-19T10:00:00Z</time></trkpt>
    <trkpt lat="37.0" lon="-122.001"><ele>12</ele><time>2026-04-19T10:01:00Z</time></trkpt>
  </trkseg></trk>
</gpx>"""

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        session_response = await client.post(
            "/api/oauth/browser-session",
            json={"access_token": "supabase-access-token"},
        )
        cookie_header = session_response.headers["set-cookie"]
        cookie_value = cookie_header.split("coach_browser_session=")[1].split(";")[0]
        token_response = await client.post(
            "/api/oauth/browser-token",
            headers=browser_session_cookie_header(cookie_value),
        )
        token_body = token_response.json()

        response = await client.post(
            "/api/engine/process-uploaded-file",
            json={
                "content_type": "application/gpx+xml",
                "filename": "run.gpx",
                "object_key": object_key,
                "public_url": "https://cdn.example.com/run.gpx",
            },
            headers={"Authorization": f"Bearer {token_body['access_token']}"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "saved"
    assert body["activity"]["id"] == "activity-1"
    assert activity_repo.created_activity is not None
    assert activity_repo.created_activity.user_id == "athlete-1"
    assert activity_repo.created_activity.source_file_key == object_key


@pytest.mark.asyncio
async def test_process_uploaded_file_parses_tcx_with_hrv_metadata(
    auth_service_fixture, monkeypatch
) -> None:
    object_key = "users/athlete-1/chat-attachment/2024/01/01/run.tcx"

    monkeypatch.setattr(api_index, "repo", EngineRepository())

    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        return b"""<?xml version="1.0" encoding="UTF-8"?>
<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">
  <Activities>
    <Activity Sport="Running">
      <Id>2026-04-19T10:00:00Z</Id>
      <Lap StartTime="2026-04-19T10:00:00Z">
        <TotalTimeSeconds>60</TotalTimeSeconds>
        <DistanceMeters>200</DistanceMeters>
        <Track>
          <Trackpoint>
            <Time>2026-04-19T10:00:00Z</Time>
            <DistanceMeters>0</DistanceMeters>
            <HeartRateBpm><Value>140</Value></HeartRateBpm>
            <Extensions><rr>820</rr><rr>830</rr></Extensions>
          </Trackpoint>
          <Trackpoint>
            <Time>2026-04-19T10:01:00Z</Time>
            <DistanceMeters>200</DistanceMeters>
            <HeartRateBpm><Value>145</Value></HeartRateBpm>
            <Extensions><rr>815</rr><rr>825</rr></Extensions>
          </Trackpoint>
        </Track>
      </Lap>
    </Activity>
  </Activities>
</TrainingCenterDatabase>"""

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        session_response = await client.post(
            "/api/oauth/browser-session",
            json={"access_token": "supabase-access-token"},
        )
        cookie_header = session_response.headers["set-cookie"]
        cookie_value = cookie_header.split("coach_browser_session=")[1].split(";")[0]
        token_response = await client.post(
            "/api/oauth/browser-token",
            headers=browser_session_cookie_header(cookie_value),
        )
        token_body = token_response.json()

        response = await client.post(
            "/api/engine/process-uploaded-file",
            json={
                "content_type": "application/vnd.garmin.tcx+xml",
                "filename": "run.tcx",
                "object_key": object_key,
                "public_url": "https://cdn.example.com/run.tcx",
                "user_id": "payload-user-is-ignored",
            },
            headers={"Authorization": f"Bearer {token_body['access_token']}"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["activity"]["source"] == "tcx_upload"
    assert body["activity"]["avg_hr_bpm"] == 142
    assert body["activity"]["activity_summary"]["schema"] == "activity_summary_v1"
    assert body["activity"]["activity_summary"]["heart_rate"]["avg_bpm"] == 142
    assert body["activity"]["activity_summary"]["data_quality"]["has_rr_intervals"] is True
    assert body["activity"]["raw_extraction"]["rr_interval_count"] == 4
    assert body["activity"]["raw_extraction"]["hrv"]["quality"] == "insufficient_rr_intervals"


@pytest.fixture
def auth_service_fixture():
    original = api_index.auth_service
    api_index.auth_service = FakeAuthService(oauth_repo=cast(Any, InMemoryOAuthRepository()))
    try:
        yield api_index.auth_service
    finally:
        api_index.auth_service = original


@pytest.mark.asyncio
async def test_oauth_authorize_redirects_to_login_without_browser_session(
    auth_service_fixture,
) -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(
            "/api/oauth/authorize",
            params={
                "client_id": "https://chat.openai.com",
                "redirect_uri": "https://chat.openai.com/callback",
                "scope": "profile:read plans:write",
                "state": "state-1",
                "code_challenge": "challenge-1",
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )

    assert response.status_code == 302
    assert response.headers["location"].startswith("http://localhost:3000/login?")


@pytest.mark.asyncio
async def test_oauth_authorize_redirects_to_consent_when_grant_missing(
    auth_service_fixture,
) -> None:
    browser_cookie = auth_service_fixture.create_browser_session_token(
        BrowserSessionContext(user_id="athlete-1", email="athlete@example.com")
    )
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(
            "/api/oauth/authorize",
            params={
                "client_id": "https://chat.openai.com",
                "redirect_uri": "https://chat.openai.com/callback",
                "scope": "profile:read plans:write",
                "state": "state-1",
                "code_challenge": "challenge-1",
                "code_challenge_method": "S256",
            },
            headers=browser_session_cookie_header(browser_cookie),
            follow_redirects=False,
        )

    assert response.status_code == 302
    assert response.headers["location"].startswith("http://localhost:3000/consent?")


@pytest.mark.asyncio
async def test_oauth_authorize_rejects_unsupported_scope(auth_service_fixture) -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(
            "/api/oauth/authorize",
            params={
                "client_id": "https://chat.openai.com",
                "redirect_uri": "https://chat.openai.com/callback",
                "scope": "profile:read admin:root",
                "state": "state-1",
                "code_challenge": "challenge-1",
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )

    assert response.status_code == 400
    assert "unsupported" in response.json()["detail"]


@pytest.mark.asyncio
async def test_oauth_authorize_rejects_invalid_redirect_uri(auth_service_fixture) -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(
            "/api/oauth/authorize",
            params={
                "client_id": "https://chat.openai.com",
                "redirect_uri": "javascript:alert(1)",
                "scope": "profile:read plans:write",
                "state": "state-1",
                "code_challenge": "challenge-1",
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )

    assert response.status_code == 400
    assert "redirect URI" in response.json()["detail"]


@pytest.mark.asyncio
async def test_oauth_authorize_invalid_browser_cookie_redirects_to_login(
    auth_service_fixture,
) -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(
            "/api/oauth/authorize",
            params={
                "client_id": "https://chat.openai.com",
                "redirect_uri": "https://chat.openai.com/callback",
                "scope": "profile:read plans:write",
                "state": "state-1",
                "code_challenge": "challenge-1",
                "code_challenge_method": "S256",
            },
            headers=browser_session_cookie_header("not-a-jwt"),
            follow_redirects=False,
        )

    assert response.status_code == 302
    assert response.headers["location"].startswith("http://localhost:3000/login?")


@pytest.mark.asyncio
async def test_oauth_authorize_prompt_consent_forces_consent(
    auth_service_fixture,
) -> None:
    browser_cookie = auth_service_fixture.create_browser_session_token(
        BrowserSessionContext(user_id="athlete-1", email="athlete@example.com")
    )
    await auth_service_fixture._oauth_repo.upsert_grant(
        user_id="athlete-1",
        client_id="https://chat.openai.com",
        redirect_uri="https://chat.openai.com/callback",
        scopes=["profile:read", "plans:write"],
    )
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(
            "/api/oauth/authorize",
            params={
                "client_id": "https://chat.openai.com",
                "redirect_uri": "https://chat.openai.com/callback",
                "scope": "profile:read plans:write",
                "state": "state-1",
                "prompt": "consent",
                "code_challenge": "challenge-1",
                "code_challenge_method": "S256",
            },
            headers=browser_session_cookie_header(browser_cookie),
            follow_redirects=False,
        )

    assert response.status_code == 302
    assert response.headers["location"].startswith("http://localhost:3000/consent?")


@pytest.mark.asyncio
async def test_oauth_authorize_decision_denial_redirects_back_with_error(
    auth_service_fixture,
) -> None:
    browser_cookie = auth_service_fixture.create_browser_session_token(
        BrowserSessionContext(user_id="athlete-1", email="athlete@example.com")
    )
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/oauth/authorize/decision",
            data={
                "client_id": "https://chat.openai.com",
                "redirect_uri": "https://chat.openai.com/callback",
                "scope": "profile:read plans:write",
                "state": "state-1",
                "code_challenge": "challenge-1",
                "code_challenge_method": "S256",
                "decision": "deny",
            },
            headers=browser_session_cookie_header(browser_cookie),
            follow_redirects=False,
        )

    assert response.status_code == 302
    assert response.headers["location"] == (
        "https://chat.openai.com/callback?error=access_denied&state=state-1"
    )


@pytest.mark.asyncio
async def test_oauth_authorize_decision_exchanges_code_refresh_and_revokes(
    auth_service_fixture,
) -> None:
    browser_cookie = auth_service_fixture.create_browser_session_token(
        BrowserSessionContext(user_id="athlete-1", email="athlete@example.com")
    )
    verifier = "verifier"
    challenge = (
        base64.urlsafe_b64encode(sha256(verifier.encode("utf-8")).digest())
        .decode("utf-8")
        .rstrip("=")
    )
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        decision_response = await client.post(
            "/api/oauth/authorize/decision",
            data={
                "client_id": "https://chat.openai.com",
                "redirect_uri": "https://chat.openai.com/callback",
                "scope": "profile:read plans:write",
                "state": "state-1",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "decision": "approve",
            },
            headers=browser_session_cookie_header(browser_cookie),
            follow_redirects=False,
        )

        assert decision_response.status_code == 302
        redirected = decision_response.headers["location"]
        assert redirected.startswith("https://chat.openai.com/callback?code=")
        code = redirected.split("code=")[1].split("&", 1)[0]

        token_response = await client.post(
            "/api/oauth/token",
            json=OAuthTokenRequest(
                client_id="https://chat.openai.com",
                code=code,
                code_verifier=verifier,
                grant_type="authorization_code",
                redirect_uri="https://chat.openai.com/callback",
            ).model_dump(mode="json"),
        )

        assert token_response.status_code == 200
        token_body = token_response.json()
        assert "access_token" in token_body
        assert token_body["refresh_token"].startswith("refresh-")

        protected_response = await client.post(
            "/api/mcp",
            headers={"Authorization": f"Bearer {token_body['access_token']}"},
        )
        assert protected_response.status_code == 200

        refresh_response = await client.post(
            "/api/oauth/token",
            json=OAuthTokenRequest(
                client_id="https://chat.openai.com",
                grant_type="refresh_token",
                refresh_token=token_body["refresh_token"],
            ).model_dump(mode="json"),
        )

        assert refresh_response.status_code == 200
        refreshed_body = refresh_response.json()
        assert refreshed_body["refresh_token"] != token_body["refresh_token"]

        revoke_response = await client.post(
            "/api/oauth/revoke",
            json=OAuthRevokeRequest(token=refreshed_body["access_token"]).model_dump(mode="json"),
        )

        assert revoke_response.status_code == 200
        assert revoke_response.json()["revoked"] is True

        revoked_access_response = await client.post(
            "/api/mcp",
            headers={"Authorization": f"Bearer {refreshed_body['access_token']}"},
        )
        assert revoked_access_response.status_code == 401


@pytest.mark.asyncio
async def test_oauth_browser_session_endpoint_sets_cookie(auth_service_fixture) -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/oauth/browser-session",
            json={"access_token": "supabase-access-token"},
        )

    assert response.status_code == 200
    assert "coach_browser_session=" in response.headers["set-cookie"]


@pytest.mark.asyncio
async def test_oauth_browser_session_failure_does_not_log_token(
    auth_service_fixture, monkeypatch, caplog
) -> None:
    sensitive_token = "supabase-sensitive-token"

    async def fail_browser_session(supabase_access_token: str) -> BrowserSessionContext:
        raise RuntimeError(f"bad token {supabase_access_token}")

    monkeypatch.setattr(auth_service_fixture, "create_browser_session", fail_browser_session)
    caplog.set_level(logging.WARNING, logger="api.index")

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/oauth/browser-session",
            json={"access_token": sensitive_token},
        )

    assert response.status_code == 401
    assert sensitive_token not in caplog.text
    assert "bad token" not in caplog.text
    assert "error_type=RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_oauth_browser_token_issues_same_origin_bearer(auth_service_fixture) -> None:
    browser_cookie = auth_service_fixture.create_browser_session_token(
        BrowserSessionContext(user_id="athlete-1", email="athlete@example.com")
    )
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/oauth/browser-token",
            headers=browser_session_cookie_header(browser_cookie),
        )

    assert response.status_code == 200
    payload = BrowserTokenResponse.model_validate(response.json())
    assert payload.user_id == "athlete-1"
    assert "profile:write" in payload.scopes


@pytest.mark.asyncio
async def test_oauth_browser_token_requires_browser_cookie(auth_service_fixture) -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/oauth/browser-token")

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_oauth_token_rejects_bad_code_verifier(auth_service_fixture) -> None:
    browser_cookie = auth_service_fixture.create_browser_session_token(
        BrowserSessionContext(user_id="athlete-1", email="athlete@example.com")
    )
    verifier = "correct-verifier"
    challenge = (
        base64.urlsafe_b64encode(sha256(verifier.encode("utf-8")).digest())
        .decode("utf-8")
        .rstrip("=")
    )
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        decision_response = await client.post(
            "/api/oauth/authorize/decision",
            data={
                "client_id": "https://chat.openai.com",
                "redirect_uri": "https://chat.openai.com/callback",
                "scope": "profile:read plans:write",
                "state": "state-1",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "decision": "approve",
            },
            headers=browser_session_cookie_header(browser_cookie),
            follow_redirects=False,
        )
        code = decision_response.headers["location"].split("code=")[1].split("&", 1)[0]

        token_response = await client.post(
            "/api/oauth/token",
            json=OAuthTokenRequest(
                client_id="https://chat.openai.com",
                code=code,
                code_verifier="wrong-verifier",
                grant_type="authorization_code",
                redirect_uri="https://chat.openai.com/callback",
            ).model_dump(mode="json"),
        )

    assert token_response.status_code == 400
    assert "code_verifier" in token_response.json()["detail"]
    assert auth_service_fixture._oauth_repo.codes[code]["consumed_at"] is None


@pytest.mark.asyncio
async def test_oauth_token_rejects_client_mismatch_without_consuming_code(
    auth_service_fixture,
) -> None:
    browser_cookie = auth_service_fixture.create_browser_session_token(
        BrowserSessionContext(user_id="athlete-1", email="athlete@example.com")
    )
    verifier = "verifier"
    challenge = (
        base64.urlsafe_b64encode(sha256(verifier.encode("utf-8")).digest())
        .decode("utf-8")
        .rstrip("=")
    )
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        decision_response = await client.post(
            "/api/oauth/authorize/decision",
            data={
                "client_id": "https://chat.openai.com",
                "redirect_uri": "https://chat.openai.com/callback",
                "scope": "profile:read plans:write",
                "state": "state-1",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "decision": "approve",
            },
            headers=browser_session_cookie_header(browser_cookie),
            follow_redirects=False,
        )
        code = decision_response.headers["location"].split("code=")[1].split("&", 1)[0]

        response = await client.post(
            "/api/oauth/token",
            json=OAuthTokenRequest(
                client_id="https://example.com",
                code=code,
                code_verifier=verifier,
                grant_type="authorization_code",
                redirect_uri="https://chat.openai.com/callback",
            ).model_dump(mode="json"),
        )

    assert response.status_code == 400
    assert "client or redirect mismatch" in response.json()["detail"]
    assert auth_service_fixture._oauth_repo.codes[code]["consumed_at"] is None


@pytest.mark.asyncio
async def test_oauth_token_rejects_reused_authorization_code(auth_service_fixture) -> None:
    browser_cookie = auth_service_fixture.create_browser_session_token(
        BrowserSessionContext(user_id="athlete-1", email="athlete@example.com")
    )
    verifier = "verifier"
    challenge = (
        base64.urlsafe_b64encode(sha256(verifier.encode("utf-8")).digest())
        .decode("utf-8")
        .rstrip("=")
    )
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        decision_response = await client.post(
            "/api/oauth/authorize/decision",
            data={
                "client_id": "https://chat.openai.com",
                "redirect_uri": "https://chat.openai.com/callback",
                "scope": "profile:read plans:write",
                "state": "state-1",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "decision": "approve",
            },
            headers=browser_session_cookie_header(browser_cookie),
            follow_redirects=False,
        )
        code = decision_response.headers["location"].split("code=")[1].split("&", 1)[0]

        first_response = await client.post(
            "/api/oauth/token",
            json=OAuthTokenRequest(
                client_id="https://chat.openai.com",
                code=code,
                code_verifier=verifier,
                grant_type="authorization_code",
                redirect_uri="https://chat.openai.com/callback",
            ).model_dump(mode="json"),
        )
        second_response = await client.post(
            "/api/oauth/token",
            json=OAuthTokenRequest(
                client_id="https://chat.openai.com",
                code=code,
                code_verifier=verifier,
                grant_type="authorization_code",
                redirect_uri="https://chat.openai.com/callback",
            ).model_dump(mode="json"),
        )

    assert first_response.status_code == 200
    assert second_response.status_code == 400
    assert "no longer valid" in second_response.json()["detail"]


@pytest.mark.asyncio
async def test_oauth_refresh_rejects_client_mismatch_without_revoking_token(
    auth_service_fixture,
) -> None:
    refresh_token = await auth_service_fixture._oauth_repo.create_refresh_token(
        grant_id="grant-1",
        user_id="athlete-1",
        client_id="https://chat.openai.com",
        scopes=["profile:read"],
    )
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/oauth/token",
            json=OAuthTokenRequest(
                client_id="https://example.com",
                grant_type="refresh_token",
                refresh_token=refresh_token,
            ).model_dump(mode="json"),
        )

    assert response.status_code == 400
    assert "client mismatch" in response.json()["detail"]
    assert auth_service_fixture._oauth_repo.refresh_tokens[refresh_token]["revoked_at"] is None


async def test_engine_endpoint_requires_bearer_token() -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/engine/calculate-zones", json={"sport": "cycling"})

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_calculate_zones_returns_power_boundaries() -> None:
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["profile:read"],
        client_id="test-client",
        grant_id="grant-1",
    )

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/calculate-zones",
            json={"sport": "cycling", "ftp_watts": 300},
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["zones"][0]["name"] == "Recovery"
    assert body["zones"][1]["power_high"] == 225


@pytest.mark.asyncio
async def test_compute_tss_returns_power_based_score() -> None:
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["profile:read"],
        client_id="test-client",
        grant_id="grant-1",
    )

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/compute-tss",
            json={
                "duration_seconds": 3600,
                "sport": "cycling",
                "normalized_power": 250,
                "ftp": 250,
            },
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["tss"] == 100


@pytest.mark.asyncio
async def test_record_cycling_ftp_accepts_adjacent_athlete_local_date(monkeypatch) -> None:
    day = datetime.now(UTC).date() + timedelta(days=1)
    threshold = SportThreshold(
        user_id="athlete-1", sport="cycling", lt2_power_watts=250, effective_from=day
    )
    save = AsyncMock(return_value=threshold)
    monkeypatch.setattr(api_index.repo, "record_cycling_ftp", save)
    context = UserContext(user_id="athlete-1", scopes=[], client_id="test", grant_id="test")
    payload = api_index.RecordCyclingFtpRequest(ftp_watts=250, effective_from=day)
    assert await api_index.record_cycling_ftp_endpoint(payload, context) == threshold
    save.assert_awaited_once_with("athlete-1", 250, day)

    future = api_index.RecordCyclingFtpRequest(
        ftp_watts=250, effective_from=day + timedelta(days=1)
    )
    with pytest.raises(HTTPException) as error:
        await api_index.record_cycling_ftp_endpoint(future, context)
    assert error.value.status_code == 422
    save.assert_awaited_once()


async def test_estimate_thresholds_returns_running_paces() -> None:
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["profile:read"],
        client_id="test-client",
        grant_id="grant-1",
    )

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/estimate-thresholds",
            json={
                "sport": "running",
                "race_time_seconds": 20 * 60,
                "race_distance_meters": 5000,
            },
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["sport"] == "running"
    assert body["lt1_pace_sec_km"] > body["lt2_pace_sec_km"]


async def _post_estimate_thresholds(payload: dict[str, object]) -> httpx.Response:
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["profile:read"],
        client_id="test-client",
        grant_id="grant-1",
    )
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/engine/estimate-thresholds", json=payload)
    api_index.app.dependency_overrides.clear()
    return response


# Maximal efforts for an athlete with CP 280 W and W' 20 kJ: P(t) = CP + W'/t.
_CP_EFFORTS = [
    {"duration_seconds": 180, "power_watts": 280 + 20_000 / 180},
    {"duration_seconds": 480, "power_watts": 280 + 20_000 / 480},
    {"duration_seconds": 1200, "power_watts": 280 + 20_000 / 1200},
]


@pytest.mark.asyncio
async def test_estimate_thresholds_fits_critical_power_from_efforts() -> None:
    response = await _post_estimate_thresholds({"sport": "cycling", "efforts": _CP_EFFORTS})

    assert response.status_code == 200
    assert response.json() == {
        "sport": "cycling",
        "cp_watts": 280,
        "w_prime_joules": 20_000,
        "cp_standard_error_watts": 0,
        "w_prime_standard_error_joules": 0,
        "confidence": "high",
        "ftp_watts": 280,
        "lt1_watts": 210,
    }


@pytest.mark.asyncio
async def test_estimate_thresholds_prefers_efforts_over_a_single_test() -> None:
    response = await _post_estimate_thresholds(
        {
            "sport": "cycling",
            "efforts": _CP_EFFORTS,
            "test_power_watts": 400,
            "test_duration_minutes": 20,
        }
    )

    assert response.status_code == 200
    assert response.json()["ftp_watts"] == 280


@pytest.mark.asyncio
@pytest.mark.parametrize("efforts", [None, []])
async def test_estimate_thresholds_without_efforts_keeps_the_single_test_path(
    efforts: list[object] | None,
) -> None:
    response = await _post_estimate_thresholds(
        {
            "sport": "cycling",
            "efforts": efforts,
            "test_power_watts": 300,
            "test_duration_minutes": 20,
        }
    )

    assert response.status_code == 200
    assert response.json() == {"sport": "cycling", "ftp_watts": 285, "lt1_watts": 214}


@pytest.mark.asyncio
async def test_estimate_thresholds_explains_efforts_that_cannot_be_fit() -> None:
    response = await _post_estimate_thresholds(
        {
            "sport": "cycling",
            "efforts": [{"duration_seconds": 300, "power_watts": 350}],
            "test_power_watts": 300,
            "test_duration_minutes": 20,
        }
    )

    assert response.status_code == 422
    assert "at least 2" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("power_watts", [0, -300, 3001, 1e308])
async def test_estimate_thresholds_rejects_out_of_range_effort_power(power_watts: float) -> None:
    response = await _post_estimate_thresholds(
        {
            "sport": "cycling",
            "efforts": [
                {"duration_seconds": 300, "power_watts": power_watts},
                {"duration_seconds": 1200, "power_watts": 300},
            ],
        }
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_estimate_thresholds_does_not_fit_power_efforts_for_other_sports() -> None:
    response = await _post_estimate_thresholds({"sport": "running", "efforts": _CP_EFFORTS})

    assert response.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("load_unavailable", [False, True])
async def test_get_athlete_summary_returns_context_bundle(monkeypatch, load_unavailable) -> None:
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["profile:read"],
        client_id="test-client",
        grant_id="grant-1",
    )
    repository = EngineRepository()
    if load_unavailable:
        monkeypatch.setattr(
            repository, "get_latest_load", AsyncMock(side_effect=TrainingLoadUnavailableError)
        )
    monkeypatch.setattr(api_index, "repo", repository)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/get-athlete-summary",
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["profile"]["primary_sports"] == ["running", "cycling"]
    if load_unavailable:
        assert body["current_load"] is None
    else:
        assert body["current_load"]["ctl"] == 42
    assert body["goals"][0]["course_distance_meters"] == 14_000
    assert body["ctl_ceiling_guidance"]["committed_amateur_ctl"] > 0


@pytest.mark.asyncio
async def test_get_athlete_summary_reads_recovery_after_change_snapshot(monkeypatch) -> None:
    event_id = "579ec08e-b3b0-4f01-85cb-8bd67772060b"

    class RecoveryChangeRepository(EngineRepository):
        sleep_score = 82

        async def get_coach_data_changes(self, user_id: str) -> dict[str, object]:
            # A recovery update commits just before the event snapshot is read.
            self.sleep_score = 91
            return {"event_ids": [event_id], "summaries": [], "has_more": False}

        async def list_recovery_logs(self, user_id: str, *, limit: int = 14) -> list[RecoveryLog]:
            logs = await super().list_recovery_logs(user_id, limit=limit)
            return [log.model_copy(update={"sleep_score": self.sleep_score}) for log in logs]

    monkeypatch.setattr(api_index, "repo", RecoveryChangeRepository())
    monkeypatch.setitem(
        api_index.app.dependency_overrides,
        api_index.require_user_context,
        lambda: UserContext(user_id="athlete-1", scopes=["profile:read"]),
    )
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/engine/get-athlete-summary")

    assert response.status_code == 200
    body = response.json()
    assert body["data_changes"]["event_ids"] == [event_id]
    assert body["recent_recovery"][0]["sleep_score"] == 91


@pytest.mark.asyncio
async def test_get_athlete_summary_hrv_history_35_day_lookback_caps_recent_recovery(
    monkeypatch,
) -> None:
    requested_limits: list[int] = []
    start = datetime.fromisoformat("2026-11-19T00:00:00+00:00").date()

    class DailyRecoveryRepository(EngineRepository):
        async def list_recovery_logs(self, user_id: str, *, limit: int = 14) -> list[RecoveryLog]:
            requested_limits.append(limit)
            logs = [
                RecoveryLog(
                    id=f"recovery-{offset}",
                    user_id=user_id,
                    log_date=start - timedelta(days=offset),
                    sleep_score=80,
                    hrv_ms=52.0 if offset < 7 else 64.0,
                )
                for offset in range(40)
            ]
            return logs[:limit]

    monkeypatch.setattr(api_index, "repo", DailyRecoveryRepository())
    monkeypatch.setitem(
        api_index.app.dependency_overrides,
        api_index.require_user_context,
        lambda: UserContext(user_id="athlete-1", scopes=["profile:read"]),
    )
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/engine/get-athlete-summary")

    assert response.status_code == 200
    body = response.json()
    assert requested_limits == [35]
    assert len(body["recent_recovery"]) == 7
    assert body["recent_recovery"][0]["log_date"] == "2026-11-19"
    assert body["recent_recovery"][-1]["log_date"] == "2026-11-13"
    assert len(body["hrv_history"]) == 35
    assert body["hrv_history"][0] == {"log_date": "2026-11-19", "hrv_ms": 52.0}
    assert body["hrv_history"][-1] == {"log_date": "2026-10-16", "hrv_ms": 64.0}
    assert all(set(entry.keys()) == {"log_date", "hrv_ms"} for entry in body["hrv_history"])


@pytest.mark.asyncio
async def test_get_athlete_summary_hrv_history_handles_sparse_and_empty_logs(
    monkeypatch,
) -> None:
    start = datetime.fromisoformat("2026-11-19T00:00:00+00:00").date()

    class SparseRecoveryRepository(EngineRepository):
        async def list_recovery_logs(self, user_id: str, *, limit: int = 14) -> list[RecoveryLog]:
            return [
                RecoveryLog(
                    id="r-1",
                    user_id=user_id,
                    log_date=start,
                    sleep_score=85,
                    hrv_ms=None,
                ),
                RecoveryLog(
                    id="r-2",
                    user_id=user_id,
                    log_date=start - timedelta(days=2),
                    sleep_score=78,
                    hrv_ms=58.5,
                ),
                RecoveryLog(
                    id="r-3",
                    user_id=user_id,
                    log_date=start - timedelta(days=14),
                    sleep_score=None,
                    hrv_ms=63.0,
                ),
            ][:limit]

    monkeypatch.setattr(api_index, "repo", SparseRecoveryRepository())
    monkeypatch.setitem(
        api_index.app.dependency_overrides,
        api_index.require_user_context,
        lambda: UserContext(user_id="athlete-1", scopes=["profile:read"]),
    )
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        sparse_response = await client.post("/api/engine/get-athlete-summary")

    assert sparse_response.status_code == 200
    sparse_body = sparse_response.json()
    assert len(sparse_body["recent_recovery"]) == 3
    assert sparse_body["recent_recovery"][0]["hrv_ms"] is None
    assert sparse_body["hrv_history"] == [
        {"log_date": "2026-11-17", "hrv_ms": 58.5},
        {"log_date": "2026-11-05", "hrv_ms": 63.0},
    ]

    class EmptyRecoveryRepository(EngineRepository):
        async def list_recovery_logs(self, user_id: str, *, limit: int = 14) -> list[RecoveryLog]:
            return []

    monkeypatch.setattr(api_index, "repo", EmptyRecoveryRepository())
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        empty_response = await client.post("/api/engine/get-athlete-summary")

    assert empty_response.status_code == 200
    empty_body = empty_response.json()
    assert empty_body["recent_recovery"] == []
    assert empty_body["hrv_history"] == []


@pytest.mark.asyncio
async def test_get_recent_activities_returns_normalized_activity_list(monkeypatch) -> None:
    class ActivityRepository(EngineRepository):
        async def list_activities(
            self,
            user_id: str,
            *,
            sport=None,
            since=None,
            limit: int = 50,
            exclude_sources=None,
        ):
            assert user_id == "athlete-1"
            assert sport == "running"
            assert limit == 2
            return [
                Activity(
                    id="activity-1",
                    user_id=user_id,
                    sport="running",
                    activity_date=datetime.fromisoformat("2026-04-10T00:00:00+00:00").date(),
                    duration_seconds=2700,
                    distance_meters=8000,
                    tss=55,
                )
            ]

    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["profile:read"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", ActivityRepository())

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/get-recent-activities",
            json={"limit": 2, "sport": "running"},
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200
    activities = response.json()["activities"]
    assert activities[0]["id"] == "activity-1"
    assert activities[0]["sport"] == "running"
    assert activities[0]["activity_date"] == "2026-04-10"
    assert activities[0]["distance_meters"] == 8000
    assert activities[0]["tss"] == 55


@pytest.mark.asyncio
async def test_ai_activity_helper_applies_limit_after_excluded_sources(monkeypatch) -> None:
    class ActivityRepository:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self.activities = [
                Activity(
                    id="strava-latest",
                    user_id="athlete-1",
                    sport="running",
                    activity_date=datetime.fromisoformat("2026-04-12T00:00:00+00:00").date(),
                    source="strava_sync",
                ),
                *[
                    Activity(
                        id=f"manual-{index}",
                        user_id="athlete-1",
                        sport="running",
                        activity_date=datetime.fromisoformat(
                            f"2026-04-{11 - index:02d}T00:00:00+00:00"
                        ).date(),
                        source="manual",
                    )
                    for index in range(1, 5)
                ],
            ]

        async def list_activities(
            self,
            user_id: str,
            *,
            sport: str | None = None,
            since=None,
            limit: int = 50,
            exclude_sources=None,
        ) -> list[Activity]:
            self.calls.append(
                {
                    "user_id": user_id,
                    "sport": sport,
                    "since": since,
                    "limit": limit,
                    "exclude_sources": exclude_sources,
                }
            )
            activities = [
                activity
                for activity in self.activities
                if not exclude_sources or activity.source not in exclude_sources
            ]
            return activities[:limit]

    repository = ActivityRepository()
    monkeypatch.setattr(api_index, "repo", repository)

    without_since = await api_index._list_activities_for_ai("athlete-1", sport="running", limit=3)
    with_since = await api_index._list_activities_for_ai(
        "athlete-1",
        sport="running",
        since=datetime.fromisoformat("2026-04-01T00:00:00+00:00").date(),
        limit=3,
    )

    assert [activity.id for activity in without_since] == ["manual-1", "manual-2", "manual-3"]
    assert [activity.id for activity in with_since] == ["manual-1", "manual-2", "manual-3"]
    assert len(repository.calls) == 2
    assert all(call["limit"] == 3 for call in repository.calls)
    assert all(call["exclude_sources"] == {"strava_sync"} for call in repository.calls)


@pytest.mark.asyncio
async def test_recent_activities_ai_boundary_drops_strava_canary(monkeypatch) -> None:
    canary = "STRAVA_RECENT_AI_CANARY_998877"

    class ActivityRepository(EngineRepository):
        async def list_activities(
            self,
            user_id: str,
            *,
            sport=None,
            since=None,
            limit: int = 50,
            exclude_sources=None,
        ):
            return [
                Activity(
                    id=canary,
                    user_id=user_id,
                    sport="running",
                    activity_date=datetime.fromisoformat("2026-04-11T00:00:00+00:00").date(),
                    duration_seconds=3600,
                    athlete_notes=canary,
                    source="strava_sync",
                    source_file_key=f"strava:{canary}",
                    raw_extraction={"strava_summary": {"name": canary}},
                ),
                Activity(
                    id="manual-activity",
                    user_id=user_id,
                    sport="running",
                    activity_date=datetime.fromisoformat("2026-04-10T00:00:00+00:00").date(),
                    duration_seconds=2700,
                    source="manual",
                ),
            ]

    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["profile:read"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", ActivityRepository())

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/get-recent-activities",
            json={"limit": 20, "sport": "running"},
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200
    assert [activity["id"] for activity in response.json()["activities"]] == ["manual-activity"]
    assert canary not in response.text
    assert "strava_sync" not in response.text


@pytest.mark.asyncio
async def test_recompute_load_excludes_strava_from_ai_context_derivative(monkeypatch) -> None:
    canary = "STRAVA_LOAD_AI_CANARY_998877"
    today = datetime.today().date()

    class LoadRepository(EngineRepository):
        def __init__(self) -> None:
            self.snapshots: list[dict[str, Any]] = []

        async def get_daily_activity_tss(
            self, user_id: str, *, sport, since, through, exclude_sources
        ) -> dict[date, float]:
            assert exclude_sources == {"strava_sync"}
            return {today: 10.0}

        async def get_load_snapshot_on_or_before(self, user_id: str, before, *, sport=None):
            return None

        async def request_load_rebuild(self, user_id, sport, since) -> PendingLoadRebuild:
            return PendingLoadRebuild(sport=sport, pending_from=since, generation=uuid4())

        async def finish_load_rebuild(self, user_id, work, snapshots, *, through, today) -> bool:
            self.snapshots = snapshots
            return True

    repository = LoadRepository()
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["profile:read"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", repository)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/recompute-load",
            json={"since": today.isoformat(), "sport": None},
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200
    assert repository.snapshots[0]["daily_tss"] == 10
    assert canary not in response.text
    assert "strava_sync" not in response.text


@pytest.mark.asyncio
async def test_update_goals_validation_errors_return_422(monkeypatch) -> None:
    class GoalRepository(EngineRepository):
        def __init__(self) -> None:
            self.created: Goal | None = None

        async def create_goal(self, goal: Goal) -> Goal:
            self.created = goal
            return goal

    repository = GoalRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["goals:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/update-goals",
                json={"action": "create", "goal": {"goal_type": "event"}},
            )
    finally:
        restore_override()

    assert response.status_code == 422
    assert repository.created is None
    assert any(
        error["loc"] == ["title"] and error["type"] == "missing"
        for error in response.json()["detail"]
    )


@pytest.mark.asyncio
async def test_update_goals_create_rejects_unsupported_goal_type(monkeypatch) -> None:
    class GoalRepository(EngineRepository):
        def __init__(self) -> None:
            self.created: Goal | None = None

        async def create_goal(self, goal: Goal) -> Goal:
            self.created = goal
            return goal

    repository = GoalRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["goals:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/update-goals",
                json={
                    "action": "create",
                    "goal": {"goal_type": "triathlon", "title": "A race"},
                },
            )
    finally:
        restore_override()

    assert response.status_code == 422
    assert repository.created is None
    assert any(
        error["loc"] == ["goal_type"] and error["type"] == "literal_error"
        for error in response.json()["detail"]
    )


@pytest.mark.asyncio
async def test_update_goals_create_normalizes_race_goal_type_to_event(monkeypatch) -> None:
    class GoalRepository(EngineRepository):
        def __init__(self) -> None:
            self.created_goal: Goal | None = None

        async def create_goal(self, goal: Goal) -> Goal:
            self.created_goal = goal
            return goal

    repository = GoalRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["goals:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/update-goals",
                json={
                    "action": "create",
                    "goal": {
                        "goal_type": "race",
                        "sport": "running",
                        "target_date": "2026-08-29",
                        "title": "Aug 29 Half Marathon",
                    },
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    assert response.json()["goal_type"] == "event"
    assert repository.created_goal is not None
    assert repository.created_goal.goal_type == "event"


@pytest.mark.asyncio
async def test_update_goals_contract_errors_return_400(monkeypatch) -> None:
    class GoalRepository(EngineRepository):
        def __init__(self) -> None:
            self.update_call: tuple[str, str, dict[str, object]] | None = None

        async def update_goal(self, goal_id: str, user_id: str, updates: dict) -> Goal:
            self.update_call = (goal_id, user_id, updates)
            return Goal(id=goal_id, user_id=user_id, goal_type="event", title="Race")

    repository = GoalRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["goals:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            missing_goal_id = await client.post(
                "/api/engine/update-goals",
                json={"action": "complete"},
            )
            unknown_action = await client.post(
                "/api/engine/update-goals",
                json={"action": "pause", "goal_id": "goal-1"},
            )
    finally:
        restore_override()

    assert missing_goal_id.status_code == 400
    assert unknown_action.status_code == 400
    assert repository.update_call is None


@pytest.mark.asyncio
async def test_update_goals_update_is_scoped_to_authenticated_user_and_sanitized(
    monkeypatch,
) -> None:
    class GoalRepository(EngineRepository):
        def __init__(self) -> None:
            self.update_call: tuple[str, str, dict[str, object]] | None = None

        async def update_goal(self, goal_id: str, user_id: str, updates: dict) -> Goal:
            self.update_call = (goal_id, user_id, updates)
            return Goal(
                id=goal_id,
                user_id=user_id,
                goal_type="event",
                title=str(updates.get("title", "Updated goal")),
            )

    repository = GoalRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["goals:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/update-goals",
                json={
                    "action": "update",
                    "goal_id": "goal-1",
                    "goal": {
                        "id": "other-goal",
                        "user_id": "other-user",
                        "created_at": "2026-01-01T00:00:00Z",
                        "updated_at": "2026-01-02T00:00:00Z",
                        "title": "Updated goal",
                    },
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    assert repository.update_call == ("goal-1", "athlete-1", {"title": "Updated goal"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"action": "complete", "goal_id": "goal-1"},
        # The coach tool forwards the model's explicit `goal: null` unchanged.
        {"action": "complete", "goal_id": "goal-1", "goal": None},
    ],
)
async def test_update_goals_complete_allows_omitted_goal(
    monkeypatch, body: dict[str, object]
) -> None:
    class GoalRepository(EngineRepository):
        def __init__(self) -> None:
            self.update_call: tuple[str, str, dict[str, object]] | None = None

        async def update_goal(self, goal_id: str, user_id: str, updates: dict) -> Goal:
            self.update_call = (goal_id, user_id, updates)
            return Goal(id=goal_id, user_id=user_id, goal_type="event", title="Updated goal")

    repository = GoalRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["goals:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/update-goals",
                json=body,
            )
    finally:
        restore_override()

    assert response.status_code == 200
    assert repository.update_call == ("goal-1", "athlete-1", {"status": "completed"})


@pytest.mark.asyncio
async def test_update_goals_create_rejects_malformed_target_date(monkeypatch) -> None:
    class GoalRepository(EngineRepository):
        def __init__(self) -> None:
            self.created: Goal | None = None

        async def create_goal(self, goal: Goal) -> Goal:
            self.created = goal
            return goal

    repository = GoalRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["goals:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/update-goals",
                json={
                    "action": "create",
                    "goal": {
                        "goal_type": "event",
                        "title": "Race",
                        "target_date": "summer 2026",
                    },
                },
            )
    finally:
        restore_override()

    assert response.status_code == 422
    assert repository.created is None


@pytest.mark.asyncio
async def test_update_goals_update_rejects_malformed_target_date(monkeypatch) -> None:
    class GoalRepository(EngineRepository):
        def __init__(self) -> None:
            self.update_call: tuple[str, str, dict[str, object]] | None = None

        async def update_goal(self, goal_id: str, user_id: str, updates: dict) -> Goal:
            self.update_call = (goal_id, user_id, updates)
            return Goal(id=goal_id, user_id=user_id, goal_type="event", title="Race")

    repository = GoalRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["goals:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/update-goals",
                json={
                    "action": "update",
                    "goal_id": "goal-1",
                    "goal": {"target_date": "2026-13-99"},
                },
            )
    finally:
        restore_override()

    assert response.status_code == 422
    assert repository.update_call is None


@pytest.mark.asyncio
async def test_update_goals_update_rejects_unsupported_goal_type(monkeypatch) -> None:
    class GoalRepository(EngineRepository):
        def __init__(self) -> None:
            self.update_call: tuple[str, str, dict[str, object]] | None = None

        async def update_goal(self, goal_id: str, user_id: str, updates: dict) -> Goal:
            self.update_call = (goal_id, user_id, updates)
            return Goal(id=goal_id, user_id=user_id, goal_type="event", title="Race")

    repository = GoalRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["goals:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/update-goals",
                json={
                    "action": "update",
                    "goal_id": "goal-1",
                    "goal": {"goal_type": "triathlon"},
                },
            )
    finally:
        restore_override()

    assert response.status_code == 422
    assert repository.update_call is None


@pytest.mark.asyncio
async def test_update_goals_update_requires_non_empty_fields(monkeypatch) -> None:
    class GoalRepository(EngineRepository):
        def __init__(self) -> None:
            self.update_call: tuple[str, str, dict[str, object]] | None = None

        async def update_goal(self, goal_id: str, user_id: str, updates: dict) -> Goal:
            self.update_call = (goal_id, user_id, updates)
            return Goal(id=goal_id, user_id=user_id, goal_type="event", title="Race")

    repository = GoalRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["goals:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/update-goals",
                json={"action": "update", "goal_id": "goal-1", "goal": {}},
            )
    finally:
        restore_override()

    assert response.status_code == 422
    assert repository.update_call is None


@pytest.mark.asyncio
async def test_update_goals_update_omits_null_fields_and_normalizes_alias(monkeypatch) -> None:
    class GoalRepository(EngineRepository):
        def __init__(self) -> None:
            self.update_calls: list[tuple[str, str, dict[str, object]]] = []

        async def update_goal(self, goal_id: str, user_id: str, updates: dict) -> Goal:
            self.update_calls.append((goal_id, user_id, updates))
            return Goal(id=goal_id, user_id=user_id, goal_type="event", title="Race")

    repository = GoalRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["goals:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            null_response = await client.post(
                "/api/engine/update-goals",
                json={
                    "action": "update",
                    "goal_id": "goal-1",
                    "goal": {"goal_type": None, "sport": None, "title": "Updated race"},
                },
            )
            alias_response = await client.post(
                "/api/engine/update-goals",
                json={
                    "action": "update",
                    "goal_id": "goal-1",
                    "goal": {"goal_type": "race"},
                },
            )
    finally:
        restore_override()

    assert null_response.status_code == 200
    assert alias_response.status_code == 200
    assert repository.update_calls == [
        ("goal-1", "athlete-1", {"title": "Updated race"}),
        ("goal-1", "athlete-1", {"goal_type": "event"}),
    ]


@pytest.mark.asyncio
async def test_update_goals_update_merges_notes_when_profile_is_null(monkeypatch) -> None:
    class GoalRepository(EngineRepository):
        def __init__(self) -> None:
            self.notes_call: tuple[str, str, str] | None = None

        async def update_goal_course_profile_notes(
            self, goal_id: str, user_id: str, notes: str
        ) -> Goal:
            self.notes_call = (goal_id, user_id, notes)
            return Goal(
                id=goal_id,
                user_id=user_id,
                goal_type="event",
                title="Hill climb race",
                course_profile={
                    "aid_stations": 3,
                    "notes": notes,
                    "terrain": "trail",
                },
            )

    repository = GoalRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["goals:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/update-goals",
                json={
                    "action": "update",
                    "goal_id": "goal-1",
                    "goal": {
                        "course_profile": None,
                        "course_profile_notes": "Steep final mile.",
                    },
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    assert repository.notes_call == ("goal-1", "athlete-1", "Steep final mile.")


@pytest.mark.asyncio
async def test_update_goals_update_merges_notes_into_provided_course_profile(monkeypatch) -> None:
    class GoalRepository(EngineRepository):
        def __init__(self) -> None:
            self.update_call: tuple[str, str, dict[str, object]] | None = None

        async def update_goal(self, goal_id: str, user_id: str, updates: dict) -> Goal:
            self.update_call = (goal_id, user_id, updates)
            return Goal(id=goal_id, user_id=user_id, goal_type="event", title="Hill climb race")

    repository = GoalRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["goals:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/update-goals",
                json={
                    "action": "update",
                    "goal_id": "goal-1",
                    "goal": {
                        "course_profile": {"aid_stations": 3, "terrain": "trail"},
                        "course_profile_notes": "Steep final mile.",
                    },
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    assert repository.update_call == (
        "goal-1",
        "athlete-1",
        {
            "course_profile": {
                "aid_stations": 3,
                "notes": "Steep final mile.",
                "terrain": "trail",
            }
        },
    )


@pytest.mark.asyncio
async def test_update_goals_returns_503_when_repository_unconfigured(monkeypatch) -> None:
    class UnconfiguredRepository(EngineRepository):
        async def create_goal(self, goal: Goal) -> Goal:
            raise RepositoryNotConfiguredError("Supabase is not configured.")

    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["goals:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", UnconfiguredRepository())

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/update-goals",
                json={"action": "create", "goal": {"goal_type": "event", "title": "Race"}},
            )
    finally:
        restore_override()

    assert response.status_code == 503
    assert response.json() == {"detail": "Supabase is not configured."}


@pytest.mark.asyncio
async def test_update_schedule_validation_errors_return_422(monkeypatch) -> None:
    class ScheduleRepository(EngineRepository):
        async def upsert_schedule(self, schedule: ScheduleAvailability) -> ScheduleAvailability:
            return schedule

        async def upsert_schedule_override(self, override: ScheduleOverride) -> ScheduleOverride:
            return override

    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["schedule:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", ScheduleRepository())

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/update-schedule",
                json={"overrides": [{"override_date": "not-a-date", "available": True}]},
            )
    finally:
        restore_override()

    assert response.status_code == 422


@pytest.fixture
def recovery_user_context():
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["recovery:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    try:
        yield
    finally:
        restore_override()


class RecoveryRepository(EngineRepository):
    def __init__(self) -> None:
        self.saved: list[RecoveryLog] = []

    async def upsert_recovery_log(self, log: RecoveryLog) -> RecoveryLog:
        self.saved.append(log)
        return log.model_copy(update={"id": f"recovery-{len(self.saved)}"})


@pytest.mark.asyncio
@pytest.mark.usefixtures("recovery_user_context")
async def test_save_recovery_data_persists_entries(monkeypatch) -> None:
    repository = RecoveryRepository()
    monkeypatch.setattr(api_index, "repo", repository)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/save-recovery-data",
            json={
                "entries": [
                    {
                        "log_date": "2026-05-30",
                        "hrv_ms": 48,
                        "sleep_duration_hours": 7.5,
                        "subjective_energy": 4,
                        "notes": None,
                        "user_id": "ignored-client-user",
                    }
                ]
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert body["saved"][0]["id"] == "recovery-1"
    assert len(repository.saved) == 1
    saved = repository.saved[0]
    # user_id is always derived from the bearer token, never the client payload.
    assert saved.user_id == "athlete-1"
    assert saved.log_date.isoformat() == "2026-05-30"
    assert saved.hrv_ms == 48
    assert saved.sleep_duration_hours == 7.5


@pytest.mark.asyncio
@pytest.mark.usefixtures("recovery_user_context")
async def test_save_recovery_data_defaults_missing_log_date_to_today(monkeypatch) -> None:
    repository = RecoveryRepository()
    monkeypatch.setattr(api_index, "repo", repository)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/save-recovery-data",
            json={"entries": [{"hrv_ms": 51}]},
        )

    assert response.status_code == 200
    assert repository.saved[0].log_date == datetime.now(UTC).date()


@pytest.mark.asyncio
@pytest.mark.usefixtures("recovery_user_context")
async def test_save_recovery_data_persists_explicit_source(monkeypatch) -> None:
    repository = RecoveryRepository()
    monkeypatch.setattr(api_index, "repo", repository)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/save-recovery-data",
            json={
                "entries": [
                    {"log_date": "2026-05-30", "hrv_ms": 48, "source": "garmin_sidecar"},
                    {"log_date": "2026-05-31", "hrv_ms": 50, "source": "intervals_sync"},
                ]
            },
        )

    assert response.status_code == 200
    assert [log.source for log in repository.saved] == ["garmin_sidecar", "intervals_sync"]
    assert all("source" in log.model_fields_set for log in repository.saved)


@pytest.mark.asyncio
@pytest.mark.usefixtures("recovery_user_context")
@pytest.mark.parametrize("entry_extra", [{}, {"source": None}])
async def test_save_recovery_data_omitted_or_null_source_defaults_to_manual_without_overwrite(
    monkeypatch, entry_extra
) -> None:
    repository = RecoveryRepository()
    monkeypatch.setattr(api_index, "repo", repository)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/save-recovery-data",
            json={"entries": [{"log_date": "2026-05-30", "hrv_ms": 48, **entry_extra}]},
        )

    assert response.status_code == 200
    saved = repository.saved[0]
    assert saved.source == "manual"
    # Unset source must stay out of fields_set so the repo never overwrites stored provenance.
    assert "source" not in saved.model_fields_set


@pytest.mark.asyncio
@pytest.mark.usefixtures("recovery_user_context")
@pytest.mark.parametrize(
    ("raw_source", "stored"),
    [
        ("whoop", "whoop"),
        ("Oura Ring", "oura_ring"),
        ("  Eight Sleep ", "eight_sleep"),
        ("Elite-HRV", "elite_hrv"),
        ("Polar Flow (export)", "polar_flow_export"),
        ("Ōura", "oura"),
        ("Suunto Café", "suunto_cafe"),
        ("İ" * 64, "i" * 64),
    ],
)
async def test_save_recovery_data_accepts_any_source_as_normalized_slug(
    monkeypatch, raw_source: str, stored: str
) -> None:
    repository = RecoveryRepository()
    monkeypatch.setattr(api_index, "repo", repository)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/save-recovery-data",
            json={"entries": [{"log_date": "2026-05-30", "hrv_ms": 48, "source": raw_source}]},
        )

    assert response.status_code == 200
    assert repository.saved[0].source == stored


@pytest.mark.asyncio
@pytest.mark.usefixtures("recovery_user_context")
@pytest.mark.parametrize("raw_source", ["--", "   ", "!!!", "心拍", "ﬃ" * 22, "x" * 65])
async def test_save_recovery_data_rejects_unusable_source(monkeypatch, raw_source: str) -> None:
    repository = RecoveryRepository()
    monkeypatch.setattr(api_index, "repo", repository)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/save-recovery-data",
            json={"entries": [{"log_date": "2026-05-30", "hrv_ms": 48, "source": raw_source}]},
        )

    assert response.status_code == 422
    assert repository.saved == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("recovery_user_context")
async def test_save_recovery_data_repo_not_configured_returns_503(monkeypatch) -> None:
    class UnconfiguredRepository(EngineRepository):
        async def upsert_recovery_log(self, log: RecoveryLog) -> RecoveryLog:
            raise RepositoryNotConfiguredError("Supabase is not configured.")

    monkeypatch.setattr(api_index, "repo", UnconfiguredRepository())

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/save-recovery-data",
            json={"entries": [{"hrv_ms": 51, "log_date": "2026-05-30"}]},
        )

    assert response.status_code == 503
    assert response.json() == {"detail": "Supabase is not configured."}


@pytest.mark.asyncio
@pytest.mark.usefixtures("recovery_user_context")
async def test_save_recovery_data_rejects_malformed_entry_without_partial_write(
    monkeypatch,
) -> None:
    repository = RecoveryRepository()
    monkeypatch.setattr(api_index, "repo", repository)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/save-recovery-data",
            json={
                "entries": [
                    {"log_date": "2026-05-30", "hrv_ms": 48},
                    {"log_date": "not-a-date", "hrv_ms": 51},
                ]
            },
        )

    assert response.status_code == 422
    # The valid first entry must not be persisted when a later entry is malformed.
    assert repository.saved == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("recovery_user_context")
async def test_save_recovery_data_requires_at_least_one_entry(monkeypatch) -> None:
    monkeypatch.setattr(api_index, "repo", EngineRepository())

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/save-recovery-data",
            json={"entries": []},
        )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_save_activity_from_text_persists_summary_and_estimates(monkeypatch) -> None:
    from backend.services import activity_text
    from backend.services.activity_text import (
        ActivityTextExtraction,
        AdditionalImportantData,
        NutritionEstimate,
    )

    class ActivityRepository(EngineRepository):
        def __init__(self) -> None:
            self.created_activity: Activity | None = None

        async def create_activity(
            self, activity: Activity, *, content_hash: str | None = None
        ) -> Activity:
            self.created_activity = activity
            return activity.model_copy(update={"id": "activity-1"})

    async def fake_extract_activity_text(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            activity_date="2026-06-13",
            activity_date_confidence=0.9,
            additional_important_data=[
                AdditionalImportantData(key="race_context", value="blew up", confidence=0.8)
            ],
            avg_hr_bpm=183,
            avg_hr_bpm_confidence=0.95,
            avg_power_watts=198,
            avg_power_watts_confidence=0.95,
            elapsed_duration_seconds=2700,
            elapsed_duration_seconds_confidence=0.8,
            food_items=[],
            max_hr_bpm=193,
            max_hr_bpm_confidence=0.95,
            moving_duration_seconds=1140,
            moving_duration_seconds_confidence=0.86,
            normalized_power_watts=243,
            normalized_power_watts_confidence=0.95,
            nutrition_estimates=[
                NutritionEstimate(
                    calories_kcal=412,
                    calories_kcal_confidence=0.9,
                    carbs_g=103,
                    carbs_g_confidence=0.95,
                    item_name="reported CHO",
                    source_title=None,
                    source_url=None,
                )
            ],
            sport="cycling",
            sport_confidence=0.86,
            sub_sport="criterium",
            sub_sport_confidence=0.84,
        )

    repository = ActivityRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["activities:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)
    monkeypatch.setattr(activity_text, "extract_activity_text", fake_extract_activity_text)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/save-activity-from-text",
                json={
                    "text": (
                        "Volunteer Park crit, Sat 13 Jun 2026 — 45 min race start at "
                        "~12:56-13:00. Report: in race ~19 minutes then blew up; "
                        "avg HR 183 bpm, max 193 bpm; avg power 198 W, NP 243 W; "
                        "CHO used ~103 g; short high-power surges up to ~450 W for "
                        "8-15s; felt competitive for first 19 minutes."
                    )
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "saved"
    assert body["activity"]["id"] == "activity-1"
    assert body["activity"]["source"] == "text_extract"
    assert body["activity"]["activity_summary"]["estimates"]["estimated_duration_moving_s"] == 1140
    assert body["activity"]["activity_summary"]["thresholds_used"]["ftp_w"] == 250
    assert body["activity"]["activity_summary"]["fueling"]["carbs_g"] == 103
    assert repository.created_activity is not None
    assert repository.created_activity.tss == 29.9


@pytest.mark.asyncio
async def test_save_activity_from_text_fails_when_openai_extraction_unavailable(
    monkeypatch,
) -> None:
    from backend.services import activity_text
    from backend.services.activity_text import ActivityTextExtractionUnavailable

    class ActivityRepository(EngineRepository):
        def __init__(self) -> None:
            self.create_called = False

        async def create_activity(
            self, activity: Activity, *, content_hash: str | None = None
        ) -> Activity:
            self.create_called = True
            return activity

    async def failing_extract_activity_text(_text: str):
        raise ActivityTextExtractionUnavailable("OpenAI activity text extraction unavailable.")

    repository = ActivityRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["activities:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)
    monkeypatch.setattr(activity_text, "extract_activity_text", failing_extract_activity_text)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/save-activity-from-text",
                json={"text": "Ran yesterday and ate a gel."},
            )
    finally:
        restore_override()

    assert response.status_code == 503
    assert response.json()["detail"] == "OpenAI activity text extraction unavailable."
    assert repository.create_called is False


@pytest.mark.asyncio
async def test_save_activity_from_text_updates_existing_activity(monkeypatch) -> None:
    from backend.services import activity_text
    from backend.services.activity_text import ActivityTextExtraction, NutritionEstimate

    class ActivityRepository(EngineRepository):
        def __init__(self) -> None:
            self.updated_activity: Activity | None = None

        async def update_activity(self, activity: Activity) -> Activity:
            self.updated_activity = activity
            return activity

    async def fake_extract_activity_text(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            food_items=[],
            gut_comfort_1_10=8,
            gut_comfort_1_10_confidence=0.8,
            nutrition_estimates=[
                NutritionEstimate(
                    calories_kcal=200,
                    calories_kcal_confidence=0.5,
                    carbs_g=50,
                    carbs_g_confidence=0.5,
                    item_name="2 generic energy gels",
                    source_title=None,
                    source_url=None,
                )
            ],
            overdid_it_flag=True,
            overdid_it_flag_confidence=0.9,
            rpe=9,
            rpe_confidence=0.8,
        )

    repository = ActivityRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["activities:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)
    monkeypatch.setattr(activity_text, "extract_activity_text", fake_extract_activity_text)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/save-activity-from-text",
                json={
                    "activity_id": "activity-1",
                    "text": "Add that I took 2 gels, gut felt 8/10, RPE 9, and I overdid it.",
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "updated"
    assert body["rejected_updates"] == []
    assert body["activity"]["source"] == "fit_upload"
    assert body["activity"]["rpe"] == 9
    assert body["activity"]["activity_summary"]["subjective"]["overdid_it_flag"] is True
    assert repository.updated_activity is not None
    assert repository.updated_activity.source == "fit_upload"


@pytest.mark.asyncio
async def test_activity_date_update_unlinks_old_workout_and_matches_new_date(monkeypatch) -> None:
    from backend.services import activity_text
    from backend.services.activity_text import ActivityTextExtraction

    class ActivityRepository(EngineRepository):
        def __init__(self) -> None:
            self.unlink_calls: list[tuple[str, str, str]] = []
            self.workout_actual_activity_id: str | None = "activity-1"
            self.matched_workout_ids: list[str] = []
            self.match_windows: list[tuple[date, date]] = []
            self.updated_activity: Activity | None = None

        async def get_activity(self, user_id: str, activity_id: str) -> Activity:
            return Activity(
                id=activity_id,
                user_id=user_id,
                sport="cycling",
                activity_date=datetime(2026, 7, 6, tzinfo=UTC).date(),
                started_at=datetime(2026, 7, 6, 3, 31, 48, tzinfo=UTC),
                duration_seconds=3600,
                planned_workout_id="old-workout",
                source="fit_upload",
                raw_extraction={"filename": "ride.fit"},
            )

        async def update_activity(self, activity: Activity) -> Activity:
            self.updated_activity = activity
            return activity

        async def unlink_plan_workout_from_activity(
            self,
            *,
            user_id: str,
            workout_id: str,
            activity_id: str,
        ) -> Activity:
            self.unlink_calls.append((user_id, workout_id, activity_id))
            assert self.workout_actual_activity_id == activity_id
            self.workout_actual_activity_id = None
            assert self.updated_activity is not None
            assert self.updated_activity.id == activity_id
            return self.updated_activity.model_copy(update={"planned_workout_id": None})

        async def list_plan_workouts_between(
            self, user_id: str, *, start: date, end: date
        ) -> list[PlanWorkout]:
            self.match_windows.append((start, end))
            return [
                PlanWorkout(
                    id="new-workout",
                    plan_id="plan-1",
                    user_id=user_id,
                    workout_date=datetime(2026, 7, 5, tzinfo=UTC).date(),
                    day_of_week=6,
                    week_number=1,
                    sport="cycling",
                    title="Correct-day ride",
                    workout_type="endurance",
                )
            ]

        async def match_plan_workout_to_activity(
            self,
            *,
            user_id: str,
            workout_id: str,
            activity_id: str,
            completion_source: Literal["auto_matched", "athlete_confirmed", "coach_confirmed"],
        ) -> PlanWorkout:
            self.matched_workout_ids.append(workout_id)
            assert self.updated_activity is not None
            self.updated_activity = self.updated_activity.model_copy(
                update={"planned_workout_id": workout_id}
            )
            return await super().match_plan_workout_to_activity(
                user_id=user_id,
                workout_id=workout_id,
                activity_id=activity_id,
                completion_source=completion_source,
            )

    async def fake_extract_activity_text(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            activity_date="2026-07-05",
            activity_date_confidence=0.99,
        )

    repository = ActivityRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["activities:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)
    monkeypatch.setattr(activity_text, "extract_activity_text", fake_extract_activity_text)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/save-activity-from-text",
                json={"activity_id": "activity-1", "text": "Move this ride to July 5."},
            )
    finally:
        restore_override()

    assert response.status_code == 200
    body = response.json()
    assert body["activity"]["activity_date"] == "2026-07-05"
    assert body["activity"]["planned_workout_id"] == "new-workout"
    assert body["matched_plan_workout"]["plan_workout_id"] == "new-workout"
    assert repository.unlink_calls == [("athlete-1", "old-workout", "activity-1")]
    assert repository.workout_actual_activity_id is None
    assert repository.matched_workout_ids == ["new-workout"]
    assert len(repository.match_windows) == 1
    match_start, match_end = repository.match_windows[0]
    assert match_start <= date(2026, 7, 5) <= match_end
    assert repository.updated_activity is not None
    assert repository.updated_activity.planned_workout_id == "new-workout"


@pytest.mark.asyncio
async def test_activity_date_update_preserves_both_links_when_atomic_unlink_fails(
    monkeypatch,
) -> None:
    from backend.services import activity_text
    from backend.services.activity_text import ActivityTextExtraction

    class ActivityRepository(EngineRepository):
        def __init__(self) -> None:
            self.stored_activity = Activity(
                id="activity-1",
                user_id="athlete-1",
                sport="cycling",
                activity_date=datetime(2026, 7, 6, tzinfo=UTC).date(),
                planned_workout_id="old-workout",
                source="fit_upload",
            )
            self.workout_actual_activity_id: str | None = "activity-1"
            self.unlink_should_fail = True
            self.unlink_attempts = 0
            self.match_attempts = 0

        async def get_activity(self, user_id: str, activity_id: str) -> Activity:
            assert user_id == self.stored_activity.user_id
            assert activity_id == self.stored_activity.id
            return self.stored_activity

        async def update_activity(self, activity: Activity) -> Activity:
            self.stored_activity = activity
            return activity

        async def unlink_plan_workout_from_activity(self, **_kwargs) -> Activity:
            self.unlink_attempts += 1
            if self.unlink_should_fail:
                raise RuntimeError("unlink unavailable")
            self.workout_actual_activity_id = None
            self.stored_activity = self.stored_activity.model_copy(
                update={"planned_workout_id": None}
            )
            return self.stored_activity

        async def list_plan_workouts_between(self, *_args, **_kwargs) -> list[PlanWorkout]:
            self.match_attempts += 1
            return []

    async def fake_extract_activity_text(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            activity_date="2026-07-05",
            activity_date_confidence=0.99,
        )

    repository = ActivityRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["activities:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)
    monkeypatch.setattr(activity_text, "extract_activity_text", fake_extract_activity_text)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/save-activity-from-text",
                json={"activity_id": "activity-1", "text": "Move this ride to July 5."},
            )
    finally:
        restore_override()

    assert response.status_code == 200
    assert response.json()["activity"]["activity_date"] == "2026-07-05"
    assert response.json()["activity"]["planned_workout_id"] == "old-workout"
    assert repository.stored_activity.planned_workout_id == "old-workout"
    assert repository.workout_actual_activity_id == "activity-1"
    assert repository.unlink_attempts == 1
    assert repository.match_attempts == 0


@pytest.mark.asyncio
async def test_non_date_activity_update_does_not_touch_plan_workouts(monkeypatch) -> None:
    from backend.services import activity_text
    from backend.services.activity_text import ActivityTextExtraction

    class ActivityRepository(EngineRepository):
        def __init__(self) -> None:
            self.plan_workout_calls = 0

        async def get_activity(self, user_id: str, activity_id: str) -> Activity:
            activity = await super().get_activity(user_id, activity_id)
            return activity.model_copy(update={"planned_workout_id": "existing-workout"})

        async def update_plan_workout_fields(self, *_args, **_kwargs) -> PlanWorkout:
            self.plan_workout_calls += 1
            raise AssertionError("non-date updates must not touch plan workouts")

        async def list_plan_workouts_between(self, *_args, **_kwargs) -> list[PlanWorkout]:
            self.plan_workout_calls += 1
            raise AssertionError("non-date updates must not attempt plan matching")

    async def fake_extract_activity_text(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(rpe=2, rpe_confidence=0.99)

    repository = ActivityRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["activities:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)
    monkeypatch.setattr(activity_text, "extract_activity_text", fake_extract_activity_text)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/save-activity-from-text",
                json={"activity_id": "activity-1", "text": "RPE was 2."},
            )
    finally:
        restore_override()

    assert response.status_code == 200
    assert response.json()["activity"]["rpe"] == 2
    assert repository.plan_workout_calls == 0


@pytest.mark.asyncio
async def test_activity_date_update_swallows_outer_plan_matching_failure(monkeypatch) -> None:
    from backend.services import activity_text
    from backend.services.activity_text import ActivityTextExtraction

    class ActivityRepository(EngineRepository):
        async def get_activity(self, user_id: str, activity_id: str) -> Activity:
            return Activity(
                id=activity_id,
                user_id=user_id,
                sport="cycling",
                activity_date=datetime(2026, 7, 6, tzinfo=UTC).date(),
                started_at=datetime(2026, 7, 6, 3, 31, 48, tzinfo=UTC),
                source="fit_upload",
                raw_extraction={"filename": "ride.fit"},
            )

    async def fake_extract_activity_text(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            activity_date="2026-07-05",
            activity_date_confidence=0.99,
        )

    match_attempts = 0

    async def fail_plan_match(_user_id: str, _activity: Activity) -> None:
        nonlocal match_attempts
        match_attempts += 1
        raise RuntimeError("matching unavailable")

    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["activities:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", ActivityRepository())
    monkeypatch.setattr(activity_text, "extract_activity_text", fake_extract_activity_text)
    monkeypatch.setattr(api_index, "_try_match_activity_to_plan", fail_plan_match)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/save-activity-from-text",
                json={"activity_id": "activity-1", "text": "Move this ride to July 5."},
            )
    finally:
        restore_override()

    assert response.status_code == 200
    assert response.json()["activity"]["activity_date"] == "2026-07-05"
    assert "matched_plan_workout" not in response.json()
    assert match_attempts == 1


@pytest.mark.asyncio
async def test_save_activity_from_text_rejects_blank_activity_id(monkeypatch) -> None:
    class ActivityRepository(EngineRepository):
        def __init__(self) -> None:
            self.create_called = False
            self.update_called = False

        async def create_activity(
            self, activity: Activity, *, content_hash: str | None = None
        ) -> Activity:
            self.create_called = True
            return activity

        async def update_activity(self, activity: Activity) -> Activity:
            self.update_called = True
            return activity

    repository = ActivityRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["activities:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/save-activity-from-text",
                json={"activity_id": "   ", "text": "Add RPE 9."},
            )
    finally:
        restore_override()

    assert response.status_code == 422
    assert repository.create_called is False
    assert repository.update_called is False


@pytest.mark.asyncio
async def test_save_activity_from_text_update_missing_activity_returns_404(monkeypatch) -> None:
    class ActivityRepository(EngineRepository):
        def __init__(self) -> None:
            self.update_called = False

        async def get_activity(self, user_id: str, activity_id: str) -> Activity:
            raise RecordNotFoundError(
                f"No activity found for user '{user_id}' and id '{activity_id}'."
            )

        async def update_activity(self, activity: Activity) -> Activity:
            self.update_called = True
            return activity

    repository = ActivityRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["activities:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/save-activity-from-text",
                json={"activity_id": "missing-activity", "text": "Add RPE 9."},
            )
    finally:
        restore_override()

    assert response.status_code == 404
    assert response.json()["detail"] == "Activity not found."
    assert repository.update_called is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failing_method", "expected_detail"),
    [
        ("get_athlete_profile", "Failed to load athlete profile."),
        ("get_active_thresholds", "Failed to load athlete thresholds."),
        ("create_activity", "Failed to save activity."),
    ],
)
async def test_save_activity_from_text_create_maps_repository_failures_to_503(
    failing_method: str,
    expected_detail: str,
    monkeypatch,
) -> None:
    from backend.services import activity_text
    from backend.services.activity_text import ActivityTextBuildResult

    class ActivityRepository(EngineRepository):
        async def get_athlete_profile(self, user_id: str) -> AthleteProfile:
            if failing_method == "get_athlete_profile":
                raise HTTPError("profile unavailable")
            return await super().get_athlete_profile(user_id)

        async def get_active_thresholds(self, user_id: str) -> list[SportThreshold]:
            if failing_method == "get_active_thresholds":
                raise HTTPError("thresholds unavailable")
            return await super().get_active_thresholds(user_id)

        async def create_activity(
            self, activity: Activity, *, content_hash: str | None = None
        ) -> Activity:
            if failing_method == "create_activity":
                raise HTTPError("insert unavailable")
            return activity

    async def fake_build_activity_from_text(*_args, **_kwargs) -> ActivityTextBuildResult:
        return ActivityTextBuildResult(
            activity=Activity(
                user_id="athlete-1",
                sport="cycling",
                activity_date=datetime.fromisoformat("2026-06-13T00:00:00+00:00").date(),
                source="text_extract",
            ),
            missing=[],
            raw_extraction={},
        )

    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["activities:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", ActivityRepository())
    monkeypatch.setattr(activity_text, "build_activity_from_text", fake_build_activity_from_text)

    try:
        transport = ASGITransport(app=api_index.app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/save-activity-from-text",
                json={"text": "Rode hard yesterday."},
            )
    finally:
        restore_override()

    assert response.status_code == 503
    assert response.json()["detail"] == expected_detail


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failing_method", "expected_detail"),
    [
        ("get_activity", "Failed to load activity."),
        ("update_activity", "Failed to update activity."),
    ],
)
async def test_save_activity_from_text_update_maps_repository_failures_to_503(
    failing_method: str,
    expected_detail: str,
    monkeypatch,
) -> None:
    from backend.services import activity_text

    class ActivityRepository(EngineRepository):
        async def get_activity(self, user_id: str, activity_id: str) -> Activity:
            if failing_method == "get_activity":
                raise HTTPError("activity load unavailable")
            return await super().get_activity(user_id, activity_id)

        async def update_activity(self, activity: Activity) -> Activity:
            if failing_method == "update_activity":
                raise HTTPError("activity update unavailable")
            return activity

    async def fake_merge_activity_text_update(
        existing: Activity,
        _text: str,
        *,
        profile: AthleteProfile,
        thresholds: list[SportThreshold],
    ):
        from backend.services.activity_text import ActivityTextUpdateResult

        assert profile.user_id == existing.user_id
        assert thresholds
        return ActivityTextUpdateResult(
            activity=existing.model_copy(update={"rpe": 9}),
            rejected_updates=[],
        )

    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["activities:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", ActivityRepository())
    monkeypatch.setattr(
        activity_text, "merge_activity_text_update", fake_merge_activity_text_update
    )

    try:
        transport = ASGITransport(app=api_index.app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/save-activity-from-text",
                json={"activity_id": "activity-1", "text": "Add RPE 9."},
            )
    finally:
        restore_override()

    assert response.status_code == 503
    assert response.json()["detail"] == expected_detail


@pytest.mark.asyncio
@pytest.mark.parametrize("has_history, expected_tss", [(True, 375), (False, 135)])
async def test_generate_plan_structure_uses_goal_and_load(
    monkeypatch, has_history: bool, expected_tss: int
) -> None:
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["plans:write"],
        client_id="test-client",
        grant_id="grant-1",
    )
    repository = EngineRepository()
    if not has_history:
        monkeypatch.setattr(repository, "get_latest_load", AsyncMock(return_value=None))
    monkeypatch.setattr(api_index, "repo", repository)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/generate-plan-structure",
            json={},
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["target_goal"]["title"] == "Hill climb race"
    # CTL 42 needs ~429 TSS for +3 CTL/week; 7.5 h at the default 50 TSS/h caps it
    # at 375, so the plan says it is availability-limited rather than flat (#631).
    # Without history (CTL 0), +3 CTL/week needs ~135 TSS and fits inside 7.5 h.
    assert body["starting_weekly_tss"] == expected_tss
    assert body["load_progression"]["availability_limited"] is has_history
    assert body["load_progression"]["weeks"][0]["limited_by"] == (
        "availability" if has_history else None
    )
    assert body["phases"]
    assert body["plan_id"] == "plan-1"
    assert body["sport"] == "running"
    assert body["workouts_created"] == body["total_weeks"] * 7


@pytest.mark.asyncio
async def test_generate_plan_structure_does_not_persist_when_load_is_unavailable(
    monkeypatch,
) -> None:
    repository = EngineRepository()
    create_plan = AsyncMock(wraps=repository.create_training_plan)
    create_workouts = AsyncMock(wraps=repository.create_plan_workouts)
    monkeypatch.setattr(repository, "create_training_plan", create_plan)
    monkeypatch.setattr(repository, "create_plan_workouts", create_workouts)
    monkeypatch.setattr(
        repository, "get_latest_load", AsyncMock(side_effect=TrainingLoadUnavailableError)
    )
    monkeypatch.setattr(api_index, "repo", repository)
    monkeypatch.setitem(
        api_index.app.dependency_overrides,
        api_index.require_user_context,
        lambda: UserContext(
            user_id="athlete-1", scopes=["plans:write"], client_id="test-client", grant_id="grant-1"
        ),
    )

    async with AsyncClient(
        transport=ASGITransport(app=api_index.app), base_url="http://testserver"
    ) as client:
        response = await client.post("/api/engine/generate-plan-structure", json={})

    assert response.status_code == 503
    assert "try again" in response.json()["detail"].lower()
    create_plan.assert_not_called()
    create_workouts.assert_not_called()


@pytest.mark.asyncio
async def test_generate_plan_structure_persists_plan_and_workouts(monkeypatch) -> None:
    class RecordingRepository(EngineRepository):
        def __init__(self) -> None:
            self.created_plan: TrainingPlan | None = None
            self.created_workouts: list[PlanWorkout] = []

        async def get_athlete_profile(self, user_id: str) -> AthleteProfile:
            profile = await super().get_athlete_profile(user_id)
            # Put a non-goal sport first so the assertion below proves the
            # goal sport (running) wins over profile ordering.
            return profile.model_copy(update={"primary_sports": ["cycling", "running"]})

        async def create_training_plan(self, plan: TrainingPlan) -> TrainingPlan:
            self.created_plan = plan
            return plan.model_copy(update={"id": "plan-1"})

        async def create_plan_workouts(self, workouts: list[PlanWorkout]) -> list[PlanWorkout]:
            self.created_workouts = workouts
            return workouts

    recording_repo = RecordingRepository()
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["plans:write"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", recording_repo)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/engine/generate-plan-structure", json={})

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200
    assert recording_repo.created_plan is not None
    assert recording_repo.created_plan.status == "active"
    assert recording_repo.created_plan.target_goal_id == "goal-1"
    workouts = recording_repo.created_workouts
    assert workouts
    assert all(w.plan_id == "plan-1" for w in workouts)
    assert all(w.user_id == "athlete-1" for w in workouts)
    # Goal sport (running) wins over profile ordering.
    assert {w.sport for w in workouts} == {"running"}
    assert all(w.status == "scheduled" for w in workouts)


@pytest.mark.asyncio
async def test_generate_plan_structure_persists_explicit_mixed_sport_schedule(
    monkeypatch,
) -> None:
    class RecordingRepository(EngineRepository):
        def __init__(self) -> None:
            self.created_plan: TrainingPlan | None = None
            self.created_workouts: list[PlanWorkout] = []

        async def create_training_plan(self, plan: TrainingPlan) -> TrainingPlan:
            self.created_plan = plan
            return plan.model_copy(update={"id": "plan-explicit"})

        async def create_plan_workouts(self, workouts: list[PlanWorkout]) -> list[PlanWorkout]:
            self.created_workouts = workouts
            return list(reversed(workouts))

    recording_repo = RecordingRepository()
    read_load = AsyncMock(side_effect=TrainingLoadUnavailableError)
    monkeypatch.setattr(recording_repo, "get_latest_load", read_load)
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["plans:write"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", recording_repo)

    workouts = [
        {
            "description": "Keep this easy after travel.",
            "phase_name": "Run build",
            "sport": "running",
            "target_distance_meters": None,
            "target_duration_minutes": 45,
            "target_tss": None,
            "title": "Easy trail run",
            "workout_date": "2026-07-14",
            "workout_type": "endurance",
        },
        {
            "description": "Planned bike intensity; running remains the priority.",
            "phase_name": "Run build",
            "sport": "cycling",
            "target_distance_meters": None,
            "target_duration_minutes": 165,
            "target_tss": None,
            "title": "Ride with criterium",
            "workout_date": "2026-07-16",
            "workout_type": "race",
        },
        {
            "description": "Primary trail-running goal event.",
            "phase_name": "Race",
            "sport": "running",
            "target_distance_meters": 21_097,
            "target_duration_minutes": None,
            "target_tss": None,
            "title": "Coldwater Lake half marathon",
            "workout_date": "2026-08-29",
            "workout_type": "race",
        },
    ]

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/generate-plan-structure",
            json={
                "goal_id": "goal-1",
                "title": "Half-marathon-first plan",
                "training_model": "performance",
                "workouts": workouts,
            },
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert "load_check" not in body
    assert body["plan_mode"] == "explicit"
    assert body["plan_id"] == "plan-explicit"
    assert body["start_date"] == "2026-07-14"
    assert body["end_date"] == "2026-08-29"
    assert body["workouts_created"] == 3
    assert body["scheduled_workouts"] == [
        {
            "day_name": "Tuesday",
            "sport": "running",
            "title": "Easy trail run",
            "workout_date": "2026-07-14",
        },
        {
            "day_name": "Thursday",
            "sport": "cycling",
            "title": "Ride with criterium",
            "workout_date": "2026-07-16",
        },
        {
            "day_name": "Saturday",
            "sport": "running",
            "title": "Coldwater Lake half marathon",
            "workout_date": "2026-08-29",
        },
    ]

    assert recording_repo.created_plan is not None
    assert recording_repo.created_plan.title == "Half-marathon-first plan"
    assert recording_repo.created_plan.start_date.isoformat() == "2026-07-14"
    assert recording_repo.created_plan.end_date.isoformat() == "2026-08-29"
    assert recording_repo.created_plan.target_goal_id == "goal-1"
    # Explicit plans carry no generated training model — only the plan_mode marker.
    assert recording_repo.created_plan.generation_context == {"plan_mode": "explicit"}
    assert body["training_model"] is None
    assert recording_repo.created_plan.weekly_hours_target is None
    assert recording_repo.created_plan.weekly_tss_target is None
    assert {workout.sport for workout in recording_repo.created_workouts} == {
        "cycling",
        "running",
    }
    assert [workout.day_of_week for workout in recording_repo.created_workouts] == [1, 3, 5]
    assert [workout.week_number for workout in recording_repo.created_workouts] == [1, 1, 7]


@pytest.mark.asyncio
async def test_generate_plan_structure_accepts_zero_minute_rest_day(monkeypatch) -> None:
    # Regression: the coach prescribes rest days as 0 minutes / 0 meters; rejecting
    # zero made every explicit plan containing a rest day fail to save.
    class RecordingRepository(EngineRepository):
        def __init__(self) -> None:
            self.created_plan: TrainingPlan | None = None
            self.created_workouts: list[PlanWorkout] = []

        async def create_training_plan(self, plan: TrainingPlan) -> TrainingPlan:
            self.created_plan = plan
            return plan.model_copy(update={"id": "plan-rest"})

        async def create_plan_workouts(self, workouts: list[PlanWorkout]) -> list[PlanWorkout]:
            self.created_workouts = workouts
            return workouts

    recording_repo = RecordingRepository()
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["plans:write"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", recording_repo)

    workouts = [
        {
            "description": "Easy spin.",
            "phase_name": "constrained reset",
            "sport": "cycling",
            "target_distance_meters": None,
            "target_duration_minutes": 60,
            "target_tss": None,
            "title": "Easy ride",
            "workout_date": "2026-10-21",
            "workout_type": "endurance",
        },
        {
            "description": "Full rest day.",
            "phase_name": "constrained reset",
            "sport": "rest",
            "target_distance_meters": 0,
            "target_duration_minutes": 0,
            "target_tss": None,
            "title": "Rest",
            "workout_date": "2026-10-22",
            "workout_type": "rest",
        },
    ]

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/generate-plan-structure",
            json={"title": "Reset block", "training_model": "performance", "workouts": workouts},
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["workouts_created"] == 2
    rest = recording_repo.created_workouts[1]
    assert rest.workout_type == "rest"
    assert rest.target_duration_minutes == 0
    assert rest.target_distance_meters == 0
    assert recording_repo.created_plan is not None
    assert recording_repo.created_plan.weekly_hours_target == 1.0


@pytest.mark.asyncio
async def test_generate_plan_structure_rejects_unknown_goal_for_explicit_schedule(
    monkeypatch,
) -> None:
    class RecordingRepository(EngineRepository):
        def __init__(self) -> None:
            self.create_called: bool = False

        async def create_training_plan(self, plan: TrainingPlan) -> TrainingPlan:
            self.create_called = True
            return plan

    recording_repo = RecordingRepository()
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["plans:write"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", recording_repo)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/generate-plan-structure",
            json={
                "goal_id": "missing-goal",
                "workouts": [
                    {
                        "description": None,
                        "phase_name": None,
                        "sport": "running",
                        "target_distance_meters": None,
                        "target_duration_minutes": 30,
                        "target_tss": None,
                        "title": "Easy run",
                        "workout_date": "2026-07-14",
                        "workout_type": "endurance",
                    }
                ],
            },
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 404
    assert response.json()["detail"] == ("goal_id does not match an active goal for this athlete.")
    assert recording_repo.create_called is False


@pytest.mark.asyncio
async def test_generate_plan_structure_accepts_training_model_policy(monkeypatch) -> None:
    class RecordingRepository(EngineRepository):
        def __init__(self) -> None:
            self.created_plan: TrainingPlan | None = None
            self.created_workouts: list[PlanWorkout] = []

        async def create_training_plan(self, plan: TrainingPlan) -> TrainingPlan:
            self.created_plan = plan
            return plan.model_copy(update={"id": "plan-1"})

        async def create_plan_workouts(self, workouts: list[PlanWorkout]) -> list[PlanWorkout]:
            self.created_workouts = workouts
            return workouts

    recording_repo = RecordingRepository()
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["plans:write"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", recording_repo)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/generate-plan-structure",
            json={"training_model": "longevity"},
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["training_model"] == "longevity"
    assert recording_repo.created_plan is not None
    assert recording_repo.created_plan.generation_context == {
        "training_model": "longevity",
        "training_model_source": "explicit",
    }
    first_week = [w for w in recording_repo.created_workouts if w.week_number == 1]
    quality = [w for w in first_week if w.workout_type in {"tempo", "threshold", "vo2max"}]
    assert len(quality) == 1


@pytest.mark.asyncio
async def test_generate_plan_structure_supersedes_partial_plan_on_workout_failure(
    monkeypatch,
) -> None:
    class FailingWorkoutRepository(EngineRepository):
        def __init__(self) -> None:
            self.status_updates: list[tuple[str, str]] = []

        async def create_training_plan(self, plan: TrainingPlan) -> TrainingPlan:
            return plan.model_copy(update={"id": "plan-1"})

        async def create_plan_workouts(self, workouts: list[PlanWorkout]) -> list[PlanWorkout]:
            raise RuntimeError("insert failed")

        async def update_training_plan_status(
            self, user_id: str, plan_id: str, status: str
        ) -> None:
            self.status_updates.append((plan_id, status))

    failing_repo = FailingWorkoutRepository()
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["plans:write"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", failing_repo)

    transport = ASGITransport(app=api_index.app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/engine/generate-plan-structure", json={})

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 503
    assert failing_repo.status_updates == [("plan-1", "superseded")]


@pytest.mark.asyncio
async def test_generate_plan_structure_survives_superseded_cleanup_failure(monkeypatch) -> None:
    """A benign failure cleaning up the *prior* plan's future workouts must not

    supersede the freshly-persisted plan: the new plan + workouts are already
    durable, the calendar read scopes to the active plan anyway (#315), so the
    request must still succeed and leave the new plan active.
    """

    class CleanupFailingRepository(EngineRepository):
        def __init__(self) -> None:
            self.status_updates: list[tuple[str, str]] = []

        async def get_active_plan(self, user_id: str):
            return TrainingPlan(
                id="plan-prior",
                user_id=user_id,
                title="Prior plan",
                plan_type="weekly",
                start_date=datetime(2026, 1, 1, tzinfo=UTC).date(),
                end_date=datetime(2026, 3, 1, tzinfo=UTC).date(),
            )

        async def create_training_plan(self, plan: TrainingPlan) -> TrainingPlan:
            return plan.model_copy(update={"id": "plan-new"})

        async def delete_future_scheduled_workouts(self, user_id, plan_id, from_date) -> int:
            raise RuntimeError("cleanup failed")

        async def update_training_plan_status(
            self, user_id: str, plan_id: str, status: str
        ) -> None:
            self.status_updates.append((plan_id, status))

    cleanup_repo = CleanupFailingRepository()
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["plans:write"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", cleanup_repo)

    transport = ASGITransport(app=api_index.app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/engine/generate-plan-structure", json={})

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200, response.text
    assert response.json()["plan_id"] == "plan-new"
    # The persisted plan must NOT be superseded by the benign cleanup failure.
    assert cleanup_repo.status_updates == []


@pytest.mark.asyncio
async def test_generate_plan_structure_maps_composer_valueerror_to_503(monkeypatch) -> None:
    from backend.services import plan_composer

    class RecordingCleanupRepository(EngineRepository):
        def __init__(self) -> None:
            self.status_updates: list[tuple[str, str]] = []

        async def create_training_plan(self, plan: TrainingPlan) -> TrainingPlan:
            return plan.model_copy(update={"id": "plan-1"})

        async def update_training_plan_status(
            self, user_id: str, plan_id: str, status: str
        ) -> None:
            self.status_updates.append((plan_id, status))

    def broken_compose(*args, **kwargs):
        raise ValueError("Plan skeleton has no phase covering week 3")

    cleanup_repo = RecordingCleanupRepository()
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["plans:write"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", cleanup_repo)
    monkeypatch.setattr(plan_composer, "compose_plan_workouts", broken_compose)

    transport = ASGITransport(app=api_index.app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/engine/generate-plan-structure", json={})

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 503
    assert cleanup_repo.status_updates == [("plan-1", "superseded")]


@pytest.mark.asyncio
async def test_get_athlete_summary_new_user_returns_onboarding_stub(monkeypatch) -> None:
    """New users without a profile row get a stub with coaching_state=onboarding."""
    from backend.repos.supabase_repo import RecordNotFoundError

    class NewUserRepository(EngineRepository):
        async def get_athlete_profile(self, user_id: str) -> AthleteProfile:
            raise RecordNotFoundError(f"No athlete profile found for user '{user_id}'.")

    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-new",
        scopes=["profile:read"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", NewUserRepository())

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/get-athlete-summary",
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["profile"]["user_id"] == "athlete-new"
    assert body["profile"]["coaching_state"] == "onboarding"
    assert body["ctl_ceiling_guidance"]["committed_amateur_ctl"] > 0


@pytest.mark.asyncio
async def test_update_athlete_profile_persists_fields(monkeypatch) -> None:
    """update-athlete-profile saves display_name, primary_sports, and weekly_available_hours."""

    class MutableRepository(EngineRepository):
        def __init__(self) -> None:
            self.saved: dict | None = None

        async def update_athlete_profile_fields(self, user_id: str, fields: dict) -> AthleteProfile:
            self.saved = {"user_id": user_id, **fields}
            return AthleteProfile(
                user_id=user_id,
                display_name=fields.get("display_name"),
                primary_sports=fields.get("primary_sports", []),
                coaching_state="onboarding",
            )

    repo = MutableRepository()
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["profile:write"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", repo)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/update-athlete-profile",
            json={
                "user_id": "athlete-1",
                "fields": {
                    "display_name": "Alex",
                    "primary_sports": ["running", "cycling"],
                    "weekly_available_hours": 8.0,
                },
            },
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["display_name"] == "Alex"
    assert repo.saved is not None
    assert repo.saved["display_name"] == "Alex"
    assert repo.saved["primary_sports"] == ["running", "cycling"]


@pytest.mark.asyncio
async def test_update_athlete_profile_returns_bounded_error(monkeypatch) -> None:
    """update-athlete-profile returns a bounded 503 when persistence fails."""

    class FailingRepository(EngineRepository):
        async def update_athlete_profile_fields(self, user_id: str, fields: dict) -> AthleteProfile:
            raise RuntimeError("database rejected profile update")

    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["profile:write"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", FailingRepository())

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/update-athlete-profile",
            json={"fields": {"hormone_status": "not_provided"}},
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 503
    assert response.json() == {"detail": "Unable to update athlete profile."}


@pytest.mark.asyncio
async def test_get_athlete_summary_includes_nutrition_fields(monkeypatch) -> None:
    """Athlete summary returns dietary_restrictions and nutrition_notes."""

    class NutritionRepository(EngineRepository):
        async def get_athlete_profile(self, user_id: str) -> AthleteProfile:
            return AthleteProfile(
                user_id=user_id,
                coaching_state="active",
                dietary_restrictions=["vegetarian"],
                nutrition_notes="Avoid dairy on race morning",
            )

    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["profile:read"],
        client_id="test-client",
        grant_id="grant-1",
    )
    monkeypatch.setattr(api_index, "repo", NutritionRepository())

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/engine/get-athlete-summary",
        )

    api_index.app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["profile"]["dietary_restrictions"] == ["vegetarian"]
    assert body["profile"]["nutrition_notes"] == "Avoid dairy on race morning"


@pytest.fixture
def model_state_chat_service_fixture():
    original = api_index.chat_service
    service = ModelStateChatService()
    api_index.chat_service = cast(Any, service)
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1", scopes=[]
    )
    try:
        yield service
    finally:
        api_index.chat_service = original
        api_index.app.dependency_overrides.pop(api_index.require_user_context, None)


@pytest.mark.asyncio
async def test_chat_model_state_get_and_replace_are_authenticated_private_endpoints(
    model_state_chat_service_fixture,
) -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        initial = await client.get("/api/chat/model-state")
        await client.post(
            "/api/chat/model-state/lease", json={"lease_id": "lease-1", "ttl_seconds": 60}
        )
        replaced = await client.put(
            "/api/chat/model-state",
            json={
                "expected_version": 3,
                "lease_id": "lease-1",
                "items": [{"role": "user", "content": "hello"}],
                "coaching_memory": [],
                "compaction_metadata": {"reason": "seed"},
            },
        )

    assert initial.status_code == 200
    assert initial.json()["version"] == 2
    assert replaced.status_code == 200
    assert replaced.json()["items"] == [{"role": "user", "content": "hello"}]


@pytest.mark.asyncio
async def test_chat_turn_lease_status_hides_private_model_state(
    model_state_chat_service_fixture,
) -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        initial = await client.get("/api/chat/model-state/lease")
        await client.post(
            "/api/chat/model-state/lease", json={"lease_id": "lease-1", "ttl_seconds": 60}
        )
        active = await client.get("/api/chat/model-state/lease")

    assert initial.json() == {"expires_at": None, "in_flight": False}
    assert active.json() == {
        "expires_at": "2026-07-10T00:00:00Z",
        "in_flight": True,
    }


@pytest.mark.asyncio
async def test_chat_model_state_replace_rejects_stale_version(
    model_state_chat_service_fixture,
) -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        await client.post(
            "/api/chat/model-state/lease", json={"lease_id": "lease-1", "ttl_seconds": 60}
        )
        response = await client.put(
            "/api/chat/model-state",
            json={
                "expected_version": 1,
                "lease_id": "lease-1",
                "items": [],
                "coaching_memory": [],
                "compaction_metadata": {},
            },
        )

    assert response.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "json"),
    [
        ("GET", "/api/chat/model-state", None),
        ("GET", "/api/chat/model-state/lease", None),
        (
            "PUT",
            "/api/chat/model-state",
            {"expected_version": 0, "lease_id": "lease-1"},
        ),
        ("POST", "/api/chat/model-state/lease", {"lease_id": "lease-1"}),
        ("PATCH", "/api/chat/model-state/lease", {"lease_id": "lease-1"}),
        ("DELETE", "/api/chat/model-state/lease", {"lease_id": "lease-1"}),
    ],
)
async def test_chat_model_state_endpoints_require_authentication(
    method: str, path: str, json: dict[str, object] | None
) -> None:
    api_index.app.dependency_overrides.pop(api_index.require_user_context, None)
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.request(method, path, json=json)

    assert response.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "json"),
    [
        ("GET", "/api/chat/messages", None),
        ("GET", "/api/chat/model-state", None),
        ("GET", "/api/chat/model-state/lease", None),
        (
            "PUT",
            "/api/chat/model-state",
            {
                "expected_version": 0,
                "lease_id": "lease-1",
                "items": [],
                "coaching_memory": [],
                "compaction_metadata": {},
            },
        ),
        ("POST", "/api/chat/model-state/lease", {"lease_id": "lease-1"}),
        ("DELETE", "/api/chat/model-state/lease", {"lease_id": "lease-1"}),
    ],
)
async def test_private_chat_state_endpoints_map_repository_configuration_errors_to_503(
    method: str,
    path: str,
    json: dict[str, object] | None,
    model_state_chat_service_fixture,
) -> None:
    service = model_state_chat_service_fixture

    async def unavailable(*_args, **_kwargs):
        raise RepositoryNotConfiguredError("Supabase unavailable")

    service.list_messages = unavailable
    service.get_model_state = unavailable
    service.get_turn_lease_status = unavailable
    service.replace_model_state = unavailable
    service.acquire_turn_lease = unavailable
    service.renew_turn_lease = unavailable
    service.release_turn_lease = unavailable
    transport = ASGITransport(app=api_index.app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.request(method, path, json=json)

    assert response.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "json", "service_method", "exception", "expected_detail"),
    [
        # httpx transport errors are still handled locally by the endpoint, which keeps
        # its own message.
        (
            "GET",
            "/api/chat/messages",
            None,
            "list_messages",
            HTTPError("connection reset"),
            "Chat session service unavailable",
        ),
        (
            "GET",
            "/api/chat/model-state",
            None,
            "get_model_state",
            HTTPError("timeout"),
            "Chat session service unavailable",
        ),
        (
            "GET",
            "/api/chat/model-state/lease",
            None,
            "get_turn_lease_status",
            HTTPError("connection reset"),
            "Chat session service unavailable",
        ),
        # A PostgREST schema-cache miss now flows to the centralized handler, which maps
        # it to 503 with the shared generic detail.
        (
            "PUT",
            "/api/chat/model-state",
            {
                "expected_version": 0,
                "lease_id": "lease-1",
                "items": [],
                "coaching_memory": [],
                "compaction_metadata": {},
            },
            "replace_model_state",
            PostgRESTAPIError(
                {
                    "message": "schema cache unavailable",
                    "code": "PGRST205",
                    "hint": None,
                    "details": None,
                }
            ),
            "Service temporarily unavailable.",
        ),
    ],
)
async def test_private_chat_state_endpoints_map_transient_storage_errors_to_503(
    method: str,
    path: str,
    json: dict[str, object] | None,
    service_method: str,
    exception: Exception,
    expected_detail: str,
    model_state_chat_service_fixture,
) -> None:
    service = model_state_chat_service_fixture

    async def unavailable(*_args, **_kwargs):
        raise exception

    setattr(service, service_method, unavailable)
    transport = ASGITransport(app=api_index.app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.request(method, path, json=json)

    assert response.status_code == 503
    assert response.json()["detail"] == expected_detail


@pytest.mark.asyncio
async def test_chat_lease_status_delegates_postgrest_conflicts_to_shared_handler(
    model_state_chat_service_fixture,
) -> None:
    async def conflict(*_args, **_kwargs):
        raise PostgRESTAPIError(
            {
                "message": "lease conflict",
                "code": "23505",
                "hint": None,
                "details": None,
            }
        )

    model_state_chat_service_fixture.get_turn_lease_status = conflict
    transport = ASGITransport(app=api_index.app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/chat/model-state/lease")

    assert response.status_code == 409
    assert response.json() == {"detail": "Conflicts with existing data."}


@pytest.mark.asyncio
async def test_private_chat_state_endpoints_do_not_mask_programming_errors(
    model_state_chat_service_fixture,
) -> None:
    service = model_state_chat_service_fixture

    async def broken_replace(*_args, **_kwargs):
        raise TypeError("programming error")

    service.replace_model_state = broken_replace
    transport = ASGITransport(app=api_index.app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.put(
            "/api/chat/model-state",
            json={
                "chat_id": "thread-1",
                "expected_version": 0,
                "lease_id": "lease-1",
                "items": [],
                "coaching_memory": [],
                "compaction_metadata": {},
            },
        )

    assert response.status_code == 500


@pytest.mark.asyncio
async def test_chat_turn_lease_acquire_and_release(model_state_chat_service_fixture) -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        acquired = await client.post(
            "/api/chat/model-state/lease",
            json={"lease_id": "lease-1", "ttl_seconds": 60},
        )
        renewed = await client.patch(
            "/api/chat/model-state/lease",
            json={"lease_id": "lease-1", "ttl_seconds": 60},
        )
        released = await client.request(
            "DELETE",
            "/api/chat/model-state/lease",
            json={"lease_id": "lease-1"},
        )

    assert acquired.status_code == 200
    assert acquired.json()["lease_id"] == "lease-1"
    assert renewed.status_code == 200
    assert renewed.json()["lease_expires_at"] == "2026-07-10T00:00:00Z"
    assert released.status_code == 200
    assert released.json()["lease_id"] is None


def _make_no_such_key_error() -> botocore.exceptions.ClientError:
    return botocore.exceptions.ClientError(
        {"Error": {"Code": "NoSuchKey", "Message": "The specified key does not exist."}},
        "GetObject",
    )


@pytest.mark.asyncio
async def test_process_uploaded_file_returns_404_on_no_such_key(
    auth_service_fixture, monkeypatch
) -> None:
    async def mock_download_raises(*, user_id: str, object_key: str) -> bytes:
        raise _make_no_such_key_error()

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_raises)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        session_response = await client.post(
            "/api/oauth/browser-session",
            json={"access_token": "supabase-access-token"},
        )
        set_cookie = session_response.headers["set-cookie"]
        cookie_value = set_cookie.split("coach_browser_session=")[1].split(";")[0]
        token_body = (
            await client.post(
                "/api/oauth/browser-token",
                headers=browser_session_cookie_header(cookie_value),
            )
        ).json()

        response = await client.post(
            "/api/engine/process-uploaded-file",
            json={
                "content_type": "application/vnd.garmin.fit",
                "filename": "ride.fit",
                "object_key": "users/athlete-1/chat-attachment/2024/01/01/ride.fit",
            },
            headers={"Authorization": f"Bearer {token_body['access_token']}"},
        )

    assert response.status_code == 404
    detail = response.json()["detail"]
    assert "Could not resolve the file reference" in detail
    # Must steer the coach away from retrying: a retry re-sends the same failing
    # reference and spends one of the turn's few tool rounds (Sentry 7633993901).
    assert "Do not retry" in detail


@pytest.mark.asyncio
async def test_process_uploaded_zip_returns_404_on_no_such_key(
    auth_service_fixture, monkeypatch
) -> None:
    async def mock_download_raises(*, user_id: str, object_key: str) -> bytes:
        raise _make_no_such_key_error()

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_raises)

    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        session_response = await client.post(
            "/api/oauth/browser-session",
            json={"access_token": "supabase-access-token"},
        )
        set_cookie = session_response.headers["set-cookie"]
        cookie_value = set_cookie.split("coach_browser_session=")[1].split(";")[0]
        token_body = (
            await client.post(
                "/api/oauth/browser-token",
                headers=browser_session_cookie_header(cookie_value),
            )
        ).json()

        response = await client.post(
            "/api/engine/process-uploaded-zip",
            json={
                "content_type": "application/zip",
                "filename": "rides.zip",
                "object_key": "users/athlete-1/chat-attachment/2024/01/01/rides.zip",
            },
            headers={"Authorization": f"Bearer {token_body['access_token']}"},
        )

    assert response.status_code == 404
    detail = response.json()["detail"]
    assert "Could not resolve the file reference" in detail
    # Must steer the coach away from retrying: a retry re-sends the same failing
    # reference and spends one of the turn's few tool rounds (Sentry 7633993901).
    assert "Do not retry" in detail


# --- Course uploads ------------------------------------------------------------
#
# A course is a route the athlete plans to ride or run. It must never reach the
# training log as a completed activity — see backend/services/course.py.

_SAMPLE_COURSE_GPX = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">
  <trk><type>cycling</type><name>Schotterfest Long</name><trkseg>
    <trkpt lat="37.0" lon="-122.0"><ele>100</ele></trkpt>
    <trkpt lat="37.0" lon="-122.01"><ele>160</ele></trkpt>
    <trkpt lat="37.0" lon="-122.02"><ele>140</ele></trkpt>
  </trkseg></trk>
</gpx>"""


class _CourseRepository(EngineRepository):
    """EngineRepository plus a body weight, so cycling analysis can actually run.

    Also records every create_activity call, because "no activity was written" is
    the assertion this whole change exists for and it must be checked directly
    rather than inferred from the response body.
    """

    def __init__(self) -> None:
        self.created: list[Activity] = []

    async def get_athlete_profile(self, user_id: str) -> AthleteProfile:
        profile = await super().get_athlete_profile(user_id)
        return profile.model_copy(update={"weight_kg": 72.0})

    async def create_activity(
        self, activity: Activity, *, content_hash: str | None = None
    ) -> Activity:
        self.created.append(activity)
        return activity.model_copy(update={"id": "activity-1"})


async def _post_uploaded_course(
    monkeypatch, file_bytes: bytes, filename: str = "course.gpx"
) -> tuple[dict[str, Any], _CourseRepository]:
    repo = _CourseRepository()
    monkeypatch.setattr(api_index, "repo", repo)

    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        return file_bytes

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/process-uploaded-file",
                json={
                    "content_type": "application/gpx+xml",
                    "filename": filename,
                    "object_key": f"users/athlete-1/chat-attachment/2024/01/01/{filename}",
                    "public_url": f"https://cdn.example.com/{filename}",
                },
            )
    finally:
        restore_override()
    assert response.status_code == 200
    return response.json(), repo


@pytest.mark.asyncio
async def test_process_uploaded_course_never_writes_an_activity(monkeypatch) -> None:
    body, repo = await _post_uploaded_course(monkeypatch, _SAMPLE_COURSE_GPX)

    # The load-bearing assertion of this entire change.
    assert repo.created == []
    assert "activity" not in body
    assert body["kind"] == "course"
    assert body["status"] == "analyzed"


@pytest.mark.asyncio
async def test_process_uploaded_course_returns_terrain_and_analysis(monkeypatch) -> None:
    body, _ = await _post_uploaded_course(monkeypatch, _SAMPLE_COURSE_GPX)

    course = body["course"]
    assert course["sport"] == "cycling"
    assert course["name"] == "Schotterfest Long"
    assert course["distance_meters"] > 0
    assert course["elevation_gain_meters"] == 60.0
    assert course["source_file_key"].endswith("course.gpx")

    # EngineRepository has a cycling FTP and _CourseRepository adds a weight, so
    # the cycling model runs end to end.
    assert body["analysis_unavailable_reason"] is None
    assert body["analysis"]["primary_training_emphasis"] == "climbing_power"
    assert body["analysis"]["vam_target"] > 0


@pytest.mark.asyncio
async def test_process_uploaded_course_degrades_when_thresholds_are_missing(
    monkeypatch,
) -> None:
    # Losing the whole upload because an athlete has not given us an FTP would be a
    # worse answer than terrain plus an explanation.
    class _NoThresholdRepository(_CourseRepository):
        async def get_active_thresholds(self, user_id: str) -> list[SportThreshold]:
            return []

    repo = _NoThresholdRepository()
    monkeypatch.setattr(api_index, "repo", repo)

    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        return _SAMPLE_COURSE_GPX

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/process-uploaded-file",
                json={
                    "content_type": "application/gpx+xml",
                    "filename": "course.gpx",
                    "object_key": "users/athlete-1/chat-attachment/2024/01/01/course.gpx",
                    "public_url": None,
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    body = response.json()
    assert repo.created == []
    assert body["kind"] == "course"
    assert body["analysis"] is None
    assert "FTP" in body["analysis_unavailable_reason"]
    # Terrain survives even when the model doesn't.
    assert body["course"]["elevation_gain_meters"] == 60.0


@pytest.mark.asyncio
async def test_process_uploaded_zip_analyzes_a_course_member_without_saving_it(
    monkeypatch,
) -> None:
    repo = _CourseRepository()
    monkeypatch.setattr(api_index, "repo", repo)
    zip_bytes = _make_zip({"course.gpx": _SAMPLE_COURSE_GPX, "run.gpx": _SAMPLE_GPX})

    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        return zip_bytes

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/process-uploaded-zip",
                json={
                    "content_type": "application/zip",
                    "filename": "export.zip",
                    "object_key": "users/athlete-1/chat-attachment/2024/01/01/export.zip",
                    "public_url": "https://cdn.example.com/export.zip",
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    processed = response.json()["processed"]
    kinds = sorted(entry["kind"] for entry in processed)
    assert kinds == ["activity", "course"]
    # The recorded run is saved; the course is not.
    assert len(repo.created) == 1
    assert repo.created[0].source == "gpx_upload"

    # The archive path must carry the same analysis as a single-file upload, not
    # just the discriminator — a course entry stripped of its terrain would satisfy
    # the kind assertion above while telling the coach nothing.
    course_entry = next(entry for entry in processed if entry["kind"] == "course")
    assert course_entry["course"]["sport"] == "cycling"
    assert course_entry["course"]["elevation_gain_meters"] == 60.0
    assert course_entry["analysis"]["primary_training_emphasis"] == "climbing_power"


@pytest.mark.asyncio
async def test_saved_activity_response_carries_the_activity_kind_discriminator(
    monkeypatch,
) -> None:
    # Pairs with kind: "course". Additive, so nothing that reads "activity" or
    # "status" today has to change.
    body, repo = await _post_uploaded_course(monkeypatch, _SAMPLE_GPX, filename="run.gpx")

    assert body["kind"] == "activity"
    assert body["status"] == "saved"
    assert len(repo.created) == 1


@pytest.mark.asyncio
async def test_process_uploaded_course_admits_a_lookup_failure_instead_of_blaming_the_athlete(
    monkeypatch,
) -> None:
    # During an outage both fetches come back empty. Telling the athlete to supply an
    # FTP they already gave us, on every upload, would be a falsehood.
    class _BrokenRepository(_CourseRepository):
        async def get_athlete_profile(self, user_id: str) -> AthleteProfile:
            raise httpx.ConnectError("supabase unreachable")

        async def get_active_thresholds(self, user_id: str) -> list[SportThreshold]:
            raise httpx.ConnectError("supabase unreachable")

    repo = _BrokenRepository()
    monkeypatch.setattr(api_index, "repo", repo)

    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        return _SAMPLE_COURSE_GPX

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/process-uploaded-file",
                json={
                    "content_type": "application/gpx+xml",
                    "filename": "course.gpx",
                    "object_key": "users/athlete-1/chat-attachment/2024/01/01/course.gpx",
                    "public_url": None,
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    body = response.json()
    assert body["kind"] == "course"
    assert "FTP" not in body["analysis_unavailable_reason"]
    assert "couldn't be read" in body["analysis_unavailable_reason"]
    # Terrain is unaffected by the outage.
    assert body["course"]["elevation_gain_meters"] == 60.0


@pytest.mark.asyncio
async def test_process_uploaded_course_survives_an_athlete_with_no_profile_row(
    monkeypatch,
) -> None:
    # get_athlete_profile raises RecordNotFoundError rather than returning None, and
    # RecordNotFoundError is a LookupError caught by no DB-fault class and no
    # registered exception handler. Sharing one try with the threshold fetch turned a
    # brand-new athlete's first course upload into a 500 — losing the upload the
    # degradation path exists to protect, for exactly the people most likely to be
    # uploading a goal event's course file.
    class _NoProfileRepository(_CourseRepository):
        async def get_athlete_profile(self, user_id: str) -> AthleteProfile:
            raise RecordNotFoundError(f"No athlete profile found for user '{user_id}'.")

    repo = _NoProfileRepository()
    monkeypatch.setattr(api_index, "repo", repo)

    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        return _SAMPLE_COURSE_GPX

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/process-uploaded-file",
                json={
                    "content_type": "application/gpx+xml",
                    "filename": "course.gpx",
                    "object_key": "users/athlete-1/chat-attachment/2024/01/01/course.gpx",
                    "public_url": None,
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    body = response.json()
    assert repo.created == []
    assert body["kind"] == "course"
    assert body["course"]["elevation_gain_meters"] == 60.0
    # No profile means no body weight, so the cycling model can't run — but that is
    # reported, not raised.
    assert "body weight" in body["analysis_unavailable_reason"]


@pytest.mark.asyncio
async def test_process_uploaded_course_degrades_when_the_database_is_unavailable(
    monkeypatch,
) -> None:
    # The catch in _athlete_context_for_course deliberately departs from the
    # AGENTS.md rule that PostgRESTAPIError reaches the centralized handler. Without
    # a test, a future narrowing of that except tuple turns a transient DB blip into
    # a 5xx that loses the athlete's upload.
    class _BrokenRepository(_CourseRepository):
        async def get_athlete_profile(self, user_id: str) -> AthleteProfile:
            raise PostgRESTAPIError({"message": "connection refused", "code": "08006"})

        async def get_active_thresholds(self, user_id: str) -> list[SportThreshold]:
            raise PostgRESTAPIError({"message": "connection refused", "code": "08006"})

    repo = _BrokenRepository()
    monkeypatch.setattr(api_index, "repo", repo)

    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        return _SAMPLE_COURSE_GPX

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/process-uploaded-file",
                json={
                    "content_type": "application/gpx+xml",
                    "filename": "course.gpx",
                    "object_key": "users/athlete-1/chat-attachment/2024/01/01/course.gpx",
                    "public_url": None,
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    body = response.json()
    assert repo.created == []
    # Terrain is unaffected by the outage.
    assert body["course"]["elevation_gain_meters"] == 60.0
    # And the athlete is not told to re-enter an FTP they already gave us.
    reason = body["analysis_unavailable_reason"]
    assert "couldn't be read" in reason
    assert "FTP" not in reason


@pytest.mark.asyncio
async def test_process_uploaded_zip_survives_a_course_member_that_cannot_be_analyzed(
    monkeypatch,
) -> None:
    # The course branch's broad catch decides whether one unanalyzable route kills a
    # 20-member archive. _athlete_context_for_course only absorbs DB faults, so
    # anything else — a pydantic ValidationError on a malformed sport_thresholds row,
    # say — lands here instead of in the degrade path. The sibling activity must
    # still be processed and the failure counted as a skip, not a 500.
    repo = _CourseRepository()
    monkeypatch.setattr(api_index, "repo", repo)

    def explode(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise ValueError("malformed threshold row")

    monkeypatch.setattr(api_index, "build_course_payload", explode)

    zip_bytes = _make_zip({"course.gpx": _SAMPLE_COURSE_GPX, "run.gpx": _SAMPLE_GPX})

    async def mock_download_file_bytes(*, user_id: str, object_key: str) -> bytes:
        return zip_bytes

    monkeypatch.setattr("api.index.r2_service.download_file_bytes", mock_download_file_bytes)
    restore_override = _override_require_user_context(_ZIP_TEST_USER)
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/process-uploaded-zip",
                json={
                    "content_type": "application/zip",
                    "filename": "export.zip",
                    "object_key": "users/athlete-1/chat-attachment/2024/01/01/export.zip",
                    "public_url": "https://cdn.example.com/export.zip",
                },
            )
    finally:
        restore_override()

    assert response.status_code == 200
    body = response.json()
    # The recorded run survives; the course is skipped rather than saved.
    assert [entry["kind"] for entry in body["processed"]] == ["activity"]
    assert body["skipped_count"] == 1
    assert len(repo.created) == 1


def test_chat_service_shares_the_process_supabase_repository() -> None:
    # #556: one async Supabase client per process; chat persistence must not build its own.
    assert api_index.chat_service._repo is api_index.repo


@pytest.mark.asyncio
async def test_save_activity_from_text_cannot_open_strava_activity(monkeypatch) -> None:
    from backend.services import activity_text

    canary = "STRAVA_ACTIVITY_UPDATE_AI_CANARY_998877"

    class ActivityRepository(EngineRepository):
        def __init__(self) -> None:
            self.update_called = False

        async def get_activity(self, user_id: str, activity_id: str) -> Activity:
            return Activity(
                id=activity_id,
                user_id=user_id,
                sport="cycling",
                activity_date=datetime.fromisoformat("2026-06-13T00:00:00+00:00").date(),
                source="strava_sync",
                athlete_notes=canary,
                raw_extraction={"strava_summary": {"name": canary}},
            )

        async def update_activity(self, activity: Activity) -> Activity:
            self.update_called = True
            return activity

    async def unexpected_merge(*_args, **_kwargs):
        raise AssertionError("Strava activity reached OpenAI-backed text merge")

    repository = ActivityRepository()
    restore_override = _override_require_user_context(
        UserContext(
            user_id="athlete-1",
            scopes=["activities:write"],
            client_id="test-client",
            grant_id="grant-1",
        )
    )
    monkeypatch.setattr(api_index, "repo", repository)
    monkeypatch.setattr(activity_text, "merge_activity_text_update", unexpected_merge)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/engine/save-activity-from-text",
                json={"activity_id": canary, "text": "Add private notes."},
            )
    finally:
        restore_override()

    assert response.status_code == 404
    assert repository.update_called is False
    assert canary not in response.text
    assert "strava_sync" not in response.text
