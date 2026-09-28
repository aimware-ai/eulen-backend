import math

from eulen_economics.actions import ActionType, credit_cost, dollar_cost
from eulen_economics.catalog import model_rates, vendor_unit_usd
from eulen_economics.config import ProviderName
from eulen_economics.providers import CREDIT_USD, default_config


def test_low_reasoning_message_cost_matches_the_measurement():
    # MEASURED 2026-09-22 (eval/economics/): the mean Low-reasoning chat call over 216
    # production turns costs $0.000739 at DeepInfra's catalogued $0.06/M input, $0.015/M
    # cache read and $0.18/M output.
    config = default_config()
    cost = dollar_cost(ActionType.LOW, config)
    assert math.isclose(cost, 0.000739, rel_tol=1e-3)


def test_the_active_pricing_is_the_catalogued_rate():
    config = default_config()
    rates = model_rates("deepinfra", "deepseek-ai/DeepSeek-V4-Flash-0731", "standard")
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
    pricing = config.deepinfra_pricing
    doubled = config.model_copy(
        update={
            "deepinfra_pricing": pricing.model_copy(
                update={
                    "input_price_per_million": pricing.input_price_per_million * 2,
                    "output_price_per_million": pricing.output_price_per_million * 2,
                }
            )
        }
    )
    assert doubled.credit_usd == config.credit_usd
    assert math.isclose(
        credit_cost(ActionType.LOW, doubled), 2 * credit_cost(ActionType.LOW, config)
    )


def test_medium_and_high_scale_as_measured_relative_to_low():
    config = default_config()
    low = dollar_cost(ActionType.LOW, config)
    medium = dollar_cost(ActionType.MEDIUM, config)
    high = dollar_cost(ActionType.HIGH, config)
    # MEASURED 2026-09-22: 1.30x and 1.91x -- the input is roughly fixed and only the
    # output grows with the dial, sub-linearly.
    assert math.isclose(medium / low, 1.300, rel_tol=5e-3)
    assert math.isclose(high / low, 1.912, rel_tol=5e-3)


def test_provider_switch_changes_cost_without_touching_action_assumptions():
    config = default_config()
    deepinfra_cost = dollar_cost(ActionType.LOW, config)
    runpod_config = config.with_provider(ProviderName.RUNPOD)
    runpod_cost = dollar_cost(ActionType.LOW, runpod_config)
    assert runpod_cost != deepinfra_cost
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


def test_council_cost_is_five_times_a_high_reasoning_message():
    config = default_config()
    high = dollar_cost(ActionType.HIGH, config)
    council = dollar_cost(ActionType.COUNCIL, config)
    # 4 agents + 1 synthesis pass, all at High-reasoning-equivalent cost.
    assert math.isclose(council, high * 5, rel_tol=1e-9)
