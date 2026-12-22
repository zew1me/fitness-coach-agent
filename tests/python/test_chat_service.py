from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, cast
from uuid import UUID

import pytest
from pydantic import ValidationError

from backend.models.athlete import AthleteProfile
from backend.models.chat import (
    CHAT_HISTORY_QUOTED_NOTICE,
    ChatHistorySearchRequest,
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


class SearchRepo:
    def __init__(self, threads: list[ChatThread], messages: list[ChatMessage]) -> None:
        self._threads = threads
        self._messages = messages
        self.created_threads: list[str] = []
        self.search_calls: list[dict[str, Any]] = []

    async def list_chat_threads(self, user_id: str) -> list[ChatThread]:
        return [thread for thread in self._threads if thread.user_id == user_id]

    async def get_or_create_chat_thread(
        self, user_id: str, *, include_messages: bool = True
    ) -> ChatThread:
        del include_messages
        self.created_threads.append(user_id)
        raise AssertionError("search_messages must stay read-only and never create a thread")

    async def list_chat_messages_for_search(
        self,
        *,
        user_id: str,
        thread_ids: list[str],
        role: str | None = None,
        date_bounds: tuple[datetime | None, datetime | None] = (None, None),
        before_cursor: tuple[datetime, str] | None = None,
        limit: int = 200,
    ) -> list[ChatMessage]:
        self.search_calls.append(
            {
                "user_id": user_id,
                "thread_ids": list(thread_ids),
                "role": role,
                "date_bounds": date_bounds,
                "before_cursor": before_cursor,
                "limit": limit,
            }
        )
        after_at, before_at = date_bounds
        filtered = [
            msg
            for msg in self._messages
            if msg.user_id == user_id
            and msg.thread_id in thread_ids
            and (role is None or msg.role == role)
            and (after_at is None or msg.created_at >= after_at)
            and (before_at is None or msg.created_at <= before_at)
            and (
                before_cursor is None
                or (msg.created_at, msg.id) < (before_cursor[0], before_cursor[1])
            )
        ]
        filtered.sort(key=lambda msg: (msg.created_at, msg.id), reverse=True)
        return filtered[:limit]


def _make_thread(thread_id: str, user_id: str, *, persona: str | None = None) -> ChatThread:
    now = datetime(2026, 6, 1, tzinfo=UTC)
    return ChatThread(
        created_at=now,
        id=thread_id,
        state={"persona": persona} if persona else {},
        updated_at=now,
        user_id=user_id,
    )


def _make_msg(
    message_id: str,
    thread_id: str,
    user_id: str,
    text: str,
    *,
    role: Literal["user", "assistant"] = "user",
    created_at: datetime | None = None,
    extra_parts: list[dict[str, Any]] | None = None,
    metadata: dict[str, Any] | None = None,
) -> ChatMessage:
    parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
    if extra_parts:
        parts.extend(extra_parts)
    return ChatMessage(
        created_at=created_at or datetime(2026, 6, 1, 12, tzinfo=UTC),
        id=message_id,
        metadata=metadata or {},
        parts=parts,
        role=role,
        thread_id=thread_id,
        user_id=user_id,
    )


@pytest.mark.asyncio
async def test_search_messages_scopes_by_athlete_and_persona_and_labels_quoted_history() -> None:
    lead_thread = "00000000-0000-0000-0000-000000000001"
    recovery_thread = "00000000-0000-0000-0000-000000000002"
    other_thread = "00000000-0000-0000-0000-000000000003"
    t0 = datetime(2026, 5, 10, 9, tzinfo=UTC)
    repo = SearchRepo(
        threads=[
            _make_thread(lead_thread, "athlete-1"),
            _make_thread(recovery_thread, "athlete-1", persona="recovery"),
            _make_thread(other_thread, "athlete-2"),
        ],
        messages=[
            _make_msg(
                "00000000-0000-0000-0000-000000000101",
                lead_thread,
                "athlete-1",
                "My cycling FTP was 265W in May.",
                created_at=t0,
            ),
            _make_msg(
                "00000000-0000-0000-0000-000000000102",
                lead_thread,
                "athlete-1",
                "Logged your FTP update.",
                role="assistant",
                created_at=t0 + timedelta(minutes=5),
            ),
            _make_msg(
                "00000000-0000-0000-0000-000000000103",
                recovery_thread,
                "athlete-1",
                "Recovery persona mentioned FTP fatigue.",
                created_at=t0 + timedelta(minutes=10),
            ),
            _make_msg(
                "00000000-0000-0000-0000-000000000104",
                other_thread,
                "athlete-2",
                "Other athlete FTP is 340W.",
                created_at=t0 + timedelta(minutes=15),
            ),
        ],
    )
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    lead_result = await service.search_messages(
        "athlete-1", ChatHistorySearchRequest(query="May FTP")
    )
    assert lead_result.content_notice == CHAT_HISTORY_QUOTED_NOTICE
    assert lead_result.persona == "lead_coach"
    assert [m.message_id for m in lead_result.matches] == ["00000000-0000-0000-0000-000000000101"]
    assert lead_result.matches[0].created_at == t0
    assert lead_result.matches[0].quoted_text == "My cycling FTP was 265W in May."
    assert lead_result.returned_count == 1
    assert lead_result.has_more is False

    recovery_result = await service.search_messages(
        "athlete-1", ChatHistorySearchRequest(query="FTP", persona="recovery")
    )
    assert [m.message_id for m in recovery_result.matches] == [
        "00000000-0000-0000-0000-000000000103"
    ]

    # Passing another athlete's thread_id returns empty without leaking existence.
    cross_thread = await service.search_messages(
        "athlete-1",
        ChatHistorySearchRequest(query="FTP", thread_id=UUID(other_thread)),
    )
    assert cross_thread.matches == []
    assert cross_thread.returned_count == 0
    assert repo.created_threads == []


@pytest.mark.asyncio
async def test_search_messages_ignores_non_text_parts_and_filters_by_role_and_dates() -> None:
    thread_id = "00000000-0000-0000-0000-000000000010"
    repo = SearchRepo(
        threads=[_make_thread(thread_id, "athlete-1")],
        messages=[
            ChatMessage(
                created_at=datetime(2026, 5, 1, 10, tzinfo=UTC),
                id="00000000-0000-0000-0000-000000000201",
                metadata={},
                parts=[
                    {
                        "type": "tool-get_recent_activities",
                        "output": {"notes": "secret-tool-only-keyword"},
                    },
                    {"type": "reasoning", "text": "secret-tool-only-keyword"},
                ],
                role="assistant",
                thread_id=thread_id,
                user_id="athlete-1",
            ),
            _make_msg(
                "00000000-0000-0000-0000-000000000202",
                thread_id,
                "athlete-1",
                "Left knee felt tight after tempo.",
                role="user",
                created_at=datetime(2026, 5, 2, 10, tzinfo=UTC),
            ),
            _make_msg(
                "00000000-0000-0000-0000-000000000203",
                thread_id,
                "athlete-1",
                "Let's back off tempo until your knee settles.",
                role="assistant",
                created_at=datetime(2026, 5, 5, 10, tzinfo=UTC),
            ),
        ],
    )
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    tool_only = await service.search_messages(
        "athlete-1", ChatHistorySearchRequest(query="secret-tool-only-keyword")
    )
    assert tool_only.matches == []

    role_and_date = await service.search_messages(
        "athlete-1",
        ChatHistorySearchRequest(
            query="knee",
            role="user",
            after=date(2026, 5, 1),
            before=date(2026, 5, 3),
        ),
    )
    assert [m.message_id for m in role_and_date.matches] == ["00000000-0000-0000-0000-000000000202"]


@pytest.mark.asyncio
async def test_search_messages_enforces_row_excerpt_char_budget_and_scan_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread_id = "00000000-0000-0000-0000-000000000020"
    base = datetime(2026, 6, 1, 12, tzinfo=UTC)
    long_text = ("prefix filler " * 40) + "Limber 11 target phrase" + (" suffix filler" * 40)
    messages = [
        _make_msg(
            f"00000000-0000-0000-0000-0000000003{i:02d}",
            thread_id,
            "athlete-1",
            long_text,
            created_at=base + timedelta(minutes=i),
        )
        for i in range(12)
    ]
    repo = SearchRepo(threads=[_make_thread(thread_id, "athlete-1")], messages=messages)
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    # Row cap (limit=3) returns newest 3 and flags has_more.
    row_capped = await service.search_messages(
        "athlete-1", ChatHistorySearchRequest(query="Limber 11", limit=3)
    )
    assert row_capped.returned_count == 3
    assert row_capped.has_more is True
    assert row_capped.truncated_by_char_budget is False
    assert row_capped.matches[0].message_id == "00000000-0000-0000-0000-000000000311"
    for match in row_capped.matches:
        assert len(match.quoted_text) <= chat_service.CHAT_HISTORY_SEARCH_MAX_EXCERPT_CHARS
        assert match.truncated is True
        assert "Limber 11 target phrase" in match.quoted_text

    # Total character budget cap stops cleanly without exceeding 4,000 chars.
    char_capped = await service.search_messages(
        "athlete-1", ChatHistorySearchRequest(query="Limber 11", limit=20)
    )
    assert char_capped.truncated_by_char_budget is True
    assert char_capped.has_more is True
    assert (
        sum(len(m.quoted_text) for m in char_capped.matches)
        <= chat_service.CHAT_HISTORY_SEARCH_MAX_TOTAL_CHARS
    )
    assert char_capped.returned_count < 12

    # Scan cap reports scan_truncated when older non-matching rows remain past the cap.
    monkeypatch.setattr(chat_service, "CHAT_HISTORY_SEARCH_PAGE_SIZE", 3)
    monkeypatch.setattr(chat_service, "CHAT_HISTORY_SEARCH_MAX_SCANNED_MESSAGES", 5)
    scan_capped = await service.search_messages(
        "athlete-1", ChatHistorySearchRequest(query="unmatched-term", limit=10)
    )
    assert scan_capped.matches == []
    assert scan_capped.scan_truncated is True


@pytest.mark.parametrize(
    ("query", "lead_in"),
    [("STRASSE", ""), ("STRASSE warmup", "warmup "), ("STRASSE ENDS", "Straße warmup ")],
)
@pytest.mark.asyncio
async def test_search_messages_anchors_unicode_casefolded_excerpt(query: str, lead_in: str) -> None:
    thread_id = "00000000-0000-0000-0000-000000000025"
    # Each ß before the hit expands to ss, so slicing at a folded offset misses the hit too.
    text = lead_in + ("ß " * 600) + "Straße ends" + (" filler" * 100)
    repo = SearchRepo(
        threads=[_make_thread(thread_id, "athlete-1")],
        messages=[
            _make_msg("00000000-0000-0000-0000-000000000350", thread_id, "athlete-1", text),
        ],
    )
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    result = await service.search_messages("athlete-1", ChatHistorySearchRequest(query=query))

    assert result.returned_count == 1
    (match,) = result.matches
    assert "Straße ends" in match.quoted_text
    assert len(match.quoted_text) <= chat_service.CHAT_HISTORY_SEARCH_MAX_EXCERPT_CHARS
    assert match.truncated is True


@pytest.mark.asyncio
async def test_search_messages_requires_every_query_token_even_past_twelve() -> None:
    thread_id = "00000000-0000-0000-0000-000000000030"
    words = [f"w{i}" for i in range(13)]
    repo = SearchRepo(
        threads=[_make_thread(thread_id, "athlete-1")],
        messages=[
            _make_msg(
                "00000000-0000-0000-0000-000000000401",
                thread_id,
                "athlete-1",
                " ".join(words[:12]),
            ),
            _make_msg(
                "00000000-0000-0000-0000-000000000402",
                thread_id,
                "athlete-1",
                " ".join(words),
                created_at=datetime(2026, 6, 1, 13, tzinfo=UTC),
            ),
        ],
    )
    service = ChatService(repo=cast(Any, repo), r2_service=cast(Any, object()))

    result = await service.search_messages(
        "athlete-1", ChatHistorySearchRequest(query=" ".join(words))
    )

    # The thirteenth token is matched too, so the message missing it is excluded.
    assert [m.message_id for m in result.matches] == ["00000000-0000-0000-0000-000000000402"]


def test_chat_history_search_request_validation() -> None:
    req = ChatHistorySearchRequest(query="  threshold pace  ")
    assert req.query == "threshold pace"
    assert req.persona == "lead_coach"
    assert req.limit is None

    with pytest.raises(ValidationError):
        ChatHistorySearchRequest(query="   ")

    with pytest.raises(ValidationError):
        ChatHistorySearchRequest(query="ftp", limit=21)

    with pytest.raises(ValidationError):
        ChatHistorySearchRequest(query="ftp", after=date(2026, 6, 10), before=date(2026, 6, 1))

    with pytest.raises(ValidationError):
        ChatHistorySearchRequest.model_validate({"query": "ftp", "user_id": "other-athlete"})
