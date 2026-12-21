from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import UUID

import pytest
from pydantic import ValidationError

from backend.models.athlete import AthleteProfile
from backend.models.chat import (
    ChatMessage,
    ChatModelState,
    ChatModelStateReplaceRequest,
    ChatPersistRequest,
    ChatThread,
    ChatTurnLeaseStatus,
)
from backend.services import chat as chat_service
from backend.services.chat import ChatService, _decode_message_cursor, _encode_message_cursor


class OnboardingRepo:
    def __init__(self) -> None:
        now = datetime(2026, 4, 19, tzinfo=UTC)
        self.thread = ChatThread(
            created_at=now,
            id="thread-1",
            messages=[],
            updated_at=now,
            user_id="athlete-1",
        )
        self.create_calls: list[dict[str, Any]] = []

    async def get_or_create_chat_thread(
        self, user_id: str, *, include_messages: bool = True
    ) -> ChatThread:
        if include_messages:
            return self.thread
        return self.thread.model_copy(update={"messages": []})

    async def get_athlete_profile(self, user_id: str) -> AthleteProfile:
        return AthleteProfile(user_id=user_id, coaching_state="onboarding")

    async def create_chat_message(
        self,
        *,
        thread_id: str,
        user_id: str,
        role: str,
        parts: list[dict[str, Any]],
        metadata: dict[str, Any] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        message_id: str | None = None,
    ) -> ChatMessage:
        self.create_calls.append(
            {
                "thread_id": thread_id,
                "user_id": user_id,
                "role": role,
                "parts": list(parts),
                "metadata": dict(metadata or {}),
                "attachments": list(attachments or []),
                "message_id": message_id,
            }
        )
        message = ChatMessage(
            attachments=list(attachments or []),
            created_at=datetime(2026, 4, 19, tzinfo=UTC),
            id=f"message-{len(self.thread.messages) + 1}",
            metadata=metadata or {},
            parts=list(parts),
            role=cast(Any, role),
            thread_id=thread_id,
            user_id=user_id,
        )
        self.thread.messages.append(message)
        return message


@pytest.mark.asyncio
async def test_onboarding_welcome_writes_assistant_welcome_message() -> None:
    repo = OnboardingRepo()
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    bootstrap = await service.bootstrap_thread("athlete-1")

    assert len(repo.create_calls) == 1
    assert repo.create_calls[0]["role"] == "assistant"
    assert repo.create_calls[0]["metadata"] == {"message_kind": "welcome"}

    assert len(bootstrap.thread.messages) == 1
    assert bootstrap.thread.messages[0].role == "assistant"
    welcome_parts = bootstrap.thread.messages[0].parts
    assert welcome_parts and welcome_parts[0]["type"] == "text"
    assert welcome_parts[0]["text"].strip()


@pytest.mark.asyncio
async def test_persist_message_writes_parts_and_metadata() -> None:
    repo = OnboardingRepo()
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    parts = [
        {
            "type": "file",
            "filename": "long-run.gpx",
            "mediaType": "application/gpx+xml",
            "url": "https://r2.example/users/athlete-1/long-run.gpx",
        },
        {"type": "text", "text": "I train ~8 hours/week"},
    ]
    message = await service.persist_message(
        "athlete-1",
        role="user",
        parts=parts,
        metadata={"message_kind": "user_turn", "client_message_id": "abc-123"},
    )

    assert message.thread_id == "thread-1"
    assert message.parts == parts
    assert len(repo.create_calls) == 1
    call = repo.create_calls[0]
    assert call["metadata"] == {"message_kind": "user_turn", "client_message_id": "abc-123"}
    assert call["parts"] == parts
    assert call["attachments"] == []
    assert call["message_id"] is None


@pytest.mark.asyncio
async def test_persist_message_threads_caller_message_id_to_repository() -> None:
    repo = OnboardingRepo()
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))
    message_id = "63ff9606-9158-43d7-a82b-d31ef9788b7d"

    await service.persist_message(
        "athlete-1",
        role="user",
        parts=[{"type": "text", "text": "I train ~8 hours/week"}],
        message_id=message_id,
    )

    assert repo.create_calls[0]["message_id"] == message_id


@pytest.mark.asyncio
async def test_persist_message_round_trips_mixed_part_kinds() -> None:
    """A mixed text / file / tool / reasoning parts array survives persistence verbatim.

    This is the contract that prevents the lossy translation bug (issue #149):
    if the AI SDK's UIMessage parts can't round-trip, tool-call pills and inline
    images disappear on reload.
    """
    repo = OnboardingRepo()
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    parts = [
        {"type": "text", "text": "Reviewing your screenshot..."},
        {
            "type": "tool-analyze_screenshot",
            "toolCallId": "call-1",
            "state": "output-available",
            "output": {"screenshot_type": "garmin_summary"},
        },
        {
            "type": "file",
            "filename": "garmin.png",
            "mediaType": "image/png",
            "url": "https://r2.example/users/athlete-1/garmin.png",
        },
        {
            "type": "reasoning",
            "text": "User uploaded a Garmin summary; explain fitness vs. fatigue.",
        },
        {"type": "text", "text": "Your fitness is trending up nicely."},
    ]

    message = await service.persist_message("athlete-1", role="assistant", parts=parts)

    assert message.parts == parts
    persisted = repo.thread.messages[-1]
    assert persisted.parts == parts


@pytest.mark.asyncio
async def test_persist_message_defaults_metadata_to_empty_dict() -> None:
    repo = OnboardingRepo()
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    await service.persist_message(
        "athlete-1",
        role="assistant",
        parts=[{"type": "text", "text": "Got it."}],
    )

    assert repo.create_calls[0]["metadata"] == {}


def test_message_cursor_round_trips_message_ids_with_delimiters() -> None:
    created_at = datetime(2026, 4, 19, 12, 30, tzinfo=UTC)
    message = ChatMessage(
        created_at=created_at,
        id="message|with|pipes",
        metadata={},
        parts=[{"type": "text", "text": "Older message"}],
        role="assistant",
        thread_id="thread-1",
        user_id="athlete-1",
    )

    cursor = _encode_message_cursor(message)

    assert _decode_message_cursor(cursor) == (created_at, "message|with|pipes")


class ModelStateRepo(OnboardingRepo):
    def __init__(self) -> None:
        super().__init__()
        now = datetime(2026, 6, 20, tzinfo=UTC)
        self.model_state = ChatModelState(
            created_at=now,
            thread_id="thread-1",
            updated_at=now,
            user_id="athlete-1",
        )
        self.thread_lookup_include_messages: list[bool] = []
        self.existing_thread_lookups = 0

    async def get_or_create_chat_thread(
        self, user_id: str, *, include_messages: bool = True
    ) -> ChatThread:
        self.thread_lookup_include_messages.append(include_messages)
        return await super().get_or_create_chat_thread(user_id, include_messages=include_messages)

    async def get_chat_thread(self, user_id: str) -> ChatThread | None:
        self.existing_thread_lookups += 1
        if user_id != "athlete-1":
            return None
        return await super().get_or_create_chat_thread(user_id, include_messages=False)

    async def get_or_create_chat_model_state(self, *, thread_id: str, user_id: str):
        assert thread_id == "thread-1"
        assert user_id == "athlete-1"
        return self.model_state

    async def get_chat_turn_lease_status(self, *, thread_id: str, user_id: str):
        assert thread_id == "thread-1"
        assert user_id == "athlete-1"
        return ChatTurnLeaseStatus(in_flight=True, expires_at=datetime(2026, 6, 21, tzinfo=UTC))

    async def replace_chat_model_state(self, **kwargs):
        replacement = kwargs["replacement"]
        assert isinstance(replacement, ChatModelStateReplaceRequest)
        assert replacement.expected_version == self.model_state.version
        assert replacement.lease_id == self.model_state.lease_id
        self.model_state = self.model_state.model_copy(
            update={
                "items": replacement.items,
                "coaching_memory": replacement.coaching_memory,
                "compaction_metadata": replacement.compaction_metadata,
                "version": self.model_state.version + 1,
            }
        )
        return self.model_state

    async def acquire_chat_turn_lease(self, **kwargs):
        self.model_state = self.model_state.model_copy(
            update={"lease_id": kwargs["lease_id"], "version": self.model_state.version + 1}
        )
        return self.model_state

    async def renew_chat_turn_lease(self, **kwargs):
        assert kwargs["lease_id"] == self.model_state.lease_id
        return self.model_state

    async def release_chat_turn_lease(self, **kwargs):
        assert kwargs["lease_id"] == self.model_state.lease_id
        self.model_state = self.model_state.model_copy(update={"lease_id": None})
        return self.model_state


@pytest.mark.asyncio
async def test_model_state_service_keeps_private_state_outside_thread_bootstrap() -> None:
    repo = ModelStateRepo()
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    await service.get_model_state("athlete-1")
    leased = await service.acquire_turn_lease("athlete-1", "lease-1", ttl_seconds=60)
    updated = await service.replace_model_state(
        "athlete-1",
        ChatModelStateReplaceRequest(
            expected_version=leased.version,
            lease_id="lease-1",
            items=[{"role": "user", "content": "hello"}],
            coaching_memory=[],
            compaction_metadata={"reason": "seed"},
        ),
    )

    assert updated.items == [{"role": "user", "content": "hello"}]
    bootstrap = await service.bootstrap_thread("athlete-1")
    assert "model_state" not in bootstrap.model_dump(mode="json")


@pytest.mark.asyncio
async def test_model_state_service_acquires_and_releases_turn_lease() -> None:
    repo = ModelStateRepo()
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    leased = await service.acquire_turn_lease("athlete-1", "lease-1", ttl_seconds=60)
    released = await service.release_turn_lease("athlete-1", "lease-1")

    assert leased.lease_id == "lease-1"
    assert released.lease_id is None


@pytest.mark.asyncio
async def test_model_state_service_renews_an_owned_turn_lease() -> None:
    repo = ModelStateRepo()
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    await service.acquire_turn_lease("athlete-1", "lease-1", ttl_seconds=60)
    renewed = await service.renew_turn_lease("athlete-1", "lease-1", ttl_seconds=60)

    assert renewed.lease_id == "lease-1"


@pytest.mark.asyncio
async def test_model_state_service_reads_lease_status_without_loading_model_state() -> None:
    repo = ModelStateRepo()
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    status = await service.get_turn_lease_status("athlete-1")

    assert status.in_flight is True
    assert status.expires_at == datetime(2026, 6, 21, tzinfo=UTC)
    assert repo.existing_thread_lookups == 1
    assert repo.thread_lookup_include_messages == []


@pytest.mark.asyncio
async def test_model_state_service_reports_no_lease_without_creating_thread() -> None:
    repo = ModelStateRepo()
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    status = await service.get_turn_lease_status("new-athlete")

    assert status.in_flight is False
    assert status.expires_at is None
    assert repo.existing_thread_lookups == 1
    assert repo.thread_lookup_include_messages == []


@pytest.mark.asyncio
async def test_model_state_service_uses_thread_lookup_without_messages() -> None:
    repo = ModelStateRepo()
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    await service.get_model_state("athlete-1")
    leased = await service.acquire_turn_lease("athlete-1", "lease-1", ttl_seconds=60)
    await service.replace_model_state(
        "athlete-1",
        ChatModelStateReplaceRequest(
            expected_version=leased.version,
            lease_id="lease-1",
            items=[],
            coaching_memory=[],
            compaction_metadata={},
        ),
    )
    await service.release_turn_lease("athlete-1", "lease-1")

    assert repo.thread_lookup_include_messages == [False, False, False, False]


class SnapshotRepo(ModelStateRepo):
    """Answers the single-statement user-message read with a configurable count."""

    # "rows" means an exact count that matches the returned rows; None is a missing count.
    def __init__(self, texts: list[str], *, total: int | None | Literal["rows"] = "rows") -> None:
        super().__init__()
        self.messages = [
            ChatMessage(
                created_at=datetime(2026, 6, 20, tzinfo=UTC),
                id=f"user-{index}",
                parts=[{"type": "text", "text": text}],
                role="user",
                thread_id="thread-1",
                user_id="athlete-1",
            )
            for index, text in enumerate(texts)
        ]
        self.total = len(texts) if isinstance(total, str) else total
        self.snapshot_calls: list[tuple[str, int]] = []

    async def list_user_chat_message_snapshot(
        self, thread_id: str, *, limit: int
    ) -> tuple[list[ChatMessage], int | None]:
        self.snapshot_calls.append((thread_id, limit))
        return self.messages[:limit], self.total


@pytest.mark.asyncio
async def test_user_message_snapshot_returns_every_message_from_one_read() -> None:
    repo = SnapshotRepo(["Limber 11 before lifting", "Same note"])
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    snapshot = await service.user_message_snapshot("athlete-1")

    assert snapshot.complete is True
    assert [message.id for message in snapshot.messages] == ["user-0", "user-1"]
    assert repo.snapshot_calls == [("thread-1", chat_service.USER_MESSAGE_SNAPSHOT_MAX_MESSAGES)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "total",
    [
        pytest.param(3, id="more-rows-than-returned"),
        pytest.param(None, id="count-missing"),
    ],
)
async def test_user_message_snapshot_reports_a_truncated_read_incomplete(
    total: int | None,
) -> None:
    # A count that disagrees with the rows means the read was cut short (by the limit or by
    # PostgREST max_rows). Returning the partial rows would let the client call a text unique.
    repo = SnapshotRepo(["One", "Two"], total=total)
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    snapshot = await service.user_message_snapshot("athlete-1")

    assert snapshot.complete is False
    assert snapshot.messages == []


@pytest.mark.asyncio
async def test_user_message_snapshot_reports_an_oversized_history_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The response must stay under Vercel's response cap; past the byte budget the read is
    # reported incomplete instead of failing the request.
    repo = SnapshotRepo(["x" * 400, "y" * 400])
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))
    monkeypatch.setattr(chat_service, "USER_MESSAGE_SNAPSHOT_MAX_BYTES", 600)

    snapshot = await service.user_message_snapshot("athlete-1")

    assert snapshot.complete is False
    assert snapshot.messages == []


@pytest.mark.asyncio
async def test_user_message_snapshot_without_a_thread_is_complete_and_creates_nothing() -> None:
    repo = SnapshotRepo(["Never read"])
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    snapshot = await service.user_message_snapshot("new-athlete")

    assert snapshot.complete is True
    assert snapshot.messages == []
    assert repo.snapshot_calls == []
    assert repo.thread_lookup_include_messages == []


def test_chat_persist_request_accepts_uuid_message_id() -> None:
    payload = ChatPersistRequest.model_validate(
        {
            "id": "63ff9606-9158-43d7-a82b-d31ef9788b7d",
            "role": "user",
            "parts": [{"type": "text", "text": "I train ~8 hours/week"}],
        }
    )

    assert payload.id == UUID("63ff9606-9158-43d7-a82b-d31ef9788b7d")


def test_chat_persist_request_rejects_invalid_message_id() -> None:
    with pytest.raises(ValidationError):
        ChatPersistRequest.model_validate(
            {"id": "not-a-uuid", "role": "user", "parts": [{"type": "text", "text": "Bad id"}]}
        )
