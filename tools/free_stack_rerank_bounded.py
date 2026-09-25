"""Reranker quality on a bounded sample, sized so it finishes.

The full 50-per-language sweep at bound 10 did not complete: two independent attempts were killed
after roughly an hour, and at the measured 2.3-2.5 s per candidate that is the arithmetic working
against it rather than a failure of the harness — 50 queries x 2 languages x 10 candidates x 2.4 s
is about 40 minutes of pure model time on four CPU threads, and the process did not survive it.

So this measures fewer queries and says so. The paired interval will be wide and that is the honest
consequence; the latency figures already decide the production question, and a ranking gain nobody
can afford to compute cannot change it. What this can settle is whether a gain exists at all.

**Every runtime figure in the report is read from the run that wrote it.** The memory after load,
the torch build, the device, the thread count and the per-candidate cost were once literals copied
from one manual reading, so any later run would have reported that machine's numbers as its own.
They are measured now; `eval/launch/free_stack_rerank.json` predates the change and its values are
that one reading.
"""

from __future__ import annotations

import json
import math
import random
import statistics
import time
from typing import Any

from rerankers import Reranker as RerankerFactory

from tools.free_stack_ablation import as_candidate
from tools.free_stack_retrieval import RELEVANT_AT, load_queries, to_works
from tools.paper_retrieval_comparison import Work, paired
from tools.paths import REPOSITORY_ROOT

SEED = 20260919
DEPTH = 10
SAMPLE = 12
"""Queries per language. Twelve is what fits in the time the model actually takes."""

RAW = REPOSITORY_ROOT / "eval/papers/free-stack-raw-v1.jsonl"
GRADES = REPOSITORY_ROOT / "eval/papers/free-stack-grades-v1.jsonl"
OUT = REPOSITORY_ROOT / "eval/launch/free_stack_rerank.json"
MODEL = "BAAI/bge-reranker-v2-m3"


def marks() -> dict[tuple[str, str], int]:
    table: dict[tuple[str, str], int] = {}
    for line in GRADES.read_text(encoding="utf-8").splitlines():
        if line.strip():
            stored = json.loads(line)
            table[(stored["query_id"], stored["key"])] = stored["grade"]
    return table


def precision(works: list[Work], table: dict[tuple[str, str], int], query_id: str) -> float:
    if not works:
        return 0.0
    return sum(1 for w in works if table.get((query_id, w.key), -1) >= RELEVANT_AT) / len(works)


def ndcg(works: list[Work], table: dict[tuple[str, str], int], query_id: str) -> float:
    gains = [max(0, table.get((query_id, w.key), 0)) for w in works]
    dcg = sum((2**g - 1) / math.log2(i + 2) for i, g in enumerate(gains))
    ideal = sorted(gains, reverse=True)
    idcg = sum((2**g - 1) / math.log2(i + 2) for i, g in enumerate(ideal))
    return dcg / idcg if idcg else 0.0


def runtime_facts() -> dict[str, Any]:
    """What the model is running on, read from this process rather than written down."""
    import psutil
    import torch

    return {
        "rss_after_load_mb": round(psutil.Process().memory_info().rss / 2**20),
        "torch": str(torch.__version__),
        "cuda": bool(torch.cuda.is_available()),
        "threads": int(torch.get_num_threads()),
    }


def main() -> int:
    from eulen.knowledge.external.fusion import fuse

    table = marks()
    queries = {row["id"]: row for row in load_queries(0)}
    fused: dict[tuple[str, str], list[Work]] = {}
    for line in RAW.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.strip():
            continue
        payload = json.loads(line)
        if payload["arm"] != "after":
            continue
        ranked: dict[str, Any] = {
            name: tuple(as_candidate(Work(**work)) for work in works)
            for name, works in (payload.get("per_provider") or {}).items()
            if works
        }
        if ranked:
            fused[("after", payload["query_id"])] = to_works(
                fuse(ranked, weights=dict.fromkeys(ranked, 1.0))
            )

    started = time.perf_counter()
    ranker = RerankerFactory(MODEL, model_type="cross-encoder")
    load_seconds = time.perf_counter() - started
    print(f"load_seconds={load_seconds:.1f}", flush=True)  # noqa: T201

    report: dict[str, Any] = {
        "_set": "free-stack-rerank-v1",
        "_what": (
            "The multilingual cross-encoder measured where production applies it: after fusion, "
            "over the top ten fused candidates, scored with the canonical pooled grades. Offline. "
            "BOUNDED SAMPLE — see `sample_per_language`; the interval is wide by construction and "
            "does not by itself decide the production question, which the latency below does."
        ),
        "model": MODEL,
        "bound": DEPTH,
        "sample_per_language": SAMPLE,
        "load_seconds": round(load_seconds, 1),
        **runtime_facts(),
        "per_candidate_ms_measured": None,
        "results": {},
    }
    ranked_ms = 0.0
    ranked_candidates = 0

    for language in ("en", "ar"):
        ids = sorted(
            q for (arm, q) in fused if arm == "after" and queries[q]["language"] == language
        )
        ids = ids[:SAMPLE]
        before_p, after_p, before_n, after_n, latencies = [], [], [], [], []
        for query_id in ids:
            pool = fused[("after", query_id)][:DEPTH]
            if not pool:
                continue
            before_p.append(precision(pool, table, query_id))
            before_n.append(ndcg(pool, table, query_id))
            payload = [w.abstract or w.title or "(no text)" for w in pool]
            began = time.perf_counter()
            result = ranker.rank(queries[query_id]["text"], payload)
            latencies.append((time.perf_counter() - began) * 1000)
            ranked_ms += latencies[-1]
            ranked_candidates += len(payload)
            order = [
                str(getattr(e.document, "text", "") or getattr(e.document, "content", ""))
                for e in result.results
            ]
            bucket: dict[str, list[Work]] = {}
            for work, rendered in zip(pool, payload, strict=True):
                bucket.setdefault(rendered, []).append(work)
            ordered: list[Work] = []
            for rendered in order:
                if bucket.get(rendered):
                    ordered.append(bucket[rendered].pop(0))
            for work in pool:
                if work not in ordered:
                    ordered.append(work)
            page = ordered[:DEPTH]
            after_p.append(precision(page, table, query_id))
            after_n.append(ndcg(page, table, query_id))

        entry: dict[str, Any] = {
            "queries": len(before_p),
            "precision_before": statistics.mean(before_p),
            "precision_after": statistics.mean(after_p),
            "ndcg_before": statistics.mean(before_n),
            "ndcg_after": statistics.mean(after_n),
            "latency_p50_ms": round(statistics.median(latencies), 1),
            "latency_p90_ms": round(sorted(latencies)[int(0.9 * (len(latencies) - 1))], 1),
            "latency_mean_ms": round(statistics.mean(latencies), 1),
        }
        for name, before, after in (
            ("precision", before_p, after_p),
            ("ndcg", before_n, after_n),
        ):
            interval = paired(after, before, random.Random(SEED))
            entry[name] = {
                "difference": interval["difference"],
                "low": interval["low"],
                "high": interval["high"],
                "separated": interval["low"] > 0 or interval["high"] < 0,
                "n": interval["n"],
            }
        report["results"][language] = entry
        p = entry["precision"]
        n = entry["ndcg"]
        print(  # noqa: T201
            f"{language} n={entry['queries']} "
            f"P {entry['precision_before']:.3f}->{entry['precision_after']:.3f} "
            f"{p['difference']:+.4f} [{p['low']:+.4f}, {p['high']:+.4f}] "
            f"nDCG {entry['ndcg_before']:.3f}->{entry['ndcg_after']:.3f} "
            f"{n['difference']:+.4f} [{n['low']:+.4f}, {n['high']:+.4f}] "
            f"p50={entry['latency_p50_ms']:.0f}ms",
            flush=True,
        )

    report["per_candidate_ms_measured"] = (
        round(ranked_ms / ranked_candidates) if ranked_candidates else None
    )
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {OUT}", flush=True)  # noqa: T201
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
