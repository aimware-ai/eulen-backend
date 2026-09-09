"""The development-spend recorder for §18.9 Group D's offline activities (§32.72).

**§32.72's second recording path, and it lives here rather than in `eulen/` on purpose.**
The decision record says it plainly: activities that are *offline scripts* — the bake-off,
the load test, `dspy` compilation — "reach the same stream through a small
development-spend recorder rather than through the application, because they never open a
request". This is that recorder, beside the scripts that use it.

**Both paths produce identical rows, and this is why they can.** Everything reaching
§25.2's cost-ledger stream goes through one `CostEvent`, whichever caller built it — the
in-application platform-call path in `CreditService.record_platform_call`, and this. A
reader of the datasource cannot tell which wrote a row, and no aggregate has to union two
sources, which is the specific property §32.72 ruled out a per-activity datasource to
keep.

**It refuses `Activity.PRODUCT`.** A development recorder that could write `product` would
let an experiment's spend hide inside the product's, which is the one direction §18.9's
register cannot be corrected in afterwards. `CostEvent` refuses the opposite mistake — a
student-attributed row carrying a development activity — so neither path can produce the
other's rows by accident.

**Pricing comes from `TokenRates`, the same object the settle path uses.** A recorder with
its own arithmetic would eventually disagree with the ledger it is meant to be summable
against, and "product and development cost are one `GROUP BY` apart" is only true if both
are priced identically.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

import httpx2

from config.base import AppSettings
from eulen.accounts.ledger import Purpose, TokenRates
from eulen.analytics.activity import Activity, ActivityMisattributedError
from eulen.analytics.tinybird import CostEvent, CostLedgerStream, build_cost_ledger_stream

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Usage:
    """One offline call's token counts, as the provider reported them.

    **Reported, not estimated.** §12's own test list requires Tier 2's recorded token
    counts to equal the provider's own for the same run, and the same standard applies to
    every activity here: a figure this recorder invented would be an estimate wearing a
    measurement's clothes.
    """

    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            cached_input_tokens=self.cached_input_tokens + other.cached_input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
        )

    @property
    def empty(self) -> bool:
        return not (self.input_tokens or self.cached_input_tokens or self.output_tokens)


class DevelopmentSpend:
    """Records one offline activity's model spend to §25.2's stream (§18.9 Group D).

    Accumulates as well as records, so a script can report its own total in its run report
    — which is what §32.72's obligation asks of any activity run before the dimension
    existed, and what makes a run's report checkable against the ledger afterwards.
    """

    def __init__(self, stream: CostLedgerStream, rates: TokenRates, *, activity: Activity) -> None:
        if activity is Activity.PRODUCT:
            raise ActivityMisattributedError(
                "The development-spend recorder cannot write `product`. §18.9's register "
                "separates development cost from product cost, and a recorder that could "
                "write the product's own value would make that separation unrecoverable."
            )
        self._stream = stream
        self._rates = rates
        self._activity = activity
        self._total = Usage()
        self._calls = 0

    @property
    def activity(self) -> Activity:
        return self._activity

    @property
    def total(self) -> Usage:
        """Everything recorded so far, for the run report."""
        return self._total

    @property
    def calls(self) -> int:
        return self._calls

    @property
    def cost_usd(self) -> Decimal:
        """The run's real dollar cost, at the configured provider rates."""
        return self._rates.cost_usd(
            input_tokens=self._total.input_tokens,
            cached_input_tokens=self._total.cached_input_tokens,
            output_tokens=self._total.output_tokens,
        )

    async def record(
        self, usage: Usage, *, purpose: Purpose = Purpose.CHAT, at: datetime | None = None
    ) -> bool:
        """Append one call's spend. Returns whether it reached the stream.

        `purpose` defaults to `chat` because that is what most Group D work *is* on the
        wire — a Tier-2 judge call is "`purpose = chat`-shaped work performed for
        `activity = retrieval_eval_tier2`", in §32.72's own words. The two axes stay
        orthogonal: the purpose says what kind of call it was, the activity says what it
        was for.
        """
        if usage.empty:
            return False
        self._total = self._total + usage
        self._calls += 1
        return await self._stream.record(
            CostEvent(
                occurred_at=at if at is not None else datetime.now(UTC),
                purpose=purpose.value,
                activity=self._activity,
                # No student, no reservation, no metered action — the three things a Group
                # D activity structurally does not have (§32.72).
                user_id=None,
                reservation_id=None,
                action=None,
                input_tokens=usage.input_tokens,
                cached_input_tokens=usage.cached_input_tokens,
                output_tokens=usage.output_tokens,
                real_cost_usd=self._rates.cost_usd(
                    input_tokens=usage.input_tokens,
                    cached_input_tokens=usage.cached_input_tokens,
                    output_tokens=usage.output_tokens,
                ),
            )
        )

    def report(self) -> dict[str, Any]:
        """This run's spend, for the script's own JSON output.

        Emitted whether or not Tinybird was configured, because §32.72's obligation is
        that "any Group D activity run before the mechanism ships records its own spend in
        its run report" — and a run against an unconfigured sink is exactly that case.
        """
        return {
            "activity": self._activity.value,
            "calls": self._calls,
            "input_tokens": self._total.input_tokens,
            "cached_input_tokens": self._total.cached_input_tokens,
            "output_tokens": self._total.output_tokens,
            "real_cost_usd": str(self.cost_usd),
            "recorded_to_stream": self._stream.is_configured,
        }


def rates_from(settings: AppSettings) -> TokenRates:
    """Provider pricing, from the one configuration surface (§25.2)."""
    return TokenRates(
        input_per_million=Decimal(str(settings.inference_input_price_per_million)),
        output_per_million=Decimal(str(settings.inference_output_price_per_million)),
        cached_input_per_million=(
            None
            if settings.inference_cached_input_price_per_million is None
            else Decimal(str(settings.inference_cached_input_price_per_million))
        ),
    )


def recorder(
    settings: AppSettings, http: httpx2.AsyncClient, activity: Activity
) -> DevelopmentSpend:
    """Build a recorder for one offline activity."""
    return DevelopmentSpend(
        build_cost_ledger_stream(settings, http), rates_from(settings), activity=activity
    )


def usage_from(block: Any) -> Usage:
    """The provider's own `usage` block, as a `Usage`.

    Written against the OpenAI-compatible response shape the route speaks (§9.2), reading
    `prompt_tokens_details.cached_tokens` where it is present — §33.1 item 4 settled that
    the route does report cached input separately, in whole 1,024-token blocks, so a
    measurement that ignored it would overstate uncached input on every replayed prefix.

    A missing or unparseable block yields an empty `Usage` rather than a guess. §12's test
    list requires these counts to *equal* the provider's own, and a fabricated number is
    the one thing that cannot satisfy that.
    """
    if block is None:
        return Usage()
    prompt = int(getattr(block, "prompt_tokens", 0) or 0)
    completion = int(getattr(block, "completion_tokens", 0) or 0)
    details = getattr(block, "prompt_tokens_details", None)
    cached = int(getattr(details, "cached_tokens", 0) or 0) if details is not None else 0
    return Usage(
        # `prompt_tokens` is the total; the ledger's `input_tokens` is the **uncached
        # remainder**, because adding the two would bill the cached portion twice
        # (`TokenRates.cost_usd`).
        input_tokens=max(prompt - cached, 0),
        cached_input_tokens=cached,
        output_tokens=completion,
    )


CACHE_BLOCK_TOKENS: Final = 1024
"""The block size the route reports cached input in (§33.1 item 4).

Settled 2026-08-25: "an identical 1,332-token prefix replayed came back as 308 uncached +
1,024 cached". A prefix *below* one block reports zero however often it is replayed, which
is a threshold rather than an absence — and a measurement taken under it answers nothing,
which is why `tools/prefix_cache.py` sizes its prefix above it.
"""


__all__ = [
    "CACHE_BLOCK_TOKENS",
    "DevelopmentSpend",
    "Usage",
    "rates_from",
    "recorder",
    "usage_from",
]
