"""Rung 3 of §10.1.1's hierarchy: the academic source stack (§10.7, §10.7.1, §10.8,
§10.11, §32.40, §32.41).

**One rung, several providers, and the difference matters to the descent.** §10.1.1 ranks
*sources*, and "the academic literature" is one source from a student's point of view even
though reaching it means calling OpenAlex, DOAJ, Crossref, PubMed, arXiv, Springer and
Elicit. Registering seven rungs would make the rung ceiling meaningless — three rungs of
budget would be spent before the personal-material rung was reached — and would put six
`retrieval_events` rows about Eulen's plumbing in front of every question.

**Providers are consulted concurrently, bounded by the rung's share of the descent budget.**
They are independent services with independent latencies, and a serial fan-out would make
the rung as slow as its slowest member on every turn. One provider timing out costs its own
results and nothing else.

**The order of the stages is the order of the guarantees, and it is not rearrangeable:**

1. **Fan out** across every available provider.
2. **Deduplicate** by canonical identifier, because one paper reached through three
   providers is one paper.
3. **Re-verify language** (§10.7.1) — mandatory, because both Arabic upstream flags are
   demonstrably noisy.
4. **Exclude retracted sources** (§32.40) — *before* ranking, because exclusion is not a
   penalty and a retracted paper must not be able to rank at all.
5. **Materialise** into `corpus_chunks`, so a passage can be cited and §10.12 can verify
   against the stored text.
6. **Adjust for credibility** (§10.7) — DOAJ membership, citation count, recency.
7. **Rerank** with the same cross-encoder the internal rungs use, then apply the floor and
   the cut.

Steps 3 and 4 are filters and come first; 6 and 7 are ranking and come last. Doing
credibility as a penalty inside ranking would let a retracted paper rank fourth instead of
not at all, which is precisely what §32.40 refuses.

**Copy and prompts frame this as well-evidenced, never exhaustive** (§10.8). An independent
peer-reviewed replication found Elicit's real-world search sensitivity averaging ~39.5%
against a marketed ~95–97%, and no combination of these seven providers is a complete view
of the literature. Nothing this rung returns implies completeness, and `SourceKind.ACADEMIC`'s
disclosure — "peer-reviewed **or preprint** literature" — is what the model reads.

**Unavailable providers are skipped, not failed** (§10.1.1). An unsigned Elicit contract, an
unset Springer key and an OpenAlex key that has not been provisioned are all the same thing
here: fewer providers answered. The rung reports `empty` when they all answered with nothing
and `error` only when every provider that was consulted failed — because "the literature has
nothing on this" and "we could not reach the literature" are different statements about a
student's coursework (§10.11, §32.44).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from eulen.data.engine import Database
from eulen.knowledge.external.credibility import (
    CredibilitySignals,
    CredibilityStore,
    adjustment,
    excluded,
)
from eulen.knowledge.external.language import LanguageVerifier
from eulen.knowledge.external.materialise import ExternalCandidate, materialise_all
from eulen.knowledge.external.providers import AcademicProvider
from eulen.knowledge.models import CapabilityState
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import Reranker
from eulen.knowledge.sources import SourceKind, SourceOutcome, SourceRequest

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Harvest:
    """What the fan-out produced, and whether anything was actually reached."""

    candidates: tuple[ExternalCandidate, ...]
    consulted: int
    failed: int

    @property
    def all_failed(self) -> bool:
        """Whether every provider that was asked came back with an error.

        The distinction §10.11 turns on. Some providers failing and some returning nothing is
        `empty` — the stack was reached and had nothing. *Every* provider failing is `error`,
        because nothing was learned about whether the material exists.
        """
        return self.consulted > 0 and self.failed == self.consulted


class AcademicSource:
    """§10.1.1's rung 3, over §10.7's provider stack.

    Holds its collaborators for the life of the process and no per-turn state, so one
    instance serves every turn on the replica.
    """

    def __init__(
        self,
        *,
        providers: Sequence[AcademicProvider],
        database: Database,
        reranker: Reranker,
        verifier: LanguageVerifier,
        english_configuration: str,
        arabic_configuration: str,
        candidate_limit: int,
        relevance_floor: float,
    ) -> None:
        self._providers = tuple(providers)
        self._database = database
        self._reranker = reranker
        self._verifier = verifier
        self._english = english_configuration
        self._arabic = arabic_configuration
        self._candidate_limit = candidate_limit
        self._floor = relevance_floor
        self._store = CredibilityStore()

    @property
    def kind(self) -> SourceKind:
        return SourceKind.ACADEMIC

    def available(self) -> bool:
        """Whether any provider in the stack can be called at all (§10.1.1, §32.44).

        Any, not all. §10.7's stack is deliberately several sources so that no one of them is
        load-bearing — an unsigned Elicit contract must not take the rung down when arXiv,
        DOAJ, Crossref and PubMed need no key at all. The rung is unavailable only when
        nothing in it is, which in practice means a deployment that has disabled the lot.
        """
        return any(provider.available() for provider in self._providers)

    async def search(self, request: SourceRequest) -> SourceOutcome:
        """Consult the academic stack within this rung's share of the budget (§10.11)."""
        started = time.monotonic()
        try:
            harvest = await asyncio.wait_for(
                self._harvest(request), timeout=request.deadline_seconds
            )
        except TimeoutError:
            logger.warning(
                "Academic rung timed out; recorded as error rather than empty",
                extra={"retrieval_source": self.kind.value},
            )
            return self._outcome(CapabilityState.ERROR, (), started)
        except Exception:
            logger.warning(
                "Academic rung failed; the descent continues",
                exc_info=True,
                extra={"retrieval_source": self.kind.value},
            )
            return self._outcome(CapabilityState.ERROR, (), started)

        if harvest.all_failed:
            # Every provider that was asked errored. Reporting `empty` here would be a false
            # statement about the literature rather than a vague one (§10.11).
            return self._outcome(CapabilityState.ERROR, (), started)
        if not harvest.candidates:
            return self._outcome(CapabilityState.EMPTY, (), started)

        passages = await self._rank(request, harvest.candidates)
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

    async def _harvest(self, request: SourceRequest) -> _Harvest:
        """Every available provider, concurrently, within the rung's deadline.

        `return_exceptions=True` rather than letting the first failure cancel the gather: a
        provider that is down must cost its own results and not the four that answered, which
        is §10.1.1's tolerance for a missing source applied one level below the hierarchy.
        """
        usable = [provider for provider in self._providers if provider.available()]
        if not usable:
            return _Harvest(candidates=(), consulted=0, failed=0)

        query = request.query if not request.hint else f"{request.query} {request.hint}"
        results = await asyncio.gather(
            *(
                provider.search(
                    query,
                    language=request.language,
                    limit=self._candidate_limit,
                    timeout=request.deadline_seconds,
                )
                for provider in usable
            ),
            return_exceptions=True,
        )

        gathered: list[ExternalCandidate] = []
        failed = 0
        for provider, result in zip(usable, results, strict=True):
            if isinstance(result, BaseException):
                failed += 1
                logger.info(
                    "An academic provider failed; the rung continues without it",
                    extra={"academic_provider": provider.name},
                )
                continue
            gathered.extend(result)
        return _Harvest(
            candidates=self._deduplicate(gathered), consulted=len(usable), failed=failed
        )

    def _deduplicate(
        self, candidates: Sequence[ExternalCandidate]
    ) -> tuple[ExternalCandidate, ...]:
        """One paper reached through three providers is one paper.

        Keyed on `canonical_id`, which is scheme-prefixed — so a DOI found by both Crossref
        and OpenAlex collapses, while an arXiv identifier and a DOI naming the same preprint
        do not. Merging those two would be a guess about identity that no provider made.

        The **longer abstract wins** where two records disagree. Providers truncate
        differently, and §10.12 verifies a quotation against the stored span: the fuller text
        is the one more quotations can be proved against, so keeping it makes verification
        more likely to succeed on a claim that is true.
        """
        best: dict[str, ExternalCandidate] = {}
        for candidate in candidates:
            held = best.get(candidate.canonical_id)
            if held is None or len(candidate.text) > len(held.text):
                if held is not None:
                    # Keep whichever signals each provider supplied. `CredibilityStore.upsert`
                    # merges on write, but a candidate dropped here would never reach it.
                    candidate = replace(candidate, signals=_merge(held.signals, candidate.signals))
                best[candidate.canonical_id] = candidate
            elif candidate.signals is not None:
                best[candidate.canonical_id] = replace(
                    held, signals=_merge(held.signals, candidate.signals)
                )
        return tuple(best.values())

    async def _rank(
        self, request: SourceRequest, candidates: Sequence[ExternalCandidate]
    ) -> tuple[Passage, ...]:
        """Steps 3 through 7 of this module's docstring."""
        now = datetime.now(UTC)

        # §10.7.1: mandatory, and before anything else touches the candidate. A record that
        # fails its own language check is dropped from the result set rather than surfaced,
        # so it is never stored, never ranked and never seen.
        verified = [
            candidate
            for candidate in candidates
            if self._verifier.verify(
                candidate.language, title=candidate.title, abstract=candidate.text
            ).verified
        ]
        if not verified:
            return ()

        async with self._database.session() as session:
            keys = [
                key
                for candidate in verified
                if candidate.signals is not None and (key := candidate.signals.key) is not None
            ]
            known = await self._store.load(session, keys)

            # §32.40: exclusion, not down-ranking, and *before* ranking. A retracted paper
            # must not be able to reach a student at all, so it is removed from the candidate
            # set rather than penalised inside it.
            admissible = [
                candidate
                for candidate in verified
                if not excluded(known.get(_key_of(candidate) or ""))
            ]
            if not admissible:
                return ()

            # In key order, not result order: two turns sharing papers then lock the shared
            # rows in the same sequence, so one waits for the other instead of both waiting
            # on each other. Nothing reads the order back — `records` is re-loaded by key.
            for signals in sorted(
                (candidate.signals for candidate in admissible if candidate.signals is not None),
                key=lambda signals: signals.key or "",
            ):
                await self._store.upsert(session, signals, now=now)
            records = await self._store.load(
                session, [key for candidate in admissible if (key := _key_of(candidate))]
            )

            passages = await materialise_all(
                session,
                admissible,
                disclosure=self.kind.disclosure,
                english_configuration=self._english,
                arabic_configuration=self._arabic,
                now=now,
            )

        if not passages:
            return ()

        # §10.7's credibility adjustment, additive on the same `[0, 1]` scale
        # `ranking.blend` uses so the two stages compose rather than compete.
        by_document = {
            candidate.canonical_id: records.get(_key_of(candidate) or "")
            for candidate in admissible
        }
        adjusted = tuple(
            replace(
                passage,
                score=max(
                    0.0,
                    passage.score
                    + adjustment(
                        by_document.get(_document_key(passage, admissible)), now_year=now.year
                    ),
                ),
            )
            for passage in passages
        )
        ordered = sorted(adjusted, key=lambda passage: (-passage.score, str(passage.chunk_id)))
        reranked = await self._reranker.rerank(request.query, ordered)
        return tuple(reranked[: max(1, request.wanted)])


def _key_of(candidate: ExternalCandidate) -> str | None:
    return candidate.signals.key if candidate.signals is not None else None


def _document_key(passage: Passage, candidates: Sequence[ExternalCandidate]) -> str:
    """Which candidate a materialised passage came from.

    Matched on the document title rather than on an identifier, because `Passage` deliberately
    carries no provider identity — it is what the *model* reads, and §26.3 forbids disclosing
    retrieval internals. The lookup is small (tens of candidates) and only decides a
    credibility boost, so a miss costs a passage its boost rather than its place.
    """
    for candidate in candidates:
        if candidate.title.strip() == passage.document_title:
            return candidate.canonical_id
    return ""


def _merge(
    held: CredibilitySignals | None, incoming: CredibilitySignals | None
) -> CredibilitySignals | None:
    """Two providers' views of one work, combined without either erasing the other.

    Each provider knows different things — OpenAlex has citation counts, DOAJ has membership,
    Crossref has retractions — so a `None` means *this provider did not say* and leaves the
    other's answer standing. `retracted` is `True`-sticky for the reason
    `CredibilityStore.upsert` gives: a provider that does not mention a retraction has not
    withdrawn one.
    """
    if held is None:
        return incoming
    if incoming is None:
        return held
    merged_ids = dict(held.external_ids)
    merged_ids.update(incoming.external_ids)
    return CredibilitySignals(
        doi=held.doi or incoming.doi,
        external_ids=merged_ids,
        in_doaj=held.in_doaj if held.in_doaj is not None else incoming.in_doaj,
        retracted=held.retracted or incoming.retracted,
        citation_count=(
            held.citation_count if held.citation_count is not None else incoming.citation_count
        ),
        year=held.year if held.year is not None else incoming.year,
    )


__all__ = ["AcademicSource"]
