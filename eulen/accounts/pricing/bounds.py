"""The hard bound on what one model call can cost (§18.5).

**Every call carries `max_tokens`, so every call has a ceiling.** Settlement charges what a
call actually cost, and the cost ceiling is asked before it runs; neither is safe unless the most a
call can cost is a number known beforehand. The output side is bounded here, per reasoning
level, from configuration measured against the largest outputs this product has produced
(`config.base.inference_max_output_tokens`). The input side is bounded by the prompt
itself, which is assembled — and therefore estimated — before the call is made
(`eulen.inference.metered` estimates it; this module only inflates it).

**The input estimate is inflated by `INPUT_TOLERANCE`, and the figure is measured.** The
estimate counts text with the provider's own tokenizer (`inference.tokens`), exactly; what it
approximates is the rendering of tool declarations and tool calls, which the route does not
publish. 1.25 was measured against a coarser estimator — over 1,091 recorded generations the
provider's count never exceeded that one by more than 1.198× (`eval/thinking/runs/`) — and an
exact text count can only sit closer to the bill, so it remains a bound. An estimate the provider
exceeds anyway is not absorbed: the difference is charged, and the student's balance
carries it (`eulen.accounts.ledger.settle`).

**Bounded at the uncached rate.** Which part of a prompt the provider will read from its
cache is only known from the usage block it returns, so a bound assumes none of it is.

**Pure arithmetic, deliberately.** This package is imported by metering, and metering is
imported by the inference layer; a bound that imported the inference layer back would be
an import cycle. The one fact it needs from there — which reasoning level is being bounded —
it takes as the level's wire value, which is also how configuration names the caps.
"""

from __future__ import annotations

import math
from decimal import ROUND_CEILING, Decimal
from typing import Final

from config.base import AppSettings
from eulen.accounts.pricing.catalog import ModelPrice

INPUT_TOLERANCE: Final = Decimal("1.25")
"""How far above the local estimate a provider's input count may land before it is an
overrun. Measured maximum 1.198× (`eval/thinking/runs/`)."""


EMBEDDING_SEGMENT_CHARACTERS: Final = 120_000
"""The most characters sent to the text embedder as one input. It refuses 131,072 or more whatever
their tokens come to (`eval/reservations/probe/42761682558/`), and text that tokenizes sparsely can
reach that long before it reaches the token limit below."""

EMBEDDING_SEGMENT_TOKENS: Final = 26_214
"""The most estimated tokens sent to the text embedder as one input: its 32,768-token context over
`INPUT_TOLERANCE`, so a text the estimate undercounts by the full tolerance still fits. A longer
text is embedded in pieces and pooled, so all of it is read (`chat.runtime.build_embedder`)."""


OUTPUT_TOLERANCE: Final = Decimal("1.07")
"""How far past its `max_tokens` a call is taken to be able to write. Measured maximum 1.063×:
17,007 output tokens reported against the 16,000 sent, the one such turn in 1,091
(`eval/thinking/runs/primary.jsonl`, §18.5). Only what guards the cost ceiling uses it; a cap
sent to the provider is the configured one."""


def output_cap(settings: AppSettings, level: str) -> int:
    """The `max_tokens` every call at reasoning `level` carries
    (`config.base.inference_max_output_tokens`, which startup checks covers every level)."""
    try:
        return settings.inference_max_output_tokens[level]
    except KeyError:
        raise ValueError(f"No output cap is configured for reasoning level {level!r}.") from None


def input_bound(estimated_tokens: int) -> int:
    """The most input tokens a prompt estimated at `estimated_tokens` is taken to hold."""
    if estimated_tokens < 0:
        raise ValueError("A token estimate is never negative.")
    return int(
        (Decimal(estimated_tokens) * INPUT_TOLERANCE).to_integral_value(rounding=ROUND_CEILING)
    )


def output_bound(max_output_tokens: int) -> int:
    """The most output a call sent with `max_tokens` is taken to be able to write."""
    return int(
        (Decimal(max_output_tokens) * OUTPUT_TOLERANCE).to_integral_value(rounding=ROUND_CEILING)
    )


def call_bound_usd(
    price: ModelPrice, *, estimated_input_tokens: int, max_output_tokens: int
) -> Decimal:
    """The most one call can cost: its input bound uncached plus its full output cap."""
    return price.cost_usd(
        input_tokens=input_bound(estimated_input_tokens),
        output_tokens=max_output_tokens if price.output_per_million is not None else 0,
    )


def billed_minutes(seconds: float) -> int:
    """The minutes a hosted-browser session is billed for: whole minutes, rounded up, with
    the one-minute minimum every session carries (`eulen/accounts/pricing/catalog.toml`)."""
    if seconds < 0:
        raise ValueError("A session never lasts a negative time.")
    return max(1, math.ceil(seconds / 60))


__all__ = [
    "INPUT_TOLERANCE",
    "OUTPUT_TOLERANCE",
    "billed_minutes",
    "call_bound_usd",
    "input_bound",
    "output_bound",
    "output_cap",
]
