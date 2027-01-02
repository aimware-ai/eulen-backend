"""The two internal rungs of §10.1.1's hierarchy: the book library, and the student's own
material (§10.1.1, §10.3.1, §10.5, §10.11, §32.21).

Both read the same table through the same ranking pipeline and differ in exactly two
predicates — which `kind` of document they admit, and whose. That they are two
registrations rather than one parameterised rung is §10.1.1's requirement 1 working: the
descent addresses them by priority, records them separately in `retrieval_events`, and can
have one available while the other is not.

**Rung 1 is the book library, by founder decision** (§10.1.1, 2026-08-21). Everything
beneath it is set by §32.71 and is tunable against §10.13's harness.

**An empty book library is ordinary fallback, not failure.** The corpus is a months-long
scanning operation that is explicitly not a launch blocker: before it exists, this rung
reports `absent` — *there is no such material* — and the descent continues. `absent` rather
than `empty` is the whole point, because "your course material does not cover this" is a
false statement about a corpus that does not exist yet (§10.11, §32.44).

**Rung 2 is tenant-filtered in application code** (§32.21). A `user_upload` document
belongs to exactly one student, and the owner predicate is not optional: `ranking.eligible`
restricts to ownerless documents when no principal is supplied, which is the safe
direction for a missing one.

**Neither rung raises.** §10.11's states are fallback triggers rather than terminal
conditions, so a database failure here is an `error` outcome the descent walks past — and
`error` is never reported as `empty`, because telling a student their coursework lacks
something when a query timed out is a false statement about their coursework.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import ARRAY, ColumnElement, Uuid, and_, column, or_, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import ComputePurpose, ModelCall
from eulen.data.engine import Database
from eulen.inference.client import InferenceError, may_have_been_billed
from eulen.inference.tokens import count_text
from eulen.inference.visual_embedding import VisualEmbedder
from eulen.knowledge import corpus, ranking, retraction
from eulen.knowledge import text as text_config
from eulen.knowledge.charging import charge_call, charger, clear_compute, conclude_vendor
from eulen.knowledge.models import (
    CapabilityState,
    CorpusChunk,
    CorpusDocument,
    CorpusPageEmbedding,
    DocumentKind,
    NotCheckedReason,
    PageEmbeddingRole,
)
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import Reranker
from eulen.knowledge.scope import Scope, ScopeKind, _standing_for
from eulen.knowledge.silos import Silo
from eulen.knowledge.sources import SourceKind, SourceOutcome, SourceRequest, elapsed_ms

logger = logging.getLogger(__name__)

BOOK_KINDS: Final[tuple[DocumentKind, ...]] = (DocumentKind.BOOK,)
"""What the book-library rung reads: Eulen's licensed course material, unowned (§10.3)."""

PERSONAL_KINDS: Final[tuple[DocumentKind, ...]] = (DocumentKind.USER_UPLOAD, DocumentKind.PAPER)
"""What the personal-material rung reads *automatically*: the student's own material (§16.1;
founder decision 2026-10-13).

Two kinds, not one. A student's Library holds their uploads and pinned passages
(`user_upload`) **and** the bibliographic records they imported from a reference manager
(`paper`), and both are theirs. `paper` is also the kind an *externally* retrieved work is
stored under, which is why this rung insists on ownership for automatic retrieval
(`ranking.eligible`'s `owned_only`): the shared academic corpus is not "the student's own
material", and a rung that returned it here would describe someone else's paper as theirs.

Tuples rather than single values because a rung is defined by what it *serves*, not by one
enum member: a later phase that adds a kind a student can own adds it here rather than
needing a new rung.
"""

SAVED_KINDS: Final[tuple[DocumentKind, ...]] = (DocumentKind.PAPER, DocumentKind.WEB)
"""What the student's own rung additionally serves **when a turn names it**: a saved source
nobody owns — a bookmarked web page, an externally retrieved paper — that no other rung holds
(§10.6, §16.1; founder decision 2026-10-13).

Never in an unscoped turn, where this rung insists on ownership. When a turn names such a
document the named id is the authority, so ownership stops being a requirement for it; the
licence gate and the tenant predicate in `ranking.eligible` still hold, which is what keeps a
named id belonging to another student a document that does not exist for this one. A bookmarked
**book** is not here: the book-library rung holds it, so a scope naming one is answered there
(`_holds_any`), and no document is served by two rungs. Its §22.4 description follows the
document's kind whichever rung finds it (`sources.disclosure_for`).
"""

LEXICAL_QUERY_CHARACTERS: Final = 4_000
"""The most of a turn the lexical arm searches for (`_question`).

Nine times the longest question measured — 298 characters across both gold sets
(`eval/gold/`), 437 across the thinking sweep's 485 turns (`eval/thinking/corpus.json`) — so
no real question is cut. A turn that carries a pasted document is: lexed whole, a 1 MB
paste made `plainto_tsquery` exceed Postgres's stack depth, so the rung failed on every such
turn after a wasted round trip (`eval/launch/capacity_sim/REPORT.md` §11). The document is
in the turn's context already; what retrieval needs from the turn is its question."""


class CorpusSource:
    """One rung backed by `corpus_chunks`, over its own slice of the corpus.

    Holds the collaborators every consultation needs — the database, the reranker, the
    embedding model's name, the two text-search configurations — and no per-turn state, so
    one instance serves every turn on the replica.

    The `Database` rather than a session, because a rung is consulted from inside a descent
    that runs between two of the turn's own short sessions (`chat/turn.py`): a rung handed a
    caller's session would hold that connection for the length of the descent, which is the
    pattern `inference/metered.py` exists to avoid one layer up.
    """

    def __init__(
        self,
        *,
        kind: SourceKind,
        document_kinds: Sequence[DocumentKind],
        database: Database,
        reranker: Reranker,
        embedding_model: str | None,
        english_configuration: str,
        arabic_configuration: str,
        candidate_limit: int,
        relevance_floor: float,
        owned: bool,
        metering: CreditService | None,
        rerank_ceiling: int = 0,
        scoped_kinds: Sequence[DocumentKind] = (),
    ) -> None:
        self._kind = kind
        self._document_kinds = tuple(document_kinds)
        self._scoped_kinds = tuple(scoped_kinds)
        self._database = database
        self._reranker = reranker
        self._embedding_model = embedding_model
        self._english = english_configuration
        self._arabic = arabic_configuration
        self._candidate_limit = candidate_limit
        self._floor = relevance_floor
        self._rerank_ceiling = rerank_ceiling
        self._owned = owned
        # Where a billed rerank is charged: the request's action. `None` only outside
        # production (an evaluation tool), where the reranker's own record applies.
        self._metering = metering

    @property
    def kind(self) -> SourceKind:
        return self._kind

    def available(self) -> bool:
        """Always, for an internal rung.

        These two need nothing beyond the Postgres every other part of this backend already
        requires — no key, no contract, no third party. A rung whose availability could
        lapse is one of Phase 8's, and it answers this differently.
        """
        return True

    async def search(self, request: SourceRequest) -> SourceOutcome:
        """Consult this rung, within its share of the descent's budget (§10.1.1, §10.11).

        The deadline is enforced here rather than left to the database, because a rung is
        one of several and the budget is shared: a slow index must cost the turn its own
        rung, not every rung beneath it. A timeout is `error` — the query might have found
        something, and reporting `empty` would assert it did not.
        """
        started = time.monotonic()
        excluded = _scope_exclusion(request.scope, owned=self._owned, shared=request.shared)
        if excluded is not None:
            return SourceOutcome(
                source=self._kind,
                rung=0,
                state=CapabilityState.NOT_CHECKED,
                not_checked_reason=excluded,
            )
        try:
            passages, empty_is_absent = await asyncio.wait_for(
                self._consult(request, deadline=started + request.deadline_seconds),
                timeout=request.deadline_seconds,
            )
        except _OutOfScopeError:
            return SourceOutcome(
                source=self._kind,
                rung=0,
                state=CapabilityState.NOT_CHECKED,
                not_checked_reason=NotCheckedReason.SCOPE_EXCLUDED,
            )
        except TimeoutError:
            logger.warning(
                "Retrieval rung timed out; recorded as error rather than empty",
                extra={"retrieval_source": self._kind.value},
            )
            return self._outcome(CapabilityState.ERROR, (), started)
        except Exception:
            logger.warning(
                "Retrieval rung failed; the descent continues",
                exc_info=True,
                extra={"retrieval_source": self._kind.value},
            )
            return self._outcome(CapabilityState.ERROR, (), started)

        if passages:
            if self._owned:
                # After the rung's own time, so that it cannot cost the student what was found.
                passages = await retraction.noted(self._database, passages)
            return self._outcome(CapabilityState.OK, passages, started)
        state = CapabilityState.ABSENT if empty_is_absent else CapabilityState.EMPTY
        return self._outcome(state, (), started)

    def _outcome(
        self, state: CapabilityState, passages: tuple[Passage, ...], started: float
    ) -> SourceOutcome:
        return SourceOutcome(
            source=self._kind,
            rung=0,
            state=state,
            passages=passages,
            latency_ms=elapsed_ms(started, time.monotonic()),
        )

    async def _consult(
        self, request: SourceRequest, *, deadline: float
    ) -> tuple[tuple[Passage, ...], bool]:
        """The two arms, the pipeline, and the `absent`-versus-`empty` question.

        The coverage check runs **only** when ranking returned nothing, so the ordinary
        path — a rung that found something — pays for it never.

        **An explicit scope skips the coverage check and reports `empty`.** Coverage asks
        whether there was anything to match across the whole rung, which is the right
        question for automatic retrieval and the wrong one here: the turn named particular
        documents, so "the corpus has material but none of it is about this" would be a
        statement about documents the turn excluded. Within a named set, nothing matching is
        simply `empty`.

        **No connection is held while the reranker answers.** It is another service, with seconds
        to answer in, and the pool is what every other request waits for.
        """
        silo = Silo(
            university_id=_as_uuid(request.university_id),
            major_id=_as_uuid(request.major_id),
        )
        owner = _as_uuid(request.user_id) if self._owned else None

        async with self._database.session() as session:
            documents = await resolve_scope(
                session, request.scope, user_id=_as_uuid(request.user_id), owned=self._owned
            )
            if documents == ():
                # A course with nothing of the student's filed under it: their own rung has
                # nothing to read, which is `empty`, and nothing to query for.
                return (), False
            # A scope that names documents also admits this rung's saved kinds — a saved source
            # nobody owns, for the student's own rung — and an unscoped turn never does.
            kinds, _ = self._retrieval_scope(documents)
            if _names_library_items(request.scope) and not await self._holds_any(
                session, documents or (), kinds=kinds, owner=owner
            ):
                raise _OutOfScopeError
            candidates = await self._candidates(
                session,
                request=request,
                owner=owner,
                document_ids=documents,
                kinds=kinds,
            )
        names_files = isinstance(request.scope, Scope) and request.scope.names_files
        passages = await ranking.rank(
            candidates,
            query=request.query,
            silo=silo,
            reranker=self._reranker,
            disclosure=self._kind.disclosure,
            top_k=request.wanted,
            # The floor decides when to look elsewhere. A turn about a file the student named has
            # nowhere else to look, so what matches it best is what there is.
            floor=0.0 if names_files else self._floor,
            rerank_ceiling=self._rerank_ceiling,
            charge=(charger(self._metering, request) if self._metering is not None else None),
            deadline=deadline,
        )
        if passages or documents is not None:
            return passages, False
        async with self._database.session() as session:
            found = await corpus.coverage(
                session,
                kinds=self._document_kinds,
                silo=silo if not self._owned else Silo(),
                owner_user_id=owner,
            )
        return (), found.state_for_no_results(silo if not self._owned else Silo())

    async def _candidates(
        self,
        session: AsyncSession,
        *,
        request: SourceRequest,
        owner: uuid.UUID | None,
        document_ids: Sequence[uuid.UUID] | None,
        kinds: Sequence[DocumentKind],
    ) -> list[ranking.Candidate]:
        """Both arms of §10.5's hybrid candidate generation, degrading independently.

        The vector arm is skipped where there is no query embedding or no configured
        embedding model — §11.6's posture one layer out, and the reason the lexical arm is
        never conditional: something must always rank.
        """
        question = _question(request)
        configuration = text_config.configuration(
            request.language, english=self._english, arabic=self._arabic, sample=question
        )
        asked = [(question, configuration)]
        # An English book carries no word of a question in Arabic, so by words it is asked in the
        # router's English ones too, and a match is weighed by whichever says more of it (§32.148).
        if request.in_english:
            asked.append((request.in_english, self._english))
        _, owned_only = self._retrieval_scope(document_ids)
        lexical: list[ranking.Candidate] = []
        for words, lexed_as in asked:
            lexical += await ranking.lexical_arm(
                session,
                query=f"{words} {request.about}" if request.about else words,
                configuration=lexed_as,
                kinds=kinds,
                user_id=owner,
                document_ids=document_ids,
                limit=self._candidate_limit,
                owned_only=owned_only,
            )
        vector: list[ranking.Candidate] = []
        if request.embedding is not None and self._embedding_model is not None:
            vector = await ranking.vector_arm(
                session,
                embedding=request.embedding,
                model=self._embedding_model,
                kinds=kinds,
                user_id=owner,
                document_ids=document_ids,
                limit=self._candidate_limit,
                owned_only=owned_only,
            )
        # The absolute strength, attached after the merge and once per candidate: it is a
        # property of the chunk against the question, whatever arm surfaced it, and the
        # relevance floor downstream gates on it (`ranking.relevance`). The names of the turn's
        # course are searched for and not weighed here: a passage that answers the question
        # seldom says which course it is for.
        candidates = ranking.merge(lexical, vector)
        for words, lexed_as in asked:
            candidates = await ranking.with_match_strengths(
                session, candidates, query=words, configuration=lexed_as
            )
        if request.embedding is None or self._embedding_model is None:
            # No vector arm ran, so no candidate has a vector score and each is judged on its
            # lexical arm alone (§11.6 — less precise ranking, never absent).
            return candidates
        # The cosine of every candidate whose chunk has a vector, and `None` for one that has
        # none yet: the floor judges each on the arms that can speak for it.
        return await ranking.with_similarities(
            session, candidates, embedding=request.embedding, model=self._embedding_model
        )

    async def _holds_any(
        self,
        session: AsyncSession,
        documents: Sequence[uuid.UUID],
        *,
        kinds: Sequence[DocumentKind],
        owner: uuid.UUID | None,
    ) -> bool:
        """Whether any of the documents a scope names could be served by *this* rung.

        What keeps `scope_excluded` meaning what it says. A turn scoped to a bookmarked book is
        for the book library, and a turn scoped to an upload is for the student's own rung;
        each rung that holds none of what was named steps aside rather than reporting `empty`
        about material the student never asked it to search.
        """
        if not documents:
            return False
        ownership: ColumnElement[bool]
        if not self._owned:
            ownership = CorpusDocument.owner_user_id.is_(None)
        elif self._scoped_kinds:
            # The student's own documents, and a named saved source nobody owns (`SAVED_KINDS`).
            ownership = or_(
                CorpusDocument.owner_user_id == owner, CorpusDocument.owner_user_id.is_(None)
            )
        else:
            ownership = CorpusDocument.owner_user_id == owner
        found = await session.scalar(
            select(
                select(CorpusDocument.id)
                .where(
                    CorpusDocument.id.in_(tuple(documents)),
                    CorpusDocument.kind.in_(tuple(kinds)),
                    CorpusDocument.licence_cleared_at.is_not(None),
                    ownership,
                )
                .exists()
            )
        )
        return bool(found)

    def _retrieval_scope(
        self, document_ids: Sequence[uuid.UUID] | None
    ) -> tuple[tuple[DocumentKind, ...], bool]:
        """Which kinds this rung reads, and whether it insists on ownership.

        Automatic retrieval reads the rung's own kinds, and the personal-material rung insists
        on ownership, so the shared external corpus is never returned as the student's own
        material. **A scope that names documents** adds the rung's `scoped_kinds` and, where it
        has any, lifts the ownership requirement for them: the ids the turn named are the
        authority (`SAVED_KINDS`).
        """
        if document_ids is None:
            return self._document_kinds, self._owned
        kinds = tuple(dict.fromkeys(self._document_kinds + self._scoped_kinds))
        return kinds, self._owned and not self._scoped_kinds


def _scope_exclusion(
    scope: object, *, owned: bool, shared: bool = False
) -> NotCheckedReason | None:
    """Whether §10.6's explicit scope, or a shared thread (§16.5), rules a rung out entirely.

    A module-level function rather than only a method, so `VisualPageSource` can apply
    the identical rule before spending a visual embed call on a query §10.6 has already
    excluded this rung from — the same predicate `CorpusSource` applies, not a second one
    that could drift from it.

    A turn scoped to an attachment is a turn the book library cannot answer, and
    consulting it anyway would spend a rung of the ceiling on a query that must return
    nothing. Recorded as `scope_excluded` rather than `empty`, because the student
    narrowed the turn and "your course material had nothing on this" would be a claim
    nobody made.

    **A Library item is not decided here.** It may be an upload or an imported reference (the
    student's own rung) or a bookmark of a book (the book library's), and which it is cannot
    be read off the scope: each rung resolves the items to documents and steps aside with the
    same `scope_excluded` if it holds none of them (`CorpusSource._holds_any`).

    **A Writer document excludes every corpus rung**: the turn already carries its whole text, and
    the corpus holds none of it.

    `course_context` excludes no rung: it narrows *which* material is preferred rather
    than which source holds it, and §10.5's silo boost is already how that preference
    is expressed.

    **A shared answer excludes the owned rung unless the student named their own
    material** (`SourceRequest.shared`). Explicitly scoping a group turn to a Library item
    or an attachment is the student bringing it to the group; anything less — automatic
    scoping, or `course_context` — would let retrieval publish their private uploads for
    them.
    """
    if isinstance(scope, Scope) and scope.kind is ScopeKind.DOCUMENT:
        return NotCheckedReason.SCOPE_EXCLUDED
    wants_owned = isinstance(scope, Scope) and scope.kind in (
        ScopeKind.ATTACHMENT,
        ScopeKind.LIBRARY_ITEM,
    )
    if owned and shared and not wants_owned:
        return NotCheckedReason.SHARED_THREAD
    if isinstance(scope, Scope) and scope.kind is ScopeKind.ATTACHMENT and not owned:
        return NotCheckedReason.SCOPE_EXCLUDED
    return None


class _OutOfScopeError(Exception):
    """The documents a scope names are none of this rung's to serve."""


def _names_library_items(scope: object) -> bool:
    return isinstance(scope, Scope) and scope.kind is ScopeKind.LIBRARY_ITEM


def _question(request: SourceRequest) -> str:
    """What was asked, as the lexical arm searches for it and weighs a match against it.

    The turn **plus** the hint, never the hint alone. §10.2's `scope_hint` is the topic worth
    searching for in the student's own words, which sharpens a full-text arm facing a
    question that is mostly preamble — but replacing the turn with it would throw away the
    question to keep a summary of it, and the terms a student used are exactly what
    `ts_rank_cd` scores cover density over.

    The vector arm is deliberately not widened this way: its embedding was taken of the
    turn, so a second query string here would rank against a vector nothing computed.

    The turn is cut to `LEXICAL_QUERY_CHARACTERS`, at a word boundary, and the hint kept
    whole: past that length a turn is carrying a document, not asking a question.
    """
    return " ".join(part for part in (_bounded(request.query), request.hint) if part)


def _bounded(text: str) -> str:
    """`text`, or its first `LEXICAL_QUERY_CHARACTERS` cut back to the last whole word."""
    if len(text) <= LEXICAL_QUERY_CHARACTERS:
        return text
    head = text[:LEXICAL_QUERY_CHARACTERS]
    boundary = head.rfind(" ")
    return head[:boundary] if boundary > 0 else head


def _as_uuid(value: object) -> uuid.UUID | None:
    """A scope identifier, or `None`.

    `SourceRequest` types these as `object` so the protocol stays readable by rungs that do
    not scope; this is where the descent's own values come back to the type they were.
    """
    return value if isinstance(value, uuid.UUID) else None


async def resolve_scope(
    session: AsyncSession, scope: object, *, user_id: uuid.UUID | None, owned: bool = False
) -> tuple[uuid.UUID, ...] | None:
    """§10.6's explicit scope, as the document ids it names, or `None` for automatic.

    **An attachment's id is its document's id**, so that scope needs no lookup. **A Library
    item's id is its document's id for an upload, a pinned passage and a reference import — and
    not for a bookmark**, which points at a document it does not own: the item's own id names
    nothing in the corpus. So a Library item is resolved here, through the student's own
    `library_items` row, to the document it stands for. A scope naming a bookmark therefore
    reaches the book it points at, from the identifier the student sees.

    An id that matches no item of this student's passes through unchanged: a raw document id
    (what a bookmark's `bookmarked_document_id` is) still works, and a stranger's item id
    resolves to a document `ranking.eligible` then refuses, because that is the tenant filter's
    job and not this function's.

    **A course narrows only the student's own rung** (`owned`): to the documents of the Library
    items they filed under it and the files they attached in conversations about it, which may
    be none. Every other rung reads a course turn as
    automatic, ranked for the course's university (`chat.turn`).
    """
    if not isinstance(scope, Scope) or scope.is_course_context:
        return None
    if scope.course_id is not None:
        if not owned or user_id is None:
            return None
        return await _filed_under(session, scope.course_id, user_id)
    if scope.kind is not ScopeKind.LIBRARY_ITEM or user_id is None:
        return scope.ids
    standing_for = await _standing_for(session, scope.ids, user_id)
    return tuple(dict.fromkeys(standing_for.values()))


_LIBRARY_ITEMS = table(
    "library_items",
    column("id"),
    column("user_id"),
    column("course_ids", ARRAY(Uuid)),
    column("deleted_at"),
    column("bookmarked_document_id"),
)
"""`library_items`, by name rather than by import, as `scope.py` reads it: `workspace` depends on
`knowledge`, and the retrieval path must not invert that."""

_ATTACHMENTS = table("attachments", column("id"), column("owner_user_id"))
_CARRIED = table("message_attachments", column("message_id"), column("attachment_id"))
_MESSAGES = table("messages", column("id"), column("thread_id"), column("deleted_at"))
_THREADS = table(
    "threads", column("id"), column("user_id"), column("course_id"), column("kit_key_id")
)
"""The student's conversations and the files they attached there, by name for the same reason:
`chat` depends on `knowledge`. An attachment's id is its document's."""


async def _filed_under(
    session: AsyncSession, course_id: uuid.UUID, user_id: uuid.UUID
) -> tuple[uuid.UUID, ...]:
    """The documents of the student's own files filed under one course: the Library items they
    put there, and the files they attached in their conversations about it."""
    items = await session.execute(
        select(_LIBRARY_ITEMS.c.id, _LIBRARY_ITEMS.c.bookmarked_document_id).where(
            _LIBRARY_ITEMS.c.user_id == user_id,
            _LIBRARY_ITEMS.c.course_ids.any(course_id),
            _LIBRARY_ITEMS.c.deleted_at.is_(None),
        )
    )
    attached = await session.scalars(
        select(_ATTACHMENTS.c.id)
        .join(_CARRIED, _CARRIED.c.attachment_id == _ATTACHMENTS.c.id)
        .join(_MESSAGES, _MESSAGES.c.id == _CARRIED.c.message_id)
        .join(_THREADS, _THREADS.c.id == _MESSAGES.c.thread_id)
        .where(
            _ATTACHMENTS.c.owner_user_id == user_id,
            _MESSAGES.c.deleted_at.is_(None),
            _THREADS.c.user_id == user_id,
            _THREADS.c.course_id == course_id,
            _THREADS.c.kit_key_id.is_(None),
        )
    )
    return tuple(
        dict.fromkeys((*(row.bookmarked_document_id or row.id for row in items), *attached))
    )


def book_library(
    *,
    database: Database,
    reranker: Reranker,
    embedding_model: str | None,
    english_configuration: str,
    arabic_configuration: str,
    candidate_limit: int,
    relevance_floor: float,
    metering: CreditService | None,
    rerank_ceiling: int = 0,
) -> CorpusSource:
    """Rung 1: the book library's three silos, as one index (§10.5, §32.39)."""
    return CorpusSource(
        kind=SourceKind.BOOK_LIBRARY,
        document_kinds=BOOK_KINDS,
        database=database,
        reranker=reranker,
        embedding_model=embedding_model,
        english_configuration=english_configuration,
        arabic_configuration=arabic_configuration,
        candidate_limit=candidate_limit,
        relevance_floor=relevance_floor,
        rerank_ceiling=rerank_ceiling,
        owned=False,
        metering=metering,
    )


class VisualPageSource:
    """Rung 1, `visual_text`-ranked, with §10.5's hybrid arm as its own fallback (§33.1
    item 5).

    **Never worse than the book library was before this feature existed.** That property,
    not raw retrieval quality, is what this class exists to guarantee: the confirmatory
    run (`eval/pixel/confirmatory-v1/PREREGISTRATION.md`) measured a large, significant
    gain from ranking pages by `visual_text` instead of the shipped hybrid — but it
    measured that gain on a fully-embedded corpus with a healthy provider, which a live
    deployment is not always. Wrapping the existing `CorpusSource` as a delegate rather
    than replacing it means a provider outage, a library not yet embedded throughout, or a
    slow visual call degrades to *exactly* the ranking the book library already shipped
    with — never to `error`, never to `absent`, and never to a worse ranking than a student
    had yesterday. This is the same
    "configuration is not availability" and "degrade, never gate" posture §11.6 and §32.44
    already hold everywhere else in this hierarchy, applied to a second-order failure mode
    (the *rung* is available; one of its two ranking strategies is not) rather than to the
    rung itself.

    **No rerank stage on the visual path, deliberately.** Neither experimental run
    measured one on top of `visual_text` — `tools/pixel_retrieval.py`'s visual arms
    (`visual`, `visual+text`, `fusion`, `fusion+text`) never call a reranker; only the
    `text` baseline's own pipeline does, and that baseline ran without a reranker in both
    runs anyway (`retrieval_reranker_model` was unconfigured in the environment both ran
    in). Adding a rerank stage here would be a production behaviour the confirmatory
    pre-registration's own "do not silently substitute a materially different retrieval
    method" commitment was written to rule out — a real future enhancement, not a
    corner cut.
    """

    def __init__(
        self,
        *,
        delegate: CorpusSource,
        database: Database,
        embedder: VisualEmbedder,
        model: str | None,
        role: PageEmbeddingRole,
        candidate_limit: int,
        relevance_floor: float,
        query_timeout_seconds: float,
        metering: CreditService,
        query_attempts: int = 1,
    ) -> None:
        self._delegate = delegate
        self._database = database
        self._metering = metering
        self._embedder = embedder
        self._model = model
        self._role = role
        self._candidate_limit = candidate_limit
        self._floor = relevance_floor
        self._query_timeout = query_timeout_seconds
        self._query_attempts = query_attempts

    @property
    def kind(self) -> SourceKind:
        return self._delegate.kind

    def available(self) -> bool:
        """Always, for the same reason `CorpusSource.available` always is: the delegate
        needs nothing beyond the Postgres every other internal rung requires, and this
        class degrades to the delegate rather than reporting itself unavailable when the
        visual embedder specifically is unconfigured or unreachable."""
        return True

    async def search(self, request: SourceRequest) -> SourceOutcome:
        """Visual ranking first, within a bounded share of this rung's own deadline; the
        existing hybrid ranking for everything else — an unconfigured embedder, a scope
        §10.6 excludes this rung from, a timeout, a provider error, a library the visual
        ranking does not cover, or a query that matched no page of it.

        **The fallback gets the deadline's remainder, not a second full budget.** A rung
        that spent its whole allowance failing visually and then spent the whole
        allowance again on the fallback would double the worst case this rung can cost
        the shared descent (§10.1.1's `DescentBudget`) — so what visual ranking did not
        use is exactly what the fallback is given.
        """
        started = time.monotonic()
        if (
            not self._embedder.is_configured
            or _scope_exclusion(request.scope, owned=False) is not None
            or _names_library_items(request.scope)
        ):
            # A Library item is resolved to its document by the hybrid rung, which also decides
            # whether this rung holds it at all; the visual path ranks the whole library.
            return await self._delegate.search(request)

        try:
            passages = await asyncio.wait_for(
                self._search_visual(request), timeout=self._query_timeout
            )
        except TimeoutError:
            logger.info(
                "Visual page ranking timed out; falling back to the hybrid ranking",
                extra={"retrieval_source": self.kind.value, "visual_ranking": "timeout"},
            )
            passages = ()
        except Exception:
            logger.warning(
                "Visual page ranking failed; falling back to the hybrid ranking",
                exc_info=True,
                extra={"retrieval_source": self.kind.value, "visual_ranking": "error"},
            )
            passages = ()

        if passages:
            logger.info(
                "Book library served by visual page ranking",
                extra={"retrieval_source": self.kind.value, "visual_ranking": "hit"},
            )
            return SourceOutcome(
                source=self.kind,
                rung=0,
                state=CapabilityState.OK,
                passages=passages,
                latency_ms=elapsed_ms(started, time.monotonic()),
            )

        logger.info(
            "Visual page ranking found nothing; falling back to the hybrid ranking",
            extra={"retrieval_source": self.kind.value, "visual_ranking": "miss"},
        )
        remaining = max(0.1, request.deadline_seconds - (time.monotonic() - started))
        return await self._delegate.search(replace(request, deadline_seconds=remaining))

    async def _covers_the_library(self, session: AsyncSession, model: str) -> bool:
        """Whether there are pages to rank, and no book the ranking would leave out.

        The visual arm orders only pages that have a vector, so a book still waiting for its own
        is not ranked low: it is missing from every answer. While one is, the hybrid ranking,
        which reads them all, serves the library.

        **Asked of each book and not of each page.** This runs on every turn, and asking it of
        pages would read every chunk of the library. So one page that failed to embed, in a book
        that did, is still missed by the visual arm.

        Both halves use the ranking's own predicates (`ranking.page_eligible`,
        `ranking.eligible`), so a private, uncleared or differently embedded document neither
        stands for the library nor holds it back.
        """
        ranked = ranking.page_eligible(
            select(CorpusPageEmbedding.document_id),
            role=self._role,
            model=model,
            kinds=BOOK_KINDS,
            user_id=None,
            # The same candidate set `rank_pages` ranks: unscoped, because `search` hands any
            # scope that names documents to the hybrid rung before this path runs.
            document_ids=None,
        )
        waiting = ranking.eligible(
            select(CorpusChunk.id), kinds=BOOK_KINDS, user_id=None, document_ids=None
        ).where(
            ~select(CorpusPageEmbedding.page)
            .where(
                CorpusPageEmbedding.document_id == CorpusDocument.id,
                CorpusPageEmbedding.model == model,
                CorpusPageEmbedding.role == self._role,
            )
            .exists()
        )
        return bool(await session.scalar(select(and_(ranked.exists(), ~waiting.exists()))))

    async def _search_visual(self, request: SourceRequest) -> tuple[Passage, ...]:
        # `search` only reaches this method after `self._embedder.is_configured`, which
        # is exactly the condition under which `self._model` (the same setting that
        # configures the embedder) is non-None — see `book_library_visual`.
        assert self._model is not None
        # Asked before the query is embedded, which is paid for.
        async with self._database.session() as session:
            if not await self._covers_the_library(session, self._model):
                return ()
        started = datetime.now(UTC)
        # The query's embedding is the student's cost — this rung runs because their turn
        # asked something (§18.9) — so it clears their ceiling and is charged to their action
        # like every other call.
        # Cleared for every attempt it may be sent: each one a `5xx` ends is recorded (§32.110).
        clearance = await clear_compute(
            self._metering,
            request,
            model=self._model,
            estimated_input_tokens=count_text(request.query) * self._query_attempts,
            at=started,
        )
        if not clearance.allowed:
            return ()
        try:
            result = await self._embedder.embed_query(request.query)
        except BaseException as error:
            billed = (
                not isinstance(error, InferenceError)
                or may_have_been_billed(error)
                or error.retried_attempts > 0
            )
            await asyncio.shield(conclude_vendor(self._metering, request, clearance, billed=billed))
            raise
        answered = ModelCall(
            purpose=ComputePurpose.EMBEDDING,
            model_requested=self._model,
            model_served=self._model,
            occurred_at=started,
            input_tokens=result.input_tokens,
        )
        await charge_call(self._metering, request, call=answered, clearance=clearance)
        for _ in range(result.retried_attempts):
            # The retried attempt sent the same query, so the answer's count is its estimate.
            await charge_call(
                self._metering,
                request,
                call=replace(
                    answered, model_served=None, estimated=True, step_key=uuid.uuid4().hex
                ),
            )
        silo = Silo(
            university_id=_as_uuid(request.university_id),
            major_id=_as_uuid(request.major_id),
        )
        async with self._database.session() as session:
            return await ranking.rank_pages(
                session,
                embedding=result.vector,
                model=self._model,
                role=self._role,
                kinds=BOOK_KINDS,
                user_id=None,
                document_ids=None,
                silo=silo,
                disclosure=self.kind.disclosure,
                top_k=request.wanted,
                candidate_limit=self._candidate_limit,
                floor=self._floor,
            )


def personal_material(
    *,
    database: Database,
    reranker: Reranker,
    embedding_model: str | None,
    english_configuration: str,
    arabic_configuration: str,
    candidate_limit: int,
    relevance_floor: float,
    metering: CreditService | None,
    rerank_ceiling: int = 0,
) -> CorpusSource:
    """Rung 2: the student's own material — uploads, pinned passages and imported references —
    and, when §10.6's scope names one, any saved source of theirs (§16.1, §32.21).

    Silo-blind by construction — a student's own file is theirs whatever university it
    came from, so the boost that ranks course material has nothing to say about it, and
    applying one would rank a document by metadata it does not carry.

    `scoped_kinds=SAVED_KINDS` is what makes a bookmarked web page or retrieved paper
    scopeable: a turn that names one is answered here, because no other rung holds it.
    """
    return CorpusSource(
        kind=SourceKind.PERSONAL_MATERIAL,
        document_kinds=PERSONAL_KINDS,
        database=database,
        reranker=reranker,
        embedding_model=embedding_model,
        english_configuration=english_configuration,
        arabic_configuration=arabic_configuration,
        candidate_limit=candidate_limit,
        relevance_floor=relevance_floor,
        rerank_ceiling=rerank_ceiling,
        owned=True,
        metering=metering,
        scoped_kinds=SAVED_KINDS,
    )


def book_library_visual(
    *,
    database: Database,
    reranker: Reranker,
    embedding_model: str | None,
    english_configuration: str,
    arabic_configuration: str,
    candidate_limit: int,
    relevance_floor: float,
    embedder: VisualEmbedder,
    visual_model: str | None,
    visual_candidate_limit: int,
    visual_relevance_floor: float,
    visual_query_timeout_seconds: float,
    metering: CreditService,
    rerank_ceiling: int = 0,
    visual_query_attempts: int = 1,
) -> VisualPageSource:
    """Rung 1, wrapped in the confirmed `visual_text` ranking (§33.1 item 5).

    **A second factory, not a parameter on `book_library`.** `tools/pixel_retrieval.py`
    calls `book_library` directly to build the *unwrapped* rung for its own text-arm
    measurement — the discovery and confirmatory runs' baseline is deliberately the
    shipped hybrid pipeline alone, not this wrapper, and a parameter defaulting one way
    in production and another in the experiment that produced the evidence for the
    default would be exactly the kind of drift this module's docstring warns about.
    Production wiring (`eulen/knowledge/runtime.py`) calls this one; every other caller,
    including the evidence-producing tool, is unaffected by this function's existence.
    """
    return VisualPageSource(
        delegate=book_library(
            database=database,
            reranker=reranker,
            embedding_model=embedding_model,
            english_configuration=english_configuration,
            arabic_configuration=arabic_configuration,
            candidate_limit=candidate_limit,
            relevance_floor=relevance_floor,
            metering=metering,
            rerank_ceiling=rerank_ceiling,
        ),
        database=database,
        embedder=embedder,
        model=visual_model,
        role=PageEmbeddingRole.VISUAL_TEXT,
        candidate_limit=visual_candidate_limit,
        relevance_floor=visual_relevance_floor,
        query_timeout_seconds=visual_query_timeout_seconds,
        query_attempts=visual_query_attempts,
        metering=metering,
    )


__all__ = [
    "BOOK_KINDS",
    "PERSONAL_KINDS",
    "SAVED_KINDS",
    "CorpusSource",
    "VisualPageSource",
    "book_library",
    "book_library_visual",
    "personal_material",
    "resolve_scope",
]
