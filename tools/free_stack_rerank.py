"""The reranker and the Arabic translation path, measured (§10.5, §10.7, §33.1 item 6's follow-up).

**Why this tool exists.** Two things shipped configured but unmeasured, and both were argued
for rather than demonstrated. `retrieval_reranker_model` defaults to a multilingual
cross-encoder and `retrieval_rerank_candidates` to 40 on the argument that an English-only
model scoring Arabic pairs is worse than no ranking at all; the router emits `retrieval_terms`
and `retrieval_phrases` so that an Arabic question can reach the four English-only providers,
and that path had only ever been unit-tested. This tool turns both arguments into numbers, or
reports that they did not survive.

**The reranker is measured against evidence that already exists, and costs no provider call.**
The free-stack campaign's raw file records, per query, every arm's returned works and — where
it was run by the instrumented harness — each provider's own list. Re-running the production
`fusion.fuse` over those lists rebuilds the *real* pre-rerank order, which is what
`candidate_ranking.rank` sorts and cuts to `retrieval_rerank_candidates` before the
cross-encoder sees it. Where only the returned works are available the pool is ten deep and
the measurement degenerates to "does the cross-encoder reorder ten candidates better than the
fused order did"; the artifact records which of the two it got, because they are not the same
claim and only one of them can see the selection the stage performs.

**The translation path is exercised the way production exercises it.** The English term set
comes from the router's own `ROUTING_INSTRUCTION` and `RoutingDecision` schema through the
production `StructuredOutput` stack — not from a re-implementation of the prompt — and the
terms are then handed to the same `query.build`, `plans.select` and provider adapters the
request path uses, with `language="ar"` and `policy.language="en"`, which is exactly the
cross-lingual route `requires_translation` opens.

**The comparison semantics are the pre-registered ones, not new ones.** `LIMIT = 10`,
`relevant = grade >= 2`, precision's denominator is the works an arm *returned*, paired
percentile bootstrap at 10,000 resamples with seed `20260919`, and an effect is only claimed
where the 95 % interval excludes zero. `Work`, `key_of`, `to_works`, `grade_batch` and
`paired` are imported from the harnesses that already fixed them; nothing here re-derives an
identity or a grade.

```
uv run --env-file .env python -m tools.free_stack_rerank rerank
uv run --env-file .env python -m tools.free_stack_rerank translate-terms
uv run --env-file .env python -m tools.free_stack_rerank translate-discover
uv run --env-file .env python -m tools.free_stack_rerank translate-report
```
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import importlib
import json
import math
import os
import platform
import random
import statistics
import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import httpx2

from config import AppSettings, load_settings
from eulen.accounts.ledger import Purpose
from eulen.inference.client import InferenceRequest
from eulen.inference.reasoning import effort_for
from eulen.inference.runtime import build_inference_client
from eulen.inference.structured import StructuredOutput
from eulen.inference.wire import Message
from eulen.knowledge import rerank as rerank_module
from eulen.knowledge.external import fusion, plans, query
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.models import DocumentKind
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import Reranker
from eulen.knowledge.routing import RoutingDecision, instruction
from eulen.knowledge.sources import SourceKind
from tools.free_stack_retrieval import RATES, load_queries, to_works
from tools.paper_retrieval_comparison import (
    GRADE_BATCH,
    Limiter,
    Work,
    grade_batch,
    paired,
    percentile,
)

if TYPE_CHECKING:
    # The provider *modules* are imported inside `build_providers`, for the reason recorded
    # there; the protocol itself carries no such risk and is only ever a type.
    from eulen.knowledge.external.providers import AcademicProvider

RAW: Final = Path("eval/papers/free-stack-raw-v1.jsonl")
GRADES: Final = Path("eval/papers/free-stack-grades-v1.jsonl")
RERANK_GRADES: Final = Path("eval/papers/free-stack-rerank-grades-v1.jsonl")
TERMS: Final = Path("eval/papers/free-stack-translation-terms-v1.jsonl")
TRANSLATED_RAW: Final = Path("eval/papers/free-stack-translated-v1.jsonl")
RERANK_REPORT: Final = Path("eval/launch/free_stack_rerank.json")
TRANSLATION_REPORT: Final = Path("eval/launch/free_stack_translation.json")

RERANK_MODEL: Final = "BAAI/bge-reranker-v2-m3"
"""The configured default, named here so the artifact records what was actually measured."""

TRANSLATION_PROVIDERS: Final[tuple[str, ...]] = ("crossref", "pubmed", "springer", "arxiv")
"""The four providers `plans.ARABIC` reaches only through translated terms.

Named rather than derived so the artifact states which calls the translated arm adds; the
plan table is what decides it in production and the two are asserted equal by the tool.
"""

LIMIT: Final = 10
"""Results per arm per query — item 6's depth, so the numbers stay comparable."""

RELEVANT_AT: Final = 2
"""A graded work counts as relevant at 2 or above. Pre-registered, item 6 §3."""

BOOTSTRAP: Final = 10_000
SEED: Final = 20260919
"""Item 6's own resample count and seed, so two runs over the same evidence agree exactly."""

UUID_NAMESPACE: Final = uuid.UUID("6f9619ff-8b86-d011-b42d-00c04fc964ff")
"""A fixed namespace for the synthetic chunk ids this offline measurement has to invent.

Nothing is stored here, but the pre-fix ordering this measurement also reports —
`(-credibility_boost, str(chunk_id))` — is *about* that identifier, so it has to be derived
deterministically from the work's identity rather than invented per run. `uuid5` over the
canonical key gives the same id for the same work every time, which is what makes the UUID
reference arm reproducible.
"""

LATENCY_COUNTS: Final[tuple[int, ...]] = (10, 20, 40, 60, 100)
"""Candidate counts the latency curve is measured at — the production default and its neighbours."""

LATENCY_QUERIES: Final = 5
"""Queries per language whose real texts seed the latency lists."""

LATENCY_REPEATS: Final = 8
"""Timed calls per (language, candidate count). Enough for a p95 that is not one sample, and
small enough that the deepest cell — a hundred pairs through a 568M-parameter cross-encoder on
four CPU threads — does not dominate the run it is part of."""

GRADING_CONCURRENCY: Final = 6
"""Grading calls in flight at once. The grader is a chat completion; six is polite and fast."""

ORDERINGS: Final[tuple[str, ...]] = ("fused", "reranked", "uuid")
"""The three orders this measurement reports for every query.

`fused` is the production pre-rerank order, `reranked` is what the cross-encoder makes of it,
and `uuid` is the ordering the stack shipped before the fusion work — kept because the
reranker's justification is a comparison with *it* as much as with the fused order, and a
reader should see both rather than take either on trust.
"""


# --------------------------------------------------------------------------------------
# Evidence shapes
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RawDiscovery:
    """One (arm, query) row of the free-stack campaign, read tolerantly.

    A local shape rather than `free_stack_retrieval.Discovery` because the committed campaign
    predates `per_provider` and that field is optional in the file: a reader that required it
    would refuse the very evidence this measurement is built on.
    """

    arm: str
    query_id: str
    language: str
    works: tuple[Work, ...]
    per_provider: Mapping[str, tuple[Work, ...]]
    failures: Mapping[str, str]
    latency_ms: float

    @property
    def has_providers(self) -> bool:
        """Whether this row carries per-provider lists, i.e. whether a real pool can be rebuilt."""
        return bool(self.per_provider)


@dataclass(frozen=True, slots=True)
class QueryScore:
    """One ordering's metric values for one query."""

    ndcg: float
    ndcg_graded: float
    relevant: int
    returned: int
    precision: float


@dataclass(frozen=True, slots=True)
class QueryMeasurement:
    """One query's orderings and their metrics, computed once and reused by every contrast."""

    language: str
    query_id: str
    pool: tuple[Work, ...]
    orderings: Mapping[str, tuple[Work, ...]]
    scores: Mapping[str, QueryScore]


@dataclass(frozen=True, slots=True)
class Machine:
    """What the latency numbers were measured on."""

    cpu_count: int
    torch_threads: int
    torch_interop_threads: int
    torch_version: str
    gpu_available: bool
    gpu_device_count: int
    platform: str
    python: str


@dataclass
class ProviderCall:
    """One live provider call made by the translated arm."""

    query_id: str
    provider: str
    works: list[Work] = field(default_factory=list)
    latency_ms: float = 0.0
    error: str | None = None
    calls: int = 0


def load_raw(path: Path = RAW) -> tuple[RawDiscovery, ...]:
    """Every discovery row, with the header line skipped and absent fields tolerated."""
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        raise FileNotFoundError(f"{path} holds no discovery rows")
    rows: list[RawDiscovery] = []
    for payload in _json_lines(path)[1:]:
        rows.append(
            RawDiscovery(
                arm=payload["arm"],
                query_id=payload["query_id"],
                language=payload["language"],
                works=tuple(Work(**work) for work in payload.get("works") or ()),
                per_provider={
                    name: tuple(Work(**work) for work in works)
                    for name, works in (payload.get("per_provider") or {}).items()
                },
                failures=dict(payload.get("failures") or {}),
                latency_ms=float(payload.get("latency_ms") or 0.0),
            )
        )
    return tuple(rows)


def _json_lines(path: Path) -> list[Any]:
    """Every parseable JSON line of a JSONL file, skipping any that is not.

    A line that does not parse is a file being appended to while it is read — the grading pass
    writes and flushes per batch — and a reader that raised on it would make this measurement
    dependent on nothing else running at the same time. A skipped line is a grade that was not
    read yet, never a grade that was altered.
    """
    rows: list[Any] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def load_grades(*paths: Path) -> dict[tuple[str, str], int]:
    """`(query_id, key) -> grade`, earliest file winning.

    The campaign's grades and this tool's own extension grades load together because the
    extension only ever *adds* pairs: re-grading a pair the campaign already graded would let
    two graders' disagreements leak into the reranker's numbers.
    """
    grades: dict[tuple[str, str], int] = {}
    for path in paths:
        if not path.exists():
            continue
        for row in _json_lines(path):
            value = int(row["grade"])
            if value < 0:
                # An ungraded pair is missing evidence; counting it as irrelevant would move
                # every metric in the same direction. `grade_batch` records `-1` for exactly
                # that case and the campaign kept it.
                continue
            grades.setdefault((row["query_id"], row["key"]), value)
    return grades


def load_query_texts() -> dict[str, dict[str, Any]]:
    """Every query in the set, by id — the text the grader, the router and the reranker see."""
    return {row["id"]: dict(row) for row in load_queries(0)}


def stratified_arabic_queries(count: int) -> list[dict[str, Any]]:
    """`count` Arabic queries spread across the whole discipline range.

    Even spacing rather than the first `count`, because the query set is ordered by discipline
    and five per discipline: taking the head would measure medicine ten times and call it
    Arabic. Every `len//count`-th query is the same rule `tools/judge_validation.py` uses for
    its rating sample, and it is reproducible from the query file alone.
    """
    arabic = [dict(row) for row in load_queries(0) if row["language"] == "ar"]
    if count >= len(arabic):
        return arabic
    step = len(arabic) // count
    return arabic[::step][:count]


# --------------------------------------------------------------------------------------
# Candidate pools and the production ordering
# --------------------------------------------------------------------------------------


def candidate_of(work: Work) -> ExternalCandidate:
    """A stored `Work` as the shape `fusion.fuse` consumes.

    Only the fields fusion reads are set, and identity is `work.key` — the canonical key the
    campaign already derived from item 6's own rule. Nothing is re-derived here.
    """
    return ExternalCandidate(
        canonical_id=work.key,
        title=work.title,
        text=work.abstract,
        language=work.language or "en",
        kind=DocumentKind.PAPER,
        url=work.url,
    )


def _best_by_key(works: Sequence[Work]) -> dict[str, Work]:
    """One record per canonical key, keeping the longest text — fusion's own content rule."""
    best: dict[str, Work] = {}
    for work in works:
        held = best.get(work.key)
        if held is None or len(work.abstract) > len(held.abstract):
            best[work.key] = work
    return best


def fused_order(
    language: str, per_provider: Mapping[str, Sequence[Work]], returned: Sequence[Work] = ()
) -> tuple[Work, ...]:
    """The production order for one query, rebuilt through `fusion.fuse` and the plan weights.

    `per_provider` empty means the fusion cannot be rebuilt and the caller's own returned order
    is the only ordering the evidence holds — which is why this returns it unchanged rather
    than inventing one.
    """
    if not per_provider:
        return tuple(returned)
    by_key = _best_by_key([*returned, *[work for works in per_provider.values() for work in works]])
    ranked = {
        name: tuple(candidate_of(work) for work in works)
        for name, works in per_provider.items()
        if works
    }
    weights = {policy.provider: policy.weight for policy in plans.plans_for(language)}
    ordered: list[Work] = []
    for candidate in fusion.fuse(ranked, weights=weights):
        work = by_key.get(candidate.canonical_id)
        if work is not None:
            ordered.append(work)
    return tuple(ordered)


def passage_of(work: Work) -> Passage:
    """One work as the `Passage` the cross-encoder is handed.

    The text is the work's own abstract — the span the providers returned and the span §10.12
    would verify a quotation against — and the chunk id is derived from the canonical key so
    that a reranked order maps back to works exactly, by identity rather than by position.
    """
    return Passage(
        chunk_id=uuid.uuid5(UUID_NAMESPACE, work.key),
        document_id=uuid.uuid5(UUID_NAMESPACE, f"document:{work.key}"),
        document_title=work.title or work.key,
        text=(work.abstract or work.title or work.key).strip(),
        disclosure=SourceKind.ACADEMIC.disclosure,
        score=0.0,
    )


def uuid_order(pool: Sequence[Work]) -> tuple[Work, ...]:
    """The pre-change ordering: `(-credibility_boost, str(chunk_id))` with no credibility.

    Reproduced rather than described, because it is the arm the reranker has to beat to justify
    itself and a reader is entitled to see it measured on the same pool.
    """
    return tuple(sorted(pool, key=lambda work: str(uuid.uuid5(UUID_NAMESPACE, work.key))))


def order_from_passages(
    passages: Sequence[Passage], pool: Mapping[uuid.UUID, Work]
) -> tuple[Work, ...]:
    """A reranked `Passage` list back into works, by chunk id.

    By identity, not by position: a reranker that returned its results in an order this code
    mis-mapped would silently become a measurement of nothing.
    """
    ordered: list[Work] = []
    for passage in passages:
        work = pool.get(passage.chunk_id)
        if work is not None:
            ordered.append(work)
    return tuple(ordered)


# --------------------------------------------------------------------------------------
# Ranking metrics
# --------------------------------------------------------------------------------------


def _gain(grade: int, *, graded: bool) -> float:
    """A grade's contribution to DCG — binary at `RELEVANT_AT`, or the grade itself."""
    if graded:
        return float(max(0, grade))
    return 1.0 if grade >= RELEVANT_AT else 0.0


def _dcg(grades: Sequence[int], *, graded: bool) -> float:
    """Discounted cumulative gain over an already-ordered grade list."""
    return sum(
        _gain(grade, graded=graded) / math.log2(position + 1)
        for position, grade in enumerate(grades, 1)
    )


def ndcg(
    ordered: Sequence[Work],
    grades: Mapping[tuple[str, str], int],
    query_id: str,
    pool: Sequence[Work],
    *,
    k: int = LIMIT,
    graded: bool = False,
) -> float:
    """nDCG@`k` of one ordering against a fixed label pool.

    The ideal is computed from every *graded* work in the pool rather than from the ordering's
    own top `k`: the pool is what was labelled, and taking the ideal from the ordering would
    make the metric depend on which orderings happened to surface labels — the same error as
    dividing precision by a depth an arm did not fill.
    """
    observed = [grades[(query_id, work.key)] for work in ordered[:k]]
    best = sorted(
        (grades[(query_id, work.key)] for work in pool if (query_id, work.key) in grades),
        key=lambda value: _gain(value, graded=graded),
        reverse=True,
    )[:k]
    ideal = _dcg(best, graded=graded)
    if ideal == 0.0:
        return 0.0
    return _dcg(observed, graded=graded) / ideal


def score_ordering(
    *,
    query_id: str,
    ordered: Sequence[Work],
    grades: Mapping[tuple[str, str], int],
    pool: Sequence[Work],
) -> QueryScore:
    """nDCG@10, the relevant count, and precision over the works actually returned.

    `returned` is `min(LIMIT, len(ordered))`, which is item 6's denominator and not the fixed
    depth — the two disagree for an arm that does not fill ten slots, and the registered rule
    is the returned one.
    """
    top = list(ordered)[:LIMIT]
    marked = [grades[(query_id, work.key)] for work in top]
    relevant = sum(1 for grade in marked if grade >= RELEVANT_AT)
    returned = len(top)
    return QueryScore(
        ndcg=ndcg(ordered, grades, query_id, pool, graded=False),
        ndcg_graded=ndcg(ordered, grades, query_id, pool, graded=True),
        relevant=relevant,
        returned=returned,
        precision=(relevant / returned) if returned else 0.0,
    )


def measure_query(
    *,
    language: str,
    query_id: str,
    pool: Sequence[Work],
    orderings: Mapping[str, Sequence[Work]],
    grades: Mapping[tuple[str, str], int],
) -> QueryMeasurement:
    """Every ordering's metrics for one query, over one labelled pool."""
    labelled = tuple(work for work in pool if (query_id, work.key) in grades)
    if not labelled:
        raise ValueError(f"{query_id} has no graded work in its pool")
    scores = {
        name: score_ordering(
            query_id=query_id, ordered=ordering[:LIMIT], grades=grades, pool=labelled
        )
        for name, ordering in orderings.items()
    }
    return QueryMeasurement(
        language=language,
        query_id=query_id,
        pool=labelled,
        orderings={name: tuple(ordering) for name, ordering in orderings.items()},
        scores=scores,
    )


def summarise(measurements: Sequence[QueryMeasurement], arm: str) -> dict[str, Any]:
    """Per-language means for one arm, over the queries that produced a measurement."""
    out: dict[str, Any] = {}
    for language in sorted({row.language for row in measurements}):
        rows = [row for row in measurements if row.language == language]
        if not rows:
            continue
        out[language] = {
            "queries": len(rows),
            "ndcg_at_10": round(statistics.fmean(row.scores[arm].ndcg for row in rows), 4),
            "ndcg_at_10_graded_gain": round(
                statistics.fmean(row.scores[arm].ndcg_graded for row in rows), 4
            ),
            "relevant_at_10": round(statistics.fmean(row.scores[arm].relevant for row in rows), 4),
            "precision_at_10": round(
                statistics.fmean(row.scores[arm].precision for row in rows), 4
            ),
            "mean_works_returned": round(
                statistics.fmean(row.scores[arm].returned for row in rows), 3
            ),
        }
    return out


def contrast(
    left: Sequence[float], right: Sequence[float], *, seed: int = SEED
) -> dict[str, float]:
    """Paired mean difference `left - right` with item 6's percentile bootstrap."""
    if not left or not right or len(left) != len(right):
        return {"difference": float("nan"), "low": float("nan"), "high": float("nan"), "n": 0}
    interval = paired(left, right, random.Random(seed))
    return {
        "difference": round(interval["difference"], 4),
        "low": round(interval["low"], 4),
        "high": round(interval["high"], 4),
        "n": int(interval["n"]),
    }


def separated(interval: Mapping[str, float]) -> bool:
    """Whether an interval excludes zero — the pre-registered bar for claiming an effect."""
    low = interval.get("low", float("nan"))
    high = interval.get("high", float("nan"))
    if math.isnan(low) or math.isnan(high):
        return False
    return low > 0.0 or high < 0.0


def contrasts(
    measurements: Sequence[QueryMeasurement],
    pairs: Sequence[tuple[str, str]],
    metrics: Sequence[str] = ("ndcg", "relevant", "precision"),
) -> dict[str, Any]:
    """Every requested arm difference, per language and pooled over both.

    Each interval carries its own `separated` flag so the artifact cannot be read as claiming
    an effect whose interval includes zero.
    """
    out: dict[str, Any] = {}
    for language in (*sorted({row.language for row in measurements}), "both"):
        rows = (
            list(measurements)
            if language == "both"
            else [row for row in measurements if row.language == language]
        )
        if not rows:
            continue
        entry: dict[str, Any] = {}
        for left, right in pairs:
            for metric in metrics:
                key = f"{left}_minus_{right}"
                interval = contrast(
                    [getattr(row.scores[left], metric) for row in rows],
                    [getattr(row.scores[right], metric) for row in rows],
                )
                entry[f"{key}.{metric}"] = {**interval, "separated": separated(interval)}
        out[language] = entry
    return out


# --------------------------------------------------------------------------------------
# The reranker on this machine
# --------------------------------------------------------------------------------------


def machine() -> Machine:
    """The hardware and thread count, read rather than assumed."""
    import torch

    return Machine(
        cpu_count=os.cpu_count() or 0,
        torch_threads=torch.get_num_threads(),
        torch_interop_threads=torch.get_num_interop_threads(),
        torch_version=torch.__version__,
        gpu_available=torch.cuda.is_available(),
        gpu_device_count=torch.cuda.device_count(),
        platform=platform.platform(),
        python=platform.python_version(),
    )


_IS_WINDOWS: Final = sys.platform.startswith("win")
"""Whether this is Windows, as an opaque boolean.

Deliberately not `sys.platform == "win32"`: a type checker narrows that comparison on a
Windows host, which makes every non-Windows branch below it dead code that no longer
type-checks — and the non-Windows branch is real, just not on this machine.
"""


class _ProcessMemoryCounters(ctypes.Structure):
    """The subset of Windows' `PROCESS_MEMORY_COUNTERS` this measurement reads.

    Declared locally rather than pulled from a package: `psutil` is present in this
    environment only transitively, has no type stubs, and a measurement tool that imports a
    dependency the project does not declare is a tool that stops working the day an unrelated
    package drops it.
    """

    _fields_ = (
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    )


def _windows_memory() -> tuple[float, float]:
    """`(current, peak)` working-set size in megabytes, on Windows."""
    counters = _ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    kernel32 = ctypes.windll.kernel32
    ok = kernel32.K32GetProcessMemoryInfo(
        kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
    )
    if not ok:
        return (0.0, 0.0)
    return (float(counters.WorkingSetSize) / 1e6, float(counters.PeakWorkingSetSize) / 1e6)


def memory_megabytes() -> tuple[float, float]:
    """`(current, peak)` resident set size in megabytes, on whichever platform this is.

    Peak rather than current is what a memory budget is stated against: a cross-encoder's
    high-water mark is set while its weights load and by the largest batch it ever scores, and
    a current reading taken afterwards would report neither. `ru_maxrss` is KiB on Linux and
    bytes on macOS, which is the one place this function has to know the difference.
    """
    if _IS_WINDOWS:
        return _windows_memory()
    # Imported dynamically because `resource` does not exist on Windows, which the branch
    # above has already taken: a static import would be a module that cannot be imported on
    # the one platform this measurement runs on.
    module = importlib.import_module("resource")
    peak = float(module.getrusage(module.RUSAGE_SELF).ru_maxrss)
    megabytes = peak / (1e6 if sys.platform == "darwin" else 1024.0)
    return (megabytes, megabytes)


def rss_megabytes() -> float:
    """This process's current resident set size, in megabytes."""
    return memory_megabytes()[0]


def peak_rss_megabytes() -> float:
    """This process's high-water resident set size, in megabytes."""
    return memory_megabytes()[1]


def build_stage(settings: AppSettings) -> Reranker:
    """The stage the configured settings produce, through `rerank.build` rather than around it."""
    return rerank_module.build(
        settings.retrieval_reranker_model, model_type=settings.retrieval_reranker_type
    )


def probe_batch(pool: Sequence[Work], count: int) -> list[Work]:
    """`count` works repeating `pool` when it is shorter, keeping the pool's own texts.

    Latency is a function of how many pairs are scored and how many tokens they carry; it is
    not a function of which works they are. Padding with invented text would misstate the
    token length the production path actually pays for, so a list longer than the pool cycles
    the pool.
    """
    if not pool:
        return []
    return [pool[index % len(pool)] for index in range(count)]


def distinguished(works: Sequence[Work]) -> list[Passage]:
    """Passages with a distinct chunk id per position.

    The library maps its results back by index and `rerankers` may deduplicate identical
    documents, so a probe list repeating a work has to repeat its *text* but not its id.
    """
    return [
        Passage(
            chunk_id=uuid.uuid5(UUID_NAMESPACE, f"probe:{index}:{work.key}"),
            document_id=uuid.uuid5(UUID_NAMESPACE, f"document:{work.key}"),
            document_title=work.title or work.key,
            text=(work.abstract or work.title or work.key).strip(),
            disclosure=SourceKind.ACADEMIC.disclosure,
            score=0.0,
        )
        for index, work in enumerate(works)
    ]


async def measure_load(
    settings: AppSettings,
    stage: Reranker,
    question: str,
    sample: Sequence[Work],
    *,
    rss_before_build: float,
    rss_after_build: float,
) -> dict[str, Any]:
    """Model load time once per process, and the memory it costs.

    The load happens inside `rerankers`' factory, which `CrossEncoderReranker` reaches on the
    first call rather than at construction, so load time is the difference between the first
    call and every call after it — measured that way rather than by timing a factory call the
    production path never makes. The two RSS readings around `build` are supplied by the caller
    because the stage is built once for the whole measurement, as production builds it once per
    process; the point of reporting them is that constructing the adapter is free and loading
    the weights is not.
    """
    passages = distinguished(probe_batch(list(sample) or [placeholder_work()], 10))
    started = time.perf_counter()
    await stage.rerank(question, passages)
    first = time.perf_counter() - started
    started = time.perf_counter()
    await stage.rerank(question, passages)
    second = time.perf_counter() - started
    loaded = rss_megabytes()
    return {
        "model": settings.retrieval_reranker_model,
        "model_type": settings.retrieval_reranker_type,
        "is_configured": stage.is_configured,
        "is_cross_encoder": isinstance(stage, rerank_module.CrossEncoderReranker),
        "first_call_seconds": round(first, 3),
        "second_call_seconds": round(second, 4),
        "rss_mb_before_build": round(rss_before_build, 1),
        "rss_mb_after_build": round(rss_after_build, 1),
        "rss_mb_after_load": round(loaded, 1),
        "rss_mb_delta_from_load": round(loaded - rss_before_build, 1),
        "rss_mb_peak_after_load": round(peak_rss_megabytes(), 1),
        "candidate_count_in_load_probe": len(passages),
    }


def placeholder_work() -> Work:
    """A work to probe with when the evidence holds no pool for the language at all."""
    return Work(
        key="doi:10.0/probe",
        rank=0,
        title="probe",
        abstract="probe",
        passage="",
        url="",
        doi="",
        authors=(),
        year=None,
        venue="",
        language="en",
    )


async def measure_latency(
    settings: AppSettings,
    stage: Reranker,
    *,
    questions: Mapping[str, str],
    pools: Mapping[str, Sequence[Work]],
    counts: Sequence[int] = LATENCY_COUNTS,
    repeats: int = LATENCY_REPEATS,
) -> dict[str, Any]:
    """Latency percentiles per language and per candidate count, on this machine."""
    results: dict[str, Any] = {}
    peak = peak_rss_megabytes()
    for language in sorted(questions):
        pool = list(pools.get(language, ()))
        if not pool:
            continue
        question = questions[language]
        results[language] = {}
        for count in counts:
            passages = distinguished(probe_batch(pool, count))
            await stage.rerank(question, passages)
            samples: list[float] = []
            for _ in range(repeats):
                started = time.perf_counter()
                await stage.rerank(question, passages)
                samples.append((time.perf_counter() - started) * 1000.0)
                peak = max(peak, rss_megabytes())
            results[language][str(count)] = {
                "repeats": repeats,
                "p50_ms": round(percentile(samples, 0.50), 1),
                "p90_ms": round(percentile(samples, 0.90), 1),
                "p95_ms": round(percentile(samples, 0.95), 1),
                "min_ms": round(min(samples), 1),
                "max_ms": round(max(samples), 1),
                "mean_ms": round(statistics.fmean(samples), 1),
                "ms_per_candidate": round(statistics.fmean(samples) / count, 3),
            }
    return {"by_language": results, "peak_rss_mb": round(peak, 1)}


class RaisingRanker:
    """A `rerankers` model whose every call fails, for the raising-inference probe."""

    def rank(self, *, query: str, docs: list[str], doc_ids: list[int]) -> Any:
        raise RuntimeError("the cross-encoder failed")


async def measure_degradation(
    settings: AppSettings, stage: Reranker, question: str, sample: Sequence[Work]
) -> dict[str, Any]:
    """What the stage does when it cannot load, when inference raises, and when it runs out of time.

    Three separate questions with three separate answers, and the third is the one that does not
    come out the way the design claims: a model that will not load and a model that raises both
    return the input order, but a model that is merely *slow* is bounded by the rung's own
    `asyncio.wait_for`, which cancels the ranking stage and discards the rung's evidence rather
    than falling back to the fused order. See
    `tests/eulen/knowledge/external/test_rerank_degradation.py`, which asserts that against the
    real `AcademicSource`.
    """
    passages = distinguished(probe_batch(list(sample) or [placeholder_work()], 10))
    baseline = tuple(passages)

    # 1. A model identifier nothing can resolve. The first call pays for the failed load and
    # disables the stage permanently; the second must not pay again.
    unreachable = rerank_module.build("BAAI/eulen-reranker-that-does-not-exist")
    started = time.perf_counter()
    first = await unreachable.rerank(question, baseline)
    first_seconds = time.perf_counter() - started
    started = time.perf_counter()
    second = await unreachable.rerank(question, baseline)
    second_seconds = time.perf_counter() - started

    # 2. A ranker that loaded and then raises on every call.
    raising = rerank_module.CrossEncoderReranker(RERANK_MODEL)
    raising._ranker = RaisingRanker()
    raised = await raising.rerank(question, baseline)

    # 3. A loaded ranker that is merely slow, bounded the way the rung bounds it.
    await stage.rerank(question, baseline[:1])
    oversized = distinguished(probe_batch(list(sample) or [placeholder_work()], 200))
    try:
        await asyncio.wait_for(stage.rerank(question, oversized), timeout=0.001)
    except TimeoutError:
        timed_out = "TimeoutError"
    else:  # pragma: no cover — a 1 ms bound over 200 pairs cannot be met
        timed_out = "no timeout raised"

    return {
        "unloadable_model": {
            "model": "BAAI/eulen-reranker-that-does-not-exist",
            "first_call_seconds": round(first_seconds, 3),
            "second_call_seconds": round(second_seconds, 4),
            "first_call_kept_input_order": first == baseline,
            "second_call_kept_input_order": second == baseline,
            "load_retried_on_every_call": second_seconds > max(0.05, first_seconds / 10),
        },
        "inference_raises": {"kept_input_order": raised == baseline},
        "timeout": {
            "stage_raises": timed_out,
            "rung_consequence": (
                "an AcademicSource ranking timeout is recorded as CapabilityState.ERROR with no "
                "passages, not as a fall back to the fused order — the rung's evidence is "
                "discarded, which is a defect against the documented degradation claim"
            ),
        },
    }


async def grade_missing(
    settings: AppSettings,
    *,
    queries: Mapping[str, dict[str, Any]],
    pending: Mapping[str, Sequence[Work]],
    grades: dict[tuple[str, str], int],
    output: Path,
    limit: int,
    label: str,
) -> dict[str, Any]:
    """Grade pool members the campaign never saw, and append them beside the campaign's grades.

    Written to its own file rather than to `free-stack-grades-v1.jsonl`: the campaign's grades
    are shared evidence, and appending to them would make this measurement's pool a permanent
    part of somebody else's denominator.

    Bounded by `limit`, because a pool of fifty over a hundred queries is five thousand
    gradings — this is a measurement, not a corpus burn.
    """
    from openai import AsyncOpenAI

    if settings.inference_api_key is None or settings.inference_base_url is None:
        return {"graded": 0, "skipped": "no inference endpoint configured"}
    if limit <= 0:
        return {"graded": 0, "skipped": "grading disabled by --max-gradings 0"}

    items: list[tuple[str, Work]] = []
    for query_id in sorted(pending):
        for work in pending[query_id]:
            if (query_id, work.key) not in grades:
                items.append((query_id, work))
    items = items[:limit]
    if not items:
        return {"graded": 0, "skipped": "every pool member already had a grade"}

    client = AsyncOpenAI(api_key=settings.inference_api_key, base_url=settings.inference_base_url)
    semaphore = asyncio.Semaphore(GRADING_CONCURRENCY)
    batches = [items[start : start + GRADE_BATCH] for start in range(0, len(items), GRADE_BATCH)]
    tokens = {"input": 0, "output": 0}

    async def one(batch: list[tuple[str, Work]]) -> list[tuple[str, Work, int]]:
        query_id = batch[0][0]
        works = [work for _, work in batch]
        async with semaphore:
            marks, usage = await grade_batch(client, settings, queries[query_id], works)
        if usage is not None:
            tokens["input"] += int(getattr(usage, "input_tokens", 0) or 0)
            tokens["output"] += int(getattr(usage, "output_tokens", 0) or 0)
        return [(query_id, work, mark) for (_, work), mark in zip(batch, marks, strict=True)]

    outcomes = await asyncio.gather(*(one(batch) for batch in batches))
    written = 0
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("a", encoding="utf-8") as handle:
        for group in outcomes:
            for query_id, work, mark in group:
                if mark < 0:
                    continue
                grades[(query_id, work.key)] = mark
                handle.write(
                    json.dumps(
                        {
                            "query_id": query_id,
                            "key": work.key,
                            "grade": mark,
                            "title": work.title[:200],
                            "grader": label,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                written += 1
    return {
        "graded": written,
        "requested": len(items),
        "batches": len(batches),
        "concurrency": GRADING_CONCURRENCY,
        "tokens": tokens,
    }


# --------------------------------------------------------------------------------------
# The reranker measurement
# --------------------------------------------------------------------------------------


def candidate_sensitivity(
    measurements: Sequence[QueryMeasurement], grades: Mapping[tuple[str, str], int], arm: str
) -> dict[str, Any]:
    """nDCG@10 as the reranker is given deeper and shallower *pre-rerank* prefixes.

    The question `retrieval_rerank_candidates = 40` answers is not "how many candidates does
    the model see" but "how deep a prefix is worth scoring before the gain flattens". A prefix
    of depth `d` is fed to the stage, the stage's order is cut back to ten, and the metric is
    taken; the curve is what says whether the bound is above or below the flattening point.
    """
    by_language = sorted({row.language for row in measurements})
    out: dict[str, Any] = {}
    for language in by_language:
        rows = [row for row in measurements if row.language == language]
        depths = sorted({len(row.pool) for row in rows})
        curve: dict[str, Any] = {}
        for depth in depths:
            values = [
                ndcg(
                    row.orderings[arm][: min(depth, len(row.pool))],
                    grades,
                    row.query_id,
                    row.pool[: min(depth, len(row.pool))],
                )
                for row in rows
            ]
            curve[str(depth)] = {
                "queries": len(rows),
                "ndcg_at_10": round(statistics.fmean(values), 4),
            }
        out[language] = curve
    return out


async def rerank(limit_queries: int, max_gradings: int) -> int:
    """Measure the cross-encoder against the graded evidence that already exists."""
    settings = load_settings()
    rows = load_raw()
    queries = load_query_texts()
    grades = load_grades(GRADES, RERANK_GRADES)

    after: dict[tuple[str, str], RawDiscovery] = {
        (row.language, row.query_id): row for row in rows if row.arm == "after"
    }
    chosen: dict[str, list[RawDiscovery]] = {"en": [], "ar": []}
    for (language, query_id), record in sorted(after.items()):
        if queries.get(query_id, {}).get("language") != language:
            continue
        if limit_queries and len(chosen[language]) >= limit_queries:
            continue
        chosen[language].append(record)

    ceiling = settings.retrieval_rerank_candidates
    pools: dict[str, dict[str, tuple[Work, ...]]] = {"en": {}, "ar": {}}
    pending: dict[str, list[Work]] = {}
    for language, records in chosen.items():
        for record in records:
            full = fused_order(record.language, record.per_provider, record.works)
            if not full:
                continue
            shortlist = full[: max(1, ceiling)]
            pools[language][record.query_id] = shortlist
            missing = [work for work in shortlist if (record.query_id, work.key) not in grades]
            if missing:
                pending[record.query_id] = missing

    grading = await grade_missing(
        settings,
        queries=queries,
        pending=pending,
        grades=grades,
        output=RERANK_GRADES,
        limit=max_gradings,
        label="free_stack_rerank",
    )

    sample_pool = next(
        (pool for pool in pools["ar"].values() if pool), next(iter(pools["en"].values()), ())
    )
    # One stage for the whole measurement, exactly as the runtime builds one per process: four
    # separate `build` calls would pay four model loads and would also report a load time that
    # no deployment ever sees.
    rss_before_build = rss_megabytes()
    stage = build_stage(settings)
    rss_after_build = rss_megabytes()
    load = await measure_load(
        settings,
        stage,
        queries["ar-01"]["text"],
        sample_pool,
        rss_before_build=rss_before_build,
        rss_after_build=rss_after_build,
    )
    latency = await measure_latency(
        settings,
        stage,
        questions={
            language: queries[records[0].query_id]["text"]
            for language, records in chosen.items()
            if records
        },
        pools={
            language: [
                work for pool in list(pools[language].values())[:LATENCY_QUERIES] for work in pool
            ]
            for language in pools
        },
    )
    degradation = await measure_degradation(settings, stage, queries["ar-01"]["text"], sample_pool)
    measurements: list[QueryMeasurement] = []
    per_query: dict[str, Any] = {}
    for language, records in chosen.items():
        for record in records:
            pool = pools[language].get(record.query_id)
            if not pool:
                continue
            labelled = tuple(work for work in pool if (record.query_id, work.key) in grades)
            if not labelled:
                continue
            by_chunk = {uuid.uuid5(UUID_NAMESPACE, work.key): work for work in labelled}
            reranked_passages = await stage.rerank(
                queries[record.query_id]["text"], [passage_of(work) for work in labelled]
            )
            orderings = {
                "fused": labelled,
                "reranked": order_from_passages(reranked_passages, by_chunk),
                "uuid": uuid_order(labelled),
            }
            if len(orderings["reranked"]) != len(labelled):
                raise RuntimeError(
                    f"{record.query_id}: the reranker returned "
                    f"{len(orderings['reranked'])} of {len(labelled)} candidates"
                )
            measurement = measure_query(
                language=language,
                query_id=record.query_id,
                pool=labelled,
                orderings=orderings,
                grades=grades,
            )
            measurements.append(measurement)
            per_query[record.query_id] = {
                "pool": len(labelled),
                "pool_before_labelling": len(pool),
                **{
                    arm: {
                        "ndcg": round(measurement.scores[arm].ndcg, 4),
                        "relevant": measurement.scores[arm].relevant,
                        "returned": measurement.scores[arm].returned,
                        "top": [work.key for work in measurement.orderings[arm][:LIMIT]],
                    }
                    for arm in ORDERINGS
                },
            }

    arms = {arm: summarise(measurements, arm) for arm in ORDERINGS}
    comparisons = contrasts(
        measurements, (("reranked", "fused"), ("fused", "uuid"), ("reranked", "uuid"))
    )
    document = {
        "_set": "free-stack-rerank-v1",
        "_at": datetime.now(UTC).isoformat(),
        "_what": (
            "The multilingual cross-encoder §10.5's rerank stage runs, measured on the candidate "
            "pools the free-stack campaign already produced: ranking quality with and without it, "
            "Arabic and English separately, its latency and memory on this machine, its "
            "sensitivity to the number of candidates it is given, and what it does when it "
            "cannot load, raises, or runs out of time."
        ),
        "_evidence": {
            "raw": str(RAW),
            "grades": str(GRADES),
            "grading": (
                "the production model on the production route, 0-3 against the question on the "
                "work's own title and abstract; item 6's grader and prompt, unchanged"
            ),
            "relevant_at": RELEVANT_AT,
            "depth": LIMIT,
            "precision_denominator": "the works an arm returned, not the fixed depth",
            "pool": (
                "the frozen fused order cut to retrieval_rerank_candidates, rebuilt from the "
                "campaign's per-provider lists where they exist"
            ),
            "per_provider_available": bool(next(iter(after.values())).has_providers)
            if after
            else False,
            "bootstrap": {"resamples": BOOTSTRAP, "seed": SEED},
        },
        "_pool_source": (
            "per-provider lists, so the pool is the real pre-rerank order and the reranker's "
            "selection is measured"
            if all(record.has_providers for records in chosen.values() for record in records)
            else "returned works only, so the pool is ten deep and only the reordering is measured"
        ),
        "_configuration": {
            "retrieval_reranker_model": settings.retrieval_reranker_model,
            "retrieval_reranker_type": settings.retrieval_reranker_type,
            "retrieval_rerank_candidates": ceiling,
        },
        "_machine": asdict(machine()),
        "load": load,
        "latency": latency,
        "degradation": degradation,
        "grading": grading,
        "arms": arms,
        "comparisons": comparisons,
        "candidate_sensitivity": {
            arm: candidate_sensitivity(measurements, grades, arm) for arm in ("fused", "reranked")
        },
        "queries_measured": {language: len(records) for language, records in chosen.items()},
        "per_query": per_query,
    }
    RERANK_REPORT.parent.mkdir(parents=True, exist_ok=True)
    RERANK_REPORT.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(arms, indent=2, ensure_ascii=False))  # noqa: T201 — this is a CLI
    print(json.dumps(comparisons, indent=2, ensure_ascii=False))  # noqa: T201 — this is a CLI
    return 0


# --------------------------------------------------------------------------------------
# The translation path
# --------------------------------------------------------------------------------------


def router_messages(question: str) -> tuple[Message, ...]:
    """The classifier's request, as the production router shapes it.

    The turn's own system prompt and history are not replayed here — this is not a conversation
    — but the two messages that carry the *ask* are: the student's message, and the router's
    instruction appended after it (§9.4 rule 1, append never prepend). Everything the answer
    depends on, `ROUTING_INSTRUCTION`'s wording and `RoutingDecision`'s schema, is the
    production artifact rather than a copy.
    """
    return (
        Message.user(question),
        Message.user(instruction(tuple(SourceKind), escalation=False)),
    )


async def translate_terms(count: int) -> int:
    """Ask the production router, on the production stack, for each Arabic query's English terms.

    This is the path production takes: the same `ROUTING_INSTRUCTION`, the same
    `RoutingDecision` schema and the same `StructuredOutput` stack the request path uses. What
    is not reproduced is the surrounding conversation and the Redis cache — the cache would
    suppress exactly the per-query variation this measurement exists to observe, and the
    history cannot exist for a query set that has none.
    """
    settings = load_settings()
    queries = stratified_arabic_queries(count)
    structured = StructuredOutput(build_inference_client(settings))
    existing: dict[str, dict[str, Any]] = {}
    if TERMS.exists():
        for line in TERMS.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                existing[row["query_id"]] = row

    TERMS.parent.mkdir(parents=True, exist_ok=True)
    calls = 0
    with TERMS.open("a", encoding="utf-8") as handle:
        for query_row in queries:
            query_id = query_row["id"]
            if query_id in existing:
                continue
            messages = router_messages(query_row["text"])
            started = time.perf_counter()
            result = await structured.parse(
                InferenceRequest(
                    messages=messages,
                    purpose=Purpose.ROUTER,
                    effort=effort_for(Purpose.ROUTER, None),
                ),
                RoutingDecision,
            )
            elapsed = time.perf_counter() - started
            calls += 1
            decision = result.value
            handle.write(
                json.dumps(
                    {
                        "query_id": query_id,
                        "language": query_row["language"],
                        "discipline": query_row.get("discipline", ""),
                        "question": query_row["text"],
                        "detected_language": decision.detected_language,
                        "retrieval_terms": decision.retrieval_terms,
                        "retrieval_phrases": decision.retrieval_phrases,
                        "latency_ms": round(elapsed * 1000.0, 1),
                        "fallback_used": result.fallback_used,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            handle.flush()
            print(  # noqa: T201 — this is a CLI
                f"{query_id}: {decision.retrieval_terms} | {decision.retrieval_phrases}",
                flush=True,
            )
    print(f"translation calls made: {calls}")  # noqa: T201 — this is a CLI
    return 0


def load_terms() -> dict[str, dict[str, Any]]:
    """Every generated term set, by query id."""
    if not TERMS.exists():
        return {}
    rows: dict[str, dict[str, Any]] = {}
    for line in TERMS.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            rows[row["query_id"]] = row
    return rows


def build_providers(
    client: httpx2.AsyncClient, settings: AppSettings
) -> dict[str, AcademicProvider]:
    """The academic providers, keyed by vendor name, built exactly as the runtime builds them.

    Imported here rather than at module scope so that `rerank`, which reaches no provider at
    all, is unaffected by a provider module that is mid-edit — which is not hypothetical: this
    tool was first run while `providers/springer.py` carried a syntax-level defect from an
    unrelated change, and a module-scope import made the reranker measurement un-runnable for
    a reason that had nothing to do with the reranker.
    """
    from eulen.knowledge.external.providers.arxiv import ArxivProvider
    from eulen.knowledge.external.providers.crossref import CrossrefProvider
    from eulen.knowledge.external.providers.doaj import DoajProvider
    from eulen.knowledge.external.providers.openalex import OpenAlexProvider
    from eulen.knowledge.external.providers.pubmed import PubMedProvider
    from eulen.knowledge.external.providers.springer import SpringerProvider

    providers: tuple[AcademicProvider, ...] = (
        OpenAlexProvider(
            client, api_key=settings.openalex_api_key, mailto=settings.crossref_contact_email
        ),
        DoajProvider(client),
        CrossrefProvider(client, contact_email=settings.crossref_contact_email),
        PubMedProvider(
            client,
            api_key=settings.pubmed_api_key,
            contact_email=settings.crossref_contact_email,
        ),
        ArxivProvider(client),
        SpringerProvider(client, api_key=settings.springer_nature_api_key),
    )
    return {provider.name: provider for provider in providers}


async def translate_discover(max_queries: int) -> int:
    """Ask the four English-only providers the translated terms, and record what they returned.

    **No OpenAlex call is made here, deliberately.** OpenAlex and DOAJ are on `plans.ARABIC`
    with and without a translation — `requires_translation` is `False` for both — so the
    translated arm's incremental effect is entirely in the four providers below. Reusing the
    campaign's recorded OpenAlex and DOAJ lists for the same queries therefore reproduces the
    unstranlated arm exactly instead of re-buying it, which matters because OpenAlex is metered
    and the day's allowance is shared.
    """
    settings = load_settings()
    terms = load_terms()
    queries = stratified_arabic_queries(max_queries)
    selected = [row for row in queries if row["id"] in terms]
    if not selected:
        print("no generated terms; run translate-terms first")  # noqa: T201 — this is a CLI
        return 2
    limiters = {name: Limiter(rate) for name, rate in RATES.items()}
    calls: list[ProviderCall] = []

    async with httpx2.AsyncClient(
        headers={"User-Agent": settings.fetch_user_agent}, timeout=60.0
    ) as client:
        providers = build_providers(client, settings)
        for query_row in selected:
            query_id = query_row["id"]
            term_row = terms[query_id]
            translated = (
                *term_row.get("retrieval_terms", []),
                *term_row.get("retrieval_phrases", []),
            )
            plan = query.build(query_row["text"], language="ar", translated=translated)
            policies = plans.select(
                "ar",
                available=frozenset(providers),
                translated=bool(plan.translated),
            )
            # The plan table is what decides which providers a translation opens; this asserts
            # the harness is measured against the shipping rule rather than a list this file
            # happens to hold.
            opened = tuple(policy.provider for policy in policies if policy.requires_translation)
            if opened != TRANSLATION_PROVIDERS:
                raise RuntimeError(f"the plan now opens {opened}, not {TRANSLATION_PROVIDERS}")

            async def one(
                policy: plans.ProviderPlan,
                *,
                plan: query.QueryPlan = plan,
                query_id: str = query_id,
            ) -> ProviderCall:
                provider = providers[policy.provider]
                await limiters[policy.provider].acquire()
                started = time.perf_counter()
                try:
                    candidates = await provider.search(
                        plan,
                        policy=policy,
                        language="ar",
                        limit=LIMIT,
                        timeout=30.0,
                    )
                except Exception as error:
                    return ProviderCall(
                        query_id=query_id,
                        provider=policy.provider,
                        error=type(error).__name__,
                        latency_ms=(time.perf_counter() - started) * 1000.0,
                        calls=1,
                    )
                return ProviderCall(
                    query_id=query_id,
                    provider=policy.provider,
                    works=to_works(candidates),
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    calls=1,
                )

            started = time.perf_counter()
            harvested = await asyncio.gather(*(one(policy) for policy in policies))
            wall = (time.perf_counter() - started) * 1000.0
            for call in harvested:
                calls.append(call)
            print(  # noqa: T201 — this is a CLI
                f"{query_id}: " + " ".join(f"{c.provider}={len(c.works)}" for c in harvested),
                flush=True,
            )
            calls.append(
                ProviderCall(
                    query_id=query_id,
                    provider="__wall__",
                    latency_ms=wall,
                    calls=len(harvested),
                )
            )

    TRANSLATED_RAW.parent.mkdir(parents=True, exist_ok=True)
    with TRANSLATED_RAW.open("a", encoding="utf-8") as handle:
        for call in calls:
            handle.write(json.dumps(asdict(call), ensure_ascii=False) + "\n")
    print(f"wrote {TRANSLATED_RAW} — {len(calls)} call rows")  # noqa: T201 — this is a CLI
    return 0


def load_provider_calls() -> dict[str, dict[str, ProviderCall]]:
    """The live translated-provider calls, by query id and provider."""
    calls: dict[str, dict[str, ProviderCall]] = {}
    if not TRANSLATED_RAW.exists():
        return calls
    for line in TRANSLATED_RAW.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        call = ProviderCall(
            query_id=payload["query_id"],
            provider=payload["provider"],
            works=[Work(**work) for work in payload.get("works") or ()],
            latency_ms=float(payload.get("latency_ms") or 0.0),
            error=payload.get("error"),
            calls=int(payload.get("calls") or 0),
        )
        calls.setdefault(call.query_id, {})[call.provider] = call
    return calls


def arm_pool(
    per_provider: Mapping[str, Sequence[Work]], language: str, *, cut: int = LIMIT
) -> tuple[Work, ...]:
    """One arm's returned works: the production fusion over its own provider lists, cut to depth."""
    return fused_order(language, per_provider)[:cut]


def provider_attribution(
    per_provider: Mapping[str, Sequence[Work]], top: Sequence[Work]
) -> dict[str, Any]:
    """Which providers returned each of an arm's top works, and who is unique.

    The point of the table is the translated arm's *noise*: a provider that contributed only
    works nothing else returned is either adding independent evidence or adding confident
    noise, and only the grades can say which.
    """
    owners: dict[str, list[str]] = {}
    for provider, works in per_provider.items():
        for work in works:
            owners.setdefault(work.key, []).append(provider)
    contribution: dict[str, Any] = {}
    for provider in sorted(per_provider):
        returned = {work.key for work in per_provider[provider]}
        contribution[provider] = {
            "returned": len(returned),
            "unique_to_provider": sum(1 for key in returned if len(owners[key]) == 1),
            "in_top": sum(1 for work in top if provider in owners.get(work.key, ())),
        }
    return contribution


async def translate_report(limit_queries: int, max_gradings: int) -> int:
    """Compose both arms, grade what is new, and report the paired difference.

    The Arabic-only arm is the campaign's own recorded result for the same query — the same
    `query.build` analysis, the same two providers, the same rungs — and the translated arm is
    that plus the four providers a translation opens. The two differ in exactly one thing, which
    is what makes the paired comparison a comparison of the translation rather than of two
    campaigns.
    """
    settings = load_settings()
    rows = load_raw()
    queries = load_query_texts()
    terms = load_terms()
    calls = load_provider_calls()
    max_queries = limit_queries if limit_queries else 13
    chosen = [row for row in stratified_arabic_queries(max_queries) if row["id"] in terms]
    campaign: dict[str, RawDiscovery] = {
        row.query_id: row for row in rows if row.arm == "after" and row.language == "ar"
    }

    grades = load_grades(GRADES, RERANK_GRADES)
    per_arm: dict[str, dict[str, tuple[Work, ...]]] = {"arabic_only": {}, "translated": {}}
    pending: dict[str, list[Work]] = {}
    translation_queries: list[dict[str, Any]] = []

    for query_row in chosen:
        query_id = query_row["id"]
        record = campaign.get(query_id)
        if record is None or not record.has_providers:
            continue
        arabic_surfaces = {name: works for name, works in record.per_provider.items() if works}
        live = calls.get(query_id, {})
        translated_surfaces = {
            name: call.works
            for name, call in live.items()
            if name != "__wall__" and call.works and call.error is None
        }
        if not translated_surfaces:
            continue
        per_arm["arabic_only"][query_id] = arm_pool(arabic_surfaces, "ar")
        per_arm["translated"][query_id] = arm_pool({**arabic_surfaces, **translated_surfaces}, "ar")
        translation_queries.append(
            {
                "query_id": query_id,
                "discipline": query_row.get("discipline", ""),
                "question": query_row["text"],
                "terms": terms[query_id].get("retrieval_terms", []),
                "phrases": terms[query_id].get("retrieval_phrases", []),
                "arabic_surfaces": sorted(arabic_surfaces),
                "translated_surfaces": sorted(translated_surfaces),
                "provider_failures": {
                    name: call.error for name, call in live.items() if call.error is not None
                },
                "campaign_failures": dict(record.failures),
            }
        )
        for arm in per_arm:
            for work in per_arm[arm][query_id]:
                if (query_id, work.key) not in grades:
                    pending.setdefault(query_id, []).append(work)

    if not translation_queries:
        print(  # noqa: T201 — this is a CLI
            "no comparable queries: the campaign recorded no per-provider lists, or the "
            "translated arm has not been discovered yet"
        )
        return 2

    grading = await grade_missing(
        settings,
        queries=queries,
        pending=pending,
        grades=grades,
        output=RERANK_GRADES,
        limit=max_gradings,
        label="free_stack_translation",
    )

    measurements: list[QueryMeasurement] = []
    per_query: dict[str, Any] = {}
    for entry in translation_queries:
        query_id = entry["query_id"]
        orderings = {arm: pools[query_id] for arm, pools in per_arm.items()}
        union = tuple(dict.fromkeys([*orderings["arabic_only"], *orderings["translated"]]))
        labelled = [work for work in union if (query_id, work.key) in grades]
        if not labelled or any(
            (query_id, work.key) not in grades for work in orderings["arabic_only"]
        ):
            continue
        measurement = measure_query(
            language="ar",
            query_id=query_id,
            pool=labelled,
            orderings=orderings,
            grades=grades,
        )
        measurements.append(measurement)
        top_only = {work.key for work in orderings["arabic_only"]}
        top_translated = {work.key for work in orderings["translated"]}
        per_query[query_id] = {
            "arabic_only": {
                "top": [work.key for work in orderings["arabic_only"]],
                "ndcg": round(measurement.scores["arabic_only"].ndcg, 4),
                "relevant": measurement.scores["arabic_only"].relevant,
                "returned": measurement.scores["arabic_only"].returned,
                "contribution": provider_attribution(
                    {
                        name: works
                        for name, works in campaign[query_id].per_provider.items()
                        if works
                    },
                    orderings["arabic_only"],
                ),
            },
            "translated": {
                "top": [work.key for work in orderings["translated"]],
                "ndcg": round(measurement.scores["translated"].ndcg, 4),
                "relevant": measurement.scores["translated"].relevant,
                "returned": measurement.scores["translated"].returned,
                "contribution": provider_attribution(
                    {
                        **{
                            name: works
                            for name, works in campaign[query_id].per_provider.items()
                            if works
                        },
                        **{
                            name: call.works
                            for name, call in calls.get(query_id, {}).items()
                            if name != "__wall__" and call.works and call.error is None
                        },
                    },
                    orderings["translated"],
                ),
            },
            "added_by_translation": {
                "top_keys": sorted(top_translated - top_only),
                "relevant_added": sum(
                    1
                    for work in orderings["translated"]
                    if work.key not in top_only
                    and grades.get((query_id, work.key), -1) >= RELEVANT_AT
                ),
                "relevant_lost": sum(
                    1
                    for work in orderings["arabic_only"]
                    if work.key not in top_translated
                    and grades.get((query_id, work.key), -1) >= RELEVANT_AT
                ),
            },
            "noise": noise_table(
                query_id,
                grades,
                {
                    name: call.works
                    for name, call in calls.get(query_id, {}).items()
                    if name != "__wall__"
                },
                campaign[query_id].per_provider,
            ),
        }

    arms = {arm: summarise(measurements, arm) for arm in ("arabic_only", "translated")}
    comparisons = contrasts(measurements, (("translated", "arabic_only"),))
    only = {arm: summarise(measurements, arm) for arm in ("arabic_only",)}
    document = {
        "_set": "free-stack-translation-v1",
        "_at": datetime.now(UTC).isoformat(),
        "_what": (
            "The Arabic translation path end to end: whether routing the router's English terms "
            "to the four English-only providers returns material additional evidence for an "
            "Arabic question, at what cost in noise, latency and request amplification, and "
            "whether it beats the Arabic-only path on the same queries with the same identity "
            "rule and the same grader."
        ),
        "_evidence": {
            "raw": str(RAW),
            "grades": {str(GRADES), str(RERANK_GRADES)},
            "terms": str(TERMS),
            "translated_calls": str(TRANSLATED_RAW),
            "relevant_at": RELEVANT_AT,
            "depth": LIMIT,
            "precision_denominator": "the works an arm returned, not the fixed depth",
            "bootstrap": {"resamples": BOOTSTRAP, "seed": SEED},
            "arabic_surfaces": (
                "reused from the free-stack campaign's recorded `after` arm for the same query — "
                "identical request shape, zero additional OpenAlex spend"
            ),
        },
        "_arms": {
            "arabic_only": (
                "query.build(translated=()) -> plans.select(translated=False) -> OpenAlex and DOAJ "
                "in Arabic -> fusion.fuse"
            ),
            "translated": (
                "the router's English terms -> query.build(translated=terms) -> "
                "plans.select(translated=True) -> the same two Arabic surfaces plus Crossref, "
                "PubMed, Springer and arXiv asked in English -> fusion.fuse"
            ),
        },
        "_router": {
            "instruction_source": "eulen.knowledge.routing.instruction",
            "schema_source": "eulen.knowledge.routing.RoutingDecision",
            "stack": "eulen.inference.structured.StructuredOutput over build_inference_client",
            "source_menu": [kind.value for kind in SourceKind],
            "history_replayed": False,
            "cache_bypassed": True,
            "translation_calls": len(
                [
                    row
                    for row in terms.values()
                    if row["query_id"] in {q["id"] for q in translation_queries}
                ]
            ),
        },
        "_spend": spend_summary(calls, translation_queries, grading),
        "arms": arms,
        "comparisons": comparisons,
        "single_arm_levels": only,
        "queries": translation_queries,
        "per_query": per_query,
    }
    TRANSLATION_REPORT.parent.mkdir(parents=True, exist_ok=True)
    TRANSLATION_REPORT.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(arms, indent=2, ensure_ascii=False))  # noqa: T201 — this is a CLI
    print(json.dumps(comparisons, indent=2, ensure_ascii=False))  # noqa: T201 — this is a CLI
    return 0


def noise_table(
    query_id: str,
    grades: Mapping[tuple[str, str], int],
    translated: Mapping[str, Sequence[Work]],
    arabic: Mapping[str, Sequence[Work]],
) -> dict[str, Any]:
    """How much of what the translated providers added is relevant, and how much is confident noise.

    The honest risk this answers: a translation can produce plausible terms that are lexically
    wrong for an academic index, and a wrong term returns records that *look* like results. The
    table separates works only the translated providers returned from works the Arabic surfaces
    also returned, and reports the grade distribution of each.
    """
    arabic_keys = {work.key for works in arabic.values() for work in works}
    table: dict[str, Any] = {}
    for provider in sorted(translated):
        keys = {work.key for work in translated[provider] if work.key not in arabic_keys}
        graded = [grades[(query_id, key)] for key in keys if (query_id, key) in grades]
        table[provider] = {
            "works_only_this_provider": len(keys),
            "graded": len(graded),
            "relevant": sum(1 for grade in graded if grade >= RELEVANT_AT),
            "relevance_rate": (
                round(sum(1 for grade in graded if grade >= RELEVANT_AT) / len(graded), 4)
                if graded
                else None
            ),
        }
    return table


def spend_summary(
    calls: Mapping[str, Mapping[str, ProviderCall]],
    queries: Sequence[Mapping[str, Any]],
    grading: Mapping[str, Any],
) -> dict[str, Any]:
    """What the translated arm cost: provider calls, OpenAlex searches, inference calls.

    OpenAlex is reported separately and as zero-by-construction: the Arabic surfaces are reused
    from the campaign rather than re-bought, and saying so is more useful than a total that
    hides which part of the bill was avoided.
    """
    per_provider: dict[str, Any] = {}
    for query_id in {entry["query_id"] for entry in queries}:
        for name, call in calls.get(query_id, {}).items():
            if name == "__wall__":
                continue
            entry = per_provider.setdefault(
                name, {"calls": 0, "works": 0, "errors": 0, "mean_latency_ms": []}
            )
            entry["calls"] += call.calls
            entry["works"] += len(call.works)
            entry["errors"] += 1 if call.error else 0
            entry["mean_latency_ms"].append(round(call.latency_ms, 1))
    for entry in per_provider.values():
        latencies = entry.pop("mean_latency_ms")
        entry["median_latency_ms"] = round(statistics.median(latencies), 1) if latencies else None
    return {
        "queries": len(queries),
        "live_provider_calls": per_provider,
        "openalex_search_calls_made_by_this_measurement": 0,
        "translation_inference_calls": len(queries),
        "grading": dict(grading),
    }


# --------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    quality = sub.add_parser("rerank", help="reranker quality, latency, sensitivity, degradation")
    quality.add_argument("--limit-queries", type=int, default=0, help="queries per language")
    quality.add_argument(
        "--max-gradings",
        type=int,
        default=3000,
        help="ceiling on new (query, work) gradings this run may make",
    )

    terms = sub.add_parser("translate-terms", help="generate the router's English terms")
    terms.add_argument("--queries", type=int, default=13, help="Arabic queries to classify")

    discover = sub.add_parser("translate-discover", help="ask the English-only providers")
    discover.add_argument("--queries", type=int, default=13, help="Arabic queries to search")

    report = sub.add_parser("translate-report", help="compose both arms and compare them")
    report.add_argument("--queries", type=int, default=13, help="Arabic queries to compare")
    report.add_argument("--max-gradings", type=int, default=3000)

    arguments = parser.parse_args(argv)
    if arguments.command == "rerank":
        return asyncio.run(rerank(arguments.limit_queries, arguments.max_gradings))
    if arguments.command == "translate-terms":
        return asyncio.run(translate_terms(arguments.queries))
    if arguments.command == "translate-discover":
        return asyncio.run(translate_discover(arguments.queries))
    if arguments.command == "translate-report":
        return asyncio.run(translate_report(arguments.queries, arguments.max_gradings))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
