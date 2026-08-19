"""Cost computation for each Eulen action type, given an economic config.

This is the module that makes the credit-weighting formula from
doc/USAGE_LIMIT_RESEARCH.md Part 3.2 executable:

    credit_cost(action) = round(real_cost(action) / baseline_unit_cost)

`baseline_unit_cost` is pegged to one Low-reasoning chat message (the
cheapest, highest-frequency action), matching every precedent surveyed in
that research (Notion's dollar-denominated credit peg, Anthropic/OpenAI's
token peg).
"""

from __future__ import annotations

from enum import Enum

from .config import EulenEconomicConfig, ProviderPricing, ReasoningTierTokens


class ActionType(str, Enum):
    LOW = "low_reasoning_message"
    MEDIUM = "medium_reasoning_message"
    HIGH = "high_reasoning_message"
    WEB_SEARCH = "web_search_call"
    ATTACHMENT = "attachment_processing"
    DEEP_RESEARCH = "deep_research_call"
    COUNCIL = "council_deliberation"


def _message_cost(tokens: ReasoningTierTokens, pricing: ProviderPricing) -> float:
    return (
        tokens.input_tokens / 1_000_000.0 * pricing.input_price_per_million
        + tokens.output_tokens / 1_000_000.0 * pricing.output_price_per_million
    )


def dollar_cost(action: ActionType, config: EulenEconomicConfig) -> float:
    """The real, current dollar cost of one instance of this action, under
    the config's currently-active provider. Council and the three chat
    reasoning tiers are the only action types whose cost depends on which
    inference provider is active -- web search, attachments, and Deep
    Research are priced by third-party APIs unrelated to Eulen's own model
    provider (see EULEN_UNIT_ECONOMICS.md Sec 2.3 for why this matters)."""
    pricing = config.active_pricing()
    a = config.actions

    if action == ActionType.LOW:
        return _message_cost(a.low, pricing)
    if action == ActionType.MEDIUM:
        return _message_cost(a.medium, pricing)
    if action == ActionType.HIGH:
        return _message_cost(a.high, pricing)
    if action == ActionType.WEB_SEARCH:
        return a.web_search_cost_usd
    if action == ActionType.ATTACHMENT:
        return a.attachment_cost_per_page_usd * a.attachment_avg_pages
    if action == ActionType.DEEP_RESEARCH:
        return a.deep_research_cost_usd
    if action == ActionType.COUNCIL:
        tier_tokens = {"low": a.low, "medium": a.medium, "high": a.high}[
            a.council_reasoning_tier
        ]
        per_agent_cost = _message_cost(tier_tokens, pricing)
        # council_agent_count independent agents + 1 synthesis pass, per
        # EULEN_UX_BLUEPRINT.md Sec 7.6.
        return per_agent_cost * (a.council_agent_count + 1)

    raise ValueError(f"Unhandled action type: {action!r}")


def baseline_unit_cost(config: EulenEconomicConfig) -> float:
    """The credit peg: the dollar cost of one Low-reasoning message under the
    config's active provider. 1 credit == this amount, by definition."""
    return dollar_cost(ActionType.LOW, config)


def credit_cost(action: ActionType, config: EulenEconomicConfig) -> float:
    """The action's cost expressed in credits (not rounded -- callers that
    need an integer/user-facing credit count should round explicitly; the
    simulation engine uses the unrounded figure for accuracy)."""
    base = baseline_unit_cost(config)
    if base <= 0:
        raise ValueError("baseline_unit_cost must be positive to compute credit_cost")
    return dollar_cost(action, config) / base


ALL_ACTION_TYPES: tuple[ActionType, ...] = (
    ActionType.LOW,
    ActionType.MEDIUM,
    ActionType.HIGH,
    ActionType.WEB_SEARCH,
    ActionType.ATTACHMENT,
    ActionType.DEEP_RESEARCH,
    ActionType.COUNCIL,
)


def cost_table(config: EulenEconomicConfig) -> dict[str, dict[str, float]]:
    """A full dollar-cost + credit-cost table for every action type, under
    the config's currently-active provider -- the executable version of the
    tables in EULEN_UNIT_ECONOMICS.md Sec 2.2."""
    return {
        action.value: {
            "dollar_cost": dollar_cost(action, config),
            "credit_cost": credit_cost(action, config),
        }
        for action in ALL_ACTION_TYPES
    }
