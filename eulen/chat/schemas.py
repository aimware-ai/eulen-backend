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
from typing import Annotated, Any, Final

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from eulen.chat import titles
from eulen.chat.models import (
    GenerationStatus,
    MessageRole,
    Thread,
    TurnRequestKind,
    TurnRequestMode,
    TurnRequestStatus,
)
from eulen.knowledge.scope import ScopeKind
from eulen.memory.models import MAX_FACT_LENGTH, MemoryAnchor
from eulen.workspace.diagrams import InlineDiagram

MAX_MESSAGE_CHARACTERS: Final = 2_000_000
"""The hard ceiling on one message's text, held deliberately above anything §8.4's budget
can admit.

**So that it can never be the refusal a message actually meets.** Which turns run is decided
by the token budget, applied at submission (`chat.turn.ensure_fits`) and answered with the
typed `413 context_too_large` — the refusal §8.4 is built around, which a character bound
must not shadow. A 2,000,000-character message fits 262,144 tokens only if a tokeniser
yields more than 7.6 characters per token on it; prose tokenises at a handful, so nothing
the budget could ever admit is refused here. What it does catch is the paste that could
never fit — refused at the schema, before it is streamed, fit-checked or stored, instead of
after all three. The number is also already the domain's: it is
`document_content_max_bytes` (`config.base`), the one other place a single blob of a
student's text is bounded."""

TurnText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_MESSAGE_CHARACTERS),
]
"""A message a student actually wrote.

`min_length=1` after stripping, so whitespace is a validation error rather than a turn
that reserves credits and asks the model nothing. `max_length` is the transport ceiling
(`MAX_MESSAGE_CHARACTERS`), not the budget: the budget's own refusal stays the typed `413`
a real over-budget message meets, at every door this alias guards — sending a turn, editing
a message, and rewording a queued one.
"""


def _one_line_of_text(title: str) -> str:
    """A student's title, normalised as a generated one is (`titles.safe`), or refused.

    Refused rather than stored blank when nothing visible survives: a rename made only of
    control and invisible characters is not a name, and storing `""` would show the thread
    as untitled while recording that its owner chose that.
    """
    normalised = titles.safe(title)
    if not normalised:
        raise ValueError("A title needs at least one visible character.")
    return normalised


ThreadTitle = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=80),
    AfterValidator(_one_line_of_text),
]


class CitationResponse(BaseModel):
    """One verified quoted span, as the client renders it beneath an answer (§10.12, §6.2).

    **Only verified spans reach a client.** `message_citations` records failures too,
    because §25.3 monitors the rate — but a span that failed verification was stripped from
    the answer before the student saw it, and returning it here would put back exactly what
    §10.12 exists to remove.

    **No retrieval tier, no silo, no source name** (§26.3). What a citation carries is what
    a student needs to check it: the document's title, the page, the rectangle on that page,
    and where inside the passage the quote sits. `book_library` versus `web_search` is
    Eulen's plumbing; "Introduction to Cell Biology, p. 41" is the claim's provenance.
    """

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    quote: str
    """The span as the answer stated it, and as verification found it in the source."""

    document_title: str
    page: int | None
    """The page the passage came from, or null for a source that has none."""

    bbox: dict[str, float] | None
    """The rectangle on that page, in PDF points (§10.4, §32.38).

    What turns "the passage, not just a title" into a highlight the student can see. Null
    where the source is not paginated, which is the same condition as a null `page`.
    """

    char_start: int
    char_end: int
    """Where the quote sits inside the passage, so the highlight is the sentence rather
    than the page."""


class PageImageResponse(BaseModel):
    """The rendered page a verified citation points at, as a short-lived read URL.

    Fractions in `bbox` (see `CitationResponse`) are of this image's visible page, so a client
    lays the highlight over it without needing the source file — which, for a book, it never
    has. The size is returned so the overlay can be positioned before the image has loaded."""

    model_config = ConfigDict(frozen=True)

    url: str
    page: int
    width: int
    height: int


class MessageResponse(BaseModel):
    """One message as a client sees it."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    parent_message_id: uuid.UUID | None
    role: MessageRole
    author_user_id: uuid.UUID
    """Who wrote it — on an assistant message, the participant whose turn produced it.

    In a private thread always the student reading it; in a shared one, what a client
    renders "who said this" from, against the group's member list (§16.5)."""

    content: str
    reasoning_content: str | None
    """The model's thinking on an assistant turn, or null (§4.2).

    Returned by founder decision (2026-08-26). Null on every user turn, and on assistant
    turns generated without a reasoning trace.

    **In a shared thread, returned to the turn's own author only** (§16.5.1). A trace is
    where a model restates its context, and the asker's context includes their private
    profile; everyone else in the group reads the answer, not the thinking behind it.
    """

    stopped_by_user_id: uuid.UUID | None = None
    """Who stopped or steered this answer before it finished, or null (§7.9).

    Set on an assistant message whose generation was interrupted. Its `content` is what
    had been produced by then — kept, because what was stopped was the rest of it."""

    branch_position: int
    branch_total: int
    """§7.3's "2 / 3" indicator, counted over siblings at read time."""

    citations: tuple[CitationResponse, ...] = ()
    """The verified sources beneath this answer (§10.12, §6.2).

    Empty on every user turn, and on an assistant turn that grounded nothing — which is a
    real state and not a missing one: §10.12 has Eulen say plainly when nothing grounds an
    answer, and an empty list is the machine-readable half of that sentence.
    """

    diagrams: tuple[InlineDiagram, ...] = ()
    """The answer's diagram blocks, in order, each judged (§16.4.1).

    A client draws a block fenced `mermaid` or `chart` only where its entry is `valid` —
    Mermaid with the version and configuration `GET /v1/capabilities/diagrams` publishes, a
    chart as the `svg` given here — and shows every other block as code. Judged when the
    message is read, by the validator every write and export uses, so a rule that tightens
    later applies to answers written before it. Empty on user turns: a student's own message
    is shown as they wrote it.
    """

    created_at: datetime


class ThreadResponse(BaseModel):
    """One thread's own row, without its messages."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    title: str | None
    """Null until the first turn names it — rendered as untitled rather than as a
    fabricated stand-in."""

    creator_user_id: uuid.UUID
    """Who opened the thread — the one participant who may rename, archive or unshare it."""

    study_group_id: uuid.UUID | None
    """The study group this thread is shared through, or null for a private thread (§16.5)."""

    snapshot_of_thread_id: uuid.UUID | None = None
    """The shared thread this is the caller's own copy of, or null (§16.5.1). A copy is
    taken when a participant's access to a thread they took part in ends."""

    snapshot_at: datetime | None = None
    """The instant that access ended — what the copy is exact to."""

    archived_at: datetime | None
    created_at: datetime

    @classmethod
    def of(cls, thread: Thread) -> ThreadResponse:
        """The response for one thread row — one builder for every route that returns one,
        so a private and a shared thread can never be described differently."""
        return cls(
            id=thread.id,
            title=thread.title,
            creator_user_id=thread.user_id,
            study_group_id=thread.shared_thread_id,
            snapshot_of_thread_id=thread.snapshot_of_thread_id,
            snapshot_at=thread.snapshot_at,
            archived_at=thread.archived_at,
            created_at=thread.created_at,
        )


class ThreadPage(BaseModel):
    """A cursor-paginated page of threads (§26.3)."""

    model_config = ConfigDict(frozen=True)

    threads: tuple[ThreadResponse, ...]
    next_cursor: datetime | None
    """Where the next page starts, or null at the end. The oldest row's `created_at`."""


class Refusal(BaseModel):
    """Why a submission did not run: §26.3's typed code and its facts, never prose."""

    model_config = ConfigDict(frozen=True)

    code: str
    details: dict[str, Any] | None = None


class TurnRequestResponse(BaseModel):
    """One submission to a thread, as every participant sees it (§7.9).

    **A queued message's words are visible to everyone who can read the thread.** A queue
    is shared: each participant waits behind what is ahead of them, and seeing it is how
    they know whether to wait, add to it, or ask the same thing differently. A queued
    message is not yet part of the conversation — the model has not seen it, and its
    author may still edit or withdraw it; the thread creator and the group's owner may
    withdraw it too.
    """

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    thread_id: uuid.UUID
    author_user_id: uuid.UUID
    kind: TurnRequestKind
    mode: TurnRequestMode
    status: TurnRequestStatus
    content: str
    position: int | None
    """1-based place among the thread's waiting submissions, or null once it has left the
    queue. This thread's own order — never how busy the service is (§20.3)."""

    generation_id: uuid.UUID | None
    """The generation this submission started, once it has — what to follow."""

    refusal: Refusal | None
    created_at: datetime


class TurnsSnapshot(BaseModel):
    """A thread's running turn and its queue, in the order they will run (§7.9)."""

    model_config = ConfigDict(frozen=True)

    running: TurnRequestResponse | None
    queue: tuple[TurnRequestResponse, ...]


class ThreadDetail(BaseModel):
    """A thread and its active path (§7.1).

    One root-to-leaf path, with soft-deleted messages already excluded (§7.4) — the client
    is never handed a message it must know to hide.
    """

    model_config = ConfigDict(frozen=True)

    thread: ThreadResponse
    messages: tuple[MessageResponse, ...]

    turns: TurnsSnapshot
    """What is being answered now and what is waiting (§7.9)."""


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

    mode: TurnRequestMode = TurnRequestMode.QUEUE
    """§7.9's Queue (after the running turn finishes) or Steer (instead of it, now)."""


class RegenerateRequest(BaseModel):
    """`POST /v1/messages/{id}/regenerate` — optional: how it meets a running turn."""

    model_config = ConfigDict(extra="forbid")

    mode: TurnRequestMode = TurnRequestMode.QUEUE


class TurnRequestPatch(BaseModel):
    """`PATCH /v1/turn-requests/{id}` — rewording a message still waiting in the queue."""

    model_config = ConfigDict(extra="forbid")

    content: TurnText


class ScopeRequest(BaseModel):
    """§10.6's explicit per-turn narrowing — visible object identifiers only.

    **`kind` is `ScopeKind`, which has three members and no fourth**, so a request naming a
    retrieval tier does not reach a check that rejects it — it fails to parse (§10.6,
    §26.3). That is the enforcement: a validation branch is something a later phase can
    widen by accident, and an enum with three members is not.

    Absent `scope` on a turn means automatic scoping, which stays the default. This does
    not replace it (§10.6).
    """

    model_config = ConfigDict(extra="forbid")

    kind: ScopeKind
    ids: tuple[uuid.UUID, ...] = ()
    """The objects this turn is narrowed to.

    Required for `library_item` and `attachment`, and refused for `course_context`, which
    names the student's own declared university and major rather than an object. The two
    refusals are `eulen/knowledge/scope.py`'s, applied once at this boundary.
    """


class TurnRequest(BaseModel):
    """`POST /v1/threads/{id}/messages` — one student turn (§26.2).

    Carries the student's words, optionally what to narrow them to, and nothing about how
    to answer them. The reasoning dial is a stored preference (§9.5), sampling variation is
    the backend's own (§7.3), and neither is a field a client may set on a turn — a
    per-turn override would be a second control on a surface §9.5 keeps to exactly one.
    """

    model_config = ConfigDict(extra="forbid")

    content: TurnText

    scope: ScopeRequest | None = None
    """§10.6's per-turn scope, or null for automatic."""

    attachment_ids: tuple[uuid.UUID, ...] = Field(default=(), max_length=10)
    """The files this message carries (§7.6, §7.7): attachments the student uploaded and named
    here. The turn waits for any still being read, reads each file's extracted text beside the
    message, and keeps them on the thread — an edit or a regenerated answer carries the same
    ones. Ten at most; a file that is not the student's own is `not_found`."""

    skill_id: uuid.UUID | None = None
    """A skill to invoke on this turn, or null (§15.2, Phase 10).

    Explicit and per-turn, never a stored preference: running a skill is
    architecturally identical to the student typing its instruction directly, and a
    one-shot invocation is what that means — it does not change what a later turn in
    the same thread does."""

    mode: TurnRequestMode = TurnRequestMode.QUEUE
    """§7.9: Queue — "do this next, after you finish", the default — or Steer — "stop and
    handle this now". Steering another participant's turn in a shared thread needs the
    group owner's permission (`members_may_steer_others`), which binds the owner too."""


class GenerationResponse(BaseModel):
    """A generation's own state, for a client deciding whether to reattach (§7.5)."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    message_id: uuid.UUID
    status: GenerationStatus
    """`queued` is §20.3's genuine queued state, and carries no estimate anywhere."""

    stopped_by_user_id: uuid.UUID | None = None
    """Who stopped it, once it has stopped (§7.9)."""

    created_at: datetime


class MemoryResponse(BaseModel):
    """One remembered fact, as the panel renders it (§11.4, §11.7).

    **The panel lists every fact Eulen still holds, and says which of them it is using.**
    `applies_now` is false for a fact that depends on a university or major the student is
    no longer in: it is kept, it is theirs to correct or delete, and it applies again if they
    return — but it is not shown to the model while they are elsewhere. `depends_on` says
    what it depends on and `university` and `major` name those, in the student's language, so
    a client can group such facts and say "from when you were at …" without a second call.
    All three describe the fact; none is a setting the client may write except through
    `MemoryCreate` and `MemoryPatch`'s `depends_on`.

    `applies_to_every_answer` says whether the fact is standing — how the student wants every
    answer shaped — which every turn includes rather than ranks (§11.5). Eulen sets it on what
    it learns; the student sets it on create and patch.
    """

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    content: str
    category: str
    created_at: datetime
    updated_at: datetime
    depends_on: MemoryAnchor
    university: str | None
    major: str | None
    applies_now: bool
    applies_to_every_answer: bool


class MemoryCreate(BaseModel):
    """`POST /v1/memories` — a fact the student wrote themselves (§26.2).

    Category is deliberately not accepted. §8.5 makes `category` the precedence field, and
    a client that could set it could file a fact as `safety_sensitive`, which is the one
    value with a precedence implication. A student's own entry is a `preference` — what
    they are telling Eulen is what they want it to know.

    `depends_on` is what the student says the fact depends on (§11.7): Eulen decides this for
    facts it learns from a conversation, and the student decides it for facts they write.
    Stated, it is final; naming a university or major the profile does not yet hold is
    refused rather than filed under nothing. Left out, the fact is tied to the present
    university or major its words name, and to nothing otherwise (B6 D11).

    `applies_to_every_answer` marks a fact about how every answer should be shaped ("always
    answer in Arabic"), which every turn then includes (§11.5); false unless they say so.
    """

    model_config = ConfigDict(extra="forbid")

    content: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_FACT_LENGTH)
    ]
    depends_on: MemoryAnchor | None = None
    applies_to_every_answer: bool = False


class MemoryPatch(BaseModel):
    """`PATCH /v1/memories/{id}` — editing a fact's text, what it depends on, whether it
    applies to every answer, or any of them.

    `depends_on` re-files the fact under the student's present university and major (or
    under neither): a fact that no longer applies because they moved, but is still true of
    them, is brought back with `general` or re-tied to where they are now. At least one field
    is required, because an edit that changes nothing is a request that misunderstood the
    route.
    """

    model_config = ConfigDict(extra="forbid")

    content: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_FACT_LENGTH)
        ]
        | None
    ) = None
    depends_on: MemoryAnchor | None = None
    applies_to_every_answer: bool | None = None

    @model_validator(mode="after")
    def _names_something_to_change(self) -> MemoryPatch:
        if (
            self.content is None
            and self.depends_on is None
            and self.applies_to_every_answer is None
        ):
            raise ValueError(
                "A memory edit changes its text, what it depends on, or whether it applies to "
                "every answer."
            )
        return self


class MemoryPage(BaseModel):
    """`GET /v1/memories` — the panel's whole read (§11.4)."""

    model_config = ConfigDict(frozen=True)

    memories: tuple[MemoryResponse, ...] = Field(default_factory=tuple)
