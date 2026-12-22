from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

import api.index as api_index
from backend.models.auth import UserContext
from backend.models.chat import CHAT_HISTORY_QUOTED_NOTICE, ChatMessage, ChatThread
from backend.repos.supabase_repo import RepositoryNotConfiguredError
from backend.services.chat import ChatService


class _InMemorySearchRepo:
    def __init__(self, threads: list[ChatThread], messages: list[ChatMessage]) -> None:
        self._threads = threads
        self._messages = messages

    async def list_chat_threads(self, user_id: str) -> list[ChatThread]:
        return [thread for thread in self._threads if thread.user_id == user_id]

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
        after_at, before_at = date_bounds
        rows = [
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
        rows.sort(key=lambda msg: (msg.created_at, msg.id), reverse=True)
        return rows[:limit]


async def _post_search(payload: dict[str, object], *, user_id: str = "athlete-1") -> httpx.Response:
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id=user_id,
        scopes=["profile:read"],
        client_id="test-client",
        grant_id="grant-1",
    )
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.post("/api/engine/search-chat-history", json=payload)
    finally:
        api_index.app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_search_chat_history_requires_authentication() -> None:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/engine/search-chat-history", json={"query": "FTP"})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_search_chat_history_returns_scoped_quoted_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t1 = "00000000-0000-0000-0000-000000000001"
    t2 = "00000000-0000-0000-0000-000000000002"
    ts = datetime(2026, 6, 15, 8, 30, tzinfo=UTC)
    repo = _InMemorySearchRepo(
        threads=[
            ChatThread(id=t1, user_id="athlete-1", state={}, created_at=ts, updated_at=ts),
            ChatThread(id=t2, user_id="athlete-2", state={}, created_at=ts, updated_at=ts),
        ],
        messages=[
            ChatMessage(
                id="00000000-0000-0000-0000-000000000101",
                thread_id=t1,
                user_id="athlete-1",
                role="user",
                parts=[{"type": "text", "text": "My marathon goal is Berlin in September."}],
                created_at=ts,
            ),
            ChatMessage(
                id="00000000-0000-0000-0000-000000000102",
                thread_id=t2,
                user_id="athlete-2",
                role="user",
                parts=[{"type": "text", "text": "Athlete two Berlin marathon note."}],
                created_at=ts,
            ),
        ],
    )
    monkeypatch.setattr(
        api_index,
        "chat_service",
        ChatService(repo=cast(Any, repo), r2_service=cast(Any, object())),
    )

    response = await _post_search({"query": "Berlin", "limit": 5})
    assert response.status_code == 200
    body = response.json()
    assert body["content_notice"] == CHAT_HISTORY_QUOTED_NOTICE
    assert body["returned_count"] == 1
    assert body["matches"] == [
        {
            "message_id": "00000000-0000-0000-0000-000000000101",
            "thread_id": t1,
            "role": "user",
            "created_at": "2026-06-15T08:30:00Z",
            "quoted_text": "My marathon goal is Berlin in September.",
            "truncated": False,
        }
    ]

    # Cross-athlete thread_id never reveals another athlete's rows.
    cross = await _post_search({"query": "Berlin", "thread_id": t2})
    assert cross.status_code == 200
    assert cross.json()["matches"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"query": "   "}, id="blank-query"),
        pytest.param({"query": "ftp", "user_id": "athlete-2"}, id="forbidden-user-id"),
        pytest.param({"query": "ftp", "limit": 21}, id="limit-over-cap"),
        pytest.param(
            {"query": "ftp", "after": "2026-06-10", "before": "2026-06-01"},
            id="inverted-date-range",
        ),
        pytest.param({"query": "ftp", "persona": "unknown"}, id="invalid-persona"),
    ],
)
async def test_search_chat_history_rejects_invalid_payloads(payload: dict[str, object]) -> None:
    response = await _post_search(payload)
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_search_chat_history_maps_unavailable_backend_to_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BrokenChatService:
        async def search_messages(self, user_id: str, payload: object) -> object:
            del user_id, payload
            raise RepositoryNotConfiguredError("Supabase not configured")

    monkeypatch.setattr(api_index, "chat_service", _BrokenChatService())
    response = await _post_search({"query": "ftp"})
    assert response.status_code == 503

    class _TimeoutChatService:
        async def search_messages(self, user_id: str, payload: object) -> object:
            del user_id, payload
            raise httpx.ConnectTimeout("timed out")

    monkeypatch.setattr(api_index, "chat_service", _TimeoutChatService())
    timeout_response = await _post_search({"query": "ftp"})
    assert timeout_response.status_code == 503
