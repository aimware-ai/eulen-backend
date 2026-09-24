"""Research-backed default configuration values.

Every numeric literal in this file traces to a specific source. Where a
number is a verified fact, the source is a specific document/section in
this repository (which itself cites the original primary source). Where a
number is an assumption pending real founder-supplied data, it is labeled
ASSUMED in the `source_note` -- never presented as if it were verified.

This is the *only* file in this package that should need editing to update
a default value. Everything downstream reads through `EulenEconomicConfig`.
"""

from __future__ import annotations

from .config import (
    ActionAssumptions,
    EulenEconomicConfig,
    OveragePricing,
    ProviderName,
    ProviderPricing,
    ReasoningTierTokens,
    SafetyMargin,
    SelfHostedGpuEconomics,
    TierEconomics,
)

# ---------------------------------------------------------------------------
# Provider pricing
# ---------------------------------------------------------------------------

# Observed: doc/INFERENCE_PROVIDER_COMPARISON.md Sec 2.3, sourced from
# OpenRouter's live provider telemetry (2026-08-19). DeepInfra serving
# DeepSeek-V4-Flash-0731. This is the founder-decided, standing provider for
# development and production (AIMWARE_CONCEPT.md Sec 4.2.1).
DEEPINFRA_DEEPSEEK_V4_FLASH = ProviderPricing(
    provider=ProviderName.DEEPINFRA,
    model_name="deepseek-ai/DeepSeek-V4-Flash-0731",
    input_price_per_million=0.06,
    output_price_per_million=0.18,
    cached_input_price_per_million=0.015,
    context_window_tokens=1_000_000,
    source_note=(
        "Observed: DeepInfra's own API (/v1/openai/models, metadata.pricing), "
        "read 2026-09-10 -- $0.06/M input, $0.18/M output, $0.015/M cache read. "
        "Supersedes the $0.08/M input and unknown cache rate this file carried "
        "from doc/INFERENCE_PROVIDER_COMPARISON.md Sec 2.3 (OpenRouter telemetry, "
        "2026-08-19); config/base.py was corrected then and this was not, so every "
        "figure this package produced between those dates overstated input cost by "
        "33%. See eval/launch/deepinfra_cached_pricing.json."
    ),
)

# Observed: doc/USAGE_LIMIT_RESEARCH.md Part 2.1 / Part 4.1. RunPod A100
# 80GB PCIe Secure Cloud pod pricing, and a 32B-class-model throughput proxy
# via vLLM. NOT AN ACTIVE PLAN -- Eulen does not self-host
# (AIMWARE_CONCEPT.md Sec 4.2.1), on the strength of this figure's own
# ~16x-more-expensive finding. Kept as a
# hypothetical self-hosted comparison, not a benchmark of anything Eulen
# will actually run. The duty-cycle discount is ASSUMED, within a sourced
# 3x-5x range for spiky, low-concurrency production workloads.
RUNPOD_A100_SELF_HOSTED = SelfHostedGpuEconomics(
    gpu_hourly_cost_usd=1.39,
    peak_throughput_tokens_per_sec=577.0,
    duty_cycle_discount=3.0,
    source_note=(
        "Observed: doc/USAGE_LIMIT_RESEARCH.md Part 2.1 (RunPod A100 80GB "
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
RUNPOD_CONTEXT_WINDOW_TOKENS = 200_000  # AIMWARE_CONCEPT.md Sec 4.2.3's 128K-200K
# figure, which that section itself flags as not derived against the actual serving
# model -- and not re-derived for this hypothetical either.


# ---------------------------------------------------------------------------
# Action-cost assumptions
# ---------------------------------------------------------------------------

def default_action_assumptions() -> ActionAssumptions:
    return ActionAssumptions(
        # MEASURED 2026-09-22, superseding the ASSUMED shapes this file carried from
        # EULEN_UNIT_ECONOMICS.md Sec 1.2 / Sec 2.2 (800/700, x2.5, x6 -- illustrative,
        # because no Eulen traffic existed). 216 turns at each dial through the production
        # path, in both languages: eval/economics/calibration.json.
        #
        # `input_tokens` is the *effective* input -- the uncached tokens plus the cached
        # ones discounted to the uncached rate -- because this model prices one input
        # number and a real turn carries a warm prefix billed at a quarter. Folding it in
        # here makes the dollar cost match the measurement exactly; ignoring it would
        # overstate every figure this package produces by about 5%.
        #
        # The assumed multipliers were wrong in shape, not only in scale: they scaled the
        # whole turn with the dial, when the input is roughly fixed and only the output
        # grows -- and it grows sub-linearly. Measured, the ladder is 1.00 / 1.30 / 1.91.
        low=ReasoningTierTokens(input_tokens=2717, output_tokens=3199),
        medium=ReasoningTierTokens(input_tokens=2557, output_tokens=4484),
        high=ReasoningTierTokens(input_tokens=2769, output_tokens=6927),
        # Observed: doc/ACADEMIC_SOURCE_RESEARCH.md Part 4.2 (Tavily/Brave
        # web-search API per-call pricing, ~$0.005-0.007/call; midpoint used).
        web_search_cost_usd=0.006,
        # Observed: doc/ACADEMIC_SOURCE_RESEARCH.md Part 4.1b (Firecrawl
        # Hobby tier, $16/mo / 5,000 credits = $0.0032/credit, 1 credit/page).
        attachment_cost_per_page_usd=0.0032,
        # ASSUMED: average attachment length.
        attachment_avg_pages=5,
        # ASSUMED entirely, and now stale bookkeeping rather than a live estimate:
        # Elicit is removed as a dependency (EULEN_BACKEND_ARCHITECTURE.md Sec 33.2
        # item 1, founder decision 2026-09-18), and this amortizes a $49/mo seat
        # nobody is buying over an ASSUMED 100 Deep-Research-triggering calls/month.
        # Pending re-derivation from what Deep Research actually costs without it
        # (item 2, doc/ELICIT_RESEARCH.md Sec 10 for the original basis).
        deep_research_cost_usd=0.49,
        # ASSUMED: doc/EULEN_UX_BLUEPRINT.md Sec 7.6 Council spec -- 4
        # independent agents plus 1 synthesis pass, each at High-reasoning
        # equivalent cost.
        council_agent_count=4,
        council_reasoning_tier="high",
    )


# ---------------------------------------------------------------------------
# Tier economics
# ---------------------------------------------------------------------------

def default_tiers() -> dict[str, TierEconomics]:
    # Observed + Inference: doc/COMPARABLE_USAGE_BENCHMARKS.md Sec 5.4/5.5. The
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
    # the COGS ceiling even before this change), and because the safety margin
    # and overage-markup revenue -- not the bucket architecture alone -- are
    # this model's actual backstops against a sustained-worst-case user. Re-run
    # after this change (Sec 4 of the regenerated report) to confirm margins
    # still hold; do not treat this literal as safe without that check.
    # **The ceilings below are DERIVED, not assumed.** Until 2026-09-24 this package
    # sized every window from an ASSUMED monthly COGS ceiling ($1.00 / $2.50 / $6.00).
    # Run against measured costs those produced buckets about half the size the tiers
    # actually grant (a 1.95x gap, eval/economics/REPORT.md Sec 5.1) -- so this package's
    # own exhaustion and overage statistics described a product Eulen does not ship. The
    # founder resolved it by deciding the *capacities*, not the ceilings: the windows
    # are config/base.py's founder-decided values (Idle 166/541, Mach 416/1,353,
    # Escape 999/3,248 credits). Each ceiling written below is therefore the value that
    # reproduces those capacities at the measured, margin-inclusive cost per credit
    # ($0.00087974) -- an output of the decided model, not an input to it:
    #
    #   ceiling = bucket_5d_credits * cost_per_credit / bucket_5d_fraction_of_monthly
    #
    # `tests/economics/test_canonical_capacities_match.py` asserts the agreement, so a
    # future change to either side is a failing test rather than a silent divergence.
    #
    # **Read these as sizing constants, not as Aimware's per-user budget.** A ceiling here
    # is what one fully-exhausting student costs; the budget is the average, it is still
    # $1.00 / $2.50 / $6.00, and it is checked against the business in
    # eval/economics/REPORT.md Sec 13. Confusing the two is the error
    # EULEN_UNIT_ECONOMICS.md Sec 5.1.1 exists to name. Re-deriving these changed no
    # margin and no mean cost per user in the generated report -- only the bucket sizes,
    # and with them how often a student reaches overage.
    _BUCKET_5D_FRACTION_OF_MONTHLY = 0.24375
    _BUCKET_5H_FRACTION_OF_5D = 1.0 / 3.25

    # The separate web-search quota (EULEN_BACKEND_ARCHITECTURE.md Sec 18.2),
    # closing that document's Sec 33.2 item 8 -- "per-tier web-search caps ...
    # a separate quota needs per-tier numbers that no document supplies" --
    # and its item 9, "economics/ models one pool, the product has two".
    #
    # ONE fraction, applied to every tier, rather than three independent
    # numbers. The tiers already differ by their monthly COGS ceilings
    # ($1.00 / $2.50 / $6.00), so a single share reproduces the entitlement
    # matrix's "Included, capped / Higher cap / Highest cap" ladder
    # (EULEN_UX_BLUEPRINT.md Sec 10.2) as a consequence rather than as three
    # separate judgments to defend. It is also one number to revisit when
    # real web-search invocation rates exist, not three.
    #
    # Sized to reproduce the decided caps (see the note on the ceilings above); the
    # reasoning below is why those caps are the right shape:
    #
    #  * The binding constraint is the 5-HOUR bucket, not the monthly
    #    budget. Web search is a coarse action -- one call is 8.12 credits
    #    against a ~1-credit baseline message -- so a fraction that looks
    #    generous monthly can still leave the free tier unable to run two
    #    searches in one sitting. At the active fraction, Idle's 5-hour bucket holds
    #    ~2.3 calls, so two consecutive searches on one research question fit;
    #    a fraction below ~0.09 holds fewer than two and the second search blocks.
    #    That is the difference the sizing is actually buying.
    #  * Monthly, it lands Idle at ~31 calls, Mach ~77, Escape ~185 -- unchanged
    #    across the re-peg, because the caps moved with the web-search weight so a
    #    window still buys the same number of calls.
    #  * The cost, stated plainly rather than buried: because the quota is
    #    additive to the general pool rather than carved out of it (Sec 18.1's
    #    capacities are [DECIDED] and unchanged), a student who spends the
    #    whole allowance adds ~9.5% to their tier's monthly COGS ceiling --
    #    $0.185 on Idle, $0.463 on Mach, $1.11 on Escape. That is the real
    #    budget decision, and `scenario_web_search_cap_sweep` measures what
    #    every other candidate fraction would cost instead.
    #
    # ASSUMED, and explicitly so: no real Eulen web-search invocation rate
    # exists. The recalibration trigger for this number is the same one Sec
    # 18.1 sets for the bucket capacities -- the first 30 days of production
    # traffic or the first 1,000 active users.
    #
    # DERIVED like the ceilings above, not chosen: 0.11312 is the share of the (now
    # higher) general ceiling that reproduces the founder-decided web-search caps in
    # config/base.py -- Idle 18.8/61.2, Mach 47.1/152.7, Escape 112.9/366.4 credits,
    # which kept the same calls-per-window as before the 2026-09-22 re-peg. It replaces
    # the 0.25 that was sized against the old $1.00/$2.50/$6.00 ceilings; the caps it
    # now reproduces are the same ones 0.25 used to.
    _WEB_SEARCH_BUDGET_FRACTION = 0.11312

    return {
        "idle": TierEconomics(
            name="Idle",
            monthly_price_usd=0.0,
            # DERIVED, not assumed: the monthly ceiling that reproduces Idle's
            # founder-decided capacities (166/541 credits) at the measured,
            # margin-inclusive cost per credit. See this function's header note and
            # config/base.py, the source of the decided capacities.
            target_monthly_cogs_ceiling_usd=1.9526,
            bucket_5d_fraction_of_monthly=_BUCKET_5D_FRACTION_OF_MONTHLY,
            bucket_5h_fraction_of_5d=_BUCKET_5H_FRACTION_OF_5D,
            web_search_budget_fraction_of_monthly_cogs=_WEB_SEARCH_BUDGET_FRACTION,
            allow_deep_research=False,
            allow_council=False,
            reasoning_ceiling="medium",
        ),
        "mach": TierEconomics(
            name="Mach",
            monthly_price_usd=10.0,
            # DERIVED: the ceiling that reproduces Mach's founder-decided capacities
            # (416/1,353 credits). No longer the assumed 75%-target-margin figure -- see
            # this function's header note.
            target_monthly_cogs_ceiling_usd=4.8832,
            bucket_5d_fraction_of_monthly=_BUCKET_5D_FRACTION_OF_MONTHLY,
            bucket_5h_fraction_of_5d=_BUCKET_5H_FRACTION_OF_5D,
            web_search_budget_fraction_of_monthly_cogs=_WEB_SEARCH_BUDGET_FRACTION,
            allow_deep_research=True,  # "limited" per AIMWARE_CONCEPT.md Sec 4.9.2 tier matrix
            allow_council=False,  # Escape-exclusive per EULEN_UX_BLUEPRINT.md Sec 7.6
            reasoning_ceiling="high",
        ),
        "escape": TierEconomics(
            name="Escape",
            monthly_price_usd=30.0,
            # DERIVED: the ceiling that reproduces Escape's founder-decided capacities
            # (999/3,248 credits). No longer the assumed 80%-target-margin figure.
            target_monthly_cogs_ceiling_usd=11.7226,
            bucket_5d_fraction_of_monthly=_BUCKET_5D_FRACTION_OF_MONTHLY,
            bucket_5h_fraction_of_5d=_BUCKET_5H_FRACTION_OF_5D,
            web_search_budget_fraction_of_monthly_cogs=_WEB_SEARCH_BUDGET_FRACTION,
            allow_deep_research=True,  # "full" access
            allow_council=True,
            reasoning_ceiling="high",
        ),
    }


def default_safety_margin() -> SafetyMargin:
    # COMPUTED 2026-09-22, superseding the ASSUMED 0.35 -- "a starting point within the
    # 20%-50% range" EULEN_UNIT_ECONOMICS.md Sec 8 suggested, itself not a sourced number.
    # 0.1907 is the product of two measured factors: 1.1148 for estimation and realisation
    # composed (resample the measured turns, draw one window's worth from each resample,
    # take the 95th percentile of the window mean, at the tightest window any tier has),
    # and 1.0681 for the language mix (the charge is language-blind by founder decision, so
    # the peg must hold for a population that is entirely the dearer language).
    # See eval/economics/REPORT.md Sec 6.
    return SafetyMargin(padding_fraction=0.1907)


def default_overage_pricing() -> OveragePricing:
    # DECIDED (founder, this session): a modest overage markup, not sold at
    # cost. 1.4x is the midpoint of the founder-approved 1.3x-1.5x range --
    # simulated to close the Deep-Research-on-Mach heavy-usage margin gap
    # (71.9% -> ~75%+) while remaining a genuinely modest markup, not a
    # punitive one.
    return OveragePricing(price_multiplier=1.4)


# ---------------------------------------------------------------------------
# Top-level default config
# ---------------------------------------------------------------------------

def default_config() -> EulenEconomicConfig:
    """The founder-decided default configuration: DeepInfra active and
    standing, RunPod configured as a hypothetical self-hosted comparison,
    switchable via `.with_provider(...)` for general infrastructure
    flexibility (AIMWARE_CONCEPT.md Sec 4.2.1).
    """
    return EulenEconomicConfig(
        active_provider=ProviderName.DEEPINFRA,
        deepinfra_pricing=DEEPINFRA_DEEPSEEK_V4_FLASH,
        runpod_economics=RUNPOD_A100_SELF_HOSTED,
        runpod_model_name=RUNPOD_MODEL_NAME,
        runpod_context_window_tokens=RUNPOD_CONTEXT_WINDOW_TOKENS,
        actions=default_action_assumptions(),
        tiers=default_tiers(),
        safety_margin=default_safety_margin(),
        overage_pricing=default_overage_pricing(),
    )
