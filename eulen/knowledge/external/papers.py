"""Rung 4 of §10.1.1's hierarchy: Firecrawl's research paper index (§10.9, §10.11,
§33.1 item 6).

**Two calls, and they answer different questions.** `search_papers` is semantic search over
roughly 43 million abstracts and returns abstract-level records — title, abstract, a
scheme-prefixed identity — for every hit. `read_paper` reads *inside* one specific paper for
passages that answer a specific question. §6.2's "the passage, not just a title" promise is
what `read_paper` was adopted for, and that promise still holds; what changed on
2026-09-18 is that a paper `search_papers` found and `read_paper` did not yield a passage
for is no longer treated as a paper this rung learned nothing from.

**§33.1 item 6 measured what the original design assumed: `read_paper` finds a passage for
roughly one paper in five (75 of 396 papers read).** The rung's only stored evidence was
passages, so four papers in five that `search_papers` had already found — abstract,
identity and all — were read at real cost and then discarded, and the rung reported `empty`
on turns where the index plainly had not been empty. **Both calls now contribute their own
kind of evidence, and neither is a prerequisite for the other:**

- Every `search_papers` hit with a non-empty abstract becomes an abstract-level candidate,
  identified the same way §10.7's stack identifies a paper — DOI first, then whichever
  other scheme it carries — so a paper Firecrawl and, say, OpenAlex both name by its DOI in
  one turn is one paper, not two. §32.40's retraction exclusion and §10.7's credibility
  adjustment apply to it by whichever identifier it carries (`candidate_ranking.py`). A paper
  with no resolvable external identifier still becomes evidence, keyed on Firecrawl's own
  paper id; it simply cannot be cross-referenced or retraction-checked, which is the honest
  limit of what an unidentified record supports.
- The top few hits — `MAX_PAPERS_READ`, still bounded because `read_paper` is the expensive
  per-paper call — are additionally read. Where a passage is found, it becomes its *own*
  citable unit, separate from the paper's abstract candidate: an abstract and a body excerpt
  are different evidence about the same paper, and §10.8's generalised rule — never imply
  full-text access that was not actually retrieved — is what keeps them labelled
  differently in front of the model (`ABSTRACT_DISCLOSURE` against
  `SourceKind.PAPER_PASSAGES.disclosure`) rather than merged into one.
- A `read_paper` failure — timeout, a vendor refusal, a malformed response — costs that one
  paper's passage-level enrichment and nothing else. Its abstract-level candidate, already
  built from `search_papers`, is untouched.

**The student's language does not constrain what this index is asked or what it returns**
(C4). The index is English-native and holds no Arabic coverage (§10.9), and that is not a reason
to skip an Arabic question: the question is asked in the English representation the router
supplied (`SourceRequest.translated_terms`) and English papers ground the answer, which is then
written in the student's language. Where no English representation exists — the router was
unavailable, or found no concepts — the raw question is asked, as it always was. What comes back is
kept whatever its language: `candidate_ranking.rank` labels each paper it writes with the language
its own text is written in (§10.7.1) and drops nothing for the difference, exactly as rung 3 does.
`absent` is for a scope that structurally cannot exist for this request (no silo for this
university, no personal material at all).

**Unconfigured is an unavailable rung** (§32.44). Without a Firecrawl key this reports
`not_checked` with `source_unavailable`, the descent continues, and nothing else in the
system changes. A pacing refusal on the initial `search_papers` call is the same
`not_checked`/`rate_limited` state rung 3 reports when every provider was paced out — Eulen
chose not to look, which is not the same fact as the index having nothing.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import replace
from typing import Final

from eulen.accounts.credits import CreditService
from eulen.data.engine import Database
from eulen.knowledge.charging import charger
from eulen.knowledge.external import candidate_ranking
from eulen.knowledge.external.credibility import CredibilitySignals, CredibilityStore
from eulen.knowledge.external.firecrawl import NAME as FIRECRAWL
from eulen.knowledge.external.firecrawl import (
    FirecrawlClient,
    PaperPassage,
    PaperRead,
    PaperSearchHit,
)
from eulen.knowledge.external.language import LanguageResolver
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.pacing import ProviderPacer
from eulen.knowledge.external.preprint_resolution import PreprintResolver
from eulen.knowledge.external.providers import ProviderError
from eulen.knowledge.models import CapabilityState, DocumentKind, NotCheckedReason
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import Reranker
from eulen.knowledge.sources import SourceKind, SourceOutcome, SourceRequest, elapsed_ms

logger = logging.getLogger(__name__)

MAX_PAPERS_READ: Final = 4
"""How many of the papers `search_papers` found are additionally read for passages.

`read_paper` is a per-paper call, so this multiplies directly: reading twenty candidates
would spend twenty round trips inside one rung's share of the descent budget (§10.1.1) for
enrichment most of them (§33.1 item 6 measured four in five) will not yield. It no longer
bounds how many papers this rung can return evidence for at all — `candidate_limit` does
that, and every paper it discovers keeps its abstract-level candidate whether or not it is
one of these four.
"""

VENDOR_SHARE: Final = 0.75
"""The share of the rung's budget its calls to Firecrawl may take, the search and the reads
together.

The rest is for ranking what they found. A paper not read by then is left at its abstract."""

ABSTRACT_DISCLOSURE: Final = "the abstract of an academic paper"
"""§22.4's disclosure for a `search_papers` hit that was not additionally read into a
passage, or was but yielded none.

Deliberately distinct from `SourceKind.PAPER_PASSAGES.disclosure` ("a passage from an
academic paper"), which stays reserved for genuine `read_paper` excerpts. Presenting an
abstract as if it were a body passage is exactly the over-claim §10.8's rule exists to rule
out — a student reading "[3] a passage from an academic paper" should be reading a
sentence the paper's body actually contains, not its abstract standing in for one.
"""


class PaperPassageSource:
    """§10.1.1's rung 4, over Firecrawl's research index (§10.9)."""

    def __init__(
        self,
        *,
        firecrawl: FirecrawlClient,
        pacer: ProviderPacer,
        database: Database,
        metering: CreditService,
        reranker: Reranker,
        resolver: LanguageResolver,
        english_configuration: str,
        arabic_configuration: str,
        candidate_limit: int,
        disabled: frozenset[str] = frozenset(),
        rerank_ceiling: int = 0,
        preprints: PreprintResolver | None = None,
    ) -> None:
        self._firecrawl = firecrawl
        self._pacer = pacer
        self._database = database
        # For the reranker's charge: Firecrawl's research index bills nothing (`_consult`).
        self._credits = metering
        self._reranker = reranker
        self._resolver = resolver
        self._preprints = preprints
        self._english = english_configuration
        self._arabic = arabic_configuration
        self._candidate_limit = candidate_limit
        self._disabled = disabled
        self._rerank_ceiling = rerank_ceiling
        self._store = CredibilityStore()

    @property
    def kind(self) -> SourceKind:
        return SourceKind.PAPER_PASSAGES

    def available(self) -> bool:
        """Configured, and not disabled by an operator (§32.44)."""
        return self._firecrawl.is_configured and FIRECRAWL not in self._disabled

    async def search(self, request: SourceRequest) -> SourceOutcome:
        """Discover candidate papers, enrich the best few, and rank what survived
        (§10.11).

        Shaped like `AcademicSource.search`, deliberately: the vendor gets its own bound
        (`VENDOR_SHARE`), ranking gets whatever is left, and what cannot be finished in it is
        given up in the order `candidate_ranking` states: the label, the rerank, and only then
        the papers.
        """
        started = time.monotonic()
        try:
            candidates = await asyncio.wait_for(
                self._consult(request), timeout=request.deadline_seconds
            )
        except _PacedOutError:
            return self._outcome(
                CapabilityState.NOT_CHECKED,
                (),
                started,
                reason=NotCheckedReason.RATE_LIMITED,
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

        if not candidates:
            return self._outcome(CapabilityState.EMPTY, (), started)

        remaining = request.deadline_seconds - (time.monotonic() - started)
        if remaining <= 0:
            logger.warning(
                "The paper-passage discovery used the rung's whole budget; nothing was ranked",
                extra={"retrieval_source": self.kind.value},
            )
            return self._outcome(CapabilityState.ERROR, (), started)
        try:
            passages = await asyncio.wait_for(
                candidate_ranking.rank(
                    database=self._database,
                    store=self._store,
                    reranker=self._reranker,
                    resolver=self._resolver,
                    candidates=candidates,
                    query=request.query,
                    wanted=request.wanted,
                    met=request.papers,
                    saved_by=request.library_of,
                    disclosure=SourceKind.PAPER_PASSAGES.disclosure,
                    english_configuration=self._english,
                    arabic_configuration=self._arabic,
                    rerank_ceiling=self._rerank_ceiling,
                    charge=charger(self._credits, request),
                    preprints=self._preprints,
                    deadline=time.monotonic() + remaining,
                ),
                timeout=remaining,
            )
        except TimeoutError:
            logger.warning(
                "Paper-passage ranking did not finish inside the rung's budget; recorded "
                "as error rather than empty",
                extra={"retrieval_source": self.kind.value},
            )
            return self._outcome(CapabilityState.ERROR, (), started)

        if not passages:
            return self._outcome(CapabilityState.EMPTY, (), started)
        return self._outcome(CapabilityState.OK, passages, started)

    def _outcome(
        self,
        state: CapabilityState,
        passages: tuple[Passage, ...],
        started: float,
        *,
        reason: NotCheckedReason | None = None,
    ) -> SourceOutcome:
        return SourceOutcome(
            source=self.kind,
            rung=0,
            state=state,
            passages=passages,
            not_checked_reason=reason,
            latency_ms=elapsed_ms(started, time.monotonic()),
        )

    async def _consult(self, request: SourceRequest) -> tuple[ExternalCandidate, ...]:
        """Every candidate this rung can offer for ranking: one abstract per paper
        `search_papers` found with something quotable, plus one passage per excerpt
        `read_paper` found inside the top few of them.
        """
        until = time.monotonic() + request.deadline_seconds * VENDOR_SHARE
        asked = _asked(request)
        question = " ".join(
            part for part in ((request.hint or "").strip() or asked, request.about) if part
        )
        async with self._pacer.reserve(
            FIRECRAWL,
            timeout_seconds=request.deadline_seconds,
            background=request.background,
            unanswered=request.unanswered,
        ) as decision:
            if not decision.allowed:
                logger.info(
                    "The paper-passage vendor is at its own ceiling; the rung was not asked",
                    extra={"retrieval_source": self.kind.value, "provider_vendor": FIRECRAWL},
                )
                raise _PacedOutError
            try:
                hits = await asyncio.wait_for(
                    self._firecrawl.search_papers(asked, limit=self._candidate_limit),
                    timeout=until - time.monotonic(),
                )
            except TimeoutError as error:
                # As the type the gate counts, so an index that stops answering is left alone.
                raise ProviderError(FIRECRAWL, type(error).__name__) from error
        # Nothing to charge: Firecrawl's research index bills no credits for either call
        # (`eval/launch/price_catalog_evidence.json`); the invoice reconciliation is what
        # would notice if it started to (`tools.reconcile_invoice --vendor`).
        if not hits:
            return ()

        # Firecrawl's own relevance ranking decides which hits are worth `read_paper`'s
        # extra round trip — explicit rather than trusted, because nothing in the response
        # contract promises the results already arrived in score order.
        ranked = sorted(hits, key=lambda hit: hit.score, reverse=True)

        by_paper: dict[str, ExternalCandidate] = {}
        signals_by_paper: dict[str, CredibilitySignals] = {}
        for hit in ranked:
            signals = _signals(hit.doi, hit.external_ids, paper_id=hit.paper_id)
            signals_by_paper[hit.paper_id] = signals
            candidate = _abstract_candidate(hit, signals, request)
            if candidate is not None:
                by_paper[hit.paper_id] = candidate

        to_read = ranked[:MAX_PAPERS_READ]
        reads: dict[str, PaperRead] = {}
        slots = asyncio.Semaphore(self._pacer.policy(FIRECRAWL).max_in_flight or MAX_PAPERS_READ)

        async def read_one(paper_id: str) -> None:
            # In turn for the vendor's slots, which the gate refuses rather than queues for.
            async with slots:
                reads[paper_id] = await self._paced_read(paper_id, question, request)

        with suppress(TimeoutError):
            async with asyncio.timeout(until - time.monotonic()):
                await asyncio.gather(
                    *(read_one(hit.paper_id) for hit in to_read), return_exceptions=True
                )

        passage_candidates: list[ExternalCandidate] = []
        for hit in to_read:
            read = reads.get(hit.paper_id)
            if read is None:
                logger.info(
                    "A paper could not be read; its abstract-level evidence, if any, stands",
                    extra={"retrieval_source": self.kind.value, "paper_id": hit.paper_id},
                )
                continue
            signals = signals_by_paper[hit.paper_id]

            # `read_paper`'s own record can date a paper `search_papers`' lighter one did
            # not. Applied to the working `signals` before anything below reads it, so both
            # the abstract candidate and every passage candidate built from this same
            # paper in this same pass see the same, fullest-available credibility record —
            # never two candidates for one paper disagreeing about its own year.
            if read.paper is not None and read.paper.year is not None and signals.year is None:
                signals = replace(signals, year=read.paper.year)
                signals_by_paper[hit.paper_id] = signals
                if hit.paper_id in by_paper:
                    by_paper[hit.paper_id] = replace(by_paper[hit.paper_id], signals=signals)

            if (
                read.paper is not None
                and hit.paper_id not in by_paper
                and read.paper.abstract.strip()
            ):
                # `search_papers` gave an empty abstract for this hit; `read_paper`'s own
                # copy of the paper's record did not. The paper is real evidence either
                # way, so it is not dropped for which of the two calls carried the text.
                rebuilt = _abstract_candidate(
                    replace(hit, abstract=read.paper.abstract, title=hit.title or read.paper.title),
                    signals,
                    request,
                )
                if rebuilt is not None:
                    by_paper[hit.paper_id] = rebuilt

            for passage in read.passages:
                candidate = self._passage_candidate(passage, signals, request, score=hit.score)
                if candidate is not None:
                    passage_candidates.append(candidate)

        # Defensive, not expected: nothing observed against the live endpoint has returned
        # the same paper or the same passage twice in one response, but a rung that trusted
        # that rather than enforcing it would be one vendor quirk away from showing a
        # student the same citation under two numbers (§10.1.1's no-duplicate-evidence
        # principle, applied within a single rung's own output).
        combined: dict[str, ExternalCandidate] = {}
        for candidate in (*by_paper.values(), *passage_candidates):
            combined[candidate.canonical_id] = candidate
        return tuple(combined.values())

    async def _paced_read(self, paper_id: str, question: str, request: SourceRequest) -> PaperRead:
        """One `read_paper`, through §32.73's gate.

        A refusal costs that paper's enrichment and not the rung — its abstract-level
        candidate, already built from `search_papers`, is unaffected. `PaperRead(paper=None,
        passages=())` reads as "nothing gained from reading", which is exactly what a
        refusal is.
        """
        async with self._pacer.reserve(
            FIRECRAWL,
            timeout_seconds=request.deadline_seconds,
            background=request.background,
            unanswered=request.unanswered,
        ) as decision:
            if not decision.allowed:
                logger.info(
                    "A paper read was refused by the vendor's own ceiling; its abstract "
                    "still stands",
                    extra={"retrieval_source": self.kind.value, "paper_id": paper_id},
                )
                return PaperRead(paper=None, passages=())
            read = await self._firecrawl.read_paper(paper_id, question, limit=request.wanted)
        return read

    def _passage_candidate(
        self,
        passage: PaperPassage,
        signals: CredibilitySignals,
        request: SourceRequest,
        *,
        score: float,
    ) -> ExternalCandidate | None:
        """One passage `read_paper` found, as something citable in its own right.

        **The paper's own relevance score travels with the passage.** `read_paper` answers one
        question inside one paper, so the score `search_papers` gave that paper is the only
        relevance figure the vendor offers for its passages; carrying it keeps them beside the
        paper's abstract in the rung's pre-rerank order instead of dropping them into the
        chunk-id order the old `0.0` default produced. It is one vendor's own number and is
        never combined with another source's — `candidate_ranking.rank` orders candidates
        within a rung's own spine — so it cannot lift Firecrawl's evidence over another
        source's for a reason unrelated to relevance.

        **Each passage is its own document**, keyed on the paper identifier *and* the
        passage's own content hash. That is deliberate: `read_paper` returns different
        passages from one paper for different questions, and keying on the paper alone
        would make the second question overwrite the first question's stored text —
        silently invalidating any citation already written against it, which is exactly the
        failure §10.12 exists to prevent.

        `signals` is the *paper's* credibility record, not derived from the passage — a
        retracted paper's body text must not ground an answer any more than its abstract
        may, and `candidate_ranking.rank` reads `signals.key` for that check independently
        of `canonical_id`, which is what makes this correct without this candidate's own
        identity needing to be the paper's DOI.
        """
        text = passage.text.strip()
        if not text:
            return None
        language = self._resolver.resolve(
            request.language, title=passage.title, abstract=text
        ).language
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        return ExternalCandidate(
            canonical_id=f"{FIRECRAWL}:{passage.paper_id}#{digest}",
            title=passage.title.strip() or passage.paper_id,
            text=text,
            language=language,
            kind=DocumentKind.PAPER,
            url=passage.url or _locator(signals),
            signals=signals,
            score=score,
            external_ids={FIRECRAWL: passage.paper_id},
            disclosure=SourceKind.PAPER_PASSAGES.disclosure,
        )


def _asked(request: SourceRequest) -> str:
    """What this index is asked: the English representation where there is one, else the question.

    The index is English-native, so a question in another language is asked as the concept terms
    the router already derived in English (`translated_terms`, phrases first). A question already
    in English is asked as written, and so is any question the router supplied nothing for.
    """
    return request.in_english or request.query


class _PacedOutError(Exception):
    """§32.73's gate refused the initial `search_papers` call.

    Raised rather than returning an empty candidate tuple so `search` can tell "the vendor
    was not asked" apart from "the vendor was asked and had nothing" — `not_checked` versus
    `empty`, exactly the distinction `AcademicSource.search` already draws for its own
    provider fan-out via `_Harvest.nothing_asked`. A single provider has no harvest to
    inspect, so the same fact travels as a raise instead.
    """


def _signals(
    doi: str, external_ids: Mapping[str, str], *, paper_id: str, year: int | None = None
) -> CredibilitySignals:
    """One paper's credibility identity, from whatever `search_papers`/`read_paper` gave.

    Firecrawl's own paper id always joins `external_ids`, exactly as every rung-3 provider
    adds its own identifier alongside a DOI (§10.7) — harmless beside a public identifier,
    since `CredibilitySignals.key` always prefers one, and the only identity a paper with no
    external scheme at all can be looked up or stored under.
    """
    merged = dict(external_ids)
    merged.setdefault(FIRECRAWL, paper_id)
    return CredibilitySignals(doi=doi or None, external_ids=merged, year=year)


def _locator(signals: CredibilitySignals) -> str:
    """A resolvable URL built from whichever identifier this paper carries.

    **Firecrawl's research index returns no URL for a paper at all** (§33.1 item 6) — every
    other field a student could click through to the source from is absent. A DOI, a PMID
    and a PMCID each resolve through their registry's own stable address, and an arXiv id is
    a DOI (`CredibilitySignals`); a paper identified only by Firecrawl's internal id has
    nothing this function can resolve, and returns the empty string rather than a guess.
    """
    if signals.doi:
        return f"https://doi.org/{signals.doi}"
    pmid = signals.external_ids.get("pmid")
    if pmid:
        return f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
    pmcid = signals.external_ids.get("pmcid")
    if pmcid:
        return f"https://www.ncbi.nlm.nih.gov/pmc/articles/PMC{pmcid}/"
    return ""


def _abstract_candidate(
    hit: PaperSearchHit, signals: CredibilitySignals, request: SourceRequest
) -> ExternalCandidate | None:
    """One `search_papers` hit, as abstract-level evidence (§10.9, §33.1 item 6).

    Returns `None` for a hit with nothing quotable, the same rule OpenAlex's own candidate
    builder applies: a record with no span grounds nothing, so it is dropped here rather
    than materialised as an empty document later.

    `canonical_id` is `signals.key` — never a second, independent identity — so a paper
    Firecrawl names by the DOI another rung already surfaced it under is the same document,
    not two. The one case `signals.key` cannot resolve is a paper with no doi and no external
    scheme at all, which cannot happen here: `_signals` always adds Firecrawl's own paper id,
    so a key always exists.

    `hit.score` is carried as the candidate's relevance score. It is the vendor's own ranking
    for this hit, and before the shared ranking stage it is the only relevance signal this
    rung's candidates have — discarding it left their pre-rerank order to a chunk id.
    """
    text = hit.abstract.strip()
    if not text:
        return None
    canonical_id = signals.key
    if canonical_id is None:  # pragma: no cover — `_signals` always supplies one
        return None
    return ExternalCandidate(
        canonical_id=canonical_id,
        title=hit.title.strip() or hit.paper_id,
        text=text,
        language=request.language,
        kind=DocumentKind.PAPER,
        url=_locator(signals),
        signals=signals,
        score=hit.score,
        external_ids=dict(signals.external_ids),
        disclosure=ABSTRACT_DISCLOSURE,
    )


__all__ = ["ABSTRACT_DISCLOSURE", "MAX_PAPERS_READ", "PaperPassageSource"]
