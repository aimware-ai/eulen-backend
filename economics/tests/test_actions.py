import math

from eulen_economics.actions import ActionType, baseline_unit_cost, credit_cost, dollar_cost
from eulen_economics.config import ProviderName
from eulen_economics.providers import default_config


def test_low_reasoning_message_cost_matches_hand_calculation():
    # EULEN_UNIT_ECONOMICS.md Sec 1.3: 800 input + 700 output tokens at
    # DeepInfra's $0.08/M input, $0.18/M output -> $0.00019/message.
    config = default_config()
    cost = dollar_cost(ActionType.LOW, config)
    assert math.isclose(cost, 0.00019, rel_tol=1e-6)


def test_baseline_unit_cost_equals_low_message_cost():
    config = default_config()
    assert baseline_unit_cost(config) == dollar_cost(ActionType.LOW, config)


def test_low_message_credit_cost_is_exactly_one():
    config = default_config()
    assert math.isclose(credit_cost(ActionType.LOW, config), 1.0, rel_tol=1e-9)


def test_medium_and_high_scale_correctly_relative_to_low():
    config = default_config()
    low = dollar_cost(ActionType.LOW, config)
    medium = dollar_cost(ActionType.MEDIUM, config)
    high = dollar_cost(ActionType.HIGH, config)
    # Medium/High token counts are ~2.5x/~6x Low's -- costs should scale
    # roughly the same way (exactly, since input:output ratio is preserved).
    assert medium / low > 2.0
    assert high / low > 5.0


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
