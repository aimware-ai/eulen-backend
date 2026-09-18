"""Rung 4 of §10.1.1's hierarchy: Firecrawl's passage-level paper index (§10.9, §10.11,
§33.1 item 6).

**A genuine, currently under-exploited capability in a vendor already in the stack**
(§10.9). `read_paper(id, question, k)` returns *the passages inside a paper that answer a
specific question*, over an index of roughly 43 million abstracts — which is precisely the
passage-level primitive `EULEN_UX_BLUEPRINT.md` §6.2 requires ("the passage, not just a
title") and that Elicit's raw path does not provide. Rung 3 returns abstracts; this returns
the part of a paper that bears on the question.

**Three caveats travel with it, and they are why it is rung 4 rather than part of rung 3**
(§10.9):

- Coverage is roughly **90% biomedical and life sciences plus arXiv** — the wrong shape for
  law, business, humanities and education, which are a large part of what Jordanian students
  study.
- **No Arabic coverage.** §22.1 makes Arabic an equal language, and a source that has none is
  a source that can never answer half the product's questions.
- **Its relative recall against Elicit has not been measured bilingually.** §33.1 item 6
  schedules that measurement to this phase and §10.9 is explicit that it is adopted as a
  **supplement, not a replacement for Elicit**, until it has been made.

So it sits *beneath* the academic stack, is reached only when rung 3 did not satisfy the
turn, and contributes passages rather than deciding the answer.

**Two calls, and the second is the expensive one.** `search_papers` finds candidate papers
and `read_paper` reads inside each. Reading every candidate would multiply the rung's cost by
the candidate count for material the ranking is about to discard, so only the top few papers
are read — `MAX_PAPERS_READ` — and the passages they yield are what gets ranked.

**Unconfigured is an unavailable rung** (§32.44). Without a Firecrawl key this reports
`not_checked` with `source_unavailable`, the descent continues, and nothing else in the
system changes.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Final

from eulen.data.engine import Database
from eulen.knowledge.external.firecrawl import NAME as FIRECRAWL
from eulen.knowledge.external.firecrawl import FirecrawlClient, PaperPassage
from eulen.knowledge.external.language import LanguageVerifier
from eulen.knowledge.external.materialise import ExternalCandidate, materialise_all
from eulen.knowledge.external.pacing import ProviderPacer
from eulen.knowledge.models import CapabilityState, DocumentKind
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import Reranker
from eulen.knowledge.sources import SourceKind, SourceOutcome, SourceRequest
from eulen.knowledge.text import ARABIC_SUBTAG

logger = logging.getLogger(__name__)

MAX_PAPERS_READ: Final = 4
"""How many of the papers found are actually read into passages.

`read_paper` is a per-paper call, so this multiplies directly: reading twenty candidates
would spend twenty round trips inside one rung's share of the descent budget (§10.1.1) for
passages the reranker is about to discard. Four papers at several passages each is more
candidate passages than a `top_k` of eight can use.
"""


class PaperPassageSource:
    """§10.1.1's rung 4, over Firecrawl's research index (§10.9)."""

    def __init__(
        self,
        *,
        firecrawl: FirecrawlClient,
        pacer: ProviderPacer,
        database: Database,
        reranker: Reranker,
        verifier: LanguageVerifier,
        english_configuration: str,
        arabic_configuration: str,
        relevance_floor: float,
        disabled: frozenset[str] = frozenset(),
    ) -> None:
        self._firecrawl = firecrawl
        self._pacer = pacer
        self._database = database
        self._reranker = reranker
        self._verifier = verifier
        self._english = english_configuration
        self._arabic = arabic_configuration
        self._floor = relevance_floor
        self._disabled = disabled

    @property
    def kind(self) -> SourceKind:
        return SourceKind.PAPER_PASSAGES

    def available(self) -> bool:
        """Configured, and not disabled by an operator (§32.44)."""
        return self._firecrawl.is_configured and FIRECRAWL not in self._disabled

    async def search(self, request: SourceRequest) -> SourceOutcome:
        """Find papers, read inside the best few, and rank what they said (§10.11).

        **An Arabic turn reports `absent`, not `empty`, and that is the honest state.** §10.9
        records that this index has no Arabic coverage, so "the index was searched and had
        nothing" would be a false description of a scope that does not exist — which is
        exactly the `absent`-versus-`empty` distinction §32.44 exists to preserve, and telling
        a student their question has no literature when the index simply does not cover their
        language would be a false statement about the literature.
        """
        started = time.monotonic()
        if request.language.strip().casefold().split("-")[0] == ARABIC_SUBTAG:
            return self._outcome(CapabilityState.ABSENT, (), started)

        try:
            passages = await asyncio.wait_for(
                self._consult(request), timeout=request.deadline_seconds
            )
        except TimeoutError:
            logger.warning(
                "Paper-passage rung timed out; recorded as error rather than empty",
                extra={"retrieval_source": self.kind.value},
            )
            return self._outcome(CapabilityState.ERROR, (), started)
        except Exception:
            logger.warning(
                "Paper-passage rung failed; the descent continues",
                exc_info=True,
                extra={"retrieval_source": self.kind.value},
            )
            return self._outcome(CapabilityState.ERROR, (), started)

        if not passages:
            return self._outcome(CapabilityState.EMPTY, (), started)
        return self._outcome(CapabilityState.OK, passages, started)

    def _outcome(
        self, state: CapabilityState, passages: tuple[Passage, ...], started: float
    ) -> SourceOutcome:
        return SourceOutcome(
            source=self.kind,
            rung=0,
            state=state,
            passages=passages,
            latency_ms=max(0, int((time.monotonic() - started) * 1000)),
        )

    async def _consult(self, request: SourceRequest) -> tuple[Passage, ...]:
        question = request.hint.strip() if request.hint else request.query
        async with self._pacer.reserve(
            FIRECRAWL, timeout_seconds=request.deadline_seconds, background=request.background
        ) as decision:
            if not decision.allowed:
                logger.info(
                    "The paper-passage vendor is at its own ceiling; the rung is skipped",
                    extra={"retrieval_source": self.kind.value, "provider_vendor": FIRECRAWL},
                )
                return ()
            identifiers = await self._firecrawl.search_papers(request.query, limit=MAX_PAPERS_READ)
        if not identifiers:
            return ()

        # The papers are read concurrently: they are independent calls to one service, and a
        # serial read would make this rung four round trips deep inside a shared deadline.
        # Each read takes its own §32.73 slot, so a vendor ceiling costs the individual papers
        # it refuses rather than the rung — the same shape as a read that simply failed.
        results = await asyncio.gather(
            *(
                self._paced_read(identifier, question, request)
                for identifier in identifiers[:MAX_PAPERS_READ]
            ),
            return_exceptions=True,
        )

        found: list[PaperPassage] = []
        for identifier, result in zip(identifiers[:MAX_PAPERS_READ], results, strict=True):
            if isinstance(result, BaseException):
                logger.info(
                    "A paper could not be read; the rung continues without it",
                    extra={"retrieval_source": self.kind.value, "paper_id": identifier},
                )
                continue
            found.extend(result)
        if not found:
            return ()

        candidates = tuple(
            candidate
            for passage in found
            if (candidate := self._as_candidate(passage, request)) is not None
        )
        if not candidates:
            return ()

        async with self._database.session() as session:
            passages = await materialise_all(
                session,
                candidates,
                disclosure=self.kind.disclosure,
                english_configuration=self._english,
                arabic_configuration=self._arabic,
                now=datetime.now(UTC),
            )
        if not passages:
            return ()
        reranked = await self._reranker.rerank(request.query, passages)
        return tuple(reranked[: max(1, request.wanted)])

    async def _paced_read(
        self, identifier: str, question: str, request: SourceRequest
    ) -> tuple[PaperPassage, ...]:
        """One `read_paper`, through §32.73's gate.

        A refusal costs that paper and not the rung, exactly as a failed read does — §10.1.1's
        tolerance for a missing source, one level down again.
        """
        async with self._pacer.reserve(
            FIRECRAWL, timeout_seconds=request.deadline_seconds, background=request.background
        ) as decision:
            if not decision.allowed:
                logger.info(
                    "A paper read was refused by the vendor's own ceiling; the rung continues",
                    extra={"retrieval_source": self.kind.value, "paper_id": identifier},
                )
                return ()
            return await self._firecrawl.read_paper(identifier, question, limit=request.wanted)

    def _as_candidate(
        self, passage: PaperPassage, request: SourceRequest
    ) -> ExternalCandidate | None:
        """One returned passage, as something citable.

        **Each passage is its own document**, keyed on the paper identifier *and* the
        passage's own content hash. That is deliberate: `read_paper` returns different
        passages from one paper for different questions, and keying on the paper alone would
        make the second question overwrite the first question's stored text — silently
        invalidating any citation already written against it, which is exactly the failure
        §10.12 exists to prevent.
        """
        text = passage.text.strip()
        if not text:
            return None
        verdict = self._verifier.verify(request.language, title=passage.title, abstract=text)
        if not verdict.verified:
            return None
        digest = f"{passage.paper_id}#{hash(text) & 0xFFFFFFFF:08x}"
        return ExternalCandidate(
            canonical_id=f"firecrawl:{digest}",
            title=passage.title.strip() or passage.paper_id,
            text=text,
            language=request.language,
            kind=DocumentKind.PAPER,
            url=passage.url,
            external_ids={"firecrawl": passage.paper_id},
        )


def _titles(passages: Sequence[PaperPassage]) -> tuple[str, ...]:
    """Distinct paper titles in a result set. Used only by tests and diagnostics."""
    return tuple(dict.fromkeys(passage.title for passage in passages if passage.title))


__all__ = ["MAX_PAPERS_READ", "PaperPassageSource"]
