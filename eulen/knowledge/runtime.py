"""Assembling the retrieval layer once per process (§10.1.1, §10.2, §10.5, §32.44,
§32.71).

**This module is the configuration §10.1.1 requires the hierarchy to be.** Which sources
exist, at which priority, and whether each is available is decided here and nowhere else —
so adding a rung when a contract lands is a `register` call, and removing one when it
lapses is deleting that call. Nothing in `retrieval.py` names a source, and nothing in
`library.py` knows where it sits in the order.

**The three rungs beneath the internal ones are registered as unavailable rather than left
out**, and that is the whole reason `UnavailableSource` exists. A rung that is absent from
the registry produces no `retrieval_events` row, so nothing records that Eulen has no
academic source stack — and §10.1.1's requirement 3 exists precisely so a quality
regression from a quietly missing source is distinguishable from a model regression. Phase
8 replaces each of these three registrations with a real implementation; the descent, the
telemetry and the honesty copy change not at all.

**Everything is built here rather than per turn.** The reranker holds a loaded
cross-encoder, the router holds a Redis-backed cache, and each source holds a database.
Rebuilding any of them per turn would put a model load or a connection on the busiest path
in the product.

**Configuration is not availability** (§32.44). An unconfigured reranker produces a real
stage that does not rerank; an unconfigured embedding model produces a descent whose vector
arm does not rank. Neither is a disabled retrieval layer, and neither is reported as one.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Final

from config.base import AppSettings
from eulen.data.engine import Database
from eulen.data.redis import Cache, RedisConnection
from eulen.knowledge import library, rerank
from eulen.knowledge.rerank import Reranker
from eulen.knowledge.routing import Router
from eulen.knowledge.sources import (
    DescentBudget,
    SourceKind,
    SourceRegistry,
    UnavailableSource,
)

STATE_ATTRIBUTE: Final = "knowledge"
"""Where the runtime lives on `app.state`."""

PHASE_EIGHT_SOURCES: Final[tuple[SourceKind, ...]] = (
    SourceKind.ACADEMIC,
    SourceKind.PAPER_PASSAGES,
    SourceKind.WEB_SEARCH,
)
"""The rungs §10.1.1 names that this phase has no implementation for.

Registered unavailable, for the reason this module's docstring gives. Listed as a constant
rather than inline so the day Phase 8 implements one, the change is visibly *moving a name
out of this tuple* rather than an edit somebody has to notice.
"""


@dataclass(frozen=True, slots=True)
class KnowledgeRuntime:
    """The per-process retrieval collaborators."""

    router: Router
    registry: SourceRegistry
    reranker: Reranker
    top_k: int
    rung_ceiling: int
    descent_seconds: float

    def budget(self) -> DescentBudget:
        """A fresh budget for one turn (§10.1.1 requirement 2).

        Per turn rather than shared, because a budget carries a deadline and a shared one
        would mean the second turn in a process inherits the first turn's remaining time.
        """
        return DescentBudget(rung_ceiling=self.rung_ceiling, seconds=self.descent_seconds)


def build_knowledge_runtime(
    settings: AppSettings, database: Database, redis: RedisConnection
) -> KnowledgeRuntime:
    """Assemble §10's retrieval layer from the settings surface.

    The two internal rungs are registered first because they are rungs 1 and 2 — but the
    *order they are registered in* decides nothing: `SourceRegistry.ordered` sorts by the
    priority each carries, so this function reads top to bottom for a human without the
    descent depending on it (§10.1.1).
    """
    reranker = rerank.build(
        settings.retrieval_reranker_model, model_type=settings.retrieval_reranker_type
    )

    def corpus_rung(
        factory: Callable[..., library.CorpusSource],
    ) -> library.CorpusSource:
        """One internal rung, built from the settings both of them share.

        A local function rather than a dict of keyword arguments, because the two rungs
        take the same seven collaborators and `**kwargs` over a heterogeneous mapping is
        exactly the shape `mypy --strict` cannot check — the one thing §32.2 adopts it
        for.
        """
        return factory(
            database=database,
            reranker=reranker,
            embedding_model=settings.embedding_model,
            english_configuration=settings.retrieval_text_search_config_en,
            arabic_configuration=settings.retrieval_text_search_config_ar,
            candidate_limit=settings.retrieval_candidate_limit,
            relevance_floor=settings.retrieval_relevance_floor,
        )

    registry = SourceRegistry()
    registry.register(corpus_rung(library.book_library))
    registry.register(corpus_rung(library.personal_material))
    for kind in PHASE_EIGHT_SOURCES:
        registry.register(UnavailableSource(kind=kind))

    return KnowledgeRuntime(
        router=Router(Cache(redis), ttl=timedelta(seconds=settings.router_cache_seconds)),
        registry=registry,
        reranker=reranker,
        top_k=settings.retrieval_top_k,
        rung_ceiling=settings.retrieval_rung_ceiling,
        descent_seconds=settings.retrieval_descent_timeout_seconds,
    )


__all__ = ["PHASE_EIGHT_SOURCES", "STATE_ATTRIBUTE", "KnowledgeRuntime", "build_knowledge_runtime"]
