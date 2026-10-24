"""The shipping ranking stage and reranker, over the campaign's recorded candidates (C4).

```
uv run --env-file .env python -m tools.free_stack_rank --split heldout --network <label>
```

**What the tuning campaign measured, and what it did not.** The reranker's quality was measured on
`BAAI/bge-reranker-v2-m3` run in-process, over the top *ten* fused works, at twelve queries per
language — and that model is not the one that shipped. C3 put `Qwen/Qwen3-Reranker-0.6B` behind a
hosted GPU route, fed it up to `retrieval_rerank_candidates` (forty) passages, and cut the result to
the page. At a bound equal to the page a reorder-only stage cannot change a set metric, so
precision@10 read exactly unchanged in both languages and the report had to explain that it was
arithmetic. The question production asks — does the shipping reranker, over the shipping shortlist,
improve the page? — had not been measured.

**This asks it.** Each query's recorded production-plan candidates are fused with `fusion.fuse`,
given their text back from the graded pool, and run through the real `candidate_ranking.rank`
against a scratch database: language check, retraction exclusion, materialisation (which chunks a
long abstract into several passages), credibility refinement, then the reranker. Twice — once with
`NoReranker`, once with the hosted route exactly as `rerank.build` builds it from the settings
surface — so the two orders differ by the reranker alone. Both orders are recorded, at passage level
and at work level, with the reranker's own telemetry for the call (candidates, latency, outcome,
input tokens).

**Only queries whose whole pool is graded are ranked** (`Grades.incomplete`): a ranking exists to be
scored, and a query with an ungraded pair is left out of every score.

**The baseline is production's, not a re-derivation.** `tools.free_stack_data.Replay` reproduces the
order offline for the provider-subset arms the reranker was never run on; this stage is what proves
it does — `tests/tools/test_free_stack_replay.py` compares the two against Postgres — and a
per-query comparison of the recorded baseline with the replay is reported beside every result.

**A work is on a page once.** Passages are chunks of abstracts, so a page of passages can hold one
work several times; the work-level order is the first appearance of each work, which is how the
metrics read a page.

**An evaluation run has no student action**, so its rerank receipts are Eulen's (§18.9, §32.83):
no reservation is opened and nothing is charged to a student. The spend is the inference
account's, at the catalogued rerank price.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections import defaultdict, deque
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import httpx2

from config import Environment, load_settings
from config.base import AppSettings
from eulen.data.engine import Database
from eulen.inference.client import CredentialReference
from eulen.knowledge import rerank
from eulen.knowledge.external import candidate_ranking
from eulen.knowledge.external.credibility import CredibilityStore
from eulen.knowledge.external.fusion import fuse
from eulen.knowledge.external.language import LanguageResolver
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.models import DocumentKind
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import ORDERED_OUTCOMES, HostedReranker, NoReranker, Reranker
from tools import clients
from tools import free_stack_data as data
from tools import free_stack_lattice as lattice
from tools import free_stack_provenance as provenance
from tools.free_stack_metrics import Grades
from tools.free_stack_v2 import (
    append,
    load_decisions,
    load_queries,
    load_scratch,
    load_works,
    query_scope,
)
from tools.scratch import ScratchDatabase

DOCUMENTED_ROUTE: Final = "https://api.deepinfra.com/v1/inference"
DOCUMENTED_MODEL: Final = "Qwen/Qwen3-Reranker-0.6B"
"""`OPERATIONS.md`'s documented defaults for the hosted route — used only where the settings surface
configures none, and recorded in the run header so a result names the route it was measured on."""

DISCLOSURE: Final = "peer-reviewed or preprint literature"
"""The rung's disclosure string. Passed through unchanged; nothing in the order reads it."""


class RerankTelemetry(logging.Handler):
    """The shipping reranker's own log line, collected for each call it makes.

    `HostedReranker` reports every call — candidates, latency, outcome, input tokens — as one
    structured `Rerank stage complete` record, which is the line operators read (`OPERATIONS.md`).
    Reading that line rather than timing the call from outside means the evaluation measures the
    number an operator would see, and it needs no subclass of a class that is deliberately final.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.calls: list[dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        outcome = getattr(record, "reranker_outcome", None)
        if outcome is None:
            return
        self.calls.append(
            {
                "candidates": getattr(record, "reranker_candidates", None),
                "latency_ms": getattr(record, "reranker_latency_ms", None),
                "outcome": outcome,
                "input_tokens": getattr(record, "reranker_input_tokens", None),
            }
        )


@contextmanager
def watching() -> Iterator[RerankTelemetry]:
    """Collect the reranker's log line for the calls made inside the block.

    The logger's level is lowered to INFO for the block and restored: the line is emitted at INFO
    and a process whose root logger is at WARNING would drop it before any handler saw it.
    """
    telemetry = RerankTelemetry()
    logger = logging.getLogger(rerank.__name__)
    previous = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(telemetry)
    try:
        yield telemetry
    finally:
        logger.removeHandler(telemetry)
        logger.setLevel(previous)


def build_reranker(
    settings: AppSettings, client: httpx2.AsyncClient
) -> tuple[HostedReranker, dict[str, Any]]:
    """The hosted reranker as `rerank.build` makes it, from the settings or the documented route."""
    configured = bool(settings.retrieval_reranker_base_url and settings.retrieval_reranker_model)
    base_url = settings.retrieval_reranker_base_url or DOCUMENTED_ROUTE
    model = settings.retrieval_reranker_model or DOCUMENTED_MODEL
    built = rerank.build(
        model=model,
        base_url=base_url,
        credential=CredentialReference(
            entry_point="RETRIEVAL_RERANKER_API_KEY",
            read=lambda: settings.retrieval_reranker_api_key or settings.inference_api_key,
        ),
        timeout_seconds=settings.retrieval_reranker_timeout_seconds,
        max_retries=settings.retrieval_reranker_max_retries,
        http_client=client,
    )
    assert isinstance(built, HostedReranker)
    return built, {
        "route": base_url,
        "model": model,
        "from_settings": configured,
        "timeout_seconds": settings.retrieval_reranker_timeout_seconds,
        "max_retries": settings.retrieval_reranker_max_retries,
    }


def candidates_for(
    production: dict[str, tuple[data.WorkRef, ...]],
    texts: dict[tuple[str, str], Any],
    *,
    query_id: str,
    language: str,
) -> tuple[list[ExternalCandidate], int]:
    """The fused production candidates that have their text back, and how many did not.

    Fusion runs over the *recorded lists*, so scores and order are the production ones for every
    candidate. Each candidate carries the language its provider gave it — recorded beside its text —
    not the question's: OpenAlex and DOAJ label a work by its own language, and the language check
    that follows compares that label with the text, so relabelling every work with the question's
    language would drop the English works an Arabic question legitimately retrieves.

    Only candidates in the graded pool have text; the rest sit below the shortlist in the filtered
    order by construction of the pool, so leaving them out cannot change which candidates the
    reranker sees. The count is returned so a result can say how many there were.
    """
    per_provider: dict[str, tuple[ExternalCandidate, ...]] = {}
    for provider, works in production.items():
        candidates: list[ExternalCandidate] = []
        for work in works:
            text = texts.get((query_id, work.key))
            candidates.append(
                ExternalCandidate(
                    canonical_id=work.canonical_id,
                    title=text.title if text else work.key,
                    text=text.abstract if text else " " * work.chars,
                    language=text.language if text else language,
                    kind=DocumentKind.PAPER,
                    url=text.url if text else "",
                    signals=work.signals.credibility() if work.signals else None,
                )
            )
        per_provider[provider] = tuple(candidates)
    fused = fuse(per_provider, weights=dict.fromkeys(per_provider, 1.0))
    known = {key for (qid, key) in texts if qid == query_id}
    keys = {work.canonical_id: work.key for works in production.values() for work in works}
    kept = [candidate for candidate in fused if keys[candidate.canonical_id] in known]
    return kept, len(fused) - len(kept)


def work_order(
    passages: tuple[Passage, ...], candidates: list[ExternalCandidate], keys: dict[str, str]
) -> tuple[list[str], list[str]]:
    """`(work keys, key per passage)` for a ranked list of passages.

    A passage names its document by title and id; two candidates can share a title, so the titles
    are consumed in candidate order — the first document seen under a title is the first candidate
    with it. `keys` maps a candidate's canonical id to its grading key.
    """
    waiting: dict[str, deque[str]] = defaultdict(deque)
    for candidate in candidates:
        waiting[candidate.title.strip()].append(keys[candidate.canonical_id])
    assigned: dict[Any, str] = {}
    per_passage: list[str] = []
    for passage in passages:
        key = assigned.get(passage.document_id)
        if key is None:
            queue = waiting.get(passage.document_title)
            key = queue.popleft() if queue else passage.document_title
            assigned[passage.document_id] = key
        per_passage.append(key)
    seen: set[str] = set()
    ordered: list[str] = []
    for key in per_passage:
        if key not in seen:
            seen.add(key)
            ordered.append(key)
    return ordered, per_passage


async def rank_query(
    database: Database,
    settings: AppSettings,
    reranker: Reranker,
    candidates: list[ExternalCandidate],
    *,
    query: str,
    wanted: int,
) -> tuple[Passage, ...]:
    """`candidate_ranking.rank` as the academic rung calls it, with the shipping settings."""
    return await candidate_ranking.rank(
        database=database,
        store=CredibilityStore(),
        reranker=reranker,
        resolver=LanguageResolver(arabic_ratio=settings.arabic_verification_ratio),
        candidates=candidates,
        query=query,
        wanted=wanted,
        disclosure=DISCLOSURE,
        english_configuration=settings.retrieval_text_search_config_en,
        arabic_configuration=settings.retrieval_text_search_config_ar,
        rerank_ceiling=settings.retrieval_rerank_candidates,
    )


def settled(split_: data.Split) -> set[str]:
    """The queries whose latest ranking had the hosted reranker reorder every call it made.

    A call the route refused returned the order it was given — the record of it is kept, and the
    report treats it as missing — so `--resume` asks such a query again, exactly as
    `discover --retry-unmeasured` asks a refused provider again. The latest line for a query is the
    one the report reads.
    """
    latest: dict[str, dict[str, Any]] = {}
    for event in data.load_events(data.ranked_path(split_)):
        if event.get("kind") == "ranked":
            latest[str(event["query_id"])] = event
    return {
        query_id
        for query_id, event in latest.items()
        if all(call["outcome"] in ORDERED_OUTCOMES for call in event.get("rerank_calls") or ())
    }


async def run(split_: data.Split, *, network: str, per_language: int, resume: bool) -> int:
    settings = load_settings(Environment.LOCAL)
    if settings.database_url is None:
        print("unrunnable: DATABASE_URL is not set, so there is nowhere to run")  # noqa: T201
        return 2
    calls = data.load_calls(data.calls_path(split_))
    incomplete = Grades(data.load_grades(data.grades_path(split_))).incomplete()
    texts = load_works(split_)
    decisions = load_decisions(split_)
    queries = load_queries(split_, per_language=per_language)
    done = settled(split_) if resume else set()

    async with clients.web(timeout=settings.retrieval_reranker_timeout_seconds) as client:
        reranker, route = build_reranker(settings, client)
        head = provenance.header(
            "rank",
            split=split_.value,
            network=network,
            settings=settings,
            inputs={
                "calls": provenance.input_digest(data.calls_path(split_)),
                "works": provenance.digest_text("\n".join(f"{q}\t{k}" for q, k in sorted(texts))),
                "reranker": json.dumps(route, sort_keys=True),
            },
        )
        append(data.runs_path(), [head])

        scratch_database = ScratchDatabase(settings.database_url, prefix="eulen_rank")
        await scratch_database.create()
        ranked = 0
        try:
            scratch = settings.model_copy(update={"database_url": scratch_database.url})
            database = Database(scratch)
            try:
                for row in queries:
                    if row.id in done or row.id not in calls or row.id in incomplete:
                        continue
                    record = calls[row.id]
                    production = {
                        name: cell.works
                        for name, cell in record.cells("after").items()
                        if cell.measured and not cell.extra
                    }
                    if not production:
                        continue
                    decision = decisions[row.id]
                    candidates, without_text = candidates_for(
                        production, texts, query_id=row.id, language=decision.asked_language
                    )
                    keys = {w.canonical_id: w.key for works in production.values() for w in works}
                    text = row.text if not decision.hint else f"{row.text} {decision.hint}"
                    unranked = await rank_query(
                        database, scratch, NoReranker(), candidates, query=text, wanted=10_000
                    )
                    with watching() as watched:
                        reranked = await rank_query(
                            database, scratch, reranker, candidates, query=text, wanted=10_000
                        )
                    telemetry = watched.calls
                    baseline, baseline_passages = work_order(unranked, candidates, keys)
                    after, after_passages = work_order(reranked, candidates, keys)
                    append(
                        data.ranked_path(split_),
                        [
                            {
                                "kind": "ranked",
                                "schema": data.SCHEMA,
                                "run": head["run"],
                                "split": split_.value,
                                "query_id": row.id,
                                "language": row.language,
                                "asked_language": decision.asked_language,
                                "recorded_at": datetime.now(UTC).isoformat(),
                                "candidates": len(candidates),
                                "candidates_without_text": without_text,
                                "shortlist": settings.retrieval_rerank_candidates,
                                "baseline": baseline,
                                "baseline_passages": baseline_passages,
                                "reranked": after,
                                "reranked_passages": after_passages,
                                "rerank_calls": telemetry,
                            }
                        ],
                    )
                    ranked += 1
                    outcome = telemetry[-1]["outcome"] if telemetry else "none"
                    print(  # noqa: T201 — this is a CLI
                        f"{row.id} passages={len(unranked)} rerank={outcome} "
                        f"{telemetry[-1]['latency_ms'] if telemetry else '-'}ms",
                        flush=True,
                    )
            finally:
                await database.dispose()
        finally:
            await scratch_database.drop()
            await reranker.aclose()
    print(f"ranked {ranked} queries")  # noqa: T201 — this is a CLI
    return 0


DEPTH_VARIANTS: Final[Mapping[str, int]] = {
    "depth20": 20,
    "depth30": 30,
    "depth60": 60,
    "depth120": 120,
}
"""The other shortlists the enrichment work measures (`FREE_STACK_ENRICHMENT_DEVIATIONS.md` D1), by
the variant that records them. `deep` is eighty, and forty is `question`."""

VARIANTS: Final[tuple[str, ...]] = ("question", "english", "unrefined", "deep", *DEPTH_VARIANTS)
"""What the reranker is asked with, and whether the credibility signals refine the order.

`question` is production: the student's question (and hint) against every passage. `english` asks
with the router's English representation instead, which is the decision D4 makes. `unrefined` is
production with the credibility signals withheld from the candidates, so `candidate_ranking.rank`
has nothing to refine by — decision D5's counterfactual, made without touching the shipping code.
`deep` is production with the reranker given `DEEP_CANDIDATES` fused works instead of the shipping
forty (`FREE_STACK_CORE_S2_PREREGISTRATION.md` §10); `depth<N>` is production with an `N`-passage
shortlist."""

DEEP_CANDIDATES: Final = 80
"""The shortlist the `deep` variant hands the reranker: twice `retrieval_rerank_candidates`."""


def shortlist_for(variant: str) -> int | None:
    """The shortlist a variant hands the reranker, or `None` for the shipping one."""
    if variant == "deep":
        return DEEP_CANDIDATES
    return DEPTH_VARIANTS.get(variant)


def query_for(variant: str, text: str, terms: Sequence[str]) -> str:
    """The text the reranker scores every passage against, for one variant."""
    if variant == "english" and terms:
        return " ".join(dict.fromkeys(terms))
    return text


def destination(split_: data.Split, config: str, *, enriched: bool = False) -> Path:
    """Where a configuration's ranked line is recorded: the larger family's (`F:` names) go to the
    later close-out's file, so the language-agnostic decision's candidate set stays the one it was
    chosen from, and the enrichment work's (`enriched`) to a file of their own for the same reason
    one level up."""
    if enriched:
        return data.enriched_ranked_path(split_)
    if config.startswith(lattice.FAMILY_PREFIX):
        return data.added_ranked_path(split_)
    return data.lattice_ranked_path(split_)


def lattice_settled(split_: data.Split) -> set[tuple[str, str, str]]:
    """The `(config, variant, query)` triples whose latest ranking had every rerank call reorder."""
    latest: dict[tuple[str, str, str], dict[str, Any]] = {}
    for path in data.lattice_ranked_paths(split_, enriched=True):
        for event in data.load_events(path):
            if event.get("kind") == "ranked":
                key = (str(event["config"]), str(event["variant"]), str(event["query_id"]))
                latest[key] = event
    return {
        triple
        for triple, event in latest.items()
        if all(call["outcome"] in ORDERED_OUTCOMES for call in event.get("rerank_calls") or ())
    }


async def rank_triple(
    database: Database,
    scratch: AppSettings,
    reranker: Reranker,
    *,
    production: dict[str, tuple[data.WorkRef, ...]],
    texts: dict[tuple[str, str], Any],
    row: Any,
    decision: Any,
    variant: str,
) -> dict[str, Any]:
    """One configuration's candidates for one query, ranked by the hosted reranker.

    Returns what the ranking stage recorded, without the identifying fields the caller adds: the
    reranked order at work level and the reranker's own telemetry for the call. The un-reranked
    order is not recorded here — it is the replay's, which `tests/tools/test_free_stack_replay.py`
    holds to the real ranking stage on Postgres, and running the stage twice per triple doubled
    its cost.
    """
    shown = production
    shortlist = shortlist_for(variant)
    if shortlist is not None:
        scratch = scratch.model_copy(update={"retrieval_rerank_candidates": shortlist})
    if variant == "unrefined":
        shown = {
            source: tuple(replace(work, signals=None) for work in works)
            for source, works in production.items()
        }
    candidates, without_text = candidates_for(
        shown, texts, query_id=row.id, language=decision.asked_language
    )
    keys = {w.canonical_id: w.key for works in production.values() for w in works}
    asked = row.text if not decision.hint else f"{row.text} {decision.hint}"
    text = query_for(variant, asked, decision.translated)
    with watching() as watched:
        reranked = await rank_query(
            database, scratch, reranker, candidates, query=text, wanted=10_000
        )
    after, _ = work_order(reranked, candidates, keys)
    return {
        "candidates": len(candidates),
        "candidates_without_text": without_text,
        "reranked": after,
        "rerank_calls": watched.calls,
        "shortlist": scratch.retrieval_rerank_candidates,
    }


async def run_lattice(
    split_: data.Split,
    *,
    network: str,
    configs: Sequence[str],
    variants: Sequence[str],
    languages: frozenset[str],
    resume: bool,
    scope: str = "all",
    enriched: bool = False,
    per_language: int = 0,
) -> int:
    """Rank named configurations of the language-agnostic family through the real ranking stage.

    For each `(configuration, variant, query)`: the configuration's recorded lists are fused, given
    their text back from the local scratch file (the shortlist beneath a page is never graded, so
    its text is not in the committed pool), and run through the real `candidate_ranking.rank`, once
    with the hosted route. The reranked order is recorded at work level with the reranker's own
    telemetry, in `ranked-lattice-<split>.jsonl`, one line per triple (`enriched`: in the enrichment
    work's file of their own).
    """
    settings = load_settings(Environment.LOCAL)
    if settings.database_url is None:
        print("unrunnable: DATABASE_URL is not set, so there is nowhere to run")  # noqa: T201
        return 2
    known: dict[str, lattice.Config] = {}
    for name in configs:
        try:
            known[name] = lattice.lookup(name)
        except ValueError:
            print(f"unrunnable: no such configuration: {name}")  # noqa: T201
            return 2
    calls = data.load_calls(data.calls_path(split_))
    texts = load_scratch(split_)
    decisions = load_decisions(split_)
    covered = query_scope(split_, languages, scope)
    queries = [
        row
        for row in load_queries(split_, per_language=per_language)
        if row.id in covered and row.id in calls
    ]
    done = lattice_settled(split_) if resume else set()

    async with clients.web(timeout=settings.retrieval_reranker_timeout_seconds) as client:
        reranker, route = build_reranker(settings, client)
        head = provenance.header(
            "rank",
            split=split_.value,
            network=network,
            settings=settings,
            inputs={
                "calls": provenance.input_digest(data.calls_path(split_)),
                "configs": ",".join(configs),
                "variants": ",".join(variants),
                "reranker": json.dumps(route, sort_keys=True),
            },
        )
        append(data.runs_path(), [head])
        scratch_database = ScratchDatabase(settings.database_url, prefix="eulen_rank")
        await scratch_database.create()
        ranked = 0
        try:
            scratch = settings.model_copy(update={"database_url": scratch_database.url})
            database = Database(scratch)
            try:
                for row in queries:
                    cells = lattice.source_cells(calls[row.id])
                    for name in configs:
                        config = known[name]
                        chosen = lattice.measured(cells, config.primary) or lattice.measured(
                            cells, config.fallback
                        )
                        for variant in variants if chosen else ():
                            if (name, variant, row.id) in done:
                                continue
                            found = await rank_triple(
                                database,
                                scratch,
                                reranker,
                                production={source: cells[source].works for source in chosen},
                                texts=texts,
                                row=row,
                                decision=decisions[row.id],
                                variant=variant,
                            )
                            append(
                                destination(split_, name, enriched=enriched),
                                [
                                    {
                                        "kind": "ranked",
                                        "schema": data.SCHEMA,
                                        "run": head["run"],
                                        "split": split_.value,
                                        "config": name,
                                        "variant": variant,
                                        "query_id": row.id,
                                        "language": row.language,
                                        "asked_language": decisions[row.id].asked_language,
                                        "recorded_at": datetime.now(UTC).isoformat(),
                                        "sources": list(chosen),
                                        "shortlist": settings.retrieval_rerank_candidates,
                                        **found,
                                    }
                                ],
                            )
                            ranked += 1
                            calls_made = found["rerank_calls"]
                            outcome = calls_made[-1]["outcome"] if calls_made else "none"
                            print(  # noqa: T201 — this is a CLI
                                f"{row.id} {name}/{variant} rerank={outcome}", flush=True
                            )
            finally:
                await database.dispose()
        finally:
            await scratch_database.drop()
            await reranker.aclose()
    print(f"ranked {ranked} (configuration, variant, query) triples")  # noqa: T201
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=[s.value for s in data.Split], required=True)
    parser.add_argument("--network", default="unlabelled")
    parser.add_argument("--limit-queries", type=int, default=0, help="per language")
    parser.add_argument(
        "--lattice",
        action="store_true",
        help="rank named configurations of the language-agnostic family, not the shipped plan",
    )
    parser.add_argument("--configs", default="", help="comma-separated configuration names")
    parser.add_argument(
        "--variants",
        default="question",
        help=f"comma-separated, from {', '.join(VARIANTS)}",
    )
    parser.add_argument("--languages", choices=["ar", "en", "both"], default="ar")
    parser.add_argument(
        "--scope",
        choices=["all", "complete", "rest"],
        default="all",
        help="with --lattice: every question, the nearly fully graded ones, or the others",
    )
    parser.add_argument(
        "--enriched",
        action="store_true",
        help="with --lattice: record the lines in the enrichment work's file of their own",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="skip queries already ranked; ask again those whose reranker call degraded",
    )
    arguments = parser.parse_args(argv)
    if arguments.lattice:
        configs = [name for name in arguments.configs.split(",") if name]
        variants = [name for name in arguments.variants.split(",") if name]
        if not configs or not set(variants) <= set(VARIANTS):
            parser.error(f"--lattice needs --configs and --variants drawn from {VARIANTS}")
        return asyncio.run(
            run_lattice(
                data.Split(arguments.split),
                network=arguments.network,
                configs=configs,
                variants=variants,
                languages=frozenset(
                    {"ar", "en"} if arguments.languages == "both" else {arguments.languages}
                ),
                resume=arguments.resume,
                scope=arguments.scope,
                enriched=arguments.enriched,
                per_language=arguments.limit_queries,
            )
        )
    return asyncio.run(
        run(
            data.Split(arguments.split),
            network=arguments.network,
            per_language=arguments.limit_queries,
            resume=arguments.resume,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "VARIANTS",
    "RerankTelemetry",
    "build_reranker",
    "candidates_for",
    "lattice_settled",
    "query_for",
    "rank_query",
    "run",
    "run_lattice",
    "watching",
    "work_order",
]
