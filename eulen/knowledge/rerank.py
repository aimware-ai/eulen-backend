"""The cross-encoder rerank stage, behind one protocol (§10.5, §18.9 Group C, §32.44).

**A deliberate "better results at fewer tokens" move** (§10.5). The rerank costs CPU
milliseconds and removes passages that would otherwise consume context budget without
earning it — it is one of the few stages in this backend that makes an answer both better
and cheaper, which is why §10.5 places it after every cheap signal rather than instead of
one.

**Reranking is CPU, not tokens** (§18.9 Group C). It reaches no provider, spends no
credits, and is platform-borne — so it takes no `purpose`, opens no reservation, and does
not pass through §20.2's admission. The register carries it as a real cost that is not a
token cost, which is exactly what it is.

**The model is configuration, and its absence is a state rather than a failure** (§32.44).
`retrieval_reranker_model` unset means the stage does not run and the turn records that it
did not: the hybrid arms and the silo boost still rank, so an unconfigured reranker
degrades ordering rather than removing grounding. That is the same "configuration is not
availability" honesty the provider client, the embedding model and every retrieval source
already follow — and it is what lets the suite, a fresh checkout and a deployment that has
not yet downloaded a cross-encoder all run the whole pipeline.

**Loaded once, lazily, and never on the request path more than once.** `rerankers` resolves
a model at construction, which for a transformer backend means loading weights. Building
one per turn would put a model load inside a student's question; building one at import
would make every process that merely imports this module — a migration, a CLI, the test
collector — pay for a download it will not use.

**The call runs off the event loop.** `rerankers` is synchronous and CPU-bound; awaiting it
inline would block the loop serving every other request in the process for the length of a
cross-encoder pass over fifty candidates, which on the busiest path in the product is the
difference between a bounded stage and a stall.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol

from eulen.knowledge.passages import Passage

logger = logging.getLogger(__name__)


class Reranker(Protocol):
    """What the ranking pipeline asks for at §10.5's fourth stage.

    Narrow on purpose: a reranker is asked to *reorder* candidates for a query, and
    everything about how it does that is its own concern. That is what lets the absent
    case be an ordinary implementation rather than a branch in the caller.
    """

    @property
    def is_configured(self) -> bool:
        """Whether this deployment has a cross-encoder at all. No I/O."""
        ...

    async def rerank(self, query: str, passages: Sequence[Passage]) -> tuple[Passage, ...]:
        """`passages`, reordered most relevant first."""
        ...


@dataclass(frozen=True, slots=True)
class NoReranker:
    """The stage, when no cross-encoder is configured (§32.44).

    Returns the candidates untouched rather than raising or returning nothing. §10.5's
    pipeline is five stages and this is one of them: the four in front of it — lexical,
    vector, silo boost, credibility — have already produced a real ordering, and a stage
    that refused would discard four stages' work over a model that is not installed.
    """

    @property
    def is_configured(self) -> bool:
        return False

    async def rerank(self, query: str, passages: Sequence[Passage]) -> tuple[Passage, ...]:
        return tuple(passages)


class CrossEncoderReranker:
    """§10.5's rerank stage, through `rerankers`.

    One instance per process, holding the loaded model. The library is addressed through
    its own facade rather than a specific backend so the model identifier stays
    configuration (§30.3) — a change from one cross-encoder to another is a variable, not
    a dependency swap.
    """

    def __init__(self, model: str, *, model_type: str | None = None) -> None:
        self._model = model
        self._model_type = model_type
        self._ranker: Any | None = None
        self._unavailable = False

    @property
    def is_configured(self) -> bool:
        return True

    def _load(self) -> Any | None:
        """The loaded cross-encoder, or `None` where it cannot be had.

        **A model that will not load disables the stage permanently rather than being
        retried per turn.** A missing backend extra or an unreachable weights host does not
        become reachable between two turns of one process, and retrying would put a failed
        download in front of every grounded question for the life of the deployment. The
        failure is logged once; ordering degrades to what the four stages in front of it
        produced.
        """
        if self._ranker is not None or self._unavailable:
            return self._ranker
        try:
            from rerankers import Reranker as RerankerFactory

            self._ranker = (
                RerankerFactory(self._model, model_type=self._model_type)
                if self._model_type
                else RerankerFactory(self._model)
            )
        except Exception:
            self._unavailable = True
            logger.warning(
                "Cross-encoder could not be loaded; ranking without the rerank stage",
                exc_info=True,
                extra={"reranker_model": self._model},
            )
        return self._ranker

    async def rerank(self, query: str, passages: Sequence[Passage]) -> tuple[Passage, ...]:
        """Reorder `passages` for `query`, or leave them as they are.

        Every failure path returns the input order. §10.5 places this stage last precisely
        because everything before it has already ranked: a reranker that raised would turn
        a quality improvement into an outage on the busiest path in the product, for a
        stage §18.9 classifies as a CPU cost rather than a capability.
        """
        if not passages:
            return ()
        ranker = self._load()
        if ranker is None:
            return tuple(passages)
        try:
            ordered = await asyncio.to_thread(self._rank, ranker, query, passages)
        except Exception:
            logger.warning("Cross-encoder rerank failed; keeping the hybrid order", exc_info=True)
            return tuple(passages)
        return ordered

    def _rank(self, ranker: Any, query: str, passages: Sequence[Passage]) -> tuple[Passage, ...]:
        """The synchronous library call, run in a worker thread.

        `doc_ids` are indices into `passages` rather than chunk ids, because the library
        returns its own result objects and the only thing this code needs back from them is
        *which* candidate each one was. Reading an index is exact; matching on text would
        collide whenever two chunks of one page share a sentence.
        """
        results = ranker.rank(
            query=query,
            docs=[passage.text for passage in passages],
            doc_ids=list(range(len(passages))),
        )
        ordered: list[Passage] = []
        for result in results.results:
            index = int(result.doc_id)
            score = getattr(result, "score", None)
            passage = passages[index]
            ordered.append(passage if score is None else replace(passage, score=float(score)))
        if len(ordered) != len(passages):  # pragma: no cover — library contract
            # A reranker that dropped candidates would silently shrink the selection, and
            # §10.5 asks it to *reorder* top ~50 into top k rather than to filter. The
            # caller's own `top_k` is what filters.
            logger.info(
                "Cross-encoder returned a different number of candidates; keeping the hybrid order"
            )
            return tuple(passages)
        return tuple(ordered)


def build(model: str | None, *, model_type: str | None = None) -> Reranker:
    """The rerank stage this deployment has (§32.44).

    Returns a real implementation either way, rather than `None`: the caller's pipeline
    has five stages and a `None` would make one of them an `if` at the call site, which is
    how a stage gets skipped somewhere and not somewhere else.
    """
    if model is None:
        return NoReranker()
    return CrossEncoderReranker(model, model_type=model_type)


__all__ = ["CrossEncoderReranker", "NoReranker", "Reranker", "build"]
