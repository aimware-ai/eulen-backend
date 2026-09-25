"""The headline pairing: the final Arabic configuration against the campaign's own `before` arm.

The subset ablation compared each subset against the *current* Arabic route (0.289). The headline in
the report is against item 6's baseline arm, which is a different comparator and needs its own
interval rather than an arithmetic difference of two means.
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
CHOSEN = ("openalex", "crossref")

CAMPAIGN = REPOSITORY_ROOT / "eval/papers/free-stack-raw-v1.jsonl"
TRANSLATED = REPOSITORY_ROOT / "eval/papers/free-stack-translated-raw-v1.jsonl"
GRADES = REPOSITORY_ROOT / "eval/papers/free-stack-grades-v1.jsonl"
OUT = REPOSITORY_ROOT / "eval/launch/free_stack_arabic_final.json"


def table() -> dict[tuple[str, str], int]:
    marks: dict[tuple[str, str], int] = {}
    for line in GRADES.read_text(encoding="utf-8").splitlines():
        if line.strip():
            stored = json.loads(line)
            marks[(stored["query_id"], stored["key"])] = stored["grade"]
    return marks


def precision(works: list[Work], marks: dict[tuple[str, str], int], query_id: str) -> float:
    if not works:
        return 0.0
    return sum(1 for w in works if marks.get((query_id, w.key), -1) >= RELEVANT_AT) / len(works)


def ndcg(works: list[Work], marks: dict[tuple[str, str], int], query_id: str) -> float:
    gains = [max(0, marks.get((query_id, w.key), 0)) for w in works]
    dcg = sum((2**g - 1) / math.log2(i + 2) for i, g in enumerate(gains))
    ideal = sorted(gains, reverse=True)
    idcg = sum((2**g - 1) / math.log2(i + 2) for i, g in enumerate(ideal))
    return dcg / idcg if idcg else 0.0


def main() -> int:
    from eulen.knowledge.external.fusion import fuse

    marks = table()
    before: dict[str, list[Work]] = {}
    for line in CAMPAIGN.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.strip():
            continue
        payload = json.loads(line)
        if payload["arm"] == "before" and payload["language"] == "ar":
            before[payload["query_id"]] = [Work(**work) for work in payload["works"]]

    recorded: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for line in TRANSLATED.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.strip():
            continue
        payload = json.loads(line)
        recorded[payload["query_id"]] = dict(payload["per_provider"].items())

    ids = sorted(set(before) & set(recorded))
    before_p = [precision(before[q][:DEPTH], marks, q) for q in ids]
    before_n = [ndcg(before[q][:DEPTH], marks, q) for q in ids]

    after_p: list[float] = []
    after_n: list[float] = []
    for query_id in ids:
        ranked = {
            name: tuple(
                as_candidate(Work(**cast(Any, work))) for work in recorded[query_id].get(name, [])
            )
            for name in CHOSEN
        }
        ranked = {name: works for name, works in ranked.items() if works}
        fused = to_works(fuse(ranked, weights=dict.fromkeys(ranked, 1.0)))[:DEPTH]
        after_p.append(precision(fused, marks, query_id))
        after_n.append(ndcg(fused, marks, query_id))

    out: dict[str, Any] = {
        "_set": "free-stack-arabic-final-v1",
        "_what": (
            "The final Arabic configuration (OpenAlex + DOAJ across the campaign, plus Crossref in "
            "translated terms) against the campaign's own `before` arm, paired on the same 50 "
            "embedded queries. This is the headline pairing; `free_stack_translation_subsets.json` "
            "compares the same subset against the *current* Arabic route instead."
        ),
        "configuration": list(CHOSEN),
        "queries": len(ids),
    }
    for name, b, a in (("precision", before_p, after_p), ("ndcg", before_n, after_n)):
        interval = paired(a, b, random.Random(SEED))
        out[name] = {
            "before_mean": statistics.mean(b),
            "after_mean": statistics.mean(a),
            "difference": interval["difference"],
            "low": interval["low"],
            "high": interval["high"],
            "separated": interval["low"] > 0 or interval["high"] < 0,
            "n": interval["n"],
        }
        print(  # noqa: T201
            f"{name}: {statistics.mean(b):.4f} -> {statistics.mean(a):.4f} "
            f"{interval['difference']:+.4f} [{interval['low']:+.4f}, {interval['high']:+.4f}] "
            f"{'SEPARATED' if out[name]['separated'] else 'includes zero'}"
        )

    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {OUT}")  # noqa: T201
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
