"""Whether the hosted reranker improves the book library's ordering (§10.5, §32.109).

```
uv run python -m tools.retrieval_activation --out eval/reservations/activation/<run>
```

`cohere/rerank-5-fast` was selected by desk evaluation. This measures it on the versioned gold set
through the production client, against the same pipeline with no rerank stage. The decision rule
is `eval/reservations/activation/PREREGISTRATION.md`, written before any result existed.

**Nothing is shared with a working database**: the harness builds and drops its own, and the
reranker's calls are the only ones it pays for.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import sys
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import httpx2

from config import Environment, load_settings
from eulen.accounts.ledger import ModelCall
from eulen.accounts.pricing.catalog import ModelKey, default_catalog
from eulen.data.engine import Database
from eulen.inference.client import CredentialReference
from eulen.knowledge import rerank
from tools.evaluation import gold as gold_set
from tools.evaluation import tier1
from tools.scratch import ScratchDatabase

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
MODEL: Final = "cohere/rerank-5-fast"
BOOTSTRAP_SAMPLES: Final = 10_000
BOOTSTRAP_SEED: Final = 20261110
NON_INFERIORITY_MARGIN: Final = -0.01
"""The pre-registered margin: a language loses no more than this at the interval's lower end."""


class BudgetExceededError(RuntimeError):
    """The approved cap would be passed."""


def difference(
    baseline: Sequence[float], treated: Sequence[float], *, samples: int = BOOTSTRAP_SAMPLES
) -> dict[str, float]:
    """The mean paired difference, with a 95% percentile bootstrap interval."""
    deltas = [after - before for before, after in zip(baseline, treated, strict=True)]
    generator = random.Random(BOOTSTRAP_SEED)
    means = sorted(
        statistics.fmean(generator.choices(deltas, k=len(deltas))) for _ in range(samples)
    )
    return {
        "mean": statistics.fmean(deltas),
        "lower": means[int(0.025 * samples)],
        "upper": means[int(0.975 * samples) - 1],
        "pairs": len(deltas),
    }


def decide(comparison: dict[str, dict[str, float]]) -> dict[str, Any]:
    """The pre-registered rule: never worse in either language, and no loss overall."""
    worse = [
        language
        for language in ("en", "ar")
        if comparison[language]["lower"] < NON_INFERIORITY_MARGIN
    ]
    pooled = comparison["pooled"]["mean"]
    return {
        "adopt": not worse and pooled >= 0,
        "languages_not_shown_non_inferior": worse,
        "pooled_mean_difference": pooled,
        "margin": NON_INFERIORITY_MARGIN,
    }


async def evaluate(out: Path, budget: Decimal, *, k: int = tier1.DEFAULT_K) -> dict[str, Any]:
    settings = load_settings(Environment.LOCAL)
    if settings.database_url is None or settings.model_gateway_base_url is None:
        raise ValueError("A database and the model gateway are required.")
    key = settings.model_gateway_api_key
    if not key:
        raise ValueError("MODEL_GATEWAY_API_KEY is required.")
    price = default_catalog().model_price(
        ModelKey(provider="openrouter", model=MODEL, service_tier="standard"),
        datetime.fromisoformat("2026-11-10T00:00:00+00:00"),
    )
    spent: dict[str, Any] = {"usd": Decimal(0), "calls": 0, "tokens": 0}
    out.mkdir(parents=True, exist_ok=True)

    async def record(call: ModelCall) -> None:
        cost = price.cost_usd(input_tokens=call.input_tokens)
        spent["usd"] += cost
        spent["calls"] += 1
        spent["tokens"] += call.input_tokens
        if spent["usd"] > budget:
            raise BudgetExceededError(f"Spent ${spent['usd']}, past the ${budget} cap.")

    gold = gold_set.load(gold_set.default_directory(REPOSITORY_ROOT))
    scratch = ScratchDatabase(settings.database_url, prefix="eulen_activation")
    await scratch.create()
    try:
        scoped = settings.model_copy(update={"database_url": scratch.url})
        database = Database(scoped)
        try:
            async with database.session() as session:
                await tier1.load_corpus(session, gold)
            async with database.session() as session:
                baseline = await tier1.score(session, gold, k=k)
            async with httpx2.AsyncClient() as client:
                reranker = rerank.build(
                    model=MODEL,
                    base_url=settings.model_gateway_base_url,
                    credential=CredentialReference(
                        entry_point="retrieval_activation", read=lambda: key
                    ),
                    timeout_seconds=settings.retrieval_reranker_timeout_seconds,
                    max_retries=settings.retrieval_reranker_max_retries,
                    hedge_seconds=settings.retrieval_reranker_hedge_seconds,
                    http_client=client,
                    record=record,
                )
                async with database.session() as session:
                    treated = await tier1.score(session, gold, k=k, reranker=reranker)
        finally:
            await database.dispose()
    finally:
        await scratch.drop()

    by_query = {result.pair_id: result for result in treated.results}
    pairs = [(before, by_query[before.pair_id]) for before in baseline.results]
    comparison: dict[str, dict[str, float]] = {
        "pooled": difference([a.ndcg for a, _ in pairs], [b.ndcg for _, b in pairs])
    }
    for language in ("en", "ar"):
        scoped_pairs = [(a, b) for a, b in pairs if a.language == language]
        comparison[language] = difference(
            [a.ndcg for a, _ in scoped_pairs], [b.ndcg for _, b in scoped_pairs]
        )
    report = {
        "model": MODEL,
        "k": k,
        "metric": f"nDCG@{k}",
        "baseline": {
            "pooled": statistics.fmean(a.ndcg for a, _ in pairs),
        },
        "treated": {
            "pooled": statistics.fmean(b.ndcg for _, b in pairs),
        },
        "difference": comparison,
        "decision": decide(comparison),
        "spent": {key_: str(value) for key_, value in spent.items()},
    }
    (out / "report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tools.retrieval_activation", description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--budget-usd", type=Decimal, required=True)
    parser.add_argument("--k", type=int, default=10, help="The registered depth is 10.")
    args = parser.parse_args(argv)
    report = asyncio.run(evaluate(args.out, args.budget_usd, k=args.k))
    sys.stdout.write(json.dumps(report, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
