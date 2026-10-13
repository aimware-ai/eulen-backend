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
from datetime import UTC, datetime
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import ModelCall, Purpose
from eulen.data.engine import Database
from eulen.inference.visual_embedding import VisualEmbedder
from eulen.knowledge import corpus, ranking
from eulen.knowledge import text as text_config
from eulen.knowledge.charging import charge_call
from eulen.knowledge.models import (
    CapabilityState,
    DocumentKind,
    NotCheckedReason,
    PageEmbeddingRole,
)
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import Reranker
from eulen.knowledge.scope import Scope, ScopeKind
from eulen.knowledge.silos import Silo
from eulen.knowledge.sources import SourceKind, SourceOutcome, SourceRequest

logger = logging.getLogger(__name__)

BOOK_KINDS: Final[tuple[DocumentKind, ...]] = (DocumentKind.BOOK,)
"""What the book-library rung reads: Eulen's licensed course material, unowned (§10.3)."""

PERSONAL_KINDS: Final[tuple[DocumentKind, ...]] = (DocumentKind.USER_UPLOAD, DocumentKind.PAPER)
"""What the personal-material rung reads *automatically*: the student's own material (§16.1).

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

RETRIEVABLE_KINDS: Final[tuple[DocumentKind, ...]] = (
    DocumentKind.BOOK,
    DocumentKind.USER_UPLOAD,
    DocumentKind.PAPER,
    DocumentKind.WEB,
)
"""Every kind §10.6's explicit scope may resolve a saved Library item to.

A bookmark points at a document the student did not create — a book-library chapter, a
cached page, an externally retrieved paper — and an import or upload is their own. When a
turn names such a document, the named ids are the authority, so the personal-material rung
reads any of these under the licence and tenant predicates `ranking.eligible` always
applies. It is a fixed tuple rather than "all kinds" so a kind added later is a deliberate
decision to make it scopeable, not a silent widening.
"""

LEXICAL_QUERY_CHARACTERS: Final = 4_000
"""The most of a turn the lexical arm searches for (`_lexical_query`).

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
        scoped_kinds: Sequence[DocumentKind] | None = None,
        rerank_ceiling: int = 0,
    ) -> None:
        self._kind = kind
        self._document_kinds = tuple(document_kinds)
        # The kinds this rung reads when §10.6's explicit scope names documents, or `None` to
        # keep `_document_kinds` under a scope (the book-library rung, which scopes by kind
        # already). The personal-material rung widens here so a saved source of any kind is
        # retrievable — see `RETRIEVABLE_KINDS`.
        self._scoped_kinds = tuple(scoped_kinds) if scoped_kinds is not None else None
        self._database = database
        self._reranker = reranker
        self._embedding_model = embedding_model
        self._english = english_configuration
        self._arabic = arabic_configuration
        self._candidate_limit = candidate_limit
        self._floor = relevance_floor
        self._rerank_ceiling = rerank_ceiling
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

    async def _consult(self, request: SourceRequest) -> tuple[tuple[Passage, ...], bool]:
        """The two arms, the pipeline, and the `absent`-versus-`empty` question.

        The coverage check runs **only** when ranking returned nothing, so the ordinary
        path — a rung that found something — pays for it never.

        **An explicit scope skips the coverage check and reports `empty`.** Coverage asks
        whether there was anything to match across the whole rung, which is the right
        question for automatic retrieval and the wrong one here: the turn named particular
        documents, so "the corpus has material but none of it is about this" would be a
        statement about documents the turn excluded. Within a named set, nothing matching is
        simply `empty`.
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
                rerank_ceiling=self._rerank_ceiling,
            )
            if passages or documents is not None:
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
        kinds, owned_only = self._retrieval_scope(document_ids)
        lexical = await ranking.lexical_arm(
            session,
            query=lexical_text,
            configuration=configuration,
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
        return ranking.merge(lexical, vector)

    def _retrieval_scope(
        self, document_ids: Sequence[uuid.UUID] | None
    ) -> tuple[Sequence[DocumentKind], bool]:
        """Which kinds this rung reads, and whether it insists on ownership.

        Automatic retrieval reads the rung's own kinds — and the personal-material rung
        insists on ownership, so the shared external corpus is never returned as the
        student's own material. **§10.6's explicit scope replaces both**: the ids the turn
        named are the authority, so the kinds widen to every retrievable kind and ownership
        stops being a requirement, because a document the student saved to their Library is
        theirs to retrieve whatever its kind. The licence gate and the tenant predicate in
        `ranking.eligible` still hold, which is what keeps a named id belonging to another
        student a document that does not exist for this one.
        """
        if document_ids is not None and self._scoped_kinds is not None:
            return self._scoped_kinds, False
        return self._document_kinds, self._owned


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

    `course_context` excludes no rung: it narrows *which* material is preferred rather
    than which source holds it, and §10.5's silo boost is already how that preference
    is expressed.

    **A shared answer excludes the owned rung unless the student named their own
    material** (`SourceRequest.shared`). Explicitly scoping a group turn to a Library item
    or an attachment is the student bringing it to the group; anything less — automatic
    scoping, or `course_context` — would let retrieval publish their private uploads for
    them.
    """
    wants_owned = isinstance(scope, Scope) and scope.kind in (
        ScopeKind.ATTACHMENT,
        ScopeKind.LIBRARY_ITEM,
    )
    if owned and shared and not wants_owned:
        return NotCheckedReason.SHARED_THREAD
    if wants_owned and not owned:
        return NotCheckedReason.SCOPE_EXCLUDED
    return None


def _lexical_query(request: SourceRequest) -> str:
    """What the lexical arm searches for (§10.2's `scope_hint`).

    The turn **plus** the hint, never the hint alone. §10.2's hint is the topic worth
    searching for in the student's own words, which sharpens a full-text arm facing a
    question that is mostly preamble — but replacing the turn with it would throw away the
    question to keep a summary of it, and the terms a student used are exactly what
    `ts_rank_cd` scores cover density over.

    The vector arm is deliberately not widened this way: its embedding was taken of the
    turn, so a second query string here would rank against a vector nothing computed.

    The turn is cut to `LEXICAL_QUERY_CHARACTERS`, at a word boundary, and the hint kept
    whole: past that length a turn is carrying a document, not asking a question.
    """
    query = _bounded(request.query)
    if not request.hint:
        return query
    return f"{query} {request.hint}"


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
    than replacing it means a provider outage, an unembedded document (mid-rollout, or a
    render/embed failure at ingestion time), or a slow visual call degrades to *exactly*
    the ranking the book library already shipped with — never to `error`, never to
    `absent`, and never to a worse ranking than a student had yesterday. This is the same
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
        §10.6 excludes this rung from, a timeout, a provider error, or a query that
        matched no visually-embedded page.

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
        ):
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
                latency_ms=max(0, int((time.monotonic() - started) * 1000)),
            )

        logger.info(
            "Visual page ranking found nothing; falling back to the hybrid ranking",
            extra={"retrieval_source": self.kind.value, "visual_ranking": "miss"},
        )
        remaining = max(0.1, request.deadline_seconds - (time.monotonic() - started))
        fallback_request = SourceRequest(
            query=request.query,
            language=request.language,
            embedding=request.embedding,
            wanted=request.wanted,
            deadline_seconds=remaining,
            university_id=request.university_id,
            major_id=request.major_id,
            user_id=request.user_id,
            reservation_id=request.reservation_id,
            hint=request.hint,
            scope=request.scope,
        )
        return await self._delegate.search(fallback_request)

    async def _search_visual(self, request: SourceRequest) -> tuple[Passage, ...]:
        # `search` only reaches this method after `self._embedder.is_configured`, which
        # is exactly the condition under which `self._model` (the same setting that
        # configures the embedder) is non-None — see `book_library_visual`.
        assert self._model is not None
        started = datetime.now(UTC)
        result = await self._embedder.embed_query(request.query)
        # The query's embedding is the student's cost — this rung runs because their turn
        # asked something (§18.9) — so it is charged to their action like every other call.
        await charge_call(
            self._metering,
            request,
            call=ModelCall(
                purpose=Purpose.EMBEDDING,
                model_requested=self._model,
                model_served=self._model,
                occurred_at=started,
                input_tokens=result.input_tokens,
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
                document_ids=_scoped_documents(request.scope),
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
    rerank_ceiling: int = 0,
) -> CorpusSource:
    """Rung 2: the student's own material — uploads, pinned passages and imported references —
    and, when §10.6's scope names one, any saved source of theirs (§16.1, §32.21).

    Silo-blind by construction — a student's own file is theirs whatever university it
    came from, so the boost that ranks course material has nothing to say about it, and
    applying one would rank a document by metadata it does not carry.

    `scoped_kinds=RETRIEVABLE_KINDS` is what makes a bookmarked source scopeable: a turn
    that names a bookmarked document — a chapter, a cached page, a retrieved paper — is
    answered here, because this is the rung a Library item resolves to.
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
        scoped_kinds=RETRIEVABLE_KINDS,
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
            rerank_ceiling=rerank_ceiling,
        ),
        database=database,
        embedder=embedder,
        model=visual_model,
        role=PageEmbeddingRole.VISUAL_TEXT,
        candidate_limit=visual_candidate_limit,
        relevance_floor=visual_relevance_floor,
        query_timeout_seconds=visual_query_timeout_seconds,
        metering=metering,
    )


__all__ = [
    "BOOK_KINDS",
    "PERSONAL_KINDS",
    "RETRIEVABLE_KINDS",
    "CorpusSource",
    "VisualPageSource",
    "book_library",
    "book_library_visual",
    "personal_material",
]
