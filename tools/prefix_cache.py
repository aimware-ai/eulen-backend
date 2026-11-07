"""§33.1 item 4: prefix-cache behaviour, pricing, and the Council layout comparison.

```
uv run python -m tools.prefix_cache --replays 4 --panelists 3
```

**What is already settled, and what is not.** §33.1 item 4 records the precondition as
answered on 2026-08-25: the route *does* report cached input separately, in whole
1,024-token blocks — "an identical 1,332-token prefix replayed came back as 308 uncached +
1,024 cached". Two questions remain, and this run answers both as far as they can be
answered:

1. **Whether the route *prices* cached input differently.** It cannot be read from a
   completion: the response reports tokens, not money. It is published instead — the served
   model's cached input is $0.006/M against $0.30/M uncached on DeepSeek
   (`eval/launch/deepseek_pricing.json`; the 2026-08-25 block measurement above was taken on
   the previous provider) — and the price catalog carries it
   (`eulen/accounts/pricing/catalog.toml`), so this run prices each layout's input and reports the
   saving in dollars. A model catalogued with no cached rate is billed at its full input
   rate, which can overstate a cost and never understate one.
2. **The Council layout comparison** (§32.32, §13.3). §32.32 makes panelists differ by a
   **trailing role message** rather than by a system prompt, and calls it "the single
   largest cost lever on this surface". That is a claim with a number behind it, and this
   is the run that produces the number: the same panel, once with the role appended and
   once with it prepended as a distinct system prompt, compared on cached input share.

**The prefix is sized above one cache block deliberately.** §33.1 item 4 is explicit that a
prefix below 1,024 tokens reports zero however often it is replayed — "a threshold rather
than an absence" — so a measurement taken under it answers nothing. `--prefix-tokens`
defaults comfortably above it and the run refuses a value beneath it rather than producing
a confident zero.

**Its spend is §18.9 Group D, `activity = prefix_cache_measurement`** (§32.72), recorded
with the provider's own reported `usage` through `tools/spend.py`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

import httpx2

from config import Environment, load_settings
from eulen.accounts.events.activity import Activity
from eulen.accounts.pricing.catalog import ModelPrice, default_catalog
from eulen.accounts.pricing.readiness import meter_for
from eulen.inference.tokens import count_text
from tools.spend import (
    CACHE_BLOCK_TOKENS,
    DevelopmentSpend,
    Usage,
    recorder,
    usage_from,
)

EXIT_OK: Final = 0
EXIT_UNRUNNABLE: Final = 2

SHARED_PREFIX_PARAGRAPH: Final = (
    "You are helping a student work through material from their course. "
    "Below is the shared context every panelist in this deliberation reads. "
)
"""The content that is identical across every call in a comparison.

Stands in for §8.2's region A plus the dynamic context snapshot — the part of a Council
fan-out that is genuinely shared, and therefore the part a prefix cache can serve.
"""

PANEL_QUESTION: Final = "Give your own answer to the question in the material above."

ROLE_INSTRUCTIONS: Final[tuple[str, ...]] = (
    "Answer as the panelist who prioritises what the source material actually says.",
    "Answer as the panelist who prioritises where the reasoning could be wrong.",
    "Answer as the panelist who prioritises what a student would find hardest here.",
    "Answer as the panelist who prioritises the practical next step.",
)
"""What distinguishes one panelist from another (§13.2).

Four, so `--panelists` up to four uses a genuinely different instruction per panelist
rather than the same string repeated — a comparison in which every panelist sent identical
bytes would measure deduplication rather than a layout.
"""


@dataclass(frozen=True, slots=True)
class Measurement:
    """Cached and uncached input across a set of calls."""

    label: str
    calls: int
    usage: Usage

    @property
    def cached_share(self) -> float | None:
        """Cached input as a share of all input, or `None` where nothing was measured."""
        total = self.usage.input_tokens + self.usage.cached_input_tokens
        return None if total == 0 else self.usage.cached_input_tokens / total

    def input_cost_usd(self, price: ModelPrice) -> Decimal:
        """What this layout's *input* cost, cached tokens at their own catalogued rate.

        Input only, deliberately. The layouts differ in how much of the prompt the route
        can serve from cache and in nothing else; folding output in would dilute the one
        thing being compared with a number that is the same either way.
        """
        return price.cost_usd(
            input_tokens=self.usage.input_tokens,
            cached_input_tokens=self.usage.cached_input_tokens,
        )

    def as_json(self, price: ModelPrice | None = None) -> dict[str, Any]:
        share = self.cached_share
        rendered: dict[str, Any] = {
            "layout": self.label,
            "calls": self.calls,
            "uncached_input_tokens": self.usage.input_tokens,
            "cached_input_tokens": self.usage.cached_input_tokens,
            "output_tokens": self.usage.output_tokens,
            "cached_share": None if share is None else round(share, 4),
        }
        if price is not None:
            rendered["input_cost_usd"] = str(self.input_cost_usd(price))
        return rendered


def build_prefix(prefix_tokens: int, *, nonce: str = "") -> str:
    """A shared prefix of approximately `prefix_tokens`, above one cache block.

    **`nonce` is what makes a measurement cold, and it is not decoration.** A prefix cache
    is shared across calls *and across runs*: the first measurement of a run populates it
    and every later one reads it, so three layouts measured against one prefix report the
    first layout's miss and two layouts' hits — and a second run of the whole tool reports
    a warm cache for everything. Measured that way the Council comparison inverted: a
    repeat run put `council_system_prompt` at 0.63 where the cold run had it at 0.00.

    A distinct nonce per measurement means each layout populates and reads only its own
    prefix, which is the only arrangement in which the numbers are comparable to each
    other.
    """
    per_paragraph = max(count_text(SHARED_PREFIX_PARAGRAPH), 1)
    repeats = max(prefix_tokens // per_paragraph, 1)
    return (
        f"{nonce}{SHARED_PREFIX_PARAGRAPH * repeats}"
        if nonce
        else SHARED_PREFIX_PARAGRAPH * repeats
    )


async def _call(
    client: Any, model: str, messages: list[dict[str, str]], spend: DevelopmentSpend
) -> Usage:
    completion = await client.chat.completions.create(model=model, messages=messages, max_tokens=64)
    usage = usage_from(getattr(completion, "usage", None))
    await spend.record(usage)
    return usage


async def _replays(
    client: Any, model: str, prefix: str, spend: DevelopmentSpend, *, replays: int
) -> Measurement:
    """The same prefix, sent `replays` times.

    **Sequentially, not concurrently.** A cache is populated by the first call and read by
    the ones after it; issuing them together would race the population and measure how many
    happened to arrive second rather than what a replay costs.
    """
    total = Usage()
    for _ in range(replays):
        total = total + await _call(
            client, model, [{"role": "user", "content": prefix + "\n\n" + PANEL_QUESTION}], spend
        )
    return Measurement(label="identical_replay", calls=replays, usage=total)


async def _council_layout(
    client: Any,
    model: str,
    prefix: str,
    spend: DevelopmentSpend,
    *,
    panelists: int,
    trailing: bool,
) -> Measurement:
    """One Council fan-out, with the panelist role appended or prepended (§32.32).

    `trailing=True` is the architecture's own layout: the shared prefix is byte-identical
    across panelists and the role arrives as a trailing message, so everything before it
    is cacheable. `trailing=False` is the layout §32.32 rules out — a distinct system
    prompt per panelist, which invalidates the cache in front of the shared content on
    every call.
    """
    total = Usage()
    for index in range(panelists):
        role = ROLE_INSTRUCTIONS[index % len(ROLE_INSTRUCTIONS)]
        messages = (
            [
                {"role": "user", "content": prefix + "\n\n" + PANEL_QUESTION},
                {"role": "user", "content": role},
            ]
            if trailing
            else [
                {"role": "system", "content": role},
                {"role": "user", "content": prefix + "\n\n" + PANEL_QUESTION},
            ]
        )
        total = total + await _call(client, model, messages, spend)
    return Measurement(
        label="council_trailing_role" if trailing else "council_system_prompt",
        calls=panelists,
        usage=total,
    )


async def run(*, replays: int, panelists: int, prefix_tokens: int) -> tuple[int, dict[str, Any]]:
    """Measure the replay, then both Council layouts, on one shared prefix."""
    if prefix_tokens < CACHE_BLOCK_TOKENS:
        return EXIT_UNRUNNABLE, {
            "error": (
                f"A prefix of {prefix_tokens} tokens is below the route's "
                f"{CACHE_BLOCK_TOKENS}-token cache block, so it reports zero cached input "
                "however often it is replayed (§33.1 item 4). That is a threshold, not an "
                "absence, and a measurement taken under it answers nothing."
            )
        }

    settings = load_settings(Environment.LOCAL)
    if settings.inference_base_url is None or settings.inference_model is None:
        return EXIT_UNRUNNABLE, {
            "error": "The inference provider is not configured, so there is nothing to measure."
        }
    price = meter_for(settings, default_catalog()).model_price(
        settings.inference_model, datetime.now(UTC)
    )

    from openai import AsyncOpenAI

    # One nonce per measurement, so no measurement is warmed by the one before it and a
    # second run of this tool is as cold as the first.
    run = uuid.uuid4().hex
    prefixes = {
        name: build_prefix(prefix_tokens, nonce=f"Run {run} measurement {name}. ")
        for name in ("replay", "trailing", "system_prompt")
    }
    async with httpx2.AsyncClient() as http:
        spend = recorder(settings, http, Activity.PREFIX_CACHE_MEASUREMENT)
        client = AsyncOpenAI(
            api_key=settings.inference_api_key or "",
            base_url=settings.inference_base_url,
            timeout=settings.inference_request_timeout_seconds,
        )
        model = settings.inference_model
        measurements = [
            await _replays(client, model, prefixes["replay"], spend, replays=replays),
            await _council_layout(
                client, model, prefixes["trailing"], spend, panelists=panelists, trailing=True
            ),
            await _council_layout(
                client,
                model,
                prefixes["system_prompt"],
                spend,
                panelists=panelists,
                trailing=False,
            ),
        ]
        await client.close()

    return EXIT_OK, {
        "activity": Activity.PREFIX_CACHE_MEASUREMENT.value,
        "measured_prefix_tokens": count_text(prefixes["replay"]),
        "cold_per_measurement": True,
        "cache_block_tokens": CACHE_BLOCK_TOKENS,
        "price_version": price.version,
        "input_prices_per_million": {
            "uncached": str(price.input_per_million),
            "cached": None
            if price.cached_input_per_million is None
            else str(price.cached_input_per_million),
        },
        "measurements": [measurement.as_json(price) for measurement in measurements],
        "council_saving": _council_saving(measurements, price),
        # Stated rather than computed, because it cannot be computed here: the response
        # reports tokens, not money. §33.1 item 4's remaining question is a *pricing*
        # question, and the honest output is the measured share plus the catalogued rate.
        "cached_input_priced_separately": price.cached_input_per_million is not None,
        "spend": spend.report(),
    }


def _council_saving(measurements: list[Measurement], price: ModelPrice) -> dict[str, Any] | None:
    """§32.32's claim, in money rather than in token counts.

    The item this tool answers decides "the size of Council's cost saving", and a cached
    share is only half of that: the other half is what a cached token costs, which was
    unknown until the provider's cached rate was established. With both, the two layouts are
    directly comparable on the same fan-out.
    """
    by_label = {m.label: m for m in measurements}
    trailing = by_label.get("council_trailing_role")
    prompted = by_label.get("council_system_prompt")
    if trailing is None or prompted is None:
        return None
    trailing_cost = trailing.input_cost_usd(price)
    prompted_cost = prompted.input_cost_usd(price)
    if prompted_cost <= 0:
        return None
    return {
        "what": (
            "Input cost of one Council fan-out under each layout (§32.32), on the same "
            "panel and the same shared prefix."
        ),
        "trailing_role_usd": str(trailing_cost),
        "system_prompt_usd": str(prompted_cost),
        "saved_usd": str(prompted_cost - trailing_cost),
        "saved_share": round(float((prompted_cost - trailing_cost) / prompted_cost), 4),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="prefix_cache", description="§33.1 item 4's prefix-cache measurement."
    )
    parser.add_argument("--replays", type=int, default=4)
    parser.add_argument("--panelists", type=int, default=3)
    parser.add_argument(
        "--prefix-tokens",
        type=int,
        default=4_096,
        help=f"Shared prefix size. Must be at least {CACHE_BLOCK_TOKENS}.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    status, payload = asyncio.run(
        run(
            replays=arguments.replays,
            panelists=arguments.panelists,
            prefix_tokens=arguments.prefix_tokens,
        )
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))  # noqa: T201 — this is a CLI
    return status


if __name__ == "__main__":
    sys.exit(main())
