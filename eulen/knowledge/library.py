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
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.data.engine import Database
from eulen.knowledge import corpus, ranking
from eulen.knowledge import text as text_config
from eulen.knowledge.models import CapabilityState, DocumentKind, NotCheckedReason
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import Reranker
from eulen.knowledge.scope import Scope, ScopeKind
from eulen.knowledge.silos import Silo
from eulen.knowledge.sources import SourceKind, SourceOutcome, SourceRequest

logger = logging.getLogger(__name__)

BOOK_KINDS: Final[tuple[DocumentKind, ...]] = (DocumentKind.BOOK,)
PERSONAL_KINDS: Final[tuple[DocumentKind, ...]] = (DocumentKind.USER_UPLOAD,)
"""Which document kinds each rung admits.

Tuples rather than single values because a rung is defined by what it *serves*, not by one
enum member: Phase 9's saved papers and Phase 11's Library items land as `PAPER` and
`USER_UPLOAD` documents, and a rung that could only ever name one kind would need a new
rung rather than a new entry here.
"""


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
    ) -> None:
        self._kind = kind
        self._document_kinds = tuple(document_kinds)
        self._database = database
        self._reranker = reranker
        self._embedding_model = embedding_model
        self._english = english_configuration
        self._arabic = arabic_configuration
        self._candidate_limit = candidate_limit
        self._floor = relevance_floor
        self._owned = owned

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
        excluded = self._scope_exclusion(request.scope)
        if excluded is not None:
            return SourceOutcome(
                source=self._kind,
                rung=0,
                state=CapabilityState.NOT_CHECKED,
                not_checked_reason=excluded,
            )
        try:
            passages, empty_is_absent = await asyncio.wait_for(
                self._consult(request), timeout=request.deadline_seconds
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
            latency_ms=max(0, int((time.monotonic() - started) * 1000)),
        )

    def _scope_exclusion(self, scope: object) -> NotCheckedReason | None:
        """Whether §10.6's explicit scope rules this rung out entirely.

        A turn scoped to an attachment is a turn the book library cannot answer, and
        consulting it anyway would spend a rung of the ceiling on a query that must return
        nothing. Recorded as `scope_excluded` rather than `empty`, because the student
        narrowed the turn and "your course material had nothing on this" would be a claim
        nobody made.

        `course_context` excludes no rung: it narrows *which* material is preferred rather
        than which source holds it, and §10.5's silo boost is already how that preference
        is expressed.
        """
        if not isinstance(scope, Scope) or scope.is_course_context:
            return None
        wants_owned = scope.kind in (ScopeKind.ATTACHMENT, ScopeKind.LIBRARY_ITEM)
        if wants_owned and not self._owned:
            return NotCheckedReason.SCOPE_EXCLUDED
        return None

    async def _consult(self, request: SourceRequest) -> tuple[tuple[Passage, ...], bool]:
        """The two arms, the pipeline, and the `absent`-versus-`empty` question.

        The coverage check runs **only** when ranking returned nothing, so the ordinary
        path — a rung that found something — pays for it never.
        """
        silo = Silo(
            university_id=_as_uuid(request.university_id),
            major_id=_as_uuid(request.major_id),
        )
        owner = _as_uuid(request.user_id) if self._owned else None
        documents = _scoped_documents(request.scope)

        async with self._database.session() as session:
            candidates = await self._candidates(
                session,
                request=request,
                owner=owner,
                document_ids=documents,
            )
            passages = await ranking.rank(
                candidates,
                query=request.query,
                silo=silo,
                reranker=self._reranker,
                disclosure=self._kind.disclosure,
                top_k=request.wanted,
                floor=self._floor,
            )
            if passages:
                return passages, False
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
    ) -> list[ranking.Candidate]:
        """Both arms of §10.5's hybrid candidate generation, degrading independently.

        The vector arm is skipped where there is no query embedding or no configured
        embedding model — §11.6's posture one layer out, and the reason the lexical arm is
        never conditional: something must always rank.
        """
        lexical_text = _lexical_query(request)
        configuration = text_config.configuration(
            request.language, english=self._english, arabic=self._arabic, sample=lexical_text
        )
        lexical = await ranking.lexical_arm(
            session,
            query=lexical_text,
            configuration=configuration,
            kinds=self._document_kinds,
            user_id=owner,
            document_ids=document_ids,
            limit=self._candidate_limit,
        )
        vector: list[ranking.Candidate] = []
        if request.embedding is not None and self._embedding_model is not None:
            vector = await ranking.vector_arm(
                session,
                embedding=request.embedding,
                model=self._embedding_model,
                kinds=self._document_kinds,
                user_id=owner,
                document_ids=document_ids,
                limit=self._candidate_limit,
            )
        return ranking.merge(lexical, vector)


def _lexical_query(request: SourceRequest) -> str:
    """What the lexical arm searches for (§10.2's `scope_hint`).

    The turn **plus** the hint, never the hint alone. §10.2's hint is the topic worth
    searching for in the student's own words, which sharpens a full-text arm facing a
    question that is mostly preamble — but replacing the turn with it would throw away the
    question to keep a summary of it, and the terms a student used are exactly what
    `ts_rank_cd` scores cover density over.

    The vector arm is deliberately not widened this way: its embedding was taken of the
    turn, so a second query string here would rank against a vector nothing computed.
    """
    if not request.hint:
        return request.query
    return f"{request.query} {request.hint}"


def _as_uuid(value: object) -> uuid.UUID | None:
    """A scope identifier, or `None`.

    `SourceRequest` types these as `object` so the protocol stays readable by rungs that do
    not scope; this is where the descent's own values come back to the type they were.
    """
    return value if isinstance(value, uuid.UUID) else None


def _scoped_documents(scope: object) -> tuple[uuid.UUID, ...] | None:
    """§10.6's explicit scope, as the document ids it names, or `None` for automatic.

    An attachment id and a Library item id are both, at this layer, the document that was
    ingested from them — the identifier the student sees resolves to the identifier the
    corpus holds, which is what "visible object identifiers only" means once it has crossed
    the boundary. The resolution is the identity function today because Phase 9's ingestion
    is what creates the mapping; a phase that separates the two changes this function and
    nothing else.
    """
    if not isinstance(scope, Scope) or scope.is_course_context:
        return None
    return scope.ids


def book_library(
    *,
    database: Database,
    reranker: Reranker,
    embedding_model: str | None,
    english_configuration: str,
    arabic_configuration: str,
    candidate_limit: int,
    relevance_floor: float,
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
        owned=False,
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
) -> CorpusSource:
    """Rung 2: the student's own uploads and Library items (§16.1, §32.21).

    Silo-blind by construction — a student's own file is theirs whatever university it
    came from, so the boost that ranks course material has nothing to say about it, and
    applying one would rank a document by metadata it does not carry.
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
        owned=True,
    )


__all__ = [
    "BOOK_KINDS",
    "PERSONAL_KINDS",
    "CorpusSource",
    "book_library",
    "personal_material",
]
