"""The hard bound on what one model call can cost (§18.5).

**Every call carries `max_tokens`, so every call has a ceiling.** Settlement charges what a
call actually cost, and a hold is taken before it runs; neither is safe unless the most a
call can cost is a number known beforehand. The output side is bounded here, per wire
effort, from configuration measured against the largest outputs this product has produced
(`config.base.inference_max_output_tokens_*`). The input side is bounded by the prompt
itself, which is assembled — and therefore estimated — before the call is made
(`eulen.inference.metered` estimates it; this module only inflates it).

**The input estimate is inflated by `INPUT_TOLERANCE`, and the figure is measured.** The
estimator is `tiktoken`'s `o200k_base` with a script correction (`inference.tokens`); over
1,091 recorded generations the provider's own count never exceeded the estimate by more
than 1.198× (`eval/thinking/runs/`). 1.25 covers every observation. An estimate the provider
exceeds anyway is not absorbed: the difference is charged, and the student's balance
carries it (`eulen.accounts.ledger.settle`).

**Bounded at the uncached rate.** Which part of a prompt the provider will read from its
cache is only known from the usage block it returns, so a bound assumes none of it is.

**Pure arithmetic, deliberately.** This package is imported by metering, and metering is
imported by the inference layer; a bound that imported the inference layer back would be
an import cycle. The one fact it needs from there — which wire effort is being bounded — it
takes as the effort's wire value, which is also how configuration names the caps.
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

_CAP_SETTING: Final[dict[str, str]] = {
    "low": "inference_max_output_tokens_low",
    "medium": "inference_max_output_tokens_medium",
    "high": "inference_max_output_tokens_high",
    "max": "inference_max_output_tokens_max",
}
"""Which setting bounds each wire effort. The keys are the route's own effort values
(`eulen.inference.reasoning.ReasoningEffort`);
`tests/eulen/accounts/pricing/test_units_bounds_holds.py` holds the two sets equal, so an effort
added there without a cap here fails the suite."""


def output_cap(settings: AppSettings, effort: str) -> int:
    """The `max_tokens` every call at wire effort `effort` carries."""
    try:
        field = _CAP_SETTING[effort]
    except KeyError:
        raise ValueError(f"No output cap is configured for wire effort {effort!r}.") from None
    value = getattr(settings, field)
    if not isinstance(value, int):  # pragma: no cover — typed on AppSettings
        raise TypeError(f"{field} is not an integer.")
    return value


def input_bound(estimated_tokens: int) -> int:
    """The most input tokens a prompt estimated at `estimated_tokens` is taken to hold."""
    if estimated_tokens < 0:
        raise ValueError("A token estimate is never negative.")
    return int(
        (Decimal(estimated_tokens) * INPUT_TOLERANCE).to_integral_value(rounding=ROUND_CEILING)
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


__all__ = ["INPUT_TOLERANCE", "billed_minutes", "call_bound_usd", "input_bound", "output_cap"]
