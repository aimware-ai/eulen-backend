import math

from eulen_economics.actions import MESSAGE_LEVEL, ActionType, credit_cost, dollar_cost
from eulen_economics.catalog import model_rates, vendor_unit_usd
from eulen_economics.config import ProviderName
from eulen_economics.measured import measured_shapes
from eulen_economics.providers import CREDIT_USD, default_config


def _priced(tokens, pricing) -> float:
    return (
        tokens.input_tokens * pricing.input_price_per_million
        + tokens.cached_input_tokens * pricing.cached_input_price_per_million
        + tokens.output_tokens * pricing.output_price_per_million
    ) / 1_000_000


def test_a_message_costs_its_measured_answer_and_auxiliary_work_at_the_catalogued_rate():
    # MEASURED 2026-09-22 (eval/economics/calls.jsonl): 108 turns at the wire effort `high`,
    # and the router, memory and title calls every turn caused. Cached input is priced at
    # the cached rate.
    config = default_config()
    pricing = config.active_pricing()
    chat, auxiliary = measured_shapes()
    expected = _priced(chat["high"], pricing) + _priced(auxiliary, pricing)
    assert math.isclose(dollar_cost(ActionType.HIGH, config), expected, rel_tol=1e-9)


def test_the_measured_shapes_are_the_calibration_s_own_turns():
    chat, auxiliary = measured_shapes()
    assert set(chat) == {"medium", "high", "max"}
    # The input is roughly fixed and only the output grows with effort, sub-linearly.
    inputs = [shape.input_tokens + shape.cached_input_tokens for shape in chat.values()]
    assert max(inputs) < 1.1 * min(inputs)
    assert chat["medium"].output_tokens < chat["high"].output_tokens < chat["max"].output_tokens
    assert chat["max"].output_tokens / chat["medium"].output_tokens < 3
    assert auxiliary.output_tokens > 0 and auxiliary.cached_input_tokens > 0


def test_unmeasured_levels_take_the_least_intensive_measured_shape_as_a_bound():
    config = default_config()
    chat, _ = measured_shapes()
    assert config.actions.none == config.actions.low == chat["medium"]
    assert config.actions.high == chat["high"]
    assert config.actions.max == chat["max"]


def test_the_active_pricing_is_the_catalogued_rate():
    config = default_config()
    rates = model_rates("deepseek", "deepseek-flash", "standard")
    pricing = config.active_pricing()
    assert pricing.input_price_per_million == rates.input_per_million
    assert pricing.output_price_per_million == rates.output_per_million
    assert pricing.cached_input_price_per_million == rates.cached_input_per_million
    assert "catalog.toml" in pricing.source_note


def test_vendor_costs_are_the_catalogued_rates():
    config = default_config()
    assert config.actions.web_search_cost_usd == vendor_unit_usd("brave")
    assert config.actions.attachment_cost_per_page_usd == vendor_unit_usd(
        "azure_document_intelligence"
    )


def test_an_action_is_charged_its_exact_cost_at_a_fixed_credit():
    config = default_config()
    assert config.credit_usd == CREDIT_USD == 0.001
    for action in ActionType:
        assert math.isclose(
            credit_cost(action, config), dollar_cost(action, config) / 0.001, rel_tol=1e-12
        )


def test_a_price_change_moves_the_charge_not_the_credit():
    config = default_config()
    pricing = config.deepseek_pricing
    doubled = config.model_copy(
        update={
            "deepseek_pricing": pricing.model_copy(
                update={
                    "input_price_per_million": pricing.input_price_per_million * 2,
                    "output_price_per_million": pricing.output_price_per_million * 2,
                }
            )
        }
    )
    assert doubled.credit_usd == config.credit_usd
    # Only the uncached and output rates doubled, so the charge rises -- by less than 2x,
    # because the cached share kept its price.
    assert credit_cost(ActionType.HIGH, config) < credit_cost(ActionType.HIGH, doubled)
    assert credit_cost(ActionType.HIGH, doubled) < 2 * credit_cost(ActionType.HIGH, config)


def test_a_more_intensive_level_never_costs_less():
    config = default_config()
    costs = [dollar_cost(action, config) for action in MESSAGE_LEVEL]
    assert costs == sorted(costs)
    assert costs[0] < costs[-1]


def test_a_rate_without_a_cached_price_bills_cached_tokens_at_the_input_rate():
    config = default_config()
    runpod = config.with_provider(ProviderName.RUNPOD)
    pricing = runpod.active_pricing()
    assert pricing.cached_input_price_per_million is None
    chat, auxiliary = measured_shapes()
    tokens = sum(
        shape.input_tokens + shape.cached_input_tokens for shape in (chat["high"], auxiliary)
    )
    output = chat["high"].output_tokens + auxiliary.output_tokens
    expected = (
        tokens * pricing.input_price_per_million + output * pricing.output_price_per_million
    ) / 1_000_000
    assert math.isclose(dollar_cost(ActionType.HIGH, runpod), expected, rel_tol=1e-9)


def test_provider_switch_changes_cost_without_touching_action_assumptions():
    config = default_config()
    deepseek_cost = dollar_cost(ActionType.HIGH, config)
    runpod_config = config.with_provider(ProviderName.RUNPOD)
    runpod_cost = dollar_cost(ActionType.HIGH, runpod_config)
    assert runpod_cost != deepseek_cost
    assert runpod_config.actions == config.actions  # action assumptions untouched


def test_web_search_and_deep_research_costs_are_provider_independent():
    config = default_config()
    runpod_config = config.with_provider(ProviderName.RUNPOD)
    assert dollar_cost(ActionType.WEB_SEARCH, config) == dollar_cost(
        ActionType.WEB_SEARCH, runpod_config
    )
    assert dollar_cost(ActionType.DEEP_RESEARCH, config) == dollar_cost(
        ActionType.DEEP_RESEARCH, runpod_config
    )


def test_council_cost_is_five_answers_at_the_council_level():
    config = default_config()
    pricing = config.active_pricing()
    answer = _priced(config.actions.high, pricing)
    council = dollar_cost(ActionType.COUNCIL, config)
    # 4 agents + 1 synthesis pass, each an answer at the default level.
    assert config.actions.council_reasoning_level == "high"
    assert math.isclose(council, answer * 5, rel_tol=1e-9)
