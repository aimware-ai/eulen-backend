"""Cost computation for each Eulen action type, given an economic config.

An action is charged exactly what it costs (EULEN_BACKEND_ARCHITECTURE.md Sec 18.6):

    credit_cost(action) = dollar_cost(action) / credit_usd

`credit_usd` is a fixed amount of money (`config.credit_usd`, the product's
`eulen/accounts/pricing/units.py`), not a peg to any action's cost -- so when a price moves, an
action costs more or fewer credits and a window buys fewer or more of them, while what a
window costs Eulen stays its capacity times `credit_usd`.
"""

from __future__ import annotations

from enum import Enum

from .config import EulenEconomicConfig, ProviderPricing, ReasoningTierTokens


class ActionType(str, Enum):
    # One student message at each reasoning level the served model accepts
    # (config/base.py's `inference_reasoning_levels`) -- the product's one
    # `reasoning_message` action with its level.
    NONE = "reasoning_message_none"
    LOW = "reasoning_message_low"
    HIGH = "reasoning_message_high"
    MAX = "reasoning_message_max"
    WEB_SEARCH = "web_search_call"
    ATTACHMENT = "attachment_processing"
    DEEP_RESEARCH = "deep_research_call"
    COUNCIL = "council_deliberation"


MESSAGE_LEVEL: dict[ActionType, str] = {
    ActionType.NONE: "none",
    ActionType.LOW: "low",
    ActionType.HIGH: "high",
    ActionType.MAX: "max",
}
"""Each message action's reasoning level, least to most intensive."""


def _call_cost(tokens: ReasoningTierTokens, pricing: ProviderPricing) -> float:
    cached_rate = pricing.cached_input_price_per_million
    if cached_rate is None:
        cached_rate = pricing.input_price_per_million
    return (
        tokens.input_tokens * pricing.input_price_per_million
        + tokens.cached_input_tokens * cached_rate
        + tokens.output_tokens * pricing.output_price_per_million
    ) / 1_000_000.0


def level_tokens(level: str, config: EulenEconomicConfig) -> ReasoningTierTokens:
    """The chat call's measured shape at one reasoning level."""
    a = config.actions
    return {"none": a.none, "low": a.low, "high": a.high, "max": a.max}[level]


def dollar_cost(action: ActionType, config: EulenEconomicConfig) -> float:
    """The real, current dollar cost of one instance of this action, under
    the config's currently-active provider. Council and the chat messages
    are the only action types whose cost depends on which
    inference provider is active -- web search, attachments, and Deep
    Research are priced by third-party APIs unrelated to Eulen's own model
    provider (see EULEN_UNIT_ECONOMICS.md Sec 2.3 for why this matters)."""
    pricing = config.active_pricing()
    a = config.actions

    if action in MESSAGE_LEVEL:
        # The answer plus the auxiliary work charged to it (`measured.py`).
        return _call_cost(level_tokens(MESSAGE_LEVEL[action], config), pricing) + _call_cost(
            a.auxiliary_per_message, pricing
        )
    if action == ActionType.WEB_SEARCH:
        return a.web_search_cost_usd
    if action == ActionType.ATTACHMENT:
        return a.attachment_cost_per_page_usd * a.attachment_avg_pages
    if action == ActionType.DEEP_RESEARCH:
        return a.deep_research_cost_usd
    if action == ActionType.COUNCIL:
        per_agent_cost = _call_cost(level_tokens(a.council_reasoning_level, config), pricing)
        # council_agent_count independent agents + 1 synthesis pass, per
        # EULEN_UX_BLUEPRINT.md Sec 7.6.
        return per_agent_cost * (a.council_agent_count + 1)

    raise ValueError(f"Unhandled action type: {action!r}")


def credit_cost(action: ActionType, config: EulenEconomicConfig) -> float:
    """The action's exact cost in credits -- its dollar cost over the credit's fixed
    dollar value, unrounded, as the product charges it."""
    return dollar_cost(action, config) / config.credit_usd


DEFAULT_MESSAGE: ActionType = ActionType.HIGH
"""A message at the level a student starts at (config/base.py's
`inference_default_reasoning_level`)."""


def default_message_tokens(config: EulenEconomicConfig) -> int:
    """Every token one default-level message moves: the answer and its auxiliary calls."""
    return sum(
        shape.input_tokens + shape.cached_input_tokens + shape.output_tokens
        for shape in (
            level_tokens(MESSAGE_LEVEL[DEFAULT_MESSAGE], config),
            config.actions.auxiliary_per_message,
        )
    )


ALL_ACTION_TYPES: tuple[ActionType, ...] = (
    ActionType.NONE,
    ActionType.LOW,
    ActionType.HIGH,
    ActionType.MAX,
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
