"""Request and response bodies for §26.2's Threads, Messages and Generations routes.

**No response discloses internal mechanics** (§26.3, `EULEN_VOICE.md` §2.1). Nothing here
carries a model name, a reasoning effort, a token count the student did not spend, a
provider identifier, or a queue position. What a client gets is the conversation it owns.

**`reasoning_content` is returned**, on both the stream and the message. **[DECIDED —
founder, 2026-08-26]** §4.2 stores it and §9.3 round-trips it either way; whether it
reaches a client was undecided, and the decision is that it does, so a client can render a
thinking view. It travels on a channel of its own rather than mixed into the answer text,
which is what keeps the two separable in a UI.

**Branch counts are computed, never stored** (§7.3). `branch_position` and `branch_total`
are what the client's "2 / 3" arrows render from; the backend models no branch entity
beyond `parent_message_id`, so these are counted per read rather than maintained.

**Cursor pagination, never offset** (§26.3). `next_cursor` is the last row's `created_at`,
because offset pagination over a list that grows at the head skips rows whenever something
is created between two page loads.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from eulen.chat.models import GenerationStatus, MessageRole

TurnText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
"""A message a student actually wrote.

`min_length=1` after stripping, so whitespace is a validation error rather than a turn
that reserves credits and asks the model nothing.
"""

ThreadTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class MessageResponse(BaseModel):
    """One message as a client sees it."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    parent_message_id: uuid.UUID | None
    role: MessageRole
    content: str
    reasoning_content: str | None
    """The model's thinking on an assistant turn, or null (§4.2).

    Returned by founder decision (2026-08-26). Null on every user turn, and on assistant
    turns generated without a reasoning trace.
    """

    branch_position: int
    branch_total: int
    """§7.3's "2 / 3" indicator, counted over siblings at read time."""

    created_at: datetime


class ThreadResponse(BaseModel):
    """One thread's own row, without its messages."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    title: str | None
    """Null until the first turn names it — rendered as untitled rather than as a
    fabricated stand-in."""

    archived_at: datetime | None
    created_at: datetime


class ThreadPage(BaseModel):
    """A cursor-paginated page of threads (§26.3)."""

    model_config = ConfigDict(frozen=True)

    threads: tuple[ThreadResponse, ...]
    next_cursor: datetime | None
    """Where the next page starts, or null at the end. The oldest row's `created_at`."""


class ThreadDetail(BaseModel):
    """A thread and its active path (§7.1).

    One root-to-leaf path, with soft-deleted messages already excluded (§7.4) — the client
    is never handed a message it must know to hide.
    """

    model_config = ConfigDict(frozen=True)

    thread: ThreadResponse
    messages: tuple[MessageResponse, ...]


class ThreadPatch(BaseModel):
    """`PATCH /v1/threads/{id}` — renaming, and nothing else."""

    model_config = ConfigDict(extra="forbid")

    title: ThreadTitle


class MessagePatch(BaseModel):
    """`PATCH /v1/messages/{id}` — §7.3's edit, which forks rather than overwrites.

    The name is the wire's, not the mechanism's: nothing is modified in place. A new
    message is inserted beside the old one with the same parent, both subtrees survive,
    and the new one becomes the active path.
    """

    model_config = ConfigDict(extra="forbid")

    content: TurnText


class TurnRequest(BaseModel):
    """`POST /v1/threads/{id}/messages` — one student turn (§26.2).

    Carries the student's words and nothing about how to answer them. The reasoning dial
    is a stored preference (§9.5), sampling variation is the backend's own (§7.3), and
    neither is a field a client may set on a turn — a per-turn override would be a second
    control on a surface §9.5 keeps to exactly one.
    """

    model_config = ConfigDict(extra="forbid")

    content: TurnText


class GenerationResponse(BaseModel):
    """A generation's own state, for a client deciding whether to reattach (§7.5)."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    message_id: uuid.UUID
    status: GenerationStatus
    """`queued` is §20.3's genuine queued state, and carries no estimate anywhere."""

    created_at: datetime


class MemoryResponse(BaseModel):
    """One remembered fact, as the panel renders it (§11.4)."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    content: str
    category: str
    created_at: datetime
    updated_at: datetime


class MemoryCreate(BaseModel):
    """`POST /v1/memories` — a fact the student wrote themselves (§26.2).

    Category is deliberately not accepted. §8.5 makes `category` the precedence field, and
    a client that could set it could file a fact as `safety_sensitive`, which is the one
    value with a precedence implication. A student's own entry is a `preference` — what
    they are telling Eulen is what they want it to know.
    """

    model_config = ConfigDict(extra="forbid")

    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class MemoryPatch(BaseModel):
    """`PATCH /v1/memories/{id}` — editing a fact's text (§11.4)."""

    model_config = ConfigDict(extra="forbid")

    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class MemoryPage(BaseModel):
    """`GET /v1/memories` — the panel's whole read (§11.4)."""

    model_config = ConfigDict(frozen=True)

    memories: tuple[MemoryResponse, ...] = Field(default_factory=tuple)
