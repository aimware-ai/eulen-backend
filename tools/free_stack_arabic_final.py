"""The headline pairing: the final Arabic configuration against the campaign's own `before` arm.

The subset ablation compared each subset against the *current* Arabic route (0.289). The headline in
the report is against item 6's baseline arm, which is a different comparator and needs its own
interval rather than an arithmetic difference of two means.
"""

from __future__ import annotations

import json
import random
import statistics
from typing import Any, cast

from tools.free_stack_ablation import ndcg_returned, precision_at_10
from tools.free_stack_retrieval import (
    arm_works,
    as_candidate,
    load_grades,
    per_provider_lists,
    to_works,
)
from tools.paper_retrieval_comparison import Work, paired
from tools.paths import REPOSITORY_ROOT

SEED = 20260919
DEPTH = 10
CHOSEN = ("openalex", "crossref")

CAMPAIGN = REPOSITORY_ROOT / "eval/papers/free-stack-raw-v1.jsonl"
TRANSLATED = REPOSITORY_ROOT / "eval/papers/free-stack-translated-raw-v1.jsonl"
GRADES = REPOSITORY_ROOT / "eval/papers/free-stack-grades-v1.jsonl"
OUT = REPOSITORY_ROOT / "eval/launch/free_stack_arabic_final.json"


def main() -> int:
    from eulen.knowledge.external.fusion import fuse

    marks = load_grades(GRADES)
    before = arm_works(CAMPAIGN, arm="before", language="ar")
    recorded = per_provider_lists(TRANSLATED)

    ids = sorted(set(before) & set(recorded))
    before_p = [precision_at_10(before[q][:DEPTH], marks, q) for q in ids]
    before_n = [ndcg_returned(before[q][:DEPTH], marks, q) for q in ids]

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
        after_p.append(precision_at_10(fused, marks, query_id))
        after_n.append(ndcg_returned(fused, marks, query_id))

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
