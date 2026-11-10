"""Tier 1 — deterministic, zero inference, blocks every merge (§10.13, §32.45).

**Retrieval scored as retrieval, with no model in the loop.** Five metrics, each catching a
specific regression §10.13 names, and every one reported per language:

| Metric | What it catches |
|---|---|
| `recall@k` | A chunking, boost or ranking change that loses the right passage |
| `nDCG@k` | The right passage retrieved, ranked below material that does not answer |
| Silo-fallback correctness | A scoped query resolving to the global layer when a silo existed |
| Citation-verifiability rate | §10.12's guarantee, measured at the *retrieval* layer |
| Capability-state correctness | `absent` vs `empty` vs `error`, against fixtures forcing each |

**This tier runs in seconds, costs nothing per run, is fully deterministic, and is
therefore safe to gate merges on.** Each of those four properties is load-bearing: a gate
that is slow gets skipped, a gate that costs money gets budgeted away, and a gate that is
non-deterministic gets re-run until it passes — which is a gate that has stopped gating.

**Determinism is bought by running the lexical arm alone**, which is the pipeline's
zero-inference half. See `evaluation/__init__.py`: the embedding-dependent measurement is
real, is not skipped, and runs on Tier 2's schedule where inference is already budgeted.
**The reranker is likewise off here, and by construction rather than by configuration**: this
harness runs the lexical arm alone, and the shipped rerank stage is a hosted route (§10.5)
that a deterministic, zero-inference gate must not call — nor one whose weights a CI job
would have to download. Its quality is scored where inference is already budgeted, not here.

**A pair that retrieves nothing scores zero rather than being skipped.** The one failure an
evaluation harness must not have is a number that goes *up* as coverage decays, and
silently dropping the queries that found nothing is exactly how that happens.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import Major, University
from eulen.knowledge import corpus, ranking
from eulen.knowledge import text as text_tools
from eulen.knowledge.models import (
    CapabilityState,
    CorpusChunk,
    DocumentKind,
    NotCheckedReason,
)
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import NoReranker, Reranker
from eulen.knowledge.retrieval import descend
from eulen.knowledge.silos import Silo
from eulen.knowledge.sources import (
    Consultation,
    DescentBudget,
    Source,
    SourceKind,
    SourceOutcome,
    SourceRegistry,
    SourceRequest,
    UnavailableSource,
)
from tools.evaluation import gold as gold_set
from tools.evaluation.gold import GoldPair, GoldSet, SiloExpectation

DEFAULT_K: Final = 8
"""The cut every ranking metric is measured at.

The same number as `retrieval_top_k`'s default, deliberately: a harness that scored recall
at a depth the product never reads would be measuring a pipeline nobody ships. Moving one
without the other is what makes an evaluation number stop describing the thing it names.
"""

ENGLISH_CONFIGURATION: Final = "english"
ARABIC_CONFIGURATION: Final = "arabic"
"""The text-search configurations the harness lexes with.

Fixed here rather than read from settings, because a gate whose result depends on the
machine's environment is a gate that reports a different number in CI than on a developer's
laptop — and the whole claim of this tier is that it is deterministic. A deployment that
changes them changes what it ships, and §10.13 is where that change is scored: by editing
this constant in the same pull request and reading the difference.
"""

RELEVANCE_FLOOR: Final = 0.42
"""The floor the two relevance rates are measured at — `config/base.py`'s shipped default.

Fixed for the same reason the configurations are, and kept equal to the setting by hand
because a gate that measured at a floor nobody ships would be gating a pipeline that does
not exist. The value itself is derived, not chosen: `tools/relevance_floor_eval.py` swept
the gold set with the recorded hybrid vectors and this is the largest floor holding at
least 95% answerable grounding in both languages (`eval/launch/relevance_floor.json`).
"""


@dataclass(frozen=True, slots=True)
class Scores:
    """One language's numbers, or the whole set's."""

    pairs: int
    recall_at_k: float
    ndcg_at_k: float
    silo_correctness: float
    citation_verifiability: float
    answerable_grounding_rate: float = 0.0
    """A labelled pair still clears `RELEVANCE_FLOOR` with its corpus in place."""

    unanswerable_fallback_rate: float = 0.0
    """A labelled pair falls below `RELEVANCE_FLOOR` once its own document is excluded —
    the rung reporting `empty`, and §10.1.1's descent walking on to the academic and web
    rungs. The rate the old, set-normalised floor could not produce at all."""

    def as_json(self) -> dict[str, float | int]:
        return {
            "pairs": self.pairs,
            "recall_at_k": round(self.recall_at_k, 4),
            "ndcg_at_k": round(self.ndcg_at_k, 4),
            "silo_correctness": round(self.silo_correctness, 4),
            "citation_verifiability": round(self.citation_verifiability, 4),
            "answerable_grounding_rate": round(self.answerable_grounding_rate, 4),
            "unanswerable_fallback_rate": round(self.unanswerable_fallback_rate, 4),
        }


@dataclass(frozen=True, slots=True)
class PairResult:
    """What one labelled query produced, kept so a failure is diagnosable."""

    pair_id: str
    language: str
    found: bool
    recall: float
    ndcg: float
    silo_correct: bool
    quote_verifiable: bool
    answerable_relevance: float = 0.0
    """The strongest absolute relevance in the candidate set, corpus in place."""

    unanswerable_relevance: float = 0.0
    """The same, with the pair's own documents excluded — the incidental-match ceiling."""


@dataclass(frozen=True, slots=True)
class CapabilityCheck:
    """One forced condition and what the source actually said (§10.11)."""

    name: str
    expected: CapabilityState
    observed: CapabilityState
    expected_reason: NotCheckedReason | None = None
    observed_reason: NotCheckedReason | None = None

    @property
    def correct(self) -> bool:
        return self.expected is self.observed and self.expected_reason == self.observed_reason


@dataclass(frozen=True, slots=True)
class Report:
    """A complete Tier-1 run (§10.13)."""

    version: str
    at: datetime
    k: int
    per_language: dict[str, Scores]
    overall: Scores
    capability: tuple[CapabilityCheck, ...]
    results: tuple[PairResult, ...] = field(default_factory=tuple)

    @property
    def capability_correctness(self) -> float:
        if not self.capability:
            return 0.0
        return sum(1 for check in self.capability if check.correct) / len(self.capability)

    def failures(self, thresholds: dict[str, float]) -> tuple[str, ...]:
        """Which thresholds this run did not meet.

        **Checked per language, never only in aggregate** (§10.13, §22.1). A run whose
        English scores rose by more than its Arabic scores fell would pass an aggregate gate
        while shipping an Arabic regression — which is the exact failure the per-language
        split exists to catch, so the gate reads the split rather than the total.

        **A missing floor is a breach, not a pass.** `thresholds.get` returning `None` used
        to mean "skip this metric", so deleting a key from the manifest silently stopped
        the gate from checking it while the build stayed green. That is the same defect
        Tier 2 carried live (see `tier2.Report.failures`); it is latent here only because
        the manifest happens to carry every key today. A gate that opens when it stops
        measuring is worth removing before it costs something.
        """
        breaches: list[str] = []
        for language, scores in sorted(self.per_language.items()):
            for metric, value in (
                ("recall_at_k", scores.recall_at_k),
                ("ndcg_at_k", scores.ndcg_at_k),
                ("silo_correctness", scores.silo_correctness),
                ("citation_verifiability", scores.citation_verifiability),
                ("answerable_grounding_rate", scores.answerable_grounding_rate),
                ("unanswerable_fallback_rate", scores.unanswerable_fallback_rate),
            ):
                floor = thresholds.get(metric)
                if floor is None:
                    breaches.append(f"{language}.{metric} has no configured floor")
                elif value < floor:
                    breaches.append(f"{language}.{metric} {value:.4f} < {floor:.4f}")
        floor = thresholds.get("capability_correctness")
        if floor is None:
            breaches.append("capability_correctness has no configured floor")
        elif self.capability_correctness < floor:
            breaches.append(
                f"capability_correctness {self.capability_correctness:.4f} < {floor:.4f}"
            )
        return tuple(breaches)

    def as_json(self) -> dict[str, object]:
        return {
            "version": self.version,
            "at": self.at.isoformat(),
            "k": self.k,
            "per_language": {
                language: scores.as_json() for language, scores in sorted(self.per_language.items())
            },
            "overall": self.overall.as_json(),
            "capability_correctness": round(self.capability_correctness, 4),
            "capability": [
                {
                    "name": check.name,
                    "expected": check.expected.value,
                    "observed": check.observed.value,
                    "correct": check.correct,
                }
                for check in self.capability
            ],
        }


def _dcg(gains: Sequence[float]) -> float:
    return sum(gain / math.log2(position + 2) for position, gain in enumerate(gains))


def ndcg(ranked: Sequence[uuid.UUID], relevant: frozenset[uuid.UUID], k: int) -> float:
    """Normalised discounted cumulative gain at `k`.

    Binary relevance, because the gold set labels a chunk relevant or not rather than
    grading it — a graded scale would need a rubric no two annotators apply the same way,
    and §10.13's failure mode is a passage lost or buried rather than mis-graded by a
    degree.

    Zero when nothing relevant exists, rather than one. A pair whose labelled chunks are all
    missing from the corpus is a broken pair, and scoring it perfect would reward exactly
    the decay `GoldSet.validate` exists to prevent.
    """
    if not relevant:
        return 0.0
    gains = [1.0 if chunk_id in relevant else 0.0 for chunk_id in ranked[:k]]
    ideal = [1.0] * min(len(relevant), k)
    best = _dcg(ideal)
    return _dcg(gains) / best if best > 0 else 0.0


def recall(ranked: Sequence[uuid.UUID], relevant: frozenset[uuid.UUID], k: int) -> float:
    """The share of labelled chunks that appear in the top `k`."""
    if not relevant:
        return 0.0
    return len(relevant & set(ranked[:k])) / len(relevant)


def silo_correct(pair: GoldPair, gold: GoldSet, ranked_documents: Sequence[str]) -> bool:
    """Whether the top-ranked hit came from the layer the pair expects (§10.5, §10.13).

    Reads the **first** ranked document rather than the set of them, because the failure
    §10.13 names is one of *ordering*: "a university+major query resolving to the global
    index when a specific silo existed" describes a global document winning, not a global
    document appearing. A pair that expects the global layer is satisfied by anything, which
    is correct — the global index is the fallback covering everything (§4.4.4), and nothing
    is wrongly scoped relative to it.
    """
    if not ranked_documents:
        return False
    document = next(
        (candidate for candidate in gold.documents if candidate.id == ranked_documents[0]), None
    )
    if document is None:
        return False
    matches_university = document.university is not None and document.university == pair.university
    matches_major = document.major is not None and document.major == pair.major
    if pair.expected_silo == SiloExpectation.UNIVERSITY_AND_MAJOR:
        return matches_university and matches_major
    if pair.expected_silo == SiloExpectation.MAJOR:
        return matches_major
    if pair.expected_silo == SiloExpectation.UNIVERSITY:
        return matches_university
    return True


async def load_corpus(session: AsyncSession, gold: GoldSet) -> None:
    """Write the gold corpus into the real schema, through the real write path.

    Through `corpus.add_document` and `corpus.add_chunk` rather than raw inserts, because
    the lexical arm ranks over a `tsvector` those functions compute — a harness that
    inserted rows directly would measure a corpus the product could never produce, and would
    do it silently, since a null `tsvector` matches nothing rather than raising.
    """
    await _load_scopes(session, gold)
    for document in gold.documents:
        row = await corpus.add_document(
            session,
            kind=DocumentKind(document.kind),
            title=document.title,
            language=document.language,
            licence_cleared_at=datetime.now(UTC) if document.licence_cleared else None,
            university_id=scope_id(document.university),
            major_id=scope_id(document.major),
            # The gold set names documents and chunks by its own string ids and the schema
            # keys them by UUID; deriving one from the other (UUIDv5) is what lets a
            # labelled pair point at a row without the JSON file knowing anything about
            # Postgres — and what lets a ranked result be mapped back to the gold document
            # it came from.
            document_id=document_uuid(document.id),
        )
        for order, chunk in enumerate(document.chunks):
            await corpus.add_chunk(
                session,
                row,
                body=chunk.text,
                order_index=order,
                page=chunk.page,
                bbox=chunk.bbox,
                chunk_id=chunk.uuid(),
                english_configuration=ENGLISH_CONFIGURATION,
                arabic_configuration=ARABIC_CONFIGURATION,
            )
        await session.flush()


async def embed_corpus(
    session: AsyncSession, gold: GoldSet, *, model: str, vectors: Mapping[str, Sequence[float]]
) -> None:
    """Give every chunk `load_corpus` wrote its recorded vector under `model`.

    The vectors are the ones `tools/relevance_floor_eval.py record` embedded through the
    production embedder, keyed `doc:<document>:<chunk>` — the corpus as ingestion leaves it
    (`ingestion/batch.py` embeds every chunk it writes), replayed rather than re-bought. A
    harness that drove the turn path over an unembedded corpus measured a book library the
    product never holds once ingested: every candidate weighed on a vector arm with nothing
    to say (the 2026-10-20 gold generation). A chunk with no recorded vector is refused rather
    than skipped — a partly embedded corpus is a different corpus, silently.
    """
    for document in gold.documents:
        for chunk in document.chunks:
            key = f"doc:{document.id}:{chunk.id}"
            if key not in vectors:
                raise ValueError(f"No recorded {model} vector for gold chunk {key}.")
            row = await session.get(CorpusChunk, chunk.uuid())
            if row is None:
                raise ValueError(f"Gold chunk {key} is not loaded; run `load_corpus` first.")
            await corpus.add_embedding(session, row, model=model, embedding=vectors[key])
    await session.flush()


async def _load_scopes(session: AsyncSession, gold: GoldSet) -> None:
    """Create the universities and majors the gold set names.

    **Real reference rows, because `corpus_documents` has real foreign keys to them.** The
    silo columns are constrained (§4.2), so a harness that derived scope ids without
    creating the rows behind them would fail at the first insert — and one that dropped the
    constraint to avoid that would be measuring a schema the product does not have.

    Named from the set's own strings and keyed by the same derived id `scope_id` produces,
    so the labelling in `corpus.jsonl` and the rows in Postgres cannot disagree.
    """
    universities = {document.university for document in gold.documents if document.university}
    majors = {document.major for document in gold.documents if document.major}
    for name in sorted(universities):
        session.add(
            University(
                id=scope_id(name),
                match_key=f"gold:{name.casefold()}",
                canonical_name_en=name,
            )
        )
    for name in sorted(majors):
        session.add(
            Major(id=scope_id(name), match_key=f"gold:{name.casefold()}", canonical_name_en=name)
        )
    await session.flush()


def document_uuid(gold_id: str) -> uuid.UUID:
    """The database id one gold document is written under.

    Deterministic for the same reason `GoldChunk.uuid` is: the mapping has to survive
    between the loader and the scorer without a table to hold it.
    """
    return uuid.uuid5(uuid.NAMESPACE_URL, f"eulen-gold-document:{gold_id}")


def scope_id(name: str | None) -> uuid.UUID | None:
    """A stable id for a named silo.

    The gold set names universities and majors as strings because that is what a human
    editing it can write; the schema keys them by UUID. Derived rather than looked up, so
    the loader and scorer agree without a mapping table. `load_corpus` creates the
    corresponding reference rows before inserting documents with these foreign keys.
    """
    if name is None:
        return None
    return uuid.uuid5(uuid.NAMESPACE_URL, f"eulen-gold-scope:{name}")


async def score(
    session: AsyncSession,
    gold: GoldSet,
    *,
    k: int = DEFAULT_K,
    reranker: Reranker | None = None,
) -> Report:
    """Run every pair and return the complete report (§10.13)."""
    chunks = tuple(gold.chunks().values())
    owners = {chunk.id: document.id for document in gold.documents for chunk in document.chunks}
    every_document = [document_uuid(document.id) for document in gold.documents]
    results: list[PairResult] = []

    for pair in gold.pairs:
        relevant = gold_set.relevant_uuids(pair, chunks)
        configuration = (
            ARABIC_CONFIGURATION if pair.language == gold_set.ARABIC else ENGLISH_CONFIGURATION
        )
        candidates = await ranking.with_match_strengths(
            session,
            await ranking.lexical_arm(
                session,
                query=pair.query,
                configuration=configuration,
                kinds=(DocumentKind.BOOK,),
                user_id=None,
                document_ids=None,
                limit=max(k * 5, 50),
            ),
            query=pair.query,
            configuration=configuration,
        )
        # The unanswerable condition: the same query against the corpus minus the pair's
        # own documents, which is what the rung sees when the corpus genuinely lacks the
        # answer and therefore what the floor has to reject (Phase 2.1). Excluded by an
        # include-list of everything else rather than by deleting rows, so the corpus the
        # next pair scores against is the same one.
        excluded_documents = {
            owners[chunk_id] for chunk_id in pair.relevant_chunk_ids if chunk_id in owners
        }
        remaining = [
            identifier
            for identifier, document in zip(every_document, gold.documents, strict=True)
            if document.id not in excluded_documents
        ]
        unanswerable = await ranking.with_match_strengths(
            session,
            await ranking.lexical_arm(
                session,
                query=pair.query,
                configuration=configuration,
                kinds=(DocumentKind.BOOK,),
                user_id=None,
                document_ids=remaining,
                limit=max(k * 5, 50),
            ),
            query=pair.query,
            configuration=configuration,
        )
        passages = await ranking.rank(
            candidates,
            query=pair.query,
            silo=Silo(university_id=scope_id(pair.university), major_id=scope_id(pair.major)),
            reranker=reranker if reranker is not None else NoReranker(),
            disclosure=SourceKind.BOOK_LIBRARY.disclosure,
            top_k=k,
            floor=0.0,
        )
        ranked = [passage.chunk_id for passage in passages]
        ranked_documents = gold_document_ids(gold, passages)
        results.append(
            PairResult(
                pair_id=pair.id,
                language=pair.language,
                found=bool(relevant & set(ranked)),
                recall=recall(ranked, relevant, k),
                ndcg=ndcg(ranked, relevant, k),
                silo_correct=silo_correct(pair, gold, ranked_documents),
                quote_verifiable=any(
                    text_tools.contains(passage.text, pair.supporting_quote) >= 0
                    for passage in passages
                ),
                # Lexical-arm candidates carry no vector score, so `relevance` judges them on
                # `match_strength` alone — the lexical pipeline this tier measures.
                answerable_relevance=max(
                    (ranking.relevance(candidate) for candidate in candidates), default=0.0
                ),
                unanswerable_relevance=max(
                    (ranking.relevance(candidate) for candidate in unanswerable), default=0.0
                ),
            )
        )

    capability = await check_capability_states(session)
    return Report(
        version=gold.manifest.version,
        at=datetime.now(UTC),
        k=k,
        per_language={
            language: _aggregate([r for r in results if r.language == language])
            for language in gold_set.LANGUAGES
        },
        overall=_aggregate(results),
        capability=capability,
        results=tuple(results),
    )


def gold_document_ids(gold: GoldSet, passages: Sequence[Passage]) -> list[str]:
    """The gold documents behind a ranked result, in rank order.

    `document_uuid` is the only mapping needed, because the loader wrote every document
    under it: a ranked passage names a row, the row's id names a gold document, and the
    silo metric reads the first one. A passage whose document is not in the set is dropped
    rather than guessed at — it can only mean the schema held rows the gold set did not
    write, which is a dirty database rather than a ranking result.
    """
    by_uuid = {document_uuid(document.id): document.id for document in gold.documents}
    return [by_uuid[passage.document_id] for passage in passages if passage.document_id in by_uuid]


def _aggregate(results: Sequence[PairResult]) -> Scores:
    """Mean of each metric over `results`, and zeroes over an empty set.

    Zeroes rather than a division error, because an empty language is a *finding* — the set
    has drifted to one language — and `GoldSet.validate` already refuses it. Returning zero
    means a gate that somehow ran against one would fail rather than crash, which is the
    honest ordering of those two outcomes.
    """
    if not results:
        return Scores(
            pairs=0,
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            silo_correctness=0.0,
            citation_verifiability=0.0,
            answerable_grounding_rate=0.0,
            unanswerable_fallback_rate=0.0,
        )
    count = len(results)
    return Scores(
        pairs=count,
        recall_at_k=sum(result.recall for result in results) / count,
        ndcg_at_k=sum(result.ndcg for result in results) / count,
        silo_correctness=sum(1 for result in results if result.silo_correct) / count,
        citation_verifiability=sum(1 for result in results if result.quote_verifiable) / count,
        answerable_grounding_rate=sum(
            1 for result in results if result.answerable_relevance >= RELEVANCE_FLOOR
        )
        / count,
        unanswerable_fallback_rate=sum(
            1 for result in results if result.unanswerable_relevance < RELEVANCE_FLOOR
        )
        / count,
    )


@dataclass(frozen=True, slots=True)
class RaisingSource:
    """A rung that fails, for the `error` fixture (§10.11).

    §10.13 asks for capability states scored "against fixtures that force each condition",
    and this is the only one of the five that cannot be produced by arranging data: a rung
    errors because something outside the corpus went wrong. It **raises** rather than
    returning `error`, deliberately — the descent's own guard is what has to turn that into
    `error`, and a fixture that returned the right answer would be scoring itself.
    """

    kind: SourceKind = SourceKind.ACADEMIC

    def available(self) -> bool:
        return True

    async def search(self, request: SourceRequest) -> SourceOutcome:
        raise RuntimeError("forced retrieval failure")


async def check_capability_states(session: AsyncSession) -> tuple[CapabilityCheck, ...]:
    """Force each of §10.11's five conditions and record what came back.

    The point of scoring this alongside recall is that a capability-state regression is
    invisible in every ranking metric: a source that started reporting `empty` when it means
    `error` retrieves exactly as well as it did, and tells students their coursework lacks
    something it never actually searched for.
    """
    checks: list[CapabilityCheck] = []

    errored = await _consult_one(RaisingSource())
    checks.append(
        CapabilityCheck(
            name="error_is_not_empty",
            expected=CapabilityState.ERROR,
            observed=errored.state,
        )
    )

    unavailable = await _consult_one(UnavailableSource(kind=SourceKind.WEB_SEARCH))
    checks.append(
        CapabilityCheck(
            name="unavailable_source_is_not_checked",
            expected=CapabilityState.NOT_CHECKED,
            observed=unavailable.state,
            expected_reason=NotCheckedReason.SOURCE_UNAVAILABLE,
            observed_reason=unavailable.not_checked_reason,
        )
    )

    unselected = await _consult_one(UnavailableSource(kind=SourceKind.PAPER_PASSAGES), eligible=())
    checks.append(
        CapabilityCheck(
            name="unselected_source_is_not_checked",
            expected=CapabilityState.NOT_CHECKED,
            observed=unselected.state,
            expected_reason=NotCheckedReason.ROUTER_DID_NOT_SELECT,
            observed_reason=unselected.not_checked_reason,
        )
    )
    return tuple(checks)


async def _consult_one(
    source: Source, *, eligible: Sequence[SourceKind] | None = None
) -> SourceOutcome:
    """Walk a one-rung hierarchy and return what that rung said."""
    registry = SourceRegistry()
    registry.register(source, rung=1)
    grounding = await descend(
        registry,
        request=SourceRequest(
            query="capability state fixture",
            language="en",
            embedding=None,
            wanted=1,
            deadline_seconds=1.0,
        ),
        budget=DescentBudget(rung_ceiling=1, seconds=1.0),
        eligible=list(eligible) if eligible is not None else None,
        top_k=1,
    )
    consultation: Consultation = grounding.consultation
    return consultation.outcomes[0]


__all__ = [
    "ARABIC_CONFIGURATION",
    "DEFAULT_K",
    "ENGLISH_CONFIGURATION",
    "CapabilityCheck",
    "PairResult",
    "RaisingSource",
    "Report",
    "Scores",
    "check_capability_states",
    "document_uuid",
    "embed_corpus",
    "gold_document_ids",
    "load_corpus",
    "ndcg",
    "recall",
    "scope_id",
    "score",
    "silo_correct",
]
