from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

# `parts` and `attachments` are stored verbatim as the AI SDK UIMessage shape.
# We deliberately keep them as opaque dicts so the LLM/AI SDK schema can evolve
# (new tool-* part types, new media kinds) without backend churn.
MessagePart = dict[str, Any]
MessageAttachment = dict[str, Any]


class ChatMessage(BaseModel):
    attachments: list[MessageAttachment] = Field(default_factory=list)
    created_at: datetime
    id: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    parts: list[MessagePart] = Field(default_factory=list)
    role: Literal["user", "assistant"]
    thread_id: str
    user_id: str


class ChatThread(BaseModel):
    created_at: datetime
    id: str
    messages: list[ChatMessage] = Field(default_factory=list)
    state: dict[str, Any] = Field(default_factory=dict)
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    user_id: str


class ChatThreadBootstrap(BaseModel):
    attachments_enabled: bool
    next_cursor: str | None = None
    profile_complete: bool
    thread: ChatThread


class ChatMessagePage(BaseModel):
    messages: list[ChatMessage]
    next_cursor: str | None = None


class ChatUserMessageSnapshot(BaseModel):
    """Every athlete-authored transcript message, read from one database snapshot (#687).

    When the bounded read cannot return all of them, ``complete`` is false and ``messages``
    is empty: a partial read cannot show that a message text is unique.
    """

    complete: bool
    messages: list[ChatMessage] = Field(default_factory=list)


class ChatModelState(BaseModel):
    """Private replay state for the Agents SDK; never returned in thread bootstrap."""

    coaching_memory: list[dict[str, Any]] = Field(default_factory=list)
    compaction_metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    items: list[dict[str, Any]] = Field(default_factory=list)
    lease_expires_at: datetime | None = None
    lease_id: str | None = None
    schema_version: int = 1
    thread_id: str
    updated_at: datetime
    user_id: str
    version: int = Field(default=0, ge=0)


class ChatPersistRequest(BaseModel):
    id: UUID | None = None
    attachments: list[MessageAttachment] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    parts: list[MessagePart] = Field(default_factory=list)
    role: Literal["user", "assistant"]


class ChatModelStateReplaceRequest(BaseModel):
    coaching_memory: list[dict[str, Any]] = Field(default_factory=list)
    compaction_metadata: dict[str, Any] = Field(default_factory=dict)
    expected_version: int = Field(ge=0)
    items: list[dict[str, Any]] = Field(default_factory=list)
    lease_id: str = Field(min_length=1)


class ChatTurnLeaseStatus(BaseModel):
    expires_at: datetime | None = None
    in_flight: bool
    turn_id: str | None = None


class ChatTurnLeaseRequest(BaseModel):
    lease_id: str = Field(min_length=1)
    ttl_seconds: int = Field(default=300, ge=30, le=900)


class ChatTurnLeaseReleaseRequest(BaseModel):
    lease_id: str = Field(min_length=1)
