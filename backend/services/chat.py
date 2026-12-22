from __future__ import annotations

import base64
import binascii
import json
from datetime import UTC, datetime, time
from typing import Any, Literal

from backend.config import settings
from backend.models.athlete import AthleteProfile
from backend.models.chat import (
    CHAT_HISTORY_SEARCH_DEFAULT_LIMIT,
    CHAT_HISTORY_SEARCH_MAX_LIMIT,
    ChatHistoryPersona,
    ChatHistorySearchMatch,
    ChatHistorySearchRequest,
    ChatHistorySearchResponse,
    ChatMessage,
    ChatMessagePage,
    ChatModelState,
    ChatModelStateReplaceRequest,
    ChatThread,
    ChatThreadBootstrap,
    ChatTurnLeaseStatus,
    ChatUserMessageSnapshot,
    MessageAttachment,
    MessagePart,
)
from backend.repos.supabase_repo import RecordNotFoundError, SupabaseRepository
from backend.services.r2 import R2Service

CHAT_MESSAGE_PAGE_SIZE = 50
# The user-message snapshot (#687) answers in one response or not at all. 1,000 rows matches
# PostgREST's max_rows default, and the byte cap leaves headroom under Vercel's 4.5 MB
# response limit. A larger history is reported incomplete, so its legacy compaction items
# stay unsourced rather than failing the request.
USER_MESSAGE_SNAPSHOT_MAX_MESSAGES = 1000
USER_MESSAGE_SNAPSHOT_MAX_BYTES = 3_000_000

CHAT_HISTORY_SEARCH_MAX_EXCERPT_CHARS = 500
CHAT_HISTORY_SEARCH_MAX_TOTAL_CHARS = 4_000
CHAT_HISTORY_SEARCH_PAGE_SIZE = 200
CHAT_HISTORY_SEARCH_MAX_SCANNED_MESSAGES = 1_000
_EXCERPT_ELLIPSIS = "..."
_EXCERPT_EDGE_SNAP_CHARS = 24


def _extract_message_text(parts: list[MessagePart]) -> str:
    """Extract only visible text parts from a UIMessage parts list."""
    segments: list[str] = []
    for part in parts:
        if part.get("type") != "text":
            continue
        raw = part.get("text")
        if isinstance(raw, str) and raw.strip():
            segments.append(raw.replace("\r\n", "\n").replace("\r", "\n"))
    return "\n".join(segments)


def _query_tokens(query: str) -> tuple[str, ...]:
    # Every distinct token must match. The 200-character query cap already bounds the token
    # count, so none is dropped: a silently ignored token would widen the search.
    return tuple(dict.fromkeys(raw.casefold() for raw in query.split()))


def _find_match_offset(text: str, query: str, tokens: tuple[str, ...]) -> int | None:
    if not text or not tokens:
        return None
    folded = text.casefold()
    if not all(token in folded for token in tokens):
        return None
    folded_offset = folded.find(query.casefold())
    if folded_offset < 0:
        folded_offset = folded.index(tokens[0])
    if len(folded) == len(text):
        return folded_offset

    # Casefold can expand characters (ß → ss). Map the anchor to the original
    # character, including when it lands inside an expansion, before slicing.
    original_offset = 0
    for char in text:
        folded_offset -= len(char.casefold())
        if folded_offset < 0:
            break
        original_offset += 1
    return original_offset


def _build_quoted_excerpt(text: str, anchor: int, max_chars: int) -> tuple[str, bool]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(normalized) <= max_chars:
        return normalized, False

    safe_anchor = min(max(anchor, 0), len(normalized))
    # Reserve space for up to two ellipsis markers so the output never exceeds max_chars.
    body_budget = max(1, max_chars - 2 * len(_EXCERPT_ELLIPSIS))
    start = max(0, safe_anchor - body_budget // 3)
    end = min(len(normalized), start + body_budget)
    if end == len(normalized):
        start = max(0, end - body_budget)

    if start > 0:
        next_space = normalized.find(" ", start, min(end, start + _EXCERPT_EDGE_SNAP_CHARS))
        if next_space != -1 and next_space + 1 < end:
            start = next_space + 1
    if end < len(normalized):
        prev_space = normalized.rfind(" ", max(start, end - _EXCERPT_EDGE_SNAP_CHARS), end)
        if prev_space > start:
            end = prev_space

    snippet = normalized[start:end].strip()
    prefix = _EXCERPT_ELLIPSIS if start > 0 else ""
    suffix = _EXCERPT_ELLIPSIS if end < len(normalized) else ""
    excerpt = f"{prefix}{snippet}{suffix}"
    if len(excerpt) > max_chars:
        allowed = max(1, max_chars - len(prefix) - len(suffix))
        excerpt = f"{prefix}{snippet[:allowed]}{suffix}"
    return excerpt, True


def _effective_thread_persona(thread: ChatThread) -> str:
    raw = thread.state.get("persona") if isinstance(thread.state, dict) else None
    return raw if isinstance(raw, str) and raw else "lead_coach"


def _message_matches_persona(
    message: ChatMessage, thread_persona: str, target_persona: ChatHistoryPersona
) -> bool:
    raw = message.metadata.get("persona") if isinstance(message.metadata, dict) else None
    effective = raw if isinstance(raw, str) and raw else thread_persona
    return effective == target_persona


def _encode_message_cursor(message: ChatMessage) -> str:
    payload = json.dumps(
        {"created_at": message.created_at.isoformat(), "id": message.id},
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(payload.encode()).decode("ascii")


def _decode_message_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        decoded = base64.urlsafe_b64decode(cursor.encode("ascii")).decode()
        payload = json.loads(decoded)
        created_at = datetime.fromisoformat(payload["created_at"])
        message_id = payload["id"]
    except (
        binascii.Error,
        KeyError,
        TypeError,
        UnicodeDecodeError,
        ValueError,
        json.JSONDecodeError,
    ) as exc:
        raise ValueError("Invalid chat message cursor.") from exc
    if not isinstance(message_id, str) or not message_id:
        raise ValueError("Invalid chat message cursor.")
    return created_at, message_id


class ChatUnavailableError(RuntimeError):
    """Raised when the conversational coach cannot be used in the current environment."""


class ChatService:
    """Persist the athlete-facing coaching conversation.

    The LLM coaching layer lives in the TypeScript AI SDK route; this Python service is the
    single source of truth for thread and message persistence in Supabase.
    """

    def __init__(
        self,
        repo: SupabaseRepository | None = None,
        r2_service: R2Service | None = None,
    ) -> None:
        self._repo = repo or SupabaseRepository()
        self._r2_service = r2_service or R2Service()

    async def bootstrap_thread(self, user_id: str) -> ChatThreadBootstrap:
        thread = await self._repo.get_or_create_chat_thread(user_id)
        profile = await self._get_profile(user_id)

        if not thread.messages:
            welcome_text = self._initial_welcome(profile)
            await self._repo.create_chat_message(
                thread_id=thread.id,
                user_id=user_id,
                role="assistant",
                parts=[{"type": "text", "text": welcome_text}],
                metadata={"message_kind": "welcome"},
            )
            thread = await self._repo.get_or_create_chat_thread(user_id)

        return ChatThreadBootstrap(
            attachments_enabled=self.attachments_enabled,
            next_cursor=(
                _encode_message_cursor(thread.messages[0])
                if len(thread.messages) == CHAT_MESSAGE_PAGE_SIZE
                else None
            ),
            profile_complete=self._profile_complete(profile),
            thread=thread,
        )

    # Keyword-only message fields forwarded one-to-one to create_chat_message, whose
    # signature mirrors the chat_messages columns.
    async def persist_message(  # noqa: PLR0913
        self,
        user_id: str,
        *,
        role: Literal["user", "assistant"],
        parts: list[MessagePart],
        metadata: dict[str, Any] | None = None,
        attachments: list[MessageAttachment] | None = None,
        message_id: str | None = None,
    ) -> ChatMessage:
        thread = await self._repo.get_or_create_chat_thread(user_id)
        return await self._repo.create_chat_message(
            thread_id=thread.id,
            user_id=user_id,
            role=role,
            parts=parts,
            metadata=metadata or {},
            attachments=attachments,
            message_id=message_id,
        )

    async def list_messages(
        self,
        user_id: str,
        *,
        limit: int = CHAT_MESSAGE_PAGE_SIZE,
        before: str | None = None,
    ) -> ChatMessagePage:
        thread = await self._repo.get_or_create_chat_thread(user_id, include_messages=False)
        messages = await self._repo.list_chat_messages(
            thread.id,
            limit=limit,
            before=_decode_message_cursor(before) if before is not None else None,
        )
        # list_chat_messages queries DESC then reverses, so the slice is ascending
        # (oldest-first).  messages[0] is therefore the oldest row in the page and
        # is the correct "before" anchor for the next older page.
        next_cursor = _encode_message_cursor(messages[0]) if len(messages) == limit else None
        return ChatMessagePage(messages=messages, next_cursor=next_cursor)

    async def user_message_snapshot(self, user_id: str) -> ChatUserMessageSnapshot:
        """Read the athlete's own messages from one snapshot, or report it incomplete."""
        thread = await self._repo.get_chat_thread(user_id)
        if thread is None:
            return ChatUserMessageSnapshot(complete=True)
        messages, total = await self._repo.list_user_chat_message_snapshot(
            thread.id, limit=USER_MESSAGE_SNAPSHOT_MAX_MESSAGES
        )
        # The count comes from the same statement as the rows, so any difference means the
        # read was cut short (by our limit or PostgREST's max_rows), not that it raced a write.
        if total != len(messages):
            return ChatUserMessageSnapshot(complete=False)
        size = sum(len(message.model_dump_json().encode()) for message in messages)
        if size > USER_MESSAGE_SNAPSHOT_MAX_BYTES:
            return ChatUserMessageSnapshot(complete=False)
        return ChatUserMessageSnapshot(complete=True, messages=messages)

    async def search_messages(
        self,
        user_id: str,
        request: ChatHistorySearchRequest,
    ) -> ChatHistorySearchResponse:
        """Read-only parameterized search over the athlete's own persona-bound history (#637)."""
        owned_threads = await self._repo.list_chat_threads(user_id)
        target_thread_id = str(request.thread_id) if request.thread_id is not None else None
        persona_by_thread = {
            thread.id: _effective_thread_persona(thread)
            for thread in owned_threads
            if _effective_thread_persona(thread) == request.persona
            and (target_thread_id is None or thread.id == target_thread_id)
        }
        if not persona_by_thread:
            return ChatHistorySearchResponse(query=request.query, persona=request.persona)

        capped_limit = min(
            max(request.limit or CHAT_HISTORY_SEARCH_DEFAULT_LIMIT, 1),
            CHAT_HISTORY_SEARCH_MAX_LIMIT,
        )
        date_bounds = (
            datetime.combine(request.after, time.min, tzinfo=UTC)
            if request.after is not None
            else None,
            datetime.combine(request.before, time.max, tzinfo=UTC)
            if request.before is not None
            else None,
        )
        tokens = _query_tokens(request.query)
        thread_ids = list(persona_by_thread.keys())

        matches: list[ChatHistorySearchMatch] = []
        total_chars = 0
        has_more = False
        truncated_by_char_budget = False
        scan_truncated = False
        scanned = 0
        cursor: tuple[datetime, str] | None = None

        while scanned < CHAT_HISTORY_SEARCH_MAX_SCANNED_MESSAGES:
            remaining_scan = CHAT_HISTORY_SEARCH_MAX_SCANNED_MESSAGES - scanned
            page_budget = min(CHAT_HISTORY_SEARCH_PAGE_SIZE, remaining_scan)
            # Ask for one extra row when on the final scan slice so scan_truncated is exact.
            fetch_limit = page_budget + 1 if page_budget == remaining_scan else page_budget
            page = await self._repo.list_chat_messages_for_search(
                user_id=user_id,
                thread_ids=thread_ids,
                role=request.role,
                date_bounds=date_bounds,
                before_cursor=cursor,
                limit=fetch_limit,
            )
            if not page:
                break

            has_beyond_scan_cap = len(page) > page_budget
            slice_rows = page[:page_budget]
            scanned += len(slice_rows)
            cursor = (slice_rows[-1].created_at, slice_rows[-1].id)

            page_result = self._collect_search_matches(
                rows=slice_rows,
                persona_by_thread=persona_by_thread,
                request=request,
                tokens=tokens,
                matches=matches,
                total_chars=total_chars,
                capped_limit=capped_limit,
            )
            total_chars, stop_reason = page_result
            if stop_reason == "row_cap":
                has_more = True
                break
            if stop_reason == "char_cap":
                has_more = True
                truncated_by_char_budget = True
                break
            if has_beyond_scan_cap:
                scan_truncated = True
                break
            if len(slice_rows) < page_budget:
                break

        return ChatHistorySearchResponse(
            query=request.query,
            persona=request.persona,
            matches=matches,
            returned_count=len(matches),
            has_more=has_more,
            truncated_by_char_budget=truncated_by_char_budget,
            scan_truncated=scan_truncated,
        )

    # The per-page collector receives the search's running state as keyword arguments, so
    # its only mutation is appending to the caller's own `matches` list, never shared
    # instance attributes that concurrent searches could race on.
    @staticmethod
    def _collect_search_matches(  # noqa: PLR0913
        *,
        rows: list[ChatMessage],
        persona_by_thread: dict[str, str],
        request: ChatHistorySearchRequest,
        tokens: tuple[str, ...],
        matches: list[ChatHistorySearchMatch],
        total_chars: int,
        capped_limit: int,
    ) -> tuple[int, Literal["row_cap", "char_cap"] | None]:
        for message in rows:
            thread_persona = persona_by_thread.get(message.thread_id)
            if thread_persona is None or not _message_matches_persona(
                message, thread_persona, request.persona
            ):
                continue
            text = _extract_message_text(message.parts)
            offset = _find_match_offset(text, request.query, tokens)
            if offset is None:
                continue
            if len(matches) >= capped_limit:
                return total_chars, "row_cap"
            excerpt, truncated = _build_quoted_excerpt(
                text, offset, CHAT_HISTORY_SEARCH_MAX_EXCERPT_CHARS
            )
            if total_chars + len(excerpt) > CHAT_HISTORY_SEARCH_MAX_TOTAL_CHARS:
                return total_chars, "char_cap"
            matches.append(
                ChatHistorySearchMatch(
                    message_id=message.id,
                    thread_id=message.thread_id,
                    role=message.role,
                    created_at=message.created_at,
                    quoted_text=excerpt,
                    truncated=truncated,
                )
            )
            total_chars += len(excerpt)
        return total_chars, None

    async def get_model_state(self, user_id: str) -> ChatModelState:
        thread = await self._repo.get_or_create_chat_thread(user_id, include_messages=False)
        return await self._repo.get_or_create_chat_model_state(thread_id=thread.id, user_id=user_id)

    async def get_turn_lease_status(self, user_id: str) -> ChatTurnLeaseStatus:
        thread = await self._repo.get_chat_thread(user_id)
        if thread is None:
            return ChatTurnLeaseStatus(in_flight=False, expires_at=None)
        return await self._repo.get_chat_turn_lease_status(thread_id=thread.id, user_id=user_id)

    async def replace_model_state(
        self,
        user_id: str,
        replacement: ChatModelStateReplaceRequest,
    ) -> ChatModelState:
        thread = await self._repo.get_or_create_chat_thread(user_id, include_messages=False)
        return await self._repo.replace_chat_model_state(
            thread_id=thread.id,
            user_id=user_id,
            replacement=replacement,
        )

    async def acquire_turn_lease(
        self, user_id: str, lease_id: str, *, ttl_seconds: int
    ) -> ChatModelState:
        thread = await self._repo.get_or_create_chat_thread(user_id, include_messages=False)
        return await self._repo.acquire_chat_turn_lease(
            thread_id=thread.id,
            user_id=user_id,
            lease_id=lease_id,
            ttl_seconds=ttl_seconds,
        )

    async def renew_turn_lease(
        self, user_id: str, lease_id: str, *, ttl_seconds: int
    ) -> ChatModelState:
        thread = await self._repo.get_chat_thread(user_id)
        if thread is None:
            raise ValueError("Chat turn lease is no longer owned by this request.")
        return await self._repo.renew_chat_turn_lease(
            thread_id=thread.id,
            user_id=user_id,
            lease_id=lease_id,
            ttl_seconds=ttl_seconds,
        )

    async def release_turn_lease(self, user_id: str, lease_id: str) -> ChatModelState:
        thread = await self._repo.get_or_create_chat_thread(user_id, include_messages=False)
        return await self._repo.release_chat_turn_lease(
            thread_id=thread.id, user_id=user_id, lease_id=lease_id
        )

    @property
    def attachments_enabled(self) -> bool:
        return all(
            (
                settings.r2_access_key_id,
                settings.r2_secret_access_key,
                settings.r2_bucket,
                settings.r2_account_id or settings.r2_endpoint_url,
            )
        )

    async def _get_profile(self, user_id: str) -> AthleteProfile:
        try:
            return await self._repo.get_athlete_profile(user_id)
        except RecordNotFoundError:
            return AthleteProfile(user_id=user_id)

    @staticmethod
    def _profile_complete(profile: AthleteProfile) -> bool:
        return profile.coaching_state != "onboarding"

    @staticmethod
    def _initial_welcome(profile: AthleteProfile) -> str:
        if profile.coaching_state == "onboarding":
            return (
                "Welcome. Let's start with just two things: what sport or sports are you "
                "training for, and what would you like coaching around?"
            )
        return "Welcome back. Tell me what changed in training, recovery, schedule, or goals."
