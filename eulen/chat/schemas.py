"""Request and response bodies for §26.2's Threads, Messages and Generations routes.

**No response discloses internal mechanics** (§26.3, `EULEN_VOICE.md` §2.1). Nothing here
carries a model name, a reasoning effort, a token count the student did not spend, a
provider identifier, or how busy the service is: a submission's `position` is its place in its
own thread. What a client gets is the conversation it owns.

**`reasoning_content` is returned**, on both the stream and the message. **[DECIDED —
founder, 2026-08-26]** §4.2 stores it and §9.3 round-trips it either way; whether it
reaches a client was undecided, and the decision is that it does, so a client can render a
thinking view. It travels on a channel of its own rather than mixed into the answer text,
which is what keeps the two separable in a UI.

**Branch counts are computed, never stored** (§7.3). `branch_position` and `branch_total`
are what the client's "2 / 3" arrows render from; the backend models no branch entity
beyond `parent_message_id`, so these are counted per read rather than maintained.

**Cursor pagination, never offset** (§26.3), because offset pagination over a list that grows
at the head skips rows whenever something is created between two page loads. The student's own
list pages by an opaque `(last_activity_at, id)` cursor (`ThreadPage`), a study group's list by
an opaque `(created_at, id)` one (`GroupThreadPage`).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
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
from eulen.chat.agent_reads import (
    CouncilStatus,
    DeepResearchStatus,
    DeepResearchStopReason,
    ReportKind,
)
from eulen.chat.attachment_context import MAXIMUM_ATTACHMENTS_PER_MESSAGE
from eulen.chat.attachments import IngestStatus
from eulen.chat.models import (
    AnswerRating,
    FeedbackReason,
    GenerationStatus,
    MessageRole,
    Thread,
    TurnRequestKind,
    TurnRequestMode,
    TurnRequestStatus,
)
from eulen.knowledge.external.sanitize import is_blank, strip_invisible_characters
from eulen.knowledge.scope import ScopeKind
from eulen.services.diagrams import InlineDiagram
from eulen.services.skills import SkillChoice

MAX_SCOPE_IDS: Final = 50
"""The most objects one turn may be narrowed to (`ScopeRequest.ids`). A scope is a handful of
sources a student picked; fifty is far past any real selection, and an unbounded list was a
request-sized query nothing judged."""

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
student's text is bounded.

Characters are not what a tokeniser reads, though: two million CJK characters are six
million bytes, under this ceiling yet seconds to count. The budget's own check refuses those
on their byte length before counting (`inference.context.BYTES_PER_TOKEN_CEILING`), with
the same typed `413`."""


def _says_something(text: str) -> str:
    """A message as it was written, or refused where there is nothing in it to see: the direction
    marks a keyboard or a paste leaves behind, say."""
    if is_blank(text):
        raise ValueError("A message needs at least one visible character.")
    return text


TurnText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_MESSAGE_CHARACTERS),
    AfterValidator(_says_something),
]
"""A message a student actually wrote.

One with nothing in it to see is a validation error rather than a turn that is admitted
and asks the model nothing. `max_length` is the transport ceiling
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
    """The rectangle on that page: `{"top","left","width","height"}` as fractions of the
    visible, rotated page with a top-left origin (`knowledge.geometry.normalise`; §10.4, §32.38).

    What turns "the passage, not just a title" into a highlight the student can see. Null
    where the source is not paginated, which is the same condition as a null `page`.
    """

    char_start: int
    char_end: int
    """Where the quote sits inside the passage, so the highlight is the sentence rather
    than the page."""

    source_retracted: bool = False
    """Whether the paper the source is, or is headed by, is known at this read to have been
    retracted (§32.166, §32.167). Of an uploaded file it is never said that the file was.

    False says nothing about the source: it may be a file or a page Eulen cannot ask about, so a
    client shows nothing for it, and never that the source was checked."""


class CitationMarker(BaseModel):
    """Where one citation marker stands in an answer's `content`, and the sources it names.

    What lets a client draw `"quote" [2, p. 14]` as a citation the student can open, without
    reading Eulen's citation grammar itself: the backend reads the answer with the same parser
    verification used (`knowledge.citations.markers`) and resolves each marker to the verified
    rows in `MessageResponse.citations`.
    """

    model_config = ConfigDict(frozen=True)

    start: int
    end: int
    """The bracket text alone — `[2, p. 14]`, or a whole run `[2]–[5]`, never the quotation in
    front of it — as a half-open range into `content`, counted in **UTF-16 code units**: the
    units a JavaScript string is indexed in, so `content.slice(start, end)` is the bracket. A
    character outside the Basic Multilingual Plane (an emoji) counts as two."""

    citation_ids: tuple[uuid.UUID, ...]
    """The `CitationResponse.id`s this marker cites, in the marker's own number order: one for a
    single marker, one per number for a run. The same source quoted twice is one row, so two
    markers may name the same id."""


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


class MessageAttachmentResponse(BaseModel):
    """One file a student's message carried, as the message's bubble shows it (§7.6, §7.7).

    **What the file is, never how it is read** (§26.3): its name, type, size, where its reading
    stands and how many pages it has. No storage key, digest, engine or URL — a client opens the
    file through `GET /v1/attachments/{id}`, which serves its owner alone.

    **In a shared thread every participant sees this summary** (§16.5.1): a file a student
    attaches is something they brought to the group, so the group sees that it is there and what
    it is called — the same thing the answer to it already shows them. The file itself stays its
    owner's: `GET /v1/attachments/{id}` is `not_found` to anyone else (§21.2), and nothing here
    is a way to read it. The owner is the message's author.
    """

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    filename: str
    mime: str
    """The type the file was established to be (§7.6)."""

    bytes: int
    ingest_status: IngestStatus
    """`pending` or `processing` while it is being read, then `ready` or `failed` (§7.7). Read
    when the message is read, so it is the file's state now rather than when it was sent."""

    page_count: int | None
    """How many pages the file has, once known; null for a file without pages."""

    error_reason: str | None
    """Why a `failed` file could not be read, as a stable code — **to its owner only**. Null in
    every other state, and null to every other participant: why someone's upload failed can be
    about their account (`insufficient_credits`), which is theirs alone."""


class MemoryReference(BaseModel):
    """One memory fact an answer drew on, as the student's panel holds it now (§6.6)."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    """The fact's id in `GET /v1/memories`."""
    content: str
    """The fact in the student's or Eulen's plain words, as it reads now."""


MAX_FEEDBACK_REASONS: Final = 6
"""The most reasons one rating may carry (§7.10) — every reason there is today, once each."""

MAX_FEEDBACK_NOTE_CHARACTERS: Final = 1_000
"""The longest note a rating may carry, once trimmed (§7.10). `422` beyond, never cut: a note cut
short says something its writer did not."""


def _unique_reasons(reasons: tuple[FeedbackReason, ...]) -> tuple[FeedbackReason, ...]:
    if len(set(reasons)) != len(reasons):
        raise ValueError("Each reason may be given once.")
    return reasons


def _feedback_note(note: str | None) -> str | None:
    """A note as stored: invisible and control characters removed (§21.4's rule, which keeps line
    breaks), trimmed, and null where nothing is left; refused past
    `MAX_FEEDBACK_NOTE_CHARACTERS`."""
    if note is None:
        return None
    cleaned = strip_invisible_characters(note).strip()
    if len(cleaned) > MAX_FEEDBACK_NOTE_CHARACTERS:
        raise ValueError(f"A note may be at most {MAX_FEEDBACK_NOTE_CHARACTERS} characters.")
    return cleaned or None


class AnswerFeedbackRequest(BaseModel):
    """`PUT /v1/messages/{id}/feedback` — the reader's rating of one answer (§7.10).

    Replaces any rating the reader gave before, whole: what is sent is what is kept.
    """

    model_config = ConfigDict(extra="forbid")

    rating: AnswerRating
    reasons: Annotated[
        tuple[FeedbackReason, ...],
        Field(max_length=MAX_FEEDBACK_REASONS),
        AfterValidator(_unique_reasons),
    ] = ()
    """Why it was not helpful, in the order chosen, each at most once — only with `not_helpful`.
    The list of reasons may grow; an unknown one is `422`."""

    note: Annotated[str | None, AfterValidator(_feedback_note)] = None
    """The reader's own words, with either rating: trimmed, null when blank, at most 1,000
    characters (`422` beyond). Kept for Eulen's own review of answers and returned only to its
    writer."""

    @model_validator(mode="after")
    def _reasons_need_not_helpful(self) -> AnswerFeedbackRequest:
        if self.reasons and self.rating is not AnswerRating.NOT_HELPFUL:
            raise ValueError("Reasons are given only with `not_helpful`.")
        return self


class AnswerFeedbackResponse(BaseModel):
    """The reader's own rating of one answer (§7.10), as stored."""

    model_config = ConfigDict(frozen=True)

    rating: AnswerRating
    reasons: tuple[str, ...]
    """`FeedbackReason` values. A client shows one it does not know as nothing: the list may
    grow."""
    note: str | None
    updated_at: datetime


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
    """§7.3's "2 / 3" indicator, counted at read time over the siblings a reader can be shown —
    the oldest is 1; a hidden message (§7.4) is never counted."""

    branch_previous_id: uuid.UUID | None = None
    branch_next_id: uuid.UUID | None = None
    """The sibling the "previous" and "next" arrows switch to, or null at either end.

    Switching is reading: `GET /v1/threads/{id}?through_message_id=<this id>` returns the thread
    along that sibling's branch. Nothing is stored, and no other reader's view changes."""

    attachments: tuple[MessageAttachmentResponse, ...] = ()
    """The files this message carried, in the order they were attached (§7.6). On a student's
    message only; an edit or a regenerated answer carries its source's files again, so they show
    on the new message too. Empty where it carried none."""

    citations: tuple[CitationResponse, ...] = ()
    """The verified sources beneath this answer (§10.12, §6.2).

    Empty on every user turn, and on an assistant turn that grounded nothing — which is a
    real state and not a missing one: §10.12 has Eulen say plainly when nothing grounds an
    answer, and an empty list is the machine-readable half of that sentence.
    """

    citation_markers: tuple[CitationMarker, ...] = ()
    """Each citation marker in `content`, in order, with the `citations` it resolves to.

    Read from `content` when the message is read, as `diagrams` is. Only a marker every number
    of which resolves to a verified source is listed — a marker Eulen cannot tie to its source
    for certain is left out rather than pointed at the wrong one — so a client shows any other
    bracket as the text it is. A reference list's line-leading labels are not markers, nor is a
    bracket inside code. Empty on user turns and on an answer released uncited.
    """

    diagrams: tuple[InlineDiagram, ...] = ()
    """The answer's diagram blocks, in order, each judged (§16.4.1).

    A client shows a block fenced `mermaid` or `chart` as a picture only where its entry is
    `valid` — the pictures `POST /v1/diagrams/preview` draws for that block's specification,
    which the client never draws itself — and shows every other block as code. Judged when the
    message is read, by the validator every write and export uses, so a rule that tightens
    later applies to answers written before it. Empty on user turns: a student's own message
    is shown as they wrote it.
    """

    skills: tuple[str, ...] = ()
    """Eulen's skills on this message, by identifier (§15.6): on a student's message, the ones
    they attached; on an answer, the ones it followed — theirs and any Eulen picked — which a
    client shows beside it by the names `GET /v1/skills` gives. Empty where none applied."""

    memories: tuple[MemoryReference, ...] = ()
    """The reader's memory facts this answer drew on, as they read now (`EULEN_UX_BLUEPRINT.md`
    §6.6: memory "referenced inline where relevant").

    Only on an answer to the reader's own turn, and only the facts that were in its context and
    that the question touched (`turn.referenced_memories`). Resolved on each read
    (`memory.service.referenced`): a fact since corrected reads as corrected; one since deleted,
    or superseded by Eulen, is left out. Empty on every student message, on every answer in a
    shared thread (which draws on no one's memory, §16.5.1), on another participant's answer,
    and on answers written before references existed. Managed at `GET/PATCH/DELETE
    /v1/memories`."""

    follow_ups: tuple[str, ...] = ()
    """Up to three questions the student might ask next, beneath a finished answer (§7.11), in
    order. A client shows them on the thread's newest answer only, and sends the one pressed as
    an ordinary message (`POST /v1/threads/{id}/messages`).

    Written after the answer ends, by a job of its own: empty until then, and announced by a
    `follow_ups` event on `GET /v1/threads/{id}/activity` when there are any. The same for every
    reader. Empty on every student message, on an answer that was stopped or failed, on a report,
    on an answer none would help, and on answers written before follow-ups existed."""

    feedback: AnswerFeedbackResponse | None = None
    """The reader's own rating of this answer (§7.10), or null where they have given none.

    Only ever the reader's: another participant's rating is never returned, to anyone. Null on
    every student message. Set with `PUT /v1/messages/{id}/feedback`, removed with `DELETE`."""

    report: ReportKind | None = None
    """What makes this message an exportable report, or null (§16.4).

    `deep_research` on a Deep Research run's write-up, `council` on a Council session's answer,
    `task_result` on an agent task's result posted to the thread — and on a departure snapshot's
    copy of any of them, which is the same report. Null on every student message and on an
    ordinary answer, which stays in the conversation. Set exactly where `POST /v1/exports` with
    `subject_kind: message` accepts the message (DOCX or PDF), by the one rule both read
    (`chat.service.reports_among`), so a client offers Export here and nowhere else without
    guessing."""

    research_run_id: uuid.UUID | None = None
    """The Deep Research run that wrote this report, for its student alone, or null (§12.3).

    Set where `report` is `deep_research` — on a departure snapshot's copy too, which names the
    run that wrote the original — and the reader is the student who started that run: the one
    reader `GET /v1/deep-research/{id}` and its `/trail` answer, so a client can show a finished
    run's trail beside its report after the run has left `ThreadDetail.research_runs`. Null for
    every other reader of the same message (a shared thread's other participants read the report,
    not the run), on every other message, and on a task's result."""

    research_query: str | None = None
    """The question of the Deep Research run that wrote this report, for its student alone, or
    null (§12.3).

    The run's `query` exactly as stored, under `research_run_id`'s rule: set where that is set —
    a `deep_research` report, or a departure snapshot's copy of one, read by the student who
    started the run — so a client can show the finished run, its question included, beside its
    report from the thread's read alone, before it reads `GET /v1/deep-research/{id}`. Null
    wherever `research_run_id` is null, a task's result included."""

    council_session_id: uuid.UUID | None = None
    """The Council session whose answer this is, for its student alone, or null (§13.2).

    Set where `report` is `council` — on a departure snapshot's copy too — and the reader is the
    student who asked: the one reader `GET /v1/council/sessions/{id}` and its `/trail` answer, so
    a client can show a finished deliberation's trail, and each perspective behind it, beside its
    answer. Null for every other reader of the same message and on every other message, by
    `research_run_id`'s rule. The question is not a message of the thread: it is here."""

    council_question: str | None = None
    """The question the Council session was asked, for its student alone, or null (§13.2): the
    session's `question` exactly as stored, set where `council_session_id` is set and null
    wherever it is null."""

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

    course_id: uuid.UUID | None = None
    """The catalogue course the conversation is filed under, or null. Its turns are about that
    course unless one names something else."""

    last_activity_at: datetime
    """When a message was last written into this thread — by anyone, an answer included — or
    when it was opened, if none has been. What the student's thread list is ordered by. A rename,
    an archive or a restore does not move it, nor does a message still waiting in the queue."""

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
            course_id=thread.course_id,
            last_activity_at=thread.last_activity_at,
        )


THREAD_PAGE_SIZE: Final = 30
MAX_PAGE_SIZE: Final = 100


class ThreadPage(BaseModel):
    """`GET /v1/threads`: a page of the student's threads, most recently active first (§26.2,
    §26.3; founder decision, 2026-12-05)."""

    model_config = ConfigDict(frozen=True)

    threads: tuple[ThreadResponse, ...]
    next_cursor: str | None
    """Where the next page starts — an opaque token, sent back unchanged as `?cursor=` — or null
    on the last page.

    It marks a position in `(last_activity_at, id)` order, a total order, so a page boundary
    never falls between two threads active at the same instant. Activity only moves a thread
    *towards* the head, so while a student pages, a thread is never repeated: one that becomes
    active between two page loads leaves the pages still to come and is at the head of the list
    the next time its first page is read. Any other value is `422`."""


class TextSpan(BaseModel):
    """A highlighted run of text: `[start, end)` in UTF-16 code units, as a browser's strings
    index (the unit `citation_markers` use)."""

    model_config = ConfigDict(frozen=True)

    start: int
    end: int


class MessageMatch(BaseModel):
    """The latest visible message of a thread that holds every term of a search, as a line of it."""

    model_config = ConfigDict(frozen=True)

    message_id: uuid.UUID
    """The message, for `GET /v1/threads/{id}?through_message_id=` — the branch it is on, which is
    the thread's present when it is on the active path."""

    excerpt: str
    """About a line of the message around its first match, white space collapsed. Plain text as
    written (markdown included), never markup to render."""

    highlights: tuple[TextSpan, ...]
    """Where the terms are in `excerpt`."""

    truncated_start: bool
    """Whether the message goes on before `excerpt` — a client marks it with an ellipsis."""

    truncated_end: bool
    """Whether it goes on after."""


class ThreadSearchResult(BaseModel):
    """One thread a search found: the thread, where its title matched, and the message that did."""

    model_config = ConfigDict(frozen=True)

    thread: ThreadResponse
    """The thread as the list gives it; `archived_at` set where the student archived it, since a
    search reaches archived threads too."""

    title_highlights: tuple[TextSpan, ...]
    """Where the terms are in `thread.title`; empty where the title holds none (or is null)."""

    message: MessageMatch | None
    """The latest of its visible messages holding every term, or null where only the title
    does."""


class ThreadSearchPage(BaseModel):
    """`GET /v1/threads/search`: a page of the student's own threads matching a search, most
    recently active first (`eulen/chat/search.py`)."""

    model_config = ConfigDict(frozen=True)

    results: tuple[ThreadSearchResult, ...]
    next_cursor: str | None
    """Where the next page starts — the thread list's own opaque cursor, sent back unchanged with
    the same `q` — or null on the last page. Any other value is `422`."""


class GroupThreadPage(BaseModel):
    """`GET /v1/study-groups/{id}/threads`: a page of a group's shared threads, newest first
    (§16.5, §26.3)."""

    model_config = ConfigDict(frozen=True)

    threads: tuple[ThreadResponse, ...]
    next_cursor: str | None
    """Where the next page starts, sent back unchanged as `cursor`, or null on the last page. Any
    other value is `422`."""


class Refusal(BaseModel):
    """Why a submission did not run: §26.3's typed code and its facts, never prose.

    `details` can say what the submission's author had left to spend, so it is theirs alone and
    null to everyone else who reads the thread."""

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

    question_message_id: uuid.UUID | None = None
    """The student's message this turn answers: the one it wrote when it started, whatever its
    `kind`. A send's is at the end of its branch. An edit's stands beside the message it rewords.
    A regeneration's stands beside the message it asks again and repeats its words, so it is a new
    message and never the one named in the request.

    Null, like `answer_message_id`, until the turn starts, so for good where it never does. Both
    are set together with `generation_id` and never change after, however the turn ends. Either
    message may be hidden from the thread: deleted since, or an answer that ended without a word.
    Both are also null on the submission's own stream once its author can no longer read the
    thread (§16.5.1)."""

    answer_message_id: uuid.UUID | None = None
    """The answer's message, directly beneath `question_message_id`. It exists, empty, from the
    moment the turn starts; `done` and `stopped` name the same one."""

    skills: tuple[str, ...] = ()
    """The skills attached to this submission, by identifier (§15.6)."""

    refusal: Refusal | None
    resume_at: datetime | None = None
    """Where this waiting submission's author's usage window is spent and they keep auto-resume on
    (`users.auto_resume`), the instant it starts at the latest: a new plan or bought credits can
    make room sooner. Null otherwise. It may still be reworded or withdrawn while it waits, never
    charged."""

    created_at: datetime


class TurnsSnapshot(BaseModel):
    """A thread's running turn and its queue, in the order they will run (§7.9)."""

    model_config = ConfigDict(frozen=True)

    running: TurnRequestResponse | None
    queue: tuple[TurnRequestResponse, ...]


# One Deep Research run (§12.3): `GET /v1/deep-research/{id}`, and each of the runs a thread's
# read lists as still working in it (`ThreadDetail.research_runs`). Declared here rather than in
# `agent.schemas`, which exports it, so the thread read — `chat`'s, beneath `agent` — carries
# the same shape.
class DeepResearchResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    thread_id: uuid.UUID

    user_id: uuid.UUID
    """The student who started the run and is paying for it (§16.5). Only they may cancel or
    follow it, so in a shared thread this is who a client offers Cancel to."""

    status: DeepResearchStatus
    query: str
    batches_completed: int
    confidence: Decimal | None
    stop_reason: DeepResearchStopReason | None
    message_id: uuid.UUID | None
    created_at: datetime
    """When the run was asked for — set from the start, where `started_at` stays null until a
    worker picks it up, so a client orders a thread's runs and Council sessions by it
    (`CouncilSessionSummary.created_at`)."""

    started_at: datetime | None
    finished_at: datetime | None
    skills: tuple[str, ...] = ()
    """The skills the run follows so far, by identifier (§15.6): the student's, the plan's and
    any loaded since. The report follows all of them."""

    cancel_requested: bool = False
    """The student asked for this to stop and it has not finished stopping: the run is still
    `running` until the worker that holds it closes it, which it does before its next provider
    call."""


# A Council session as a thread's read lists it while it works (`ThreadDetail.council_sessions`),
# declared here rather than in `agent.schemas` for `DeepResearchResponse`'s reason.
class CouncilSessionSummary(BaseModel):
    """A Council session still working in a thread: whose it is and where it stands. Its
    deliberation is `GET /v1/council/sessions/{id}`, its student's alone."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    thread_id: uuid.UUID
    user_id: uuid.UUID
    """The student who asked and is paying for it (§16.5): the one reader who may follow, read
    or cancel it, so in a shared thread this is who a client offers Cancel to."""

    status: CouncilStatus
    created_at: datetime
    cancel_requested: bool = False
    """The student asked for this to stop and it has not finished stopping."""


class ThreadDetail(BaseModel):
    """A thread and one root-to-leaf path through it (§7.1, §7.3).

    The active path, or the branch the reader chose with `through_message_id`, with
    soft-deleted messages already excluded (§7.4) — the client is never handed a message it
    must know to hide.
    """

    model_config = ConfigDict(frozen=True)

    thread: ThreadResponse
    messages: tuple[MessageResponse, ...]

    turns: TurnsSnapshot
    """What is being answered now and what is waiting (§7.9)."""

    research_runs: tuple[DeepResearchResponse, ...] = ()
    """The thread's Deep Research runs that have not ended — `queued` or `running` — oldest
    first, whoever started them (§12.3, §16.5). Every participant sees them, as every
    participant already sees their progress on the thread's activity stream, so a reload, a
    second tab or another member of a shared thread finds a working run without waiting for
    its next round. A run that ended is not here: its report is a message on the thread."""

    council_sessions: tuple[CouncilSessionSummary, ...] = ()
    """The thread's Council sessions that have not ended — `queued` or `running` — oldest first,
    whoever asked them (§13.2), for `research_runs`' reason: a reload, a second tab or another
    member of a shared thread finds a deliberation under way. Its question and trail are its
    student's (`council_question`, `GET /v1/council/sessions/{id}/trail`); everyone sees it start
    and end on the thread's activity stream (`council_progress`). A session that ended is not
    here: its answer is a message on the thread."""


class ThreadPatch(BaseModel):
    """`PATCH /v1/threads/{id}` — renaming, filing under a course, or both. A body naming
    neither is refused."""

    model_config = ConfigDict(extra="forbid")

    title: ThreadTitle | None = None
    course_id: uuid.UUID | None = None
    """The catalogue course to file the conversation under; `null` takes it out of any, and an
    absent field leaves it where it is."""


class ThreadCreate(BaseModel):
    """`POST /v1/threads` — optionally, the catalogue course the new conversation is about, as a
    course page opens one."""

    model_config = ConfigDict(extra="forbid")

    course_id: uuid.UUID | None = None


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

    **`kind` is `ScopeKind`, a closed set of visible kinds**, so a request naming a
    retrieval tier does not reach a check that rejects it — it fails to parse (§10.6,
    §26.3). That is the enforcement: a validation branch is something a later phase can
    widen by accident, and a closed enum is not.

    Absent `scope` on a turn means automatic scoping, which stays the default. This does
    not replace it (§10.6).
    """

    model_config = ConfigDict(extra="forbid")

    kind: ScopeKind
    ids: tuple[uuid.UUID, ...] = Field(default=(), max_length=MAX_SCOPE_IDS)
    """The objects this turn is narrowed to — at most `MAX_SCOPE_IDS`, `422` beyond.

    Required for `library_item`, `attachment` and `document`, exactly one for `course`, and refused
    for `course_context`, which names the student's own declared university and major rather than
    an object. The refusals are `eulen/knowledge/scope.py`'s, applied once at this boundary.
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

    attachment_ids: tuple[uuid.UUID, ...] = Field(
        default=(), max_length=MAXIMUM_ATTACHMENTS_PER_MESSAGE
    )
    """The files this message carries (§7.6, §7.7): attachments the student uploaded and named
    here. The turn waits for any still being read, reads each file's extracted text beside the
    message, and keeps them on the thread — an edit or a regenerated answer carries the same
    ones. Ten at most; a file that is not the student's own is `not_found`."""

    skills: SkillChoice = ()
    """Eulen's skills to apply to this message, by identifier (§15.6) — chosen from a menu, a
    slash command or a suggestion `POST /v1/skills/match` made while the student typed.

    Per message, never a stored preference: a client may pre-fill the last choice, but the
    backend applies what each message carries, and an edit or a regenerated answer carries its
    message's skills again. At most one per category — two are `422 skill_conflict`, an
    identifier the library does not have is `422 unknown_skill`. Eulen may add a skill of its
    own for a category left empty (the router's pick); it never replaces one chosen here."""

    mode: TurnRequestMode = TurnRequestMode.QUEUE
    """§7.9: Queue — "do this next, after you finish", the default — or Steer — "stop and
    handle this now". Steering another participant's turn in a shared thread needs the
    group owner's permission (`members_may_steer_others`), which binds the owner too."""

    through_message_id: uuid.UUID | None = None
    """The branch this message continues (§7.3): a visible message of this thread, normally the
    last one the student is looking at. Null continues the active path.

    The message attaches at the end of root → this message → its newest descendants **as that
    branch stands when its turn starts** (§7.9), so two messages queued on one branch follow one
    another rather than forking it, and an answer that arrived on the branch while it waited is
    one it follows. Once it is written, that branch holds the thread's newest message and so is
    the active path for everyone (§7.3) — continuing an older branch is how a student returns to
    it. A message that is not this thread's, or is hidden, is `not_found`; one hidden while the
    submission waited refuses it as `not_found` when its turn comes, never charged."""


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
