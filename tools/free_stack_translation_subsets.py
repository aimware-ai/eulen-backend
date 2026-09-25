"""Does Arabic exceed 0.289 with a *subset* of the translated providers?

The measured arm added four providers and got worse: 73 relevant works arrived, and precision@10
fell from 0.289 to 0.213. That is not a translation failure — the translated term sets are sound
and Crossref answered 55% of its positions relevant. It is a fusion result: rank-fair RRF treats
PubMed's 8th position (3.4% of its positions relevant) as comparable to OpenAlex's 8th (21%), so
PubMed's volume displaces better-ranked Arabic evidence.

Under equal weights the fix cannot be a smaller weight — a weight below ~0.87 is an elimination, not
a preference. So the mechanism has to be tested by participation instead: what happens if only the
providers that answered well are asked?

This is a bounded ablation over four subsets, all derived offline from the recorded per-provider
lists. It is not a weight search, and no threshold is tuned: the subsets are the provider sets the
routing table already names, and the reason to try Crossref alone is that it measured highest.
"""

from __future__ import annotations

import json
import math
import random
import statistics
from typing import Any, cast

from tools.free_stack_ablation import as_candidate
from tools.free_stack_retrieval import RELEVANT_AT, to_works
from tools.paper_retrieval_comparison import Work, paired
from tools.paths import REPOSITORY_ROOT

SEED = 20260919
DEPTH = 10
CAMPAIGN = REPOSITORY_ROOT / "eval/papers/free-stack-raw-v1.jsonl"
TRANSLATED = REPOSITORY_ROOT / "eval/papers/free-stack-translated-raw-v1.jsonl"
GRADES = REPOSITORY_ROOT / "eval/papers/free-stack-grades-v1.jsonl"
OUT = REPOSITORY_ROOT / "eval/launch/free_stack_translation_subsets.json"

SUBSETS = (
    ("openalex", ("openalex",)),
    ("openalex+crossref", ("openalex", "crossref")),
    ("openalex+crossref+springer", ("openalex", "crossref", "springer")),
    ("all four", ("openalex", "crossref", "pubmed", "springer")),
)


def grades() -> dict[tuple[str, str], int]:
    marks: dict[tuple[str, str], int] = {}
    for line in GRADES.read_text(encoding="utf-8").splitlines():
        if line.strip():
            stored = json.loads(line)
            marks[(stored["query_id"], stored["key"])] = stored["grade"]
    return marks


def precision(works: list[Work], marks: dict[tuple[str, str], int], query_id: str) -> float:
    if not works:
        return 0.0
    return sum(1 for work in works if marks.get((query_id, work.key), -1) >= RELEVANT_AT) / len(
        works
    )


def ndcg(works: list[Work], marks: dict[tuple[str, str], int], query_id: str) -> float:
    gains = [max(0, marks.get((query_id, work.key), 0)) for work in works]
    dcg = sum((2**gain - 1) / math.log2(rank + 2) for rank, gain in enumerate(gains))
    ideal = sorted(gains, reverse=True)
    idcg = sum((2**gain - 1) / math.log2(rank + 2) for rank, gain in enumerate(ideal))
    return dcg / idcg if idcg else 0.0


def main() -> int:
    from eulen.knowledge.external.fusion import fuse

    marks = grades()

    baseline: dict[str, list[Work]] = {}
    for line in CAMPAIGN.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.strip():
            continue
        payload = json.loads(line)
        if payload["arm"] == "after" and payload["language"] == "ar":
            baseline[payload["query_id"]] = [Work(**work) for work in payload["works"]]

    recorded: dict[str, dict[str, list[dict[str, object]]]] = {}
    for line in TRANSLATED.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.strip():
            continue
        payload = json.loads(line)
        recorded[payload["query_id"]] = dict(payload["per_provider"].items())

    ids = sorted(set(baseline) & set(recorded))
    before_p = [precision(baseline[q][:DEPTH], marks, q) for q in ids]
    before_n = [ndcg(baseline[q][:DEPTH], marks, q) for q in ids]
    print(f"queries={len(ids)}")  # noqa: T201
    print(  # noqa: T201
        f"baseline (current Arabic route): P@10={statistics.mean(before_p):.4f} "
        f"nDCG@10={statistics.mean(before_n):.4f}\n"
    )

    result: dict[str, object] = {
        "_set": "free-stack-translation-subsets-v1",
        "_what": (
            "Arabic precision@10 and nDCG@10 for four provider subsets, fused offline from "
            "the same recorded per-provider answers with equal weights, against the current "
            "Arabic route. Bounded: these are the provider sets the routing table already names."
        ),
        "baseline_precision": statistics.mean(before_p),
        "baseline_ndcg": statistics.mean(before_n),
        "subsets": {},
    }

    for label, names in SUBSETS:
        after_p: list[float] = []
        after_n: list[float] = []
        for query_id in ids:
            ranked = {
                name: tuple(
                    as_candidate(Work(**cast(Any, work)))
                    for work in recorded[query_id].get(name, [])
                )
                for name in names
            }
            ranked = {name: works for name, works in ranked.items() if works}
            if not ranked:
                after_p.append(0.0)
                after_n.append(0.0)
                continue
            fused = to_works(fuse(ranked, weights=dict.fromkeys(ranked, 1.0)))[:DEPTH]
            after_p.append(precision(fused, marks, query_id))
            after_n.append(ndcg(fused, marks, query_id))

        entry: dict[str, object] = {
            "providers": list(names),
            "precision_mean": statistics.mean(after_p),
            "ndcg_mean": statistics.mean(after_n),
        }
        pairs = (("precision", before_p, after_p), ("ndcg", before_n, after_n))
        for metric, before, after in pairs:
            interval = paired(after, before, random.Random(SEED))
            entry[metric] = {
                "difference": interval["difference"],
                "low": interval["low"],
                "high": interval["high"],
                "separated": interval["low"] > 0 or interval["high"] < 0,
                "n": interval["n"],
            }
        result["subsets"][label] = entry  # type: ignore[index]

        p = entry["precision"]
        n = entry["ndcg"]
        assert isinstance(p, dict) and isinstance(n, dict)
        print(  # noqa: T201
            f"{label:28} P@10={entry['precision_mean']:.4f} {p['difference']:+.4f} "
            f"[{p['low']:+.4f}, {p['high']:+.4f}] {'SEP' if p['separated'] else '   '}  "
            f"nDCG={entry['ndcg_mean']:.4f} {n['difference']:+.4f} "
            f"[{n['low']:+.4f}, {n['high']:+.4f}] {'SEP' if n['separated'] else '   '}"
        )

    out = OUT
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\nwrote {out}")  # noqa: T201
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
