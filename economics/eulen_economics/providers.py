"""Research-backed default configuration values.

Every numeric literal in this file traces to a specific source. Where a
number is a verified fact, the source is a specific document/section in
this repository (which itself cites the original primary source). Where a
number is an assumption pending real founder-supplied data, it is labeled
ASSUMED in the `source_note` -- never presented as if it were verified.

**Every price comes from the product's catalog** (`catalog.py`,
`eulen/accounts/pricing/catalog.toml`), so the simulator and the ledger price a token,
a page and a search with the same number. Nothing here writes a rate down.

This is the *only* file in this package that should need editing to update
a default value. Everything downstream reads through `EulenEconomicConfig`.
"""

from __future__ import annotations

from .catalog import model_rates, vendor_unit_usd
from .config import (
    ActionAssumptions,
    EulenEconomicConfig,
    OveragePricing,
    ProviderName,
    ProviderPricing,
    SelfHostedGpuEconomics,
    TierEconomics,
)
from .measured import measured_shapes

CREDIT_USD = 0.001
"""What one credit stands for -- `eulen/accounts/pricing/units.py`'s `CREDIT_USD` (founder,
2026-09-27). Fixed: a price change moves how many actions a window buys, never what a
window costs."""

DECIDED_CAPACITIES: dict[str, tuple[int, int, int, int]] = {
    "idle": (1500, 1500, 300, 300),
    "plus": (124, 405, 14, 48),
    "pro": (281, 914, 28, 97),
    "max": (422, 1374, 54, 181),
}
"""Each tier's decided windows in credits -- general 5h, general 5d, web-search 5h,
web-search 5d -- exactly as `config/base.py` states them. Every ceiling and share below
is derived from these, and `tests/economics/test_canonical_capacities_match.py` asserts
the two files agree."""

# ---------------------------------------------------------------------------
# Provider pricing
# ---------------------------------------------------------------------------


def deepseek_pricing() -> ProviderPricing:
    """DeepSeek serving `deepseek-flash` -- the active provider since the founder's
    decision of 2026-11-07 -- at the catalogued (peak) rate in force now."""
    rates = model_rates("deepseek", "deepseek-flash", "standard")
    if rates.output_per_million is None:
        raise ValueError("The catalogued chat model carries no output rate.")
    return ProviderPricing(
        provider=ProviderName.DEEPSEEK,
        model_name="deepseek-flash",
        input_price_per_million=rates.input_per_million,
        output_price_per_million=rates.output_per_million,
        cached_input_price_per_million=rates.cached_input_per_million,
        context_window_tokens=1_048_576,
        source_note=(
            f"eulen/accounts/pricing/catalog.toml, entry effective {rates.effective_from}: "
            f"{rates.source}"
        ),
    )


# Observed: USAGE_LIMIT_RESEARCH.md Part 2.1 / Part 4.1. RunPod A100
# 80GB PCIe Secure Cloud pod pricing, and a 32B-class-model throughput proxy
# via vLLM. NOT AN ACTIVE PLAN -- Eulen does not self-host
# (AIMWARE_CONCEPT.md Sec 4.2.1), a decision made on this figure's ~16x-more-
# expensive finding at the previous provider's price (about 3x at DeepSeek's
# peak price, per the generated report). Kept as a
# hypothetical self-hosted comparison, not a benchmark of anything Eulen
# will actually run. The duty-cycle discount is ASSUMED, within a sourced
# 3x-5x range for spiky, low-concurrency production workloads.
RUNPOD_A100_SELF_HOSTED = SelfHostedGpuEconomics(
    gpu_hourly_cost_usd=1.39,
    peak_throughput_tokens_per_sec=577.0,
    duty_cycle_discount=3.0,
    source_note=(
        "Observed: USAGE_LIMIT_RESEARCH.md Part 2.1 (RunPod A100 80GB "
        "PCIe Secure Cloud, $1.39/hr; throughput proxy from a 32B-class "
        "model benchmark, not Eulen's actual checkpoint). Duty-cycle "
        "discount of 3.0x is ASSUMED, within the 3x-5x range an independent "
        "source gives for spiky production workloads."
    ),
)

# Hypothetical self-hosted comparison label only -- not a model Eulen trains
# or runs (AIMWARE_CONCEPT.md Sec 4.2.1). Kept for the provider-switching
# code path's benefit, not as a plan.
RUNPOD_MODEL_NAME = "Hypothetical self-hosted comparison (no active fine-tune plan)"
RUNPOD_CONTEXT_WINDOW_TOKENS = 200_000  # the 128K-200K band AIMWARE_CONCEPT.md Sec 4.2.3
# committed to when this proxy was written; the ceiling is now 256K (EULEN_BACKEND_
# ARCHITECTURE.md Sec 8.1), but this figure is the hypothetical self-hosted model's own
# window and is not re-derived against it.


# ---------------------------------------------------------------------------
# Action-cost assumptions
# ---------------------------------------------------------------------------


def default_action_assumptions() -> ActionAssumptions:
    # MEASURED 2026-09-22 (eval/economics/calls.jsonl, read by `measured.py`): 108 turns
    # at each wire effort through the production path, in both languages, with uncached,
    # cached and output tokens per call, so each is priced at the rate in force -- a
    # cached token at the cached rate. The turns ran on an earlier checkpoint of the served
    # model's family (`measured.py`); the served model's 2026-11-10 measurement (§32.109)
    # has not been read into this model yet.
    #
    # `high` and `max` are measured directly. `low` and `none` were never sent for a
    # student's answer, so they take the least intensive measured shape (`medium` on the
    # wire, the old Low dial) as an UPPER BOUND: a lighter level does not think longer.
    # They are opt-in levels below the default, so the bound moves little; the 2026-11-10
    # measurement (§32.109) measured them, and is not read here yet.
    #
    # Every message also carries the auxiliary work charged to it -- router, memory
    # lifecycle and title -- which this model omitted until 2026-11-07 although the
    # product charges it to the message's window (`measured.py`).
    chat, auxiliary = measured_shapes()
    return ActionAssumptions(
        none=chat["medium"],
        low=chat["medium"],
        high=chat["high"],
        max=chat["max"],
        auxiliary_per_message=auxiliary,
        # Catalogued: the configured web-search provider's per-request price.
        web_search_cost_usd=vendor_unit_usd("brave"),
        # Catalogued: a page read by Azure Document Intelligence, the OCR engine an
        # attachment's scanned pages go to. A born-digital page costs nothing to read, so
        # this is the cost of a scanned attachment -- the dear case, deliberately.
        attachment_cost_per_page_usd=vendor_unit_usd("azure_document_intelligence"),
        # ASSUMED: average attachment length.
        attachment_avg_pages=5,
        # ASSUMED: the average dollar cost of one Deep Research run, for this margin
        # model only. The product no longer uses any such figure -- a run is charged
        # exactly, call by call, at catalogued prices (EULEN_BACKEND_ARCHITECTURE.md
        # Sec 12.4, closing Sec 33.2 item 2) -- so this number moves no student's charge.
        # It is the old weight's dollar basis (663 credits at $0.000738855), kept as the
        # simulator's assumption until Sec 25.2's ledger has measured runs to replace it.
        deep_research_cost_usd=0.49,
        # ASSUMED: EULEN_UX_BLUEPRINT.md Sec 7.6 Council spec -- 4
        # independent agents plus 1 synthesis pass, each at the student's Council
        # level, which starts at the default (config/base.py's
        # `inference_default_reasoning_level`).
        council_agent_count=4,
        council_reasoning_level="high",
    )


# ---------------------------------------------------------------------------
# Tier economics
# ---------------------------------------------------------------------------


def default_tiers() -> dict[str, TierEconomics]:
    # Observed + Inference: COMPARABLE_USAGE_BENCHMARKS.md Sec 5.4/5.5. The
    # original 1/6 + 0.45 split (still visible below as the derivation's
    # starting point) produces a 5-day:5-hour ratio of exactly 1/0.45 = 2.222x.
    # That research pass found the 5-hour bucket generously sized against every
    # real comparable it located (WildChat/LMSYS token data, LearnLM/Chrysalis
    # tutoring data, and -- most load-bearing -- OpenAI's own real, telemetry-
    # tuned ChatGPT Plus rolling-window rate limit, rescaled to a 5-hour window).
    # It also found the 5-hour bucket is NOT oversized once High-reasoning weighting
    # is considered -- a realistic 250-message/5hr cram session at High-reasoning
    # weighting exceeds the whole 5-hour window -- so the 5-hour number is
    # not a candidate for reduction, it is already the binding constraint for
    # heavy-reasoning single-window usage. (The comparator ratios in that pass were
    # computed against the pre-2026-09-22 credit; eval/economics/REPORT.md Sec 5 carries
    # the re-pegged figures.) The document's own recommendation
    # (Sec 5.5) is therefore to leave the 5-hour bucket alone and instead widen
    # the 5-day:5-hour RATIO to roughly 3.0-3.5x, so a realistic 4-5-heavy-night
    # exam-period pattern (Sec 5.4: 1,000-1,250 credits at the upper end of its
    # own estimate) does not consume 60-80% of the 5-day bucket, leaving
    # negligible room for anything else in that rolling window.
    #
    # Ratio target chosen: 3.25x (the midpoint of that 3.0-3.5x recommendation).
    # Implemented by solving for the fraction pair that (a) hits exactly this
    # ratio and (b) leaves the 5-hour bucket numerically unchanged from the
    # original 1/6 * 0.45 derivation, so the already-validated 5-hour number is
    # not disturbed as a side effect of fixing the 5-day figure:
    #   bucket_5h_fraction_of_5d = 1 / 3.25          = 0.307692307692...
    #   bucket_5d_fraction_of_monthly = (1/6) * 3.25 * 0.45 / (0.45 * 3.25 / 3.25)
    #     -- equivalently, scaled so 5d * new_5h_fraction == old 5d * 0.45:
    #   bucket_5d_fraction_of_monthly = (1/6) * (0.45 / (1/3.25)) = 0.24375
    # This is a deliberate, evidence-driven widening of the theoretical
    # worst-case monthly ceiling (6 * 0.24375 = 1.4625, i.e. a user who maxed
    # every rolling 5-day window all month would theoretically draw ~46% above
    # the flat monthly COGS budget, versus exactly at it under the original
    # 1/6 split) -- accepted because real usage is heavy-tailed, not a
    # sustained worst-case (Sec 4 of EULEN_ECONOMIC_SIMULATION_RESULTS.md shows
    # mean cost/user under the "heavy" profile running at a small fraction of
    # the COGS ceiling even before this change), and because overage-markup
    # revenue -- not the bucket architecture alone -- is this model's actual
    # backstop against a sustained-worst-case user. Re-run
    # after this change (Sec 4 of the regenerated report) to confirm margins
    # still hold; do not treat this literal as safe without that check.
    # **The ceilings below are DERIVED, not assumed.** The founders decided the
    # *capacities* (`DECIDED_CAPACITIES`, from config/base.py), and a credit is a fixed
    # $0.001, so each ceiling is simply the monthly spend that reproduces its tier's 5-day
    # window -- an output of the decided model, not an input to it:
    #
    #   ceiling = bucket_5d_credits * CREDIT_USD / bucket_5d_fraction_of_monthly
    #
    # **Read these as sizing constants, neither Aimware's per-user budget nor the worst
    # case.** A ceiling here counts a month as 4.1 five-day windows; a student who exhausts
    # every window draws 6.2 in a 31-day month (tests/config/test_worst_case.py), and the
    # budget is the average, checked against the business in eval/economics/REPORT.md
    # Sec 13.
    _BUCKET_5D_FRACTION_OF_MONTHLY = 0.24375

    # The separate web-search quota (EULEN_BACKEND_ARCHITECTURE.md Sec 18.2). Its caps
    # are decided too, so both of its shares are derived from them: the share of the
    # tier's ceiling its 5-day window costs, and its own 5-hour share of that window --
    # its own because the decided web-search windows do not keep the general pool's
    # 5-hour ratio. `scenario_web_search_cap_sweep` measures what other shares would buy.

    def ceiling(tier: str) -> float:
        return DECIDED_CAPACITIES[tier][1] * CREDIT_USD / _BUCKET_5D_FRACTION_OF_MONTHLY

    def general_5h_share(tier: str) -> float:
        # The decided windows keep the 3.25x ratio reasoned above to within a credit;
        # taking each tier's own share reproduces them exactly rather than to rounding.
        general_5h, general_5d, _, _ = DECIDED_CAPACITIES[tier]
        return general_5h / general_5d

    def web_search_share(tier: str) -> float:
        _, general_5d, _, web_5d = DECIDED_CAPACITIES[tier]
        return web_5d / general_5d

    def web_search_5h_share(tier: str) -> float:
        _, _, web_5h, web_5d = DECIDED_CAPACITIES[tier]
        return web_5h / web_5d

    return {
        "idle": TierEconomics(
            name="Idle",
            monthly_price_usd=0.0,
            target_monthly_cogs_ceiling_usd=ceiling("idle"),
            bucket_5d_fraction_of_monthly=_BUCKET_5D_FRACTION_OF_MONTHLY,
            bucket_5h_fraction_of_5d=general_5h_share("idle"),
            web_search_budget_fraction_of_monthly_cogs=web_search_share("idle"),
            web_search_bucket_5h_fraction_of_5d=web_search_5h_share("idle"),
            allow_deep_research=False,
            allow_council=False,
            reasoning_ceiling="below_highest",
        ),
        "plus": TierEconomics(
            name="Plus",
            monthly_price_usd=9.0,
            target_monthly_cogs_ceiling_usd=ceiling("plus"),
            bucket_5d_fraction_of_monthly=_BUCKET_5D_FRACTION_OF_MONTHLY,
            bucket_5h_fraction_of_5d=general_5h_share("plus"),
            web_search_budget_fraction_of_monthly_cogs=web_search_share("plus"),
            web_search_bucket_5h_fraction_of_5d=web_search_5h_share("plus"),
            allow_deep_research=True,  # "limited" per AIMWARE_CONCEPT.md Sec 4.9.2 tier matrix
            allow_council=False,  # top-plan exclusive per EULEN_UX_BLUEPRINT.md Sec 7.6
            reasoning_ceiling="all",
        ),
        "pro": TierEconomics(
            name="Pro",
            monthly_price_usd=19.0,
            target_monthly_cogs_ceiling_usd=ceiling("pro"),
            bucket_5d_fraction_of_monthly=_BUCKET_5D_FRACTION_OF_MONTHLY,
            bucket_5h_fraction_of_5d=general_5h_share("pro"),
            web_search_budget_fraction_of_monthly_cogs=web_search_share("pro"),
            web_search_bucket_5h_fraction_of_5d=web_search_5h_share("pro"),
            allow_deep_research=True,  # "limited", twice Plus's runs
            allow_council=False,
            reasoning_ceiling="all",
        ),
        "max": TierEconomics(
            name="Max",
            monthly_price_usd=39.0,
            target_monthly_cogs_ceiling_usd=ceiling("max"),
            bucket_5d_fraction_of_monthly=_BUCKET_5D_FRACTION_OF_MONTHLY,
            bucket_5h_fraction_of_5d=general_5h_share("max"),
            web_search_budget_fraction_of_monthly_cogs=web_search_share("max"),
            web_search_bucket_5h_fraction_of_5d=web_search_5h_share("max"),
            allow_deep_research=True,  # "full" access
            allow_council=True,
            reasoning_ceiling="all",
        ),
    }


def default_overage_pricing() -> OveragePricing:
    # DECIDED (founder, this session): a modest overage markup, not sold at
    # cost. 1.4x is the midpoint of the founder-approved 1.3x-1.5x range --
    # simulated to close the Deep-Research-on-Plus heavy-usage margin gap
    # (71.9% -> ~75%+) while remaining a genuinely modest markup, not a
    # punitive one.
    return OveragePricing(price_multiplier=1.4)


# ---------------------------------------------------------------------------
# Top-level default config
# ---------------------------------------------------------------------------


def default_config() -> EulenEconomicConfig:
    """The founder-decided default configuration: DeepSeek active (since
    2026-11-07), RunPod configured as a hypothetical self-hosted comparison,
    switchable via `.with_provider(...)` for general infrastructure flexibility.
    """
    return EulenEconomicConfig(
        active_provider=ProviderName.DEEPSEEK,
        deepseek_pricing=deepseek_pricing(),
        runpod_economics=RUNPOD_A100_SELF_HOSTED,
        runpod_model_name=RUNPOD_MODEL_NAME,
        runpod_context_window_tokens=RUNPOD_CONTEXT_WINDOW_TOKENS,
        actions=default_action_assumptions(),
        tiers=default_tiers(),
        credit_usd=CREDIT_USD,
        overage_pricing=default_overage_pricing(),
    )
