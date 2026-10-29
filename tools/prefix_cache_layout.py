"""Does emitting retrieved passages after the history actually recover the prefix cache?

```
uv run --env-file .env python -m tools.prefix_cache_layout --turns 8 \
    --out eval/economics/cache_layout.json
```

**What is being measured, and why a replica rather than the turn path.** The quantity in
question is a property of the *provider's* prefix cache as a function of message order:
given a conversation that grows by two messages a turn and a retrieved block that changes
every turn, does putting the changing block before or after the stable history decide how
much of the prompt is served from cache? That is one variable, and isolating it means
sending the two layouts and nothing else. Driving the real `TurnRunner` twice would vary
retrieval, answer length and timing at the same time, and would measure their sum.

The replica is faithful where it matters: region A is the real `region_a(language)`, the
snapshot and passage blocks carry the real `CONTEXT_OPEN`/`CONTEXT_CLOSE` framing from
`inference/context.py`, the history grows at the measured rate (about 1,100 tokens a turn,
`eval/economics/REPORT.md`), and the passages are the measured size of a grounded turn's
region B.

**The two layouts are salted apart.** Each carries a distinct nonce inside region A, so the
second layout cannot inherit cache entries the first one warmed -- which would otherwise
hand whichever ran second a saving that had nothing to do with its order.

**Cheap by construction.** Every request asks for one output token, so the run pays for
input and nothing else: a 2 x 8-turn sweep is a few tenths of a cent.

**Every call is filed to §18.9's register** under `prefix_cache_measurement` (§32.72), with
the provider's own `usage`, exactly as `tools/prefix_cache.py` files its sibling measurement.
It used to report its cost only in its own output, which left the register a zero for spend
that happened.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import httpx2

from config import Environment, load_settings
from eulen.accounts.events.activity import Activity
from eulen.accounts.models import Language
from eulen.accounts.pricing.catalog import default_catalog
from eulen.accounts.pricing.readiness import meter_for
from eulen.inference.context import CONTEXT_CLOSE, CONTEXT_OPEN
from eulen.inference.prompt import region_a
from tools import clients
from tools.spend import DevelopmentSpend, recorder, usage_from

EXIT_OK: Final = 0
EXIT_UNRUNNABLE: Final = 2

HISTORY_TOKENS_PER_TURN: Final = 1130
"""Measured history growth: a visible answer (~1,000) plus the next question (~130)."""

PASSAGE_TOKENS: Final = 2281
"""Measured size of a grounded turn's retrieved block (`eval/economics/REPORT.md`)."""

SNAPSHOT_TOKENS: Final = 120
"""A student-knowledge snapshot with a profile and a few remembered facts."""

_WORD: Final = "photosynthesis chloroplast thylakoid gradient synthase oxidation "


def _filler(tokens: int, seed: str) -> str:
    """Roughly `tokens` tokens of stable prose, distinct per `seed`.

    Prose rather than repeated punctuation because a tokenizer compresses degenerate
    input, and a block that measured 2,281 tokens of filler must measure 2,281 tokens.
    """
    words = _WORD * (tokens // 6 + 2)
    return f"[{seed}] {words}"[: tokens * 6]


def _messages(turn: int, *, passages_last: bool, nonce: str) -> list[dict[str, str]]:
    """One turn's prompt, in the layout under test."""
    system = {"role": "system", "content": f"{region_a(Language.EN)}\n<!-- {nonce} -->"}
    snapshot = {
        "role": "user",
        "content": (
            f"{CONTEXT_OPEN}\n[student]\n{_filler(SNAPSHOT_TOKENS, 'snapshot')}\n{CONTEXT_CLOSE}"
        ),
    }
    history: list[dict[str, str]] = []
    for earlier in range(1, turn):
        history.append({"role": "user", "content": _filler(130, f"q{earlier}")})
        history.append({"role": "assistant", "content": _filler(1000, f"a{earlier}")})

    # The one volatile block: different passages every turn, as a grounded turn has.
    passages = {
        "role": "user",
        "content": (
            f"{CONTEXT_OPEN}\n[retrieved]\n{_filler(PASSAGE_TOKENS, f'passages-turn-{turn}')}"
            f"\n{CONTEXT_CLOSE}"
        ),
    }
    current = {"role": "user", "content": _filler(130, f"question-{turn}")}

    if passages_last:
        return [system, snapshot, *history, passages, current]
    return [system, snapshot, passages, *history, current]


async def _ask(
    http: httpx2.AsyncClient,
    settings: Any,
    messages: list[dict[str, str]],
    spend: DevelopmentSpend,
) -> dict[str, int]:
    body = {
        "model": settings.inference_model,
        "messages": messages,
        "max_tokens": 1,
        "reasoning_effort": "none",
    }
    response = await http.post(
        f"{settings.inference_base_url}/chat/completions",
        headers={"Authorization": f"Bearer {settings.inference_api_key}"},
        json=body,
    )
    response.raise_for_status()
    usage = response.json()["usage"]
    prompt = int(usage["prompt_tokens"])
    details = usage.get("prompt_tokens_details") or {}
    cached = int(details.get("cached_tokens") or 0)
    await spend.record(usage_from(usage))
    return {"prompt_tokens": prompt, "cached_tokens": cached, "uncached": prompt - cached}


async def run(*, turns: int) -> tuple[int, dict[str, Any]]:
    settings = load_settings(Environment.LOCAL)
    if settings.inference_base_url is None or settings.inference_model is None:
        return EXIT_UNRUNNABLE, {"error": "The inference provider is not configured."}

    layouts: dict[str, list[dict[str, int]]] = {}
    async with clients.web(timeout=120.0) as http:
        spend = recorder(settings, http, Activity.PREFIX_CACHE_MEASUREMENT)
        for name, passages_last in (
            ("passages_before_history", False),
            ("passages_after_history", True),
        ):
            nonce = uuid.uuid4().hex
            rows: list[dict[str, int]] = []
            for turn in range(1, turns + 1):
                measured = await _ask(
                    http,
                    settings,
                    _messages(turn, passages_last=passages_last, nonce=nonce),
                    spend,
                )
                measured["turn"] = turn
                rows.append(measured)
                print(  # noqa: T201 — this is a CLI
                    f"{name} turn {turn}: prompt={measured['prompt_tokens']} "
                    f"cached={measured['cached_tokens']}",
                    flush=True,
                )
            layouts[name] = rows
        spend_report = spend.report()

    price = meter_for(settings, default_catalog()).model_price(
        settings.inference_model, datetime.now(UTC)
    )

    def summarise(rows: list[dict[str, int]]) -> dict[str, Any]:
        prompt = sum(r["prompt_tokens"] for r in rows)
        cached = sum(r["cached_tokens"] for r in rows)
        cost = float(price.cost_usd(input_tokens=prompt - cached, cached_input_tokens=cached))
        return {
            "turns": len(rows),
            "prompt_tokens": prompt,
            "cached_tokens": cached,
            "cached_share": round(cached / prompt, 4) if prompt else 0.0,
            "input_cost_usd": round(cost, 8),
            "by_turn": [
                {
                    "turn": r["turn"],
                    "prompt_tokens": r["prompt_tokens"],
                    "cached_tokens": r["cached_tokens"],
                    "cached_share": round(r["cached_tokens"] / r["prompt_tokens"], 4)
                    if r["prompt_tokens"]
                    else 0.0,
                }
                for r in rows
            ],
        }

    before = summarise(layouts["passages_before_history"])
    after = summarise(layouts["passages_after_history"])
    saved = before["input_cost_usd"] - after["input_cost_usd"]
    return EXIT_OK, {
        "measurement": "prefix cache reuse as a function of message order",
        "model": settings.inference_model,
        "price_version": price.version,
        "rates_per_million": {
            "input": float(price.input_per_million),
            "cached": float(
                price.cached_input_per_million
                if price.cached_input_per_million is not None
                else price.input_per_million
            ),
        },
        "history_tokens_per_turn": HISTORY_TOKENS_PER_TURN,
        "passage_tokens": PASSAGE_TOKENS,
        "passages_before_history": before,
        "passages_after_history": after,
        "cached_share_before": before["cached_share"],
        "cached_share_after": after["cached_share"],
        "input_cost_saved_usd": round(saved, 8),
        "input_cost_saved_share": (
            round(saved / before["input_cost_usd"], 4) if before["input_cost_usd"] else 0.0
        ),
        "spend": spend_report,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="prefix_cache_layout",
        description="Measure prefix-cache reuse under both region-B emission orders.",
    )
    parser.add_argument("--turns", type=int, default=8)
    parser.add_argument("--out", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    code, payload = asyncio.run(run(turns=arguments.turns))
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if arguments.out is not None:
        arguments.out.parent.mkdir(parents=True, exist_ok=True)
        arguments.out.write_text(text + "\n", encoding="utf-8")
    print(text)  # noqa: T201 — this is a CLI
    return code


if __name__ == "__main__":
    sys.exit(main())
