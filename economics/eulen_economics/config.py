"""Configuration schema for Eulen's economic / usage-model simulation.

This module defines the *shape* of every configurable parameter in the
model -- provider pricing, model settings, per-action cost assumptions,
per-tier economics, and the credit's dollar value. It intentionally holds no
concrete values; see `providers.py` for the defaults, each carrying its own
source citation, and `catalog.py` for where every price comes from.

Design intent (per the founder's explicit requirement): every economic
calculation elsewhere in this package reads from an `EulenEconomicConfig`
instance, never from a hardcoded constant. Switching the active inference
provider, changing a price, resizing a bucket, or moving a feature between
tiers is a matter of constructing a different config (or mutating one field
via `.model_copy(update=...)`, since these models are immutable/frozen) --
never an architectural change. This is what makes provider switching and
real-time-configurable parameters a first-class property of the model
rather than something bolted on later.

All models are frozen (immutable) so a config object can be safely shared
across simulation runs and diffed between scenarios without risk of one
scenario's mutation leaking into another.
"""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator


class ProviderName(str, Enum):
    """Inference providers Eulen can be configured to use.

    DEEPSEEK is the active provider: the founder retired the previous one on
    2026-11-07 and moved the chat model to DeepSeek directly. RUNPOD is a
    self-hosted comparison option, NOT an active plan -- Eulen does not
    self-host, a decision made when this package found self-hosting ~16x more
    expensive per message at the previous provider's price (at DeepSeek's peak
    price it now computes about 3x; see the generated report). It
    remains configurable purely as general infrastructure flexibility, in
    case the provider or model is ever reevaluated for ordinary vendor
    reasons. Both must remain
    switchable at any time without code changes elsewhere in this package --
    adding a third provider later means adding one more ProviderPricing
    instance and one more enum member, not restructuring anything downstream.
    """

    DEEPSEEK = "deepseek"
    RUNPOD = "runpod"


class ProviderPricing(BaseModel):
    """Per-token pricing for one (provider, model) pair.

    Prices are USD per 1,000,000 tokens. `source_note` is mandatory and
    must state where the number came from -- this package never ships a
    pricing figure without a citation or an explicit ASSUMED label in that
    note, matching the citation discipline used throughout this repository's
    research documents.
    """

    model_config = ConfigDict(frozen=True)

    provider: ProviderName
    model_name: str
    input_price_per_million: float
    output_price_per_million: float
    cached_input_price_per_million: float | None = None
    context_window_tokens: int
    source_note: str


class SelfHostedGpuEconomics(BaseModel):
    """Self-hosted GPU economics (RunPod-shaped) used to derive an effective
    per-million-token price comparable to a metered API provider's pricing.

    Source: USAGE_LIMIT_RESEARCH.md Part 2.1 / Part 4.1. Every field is
    independently adjustable -- changing the GPU class, the throughput
    benchmark, or the duty-cycle assumption recomputes the effective price
    automatically via `effective_price_per_million_tokens()`.
    """

    model_config = ConfigDict(frozen=True)

    gpu_hourly_cost_usd: float
    peak_throughput_tokens_per_sec: float
    duty_cycle_discount: float
    source_note: str

    def effective_tokens_per_sec(self) -> float:
        return self.peak_throughput_tokens_per_sec / self.duty_cycle_discount

    def effective_price_per_million_tokens(self) -> float:
        tokens_per_hour = self.effective_tokens_per_sec() * 3600.0
        cost_per_token = self.gpu_hourly_cost_usd / tokens_per_hour
        return cost_per_token * 1_000_000.0

    def to_provider_pricing(
        self, model_name: str, context_window_tokens: int
    ) -> ProviderPricing:
        """Derive a ProviderPricing so RunPod can be compared/simulated using
        exactly the same downstream cost logic as a metered API provider.

        Simplification, stated plainly rather than hidden: self-hosted
        compute cost does not naturally split into an input rate and an
        output rate the way metered APIs price it (a metered provider prices
        prefill and decode differently; a dedicated GPU's cost is simply
        dollars-per-hour regardless of which phase is running). This method
        applies the same blended effective rate to both input and output
        tokens. If a more precise prefill/decode cost split is ever needed,
        extend this method rather than working around it elsewhere.
        """
        price = self.effective_price_per_million_tokens()
        return ProviderPricing(
            provider=ProviderName.RUNPOD,
            model_name=model_name,
            input_price_per_million=price,
            output_price_per_million=price,
            context_window_tokens=context_window_tokens,
            source_note=(
                self.source_note
                + " -- derived effective $/M-token rate; blended input=output "
                "rate is a documented simplification, see method docstring."
            ),
        )


class ReasoningTierTokens(BaseModel):
    """The tokens one call (or one turn's worth of calls) carries: uncached input,
    cached input and output. Cached tokens are priced at the provider's cached rate, or
    at the input rate where it states none."""

    model_config = ConfigDict(frozen=True)

    input_tokens: int
    cached_input_tokens: int = 0
    output_tokens: int


class ActionAssumptions(BaseModel):
    """Non-pricing assumptions needed to cost each Eulen action type.

    Source: USAGE_LIMIT_RESEARCH.md Part 3, EULEN_UNIT_ECONOMICS.md
    Part 2. Every field is ASSUMED pending real Eulen traffic data unless
    stated otherwise at the call site -- see providers.py's
    `default_action_assumptions()` for the source note on each figure.
    """

    model_config = ConfigDict(frozen=True)

    # One shape per reasoning level the served model accepts (config/base.py's
    # `inference_reasoning_levels`), least to most intensive.
    none: ReasoningTierTokens
    low: ReasoningTierTokens
    high: ReasoningTierTokens
    max: ReasoningTierTokens
    auxiliary_per_message: ReasoningTierTokens
    """The router, memory and title work every message causes, charged to the message
    (`measured.py`)."""

    web_search_cost_usd: float
    attachment_cost_per_page_usd: float
    attachment_avg_pages: int

    deep_research_cost_usd: float
    council_agent_count: int
    council_reasoning_level: Literal["none", "low", "high", "max"]


class TierEconomics(BaseModel):
    """Economic and entitlement parameters for one subscription tier.

    `target_monthly_cogs_ceiling_usd` is a **capacity-sizing constant, derived from
    the founder-decided capacities** rather than chosen (see `providers.py`): the
    monthly spend that reproduces `config/base.py`'s `credits_{tier}_{window}` at the
    credit's fixed dollar value. It is **not** the worst case either: it counts a month
    as 1/0.24375 = 4.1 five-day windows, while a student who exhausts every window draws
    6.2 in a 31-day month (`tests/config/test_worst_case.py` holds the exact bound). It is
    stored as a resolved dollar figure so downstream code never has to know how it was
    produced. **It is not Aimware's per-user budget** -- that is the average, and it
    lives in `eval/economics/REPORT.md` Sec 13.

    `web_search_budget_fraction_of_monthly_cogs` is the share of that same
    ceiling budgeted for the SEPARATE web-search quota
    (EULEN_BACKEND_ARCHITECTURE.md Sec 18.2), and
    `web_search_bucket_5h_fraction_of_5d` its own 5-hour share -- its own because the
    decided web-search windows do not keep the general pool's 5-hour ratio. Both
    reproduce the decided caps (`providers.py`); `scenario_web_search_cap_sweep`
    measures what other shares would buy.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    monthly_price_usd: float
    target_monthly_cogs_ceiling_usd: float
    bucket_5d_fraction_of_monthly: float
    bucket_5h_fraction_of_5d: float
    web_search_budget_fraction_of_monthly_cogs: float
    web_search_bucket_5h_fraction_of_5d: float
    allow_deep_research: bool
    allow_council: bool
    reasoning_ceiling: Literal["below_highest", "all"]
    """`eulen.accounts.entitlements.ReasoningCeiling`: every level except the most
    intensive, or all of them."""

    @model_validator(mode="after")
    def _web_search_fraction_is_a_share(self) -> "TierEconomics":
        fraction = self.web_search_budget_fraction_of_monthly_cogs
        if not 0.0 <= fraction < 1.0:
            raise ValueError(
                "web_search_budget_fraction_of_monthly_cogs is a share of the "
                f"tier's monthly COGS ceiling and must be in [0, 1); got "
                f"{fraction!r}"
            )
        if not 0.0 < self.web_search_bucket_5h_fraction_of_5d <= 1.0:
            raise ValueError(
                "web_search_bucket_5h_fraction_of_5d is the 5-hour window's share of the "
                "5-day one and must be in (0, 1]; got "
                f"{self.web_search_bucket_5h_fraction_of_5d!r}"
            )
        return self


class OveragePricing(BaseModel):
    """How overage credits are priced to the student, relative to the credit's
    own dollar value.

    `price_multiplier = 1.0` means overage is sold at cost -- zero
    additional margin. Any value > 1.0 means overage is a real revenue/
    margin source in its own right.

    DECIDED (founder, this session): 1.4x, a modest markup within the
    founder-approved 1.3x-1.5x range -- see `providers.py`'s
    `default_overage_pricing()` for the simulated reasoning (it closes the
    Deep-Research-on-Mach heavy-usage margin gap cleanly). Still fully
    configurable -- pass a different `OveragePricing` to test any other
    value.
    """

    model_config = ConfigDict(frozen=True)

    price_multiplier: float = 1.0


class EulenEconomicConfig(BaseModel):
    """The complete, swappable configuration for one simulation run.

    Every downstream module (actions, tiers, buckets, simulate) reads from
    an instance of this class. To run a "what if we switched providers" or
    "what if Deep Research were Escape-only" scenario, construct a modified
    copy via `.model_copy(update={...})` -- never edit values in place in
    downstream code.
    """

    model_config = ConfigDict(frozen=True)

    active_provider: ProviderName
    deepseek_pricing: ProviderPricing
    runpod_economics: SelfHostedGpuEconomics
    runpod_model_name: str
    runpod_context_window_tokens: int
    actions: ActionAssumptions
    tiers: dict[str, TierEconomics]
    credit_usd: float
    """What one credit stands for, in US dollars -- fixed, not pegged to any model's
    cost (`eulen/accounts/pricing/units.py`'s `CREDIT_USD`). A student is charged each action's
    exact cost in credits, so a price change moves how many actions a window buys and
    never what a window costs."""

    overage_pricing: OveragePricing

    @model_validator(mode="after")
    def _tiers_not_empty(self) -> "EulenEconomicConfig":
        if not self.tiers:
            raise ValueError("EulenEconomicConfig requires at least one tier")
        if self.credit_usd <= 0:
            raise ValueError("A credit stands for a positive amount of money")
        return self

    def active_pricing(self) -> ProviderPricing:
        """The pricing actually in effect for this config -- this is the one
        method every cost calculation in this package calls, which is what
        makes provider switching flow through automatically."""
        if self.active_provider == ProviderName.DEEPSEEK:
            return self.deepseek_pricing
        return self.runpod_economics.to_provider_pricing(
            model_name=self.runpod_model_name,
            context_window_tokens=self.runpod_context_window_tokens,
        )

    def with_provider(self, provider: ProviderName) -> "EulenEconomicConfig":
        """Return a copy of this config with a different active provider.
        This is the entire "provider switch" operation -- one field change,
        propagating through every downstream calculation automatically."""
        return self.model_copy(update={"active_provider": provider})

    def with_tier_update(self, tier_name: str, **updates: object) -> "EulenEconomicConfig":
        """Return a copy of this config with one tier's economics/entitlements
        changed -- e.g. `.with_tier_update("mach", allow_deep_research=True)`
        to test moving Deep Research eligibility onto Mach.

        The updated tier is **reconstructed, not `model_copy`d**. Pydantic's
        `model_copy(update=...)` skips validation by design, which for a
        package whose entire purpose is validated economic parameters means a
        sweep could quietly install a nonsensical value -- a negative budget
        share, a reasoning ceiling that is not one of the two -- and every
        number downstream of it would look like arithmetic rather than like a
        mistake. Reconstruction runs the field and model validators on the
        result, so a bad sweep parameter fails where it is written.
        """
        tier = self.tiers[tier_name]
        new_tier = TierEconomics(**{**tier.model_dump(), **updates})
        new_tiers = dict(self.tiers)
        new_tiers[tier_name] = new_tier
        return self.model_copy(update={"tiers": new_tiers})
