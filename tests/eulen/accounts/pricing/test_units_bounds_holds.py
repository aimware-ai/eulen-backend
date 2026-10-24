"""The credit, the hard bounds, and holds (§18.3, §18.5, §18.6).

**The credit is a fixed $0.001.** A charge rounds up to the micro-credit, a grant down, a hold
up to a whole credit — always in the company's favour, always negligible.

**Every call has a hard bound** — its input estimate inflated by the measured tolerance, plus
its full output cap — so a stepped action can hold exactly what its next step could cost.

**A hold is the 95th percentile of measured turns at current prices**, so it moves with the
catalog, and a model with no calibration is held at the sum of its calls' bounds instead.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from config import Environment, load_settings
from eulen.accounts.models import ReasoningTemperature
from eulen.accounts.pricing import bounds, holds
from eulen.accounts.pricing.catalog import ModelKey, ModelKind, ModelPrice, default_catalog
from eulen.accounts.pricing.holds import (
    CalibrationError,
    HoldPolicy,
    TokenShape,
    calibration_for,
    calibration_path,
    parse_calibration,
    quantile,
)
from eulen.accounts.pricing.units import (
    CREDIT_USD,
    MICRO_CREDIT,
    charge_credits,
    grant_credits,
    hold_credits,
    usd_of,
)
from eulen.inference.reasoning import INTERNAL_EFFORT, WIRE_EFFORT, ReasoningEffort

NOW = datetime(2026, 10, 1, tzinfo=UTC)
CHAT = ModelKey(
    provider="deepinfra", model="deepseek-ai/DeepSeek-V4-Flash-0731", service_tier="standard"
)


def _price(scale: str = "1") -> ModelPrice:
    """The catalogued chat price, scaled — a price change, for the stress tests."""
    base = default_catalog().model_price(CHAT, NOW)
    factor = Decimal(scale)
    assert base.cached_input_per_million is not None and base.output_per_million is not None
    return ModelPrice(
        key=base.key,
        kind=ModelKind.CHAT,
        effective_from=base.effective_from,
        input_per_million=base.input_per_million * factor,
        cached_input_per_million=base.cached_input_per_million * factor,
        output_per_million=base.output_per_million * factor,
        per_million_seconds=None,
        source="scaled",
        evidence="scaled",
        version="scaled000000",
    )


# ------------------------------------------------------------------- the credit ---


def test_a_credit_is_a_tenth_of_a_cent() -> None:
    assert Decimal("0.001") == CREDIT_USD
    assert usd_of(Decimal(1000)) == Decimal("1.000")


def test_a_charge_rounds_up_to_the_micro_credit() -> None:
    assert charge_credits(Decimal("0.0015")) == Decimal("1.500000")
    assert charge_credits(Decimal("0.0000000001")) == MICRO_CREDIT
    assert charge_credits(Decimal(0)) == 0
    with pytest.raises(ValueError):
        charge_credits(Decimal("-0.001"))


def test_a_grant_rounds_down_and_a_hold_up_to_a_whole_credit() -> None:
    assert grant_credits(Decimal("1"), price_per_credit_usd=Decimal("3")) == Decimal("0.333333")
    assert hold_credits(Decimal("0.0021")) == Decimal(3)
    assert hold_credits(Decimal("0.002")) == Decimal(2)
    with pytest.raises(ValueError):
        grant_credits(Decimal(1), price_per_credit_usd=Decimal(0))
    with pytest.raises(ValueError):
        hold_credits(Decimal(-1))


# ------------------------------------------------------------------- the bounds ---


def test_every_wire_effort_has_an_output_cap() -> None:
    """The bounds and the ladder must name the same efforts, or a call at an uncapped effort
    could not be bounded — and a stepped action could not hold for it."""
    settings = load_settings(Environment.TEST)
    assert set(bounds._CAP_SETTING) == {effort.value for effort in ReasoningEffort}
    caps = [bounds.output_cap(settings, effort.value) for effort in ReasoningEffort]
    assert caps == sorted(caps), "a higher effort never has a lower cap"
    with pytest.raises(ValueError):
        bounds.output_cap(settings, "none")


def test_an_input_estimate_is_inflated_by_the_measured_tolerance() -> None:
    """1.25 against a measured worst ratio of 1.198 between estimate and provider count."""
    assert Decimal("1.25") == bounds.INPUT_TOLERANCE
    assert bounds.input_bound(1000) == 1250
    assert bounds.input_bound(1) == 2  # rounded up, never down
    with pytest.raises(ValueError):
        bounds.input_bound(-1)


def test_a_call_bound_is_its_input_bound_plus_its_whole_output_cap() -> None:
    price = _price()
    bound = bounds.call_bound_usd(price, estimated_input_tokens=1000, max_output_tokens=16000)
    assert bound == price.cost_usd(input_tokens=1250, output_tokens=16000)


# ------------------------------------------------------------------- the holds ---


def test_the_shipped_calibration_loads_for_the_catalogued_model() -> None:
    calibration = calibration_for(CHAT)
    assert calibration is not None
    assert calibration.key == CHAT
    assert all(len(calibration.turns[dial]) == 108 for dial in ReasoningTemperature)
    assert len(calibration.post_turn) == 324


def test_a_model_without_a_calibration_has_none() -> None:
    assert calibration_for(ModelKey("deepinfra", "a-later-model", "standard")) is None


def test_the_quantile_is_the_nearest_rank() -> None:
    values = [Decimal(n) for n in range(1, 21)]
    assert quantile(values, Decimal("0.95")) == Decimal(19)
    assert quantile(values, Decimal("0.5")) == Decimal(10)
    assert quantile([Decimal(7)], Decimal("0.95")) == Decimal(7)
    with pytest.raises(ValueError):
        quantile([], Decimal("0.5"))


def test_a_hold_covers_ninety_five_percent_of_measured_turns() -> None:
    policy = HoldPolicy(load_settings(Environment.TEST))
    calibration = calibration_for(CHAT)
    assert calibration is not None
    price = _price()
    for dial in ReasoningTemperature:
        hold = policy.turn_usd(price, dial, calibration)
        costs = [shape.cost_usd(price) for shape in calibration.turns[dial]]
        covered = sum(1 for cost in costs if cost <= hold)
        assert covered / len(costs) >= 0.95, dial


def test_holds_follow_the_price_and_never_the_other_way_round() -> None:
    """P1: users absorb model-price changes. A price four times higher holds four times
    as much, from the same measured turns, with no re-measurement."""
    policy = HoldPolicy(load_settings(Environment.TEST))
    calibration = calibration_for(CHAT)
    for scale in ("0.25", "0.5", "2", "4"):
        for dial in ReasoningTemperature:
            scaled = policy.turn_usd(_price(scale), dial, calibration)
            base = policy.turn_usd(_price(), dial, calibration)
            assert scaled == base * Decimal(scale), (scale, dial)


def test_an_uncalibrated_model_is_held_at_its_calls_hard_bounds() -> None:
    """Larger, refunded all the same, and correct from the first turn."""
    settings = load_settings(Environment.TEST)
    policy = HoldPolicy(settings)
    price = _price()
    budget = settings.context_budget_tokens
    for dial in ReasoningTemperature:
        answer = bounds.call_bound_usd(
            price,
            estimated_input_tokens=budget,
            max_output_tokens=bounds.output_cap(settings, WIRE_EFFORT[dial].value),
        )
        auxiliary = bounds.call_bound_usd(
            price,
            estimated_input_tokens=budget,
            max_output_tokens=bounds.output_cap(settings, INTERNAL_EFFORT.value),
        )
        expected = answer + auxiliary * holds.TURN_AUXILIARY_CALLS
        assert policy.turn_usd(price, dial, None) == expected
        assert policy.turn_usd(price, dial, None) > policy.turn_usd(
            price, dial, calibration_for(CHAT)
        )


def test_an_uncalibrated_retention_bounds_every_call_it_pays_for() -> None:
    """The judge, the title, the message embedding and the fact's embedding (§11.3).

    A bound, not a prediction: an embedding consumes a message's tokens rather than a context
    budget's, so this over-states those two — the safe direction, and one `close_retentions`
    returns. Under-stating them is what this pins against: left outside the bound, the two
    embeddings were debited the moment they landed rather than covered by the retention.
    """
    settings = load_settings(Environment.TEST)
    policy = HoldPolicy(settings)
    bound = bounds.call_bound_usd(
        _price(),
        estimated_input_tokens=settings.context_budget_tokens,
        max_output_tokens=bounds.output_cap(settings, INTERNAL_EFFORT.value),
    )

    assert policy.retention_usd(_price(), None) == bound * holds.POST_TURN_CALLS
    assert holds.POST_TURN_CALLS == 4


def test_a_retention_covers_the_measured_post_turn_work() -> None:
    policy = HoldPolicy(load_settings(Environment.TEST))
    calibration = calibration_for(CHAT)
    assert calibration is not None
    price = _price()
    retention = policy.retention_usd(price, calibration)
    costs = [shape.cost_usd(price) for shape in calibration.post_turn]
    assert sum(1 for cost in costs if cost <= retention) / len(costs) >= 0.95
    assert policy.retention(price) == hold_credits(retention)


def test_the_typical_turn_is_the_median_and_below_the_hold() -> None:
    policy = HoldPolicy(load_settings(Environment.TEST))
    price = _price()
    for dial in ReasoningTemperature:
        typical = policy.typical_turn(price, dial)
        assert typical is not None
        assert typical <= policy.turn(price, dial)
    uncalibrated = _price()
    object.__setattr__(uncalibrated, "key", ModelKey("deepinfra", "a-later-model", "standard"))
    assert policy.typical_turn(uncalibrated, ReasoningTemperature.LOW) is None


# ------------------------------------------------------ a malformed calibration ---


def _record() -> dict[str, object]:
    return {
        "schema": holds.CALIBRATION_SCHEMA,
        "provider": "p",
        "model": "m",
        "service_tier": "t",
        "measured_on": "2026-09-22",
        "evidence": "e",
        "inputs": {"configuration": {"model": "m"}, "modules": []},
        "turns": {dial.value: [[1, 0, 1]] for dial in ReasoningTemperature},
        "post_turn": [[1, 0, 1]],
    }


@pytest.mark.parametrize(
    "change",
    [
        {"schema": holds.CALIBRATION_SCHEMA + 1},
        {"model": ""},
        {"turns": {"low": [[1, 0, 1]]}},
        {"turns": {dial.value: [[1, 0]] for dial in ReasoningTemperature}},
        {"turns": {dial.value: [[-1, 0, 1]] for dial in ReasoningTemperature}},
        {"post_turn": []},
        {"measured_on": None},
        {"inputs": {"modules": []}},
        {"inputs": {"configuration": "not a mapping"}},
    ],
)
def test_a_malformed_calibration_is_refused_at_load(change: dict[str, object]) -> None:
    with pytest.raises(CalibrationError):
        parse_calibration({**_record(), **change})


def test_a_record_from_before_the_configuration_was_recorded_still_loads() -> None:
    """Read as a record whose configuration is unknown rather than refused: it is one line of
    `divergences` in every deployment, and refusing it would stop the harness that produces
    the next record from parsing the one it replaces. The suite is what makes carrying
    `inputs` mandatory."""
    document = _record()
    del document["inputs"]

    calibration = parse_calibration(document)

    assert calibration.inputs == {}


# ------------------------------------------- a record against a live deployment ---


def test_every_declared_cost_setting_still_exists() -> None:
    """The fingerprint names settings by field name, so a rename would silently drop one out
    of the comparison rather than fail — this is the tripwire that stops that.

    The shape is pinned exactly, not as a subset: a name the record carries that the
    deployment does not is as much a drift as a changed value, so `serving_configuration`
    and `COST_SETTINGS` must describe the same set of settings.
    """
    settings = load_settings(Environment.TEST)

    for name in holds.COST_SETTINGS:
        assert hasattr(settings, name), name
    assert set(holds.serving_configuration(settings)) == {
        "provider",
        "model",
        "service_tier",
        "ladder",
        *holds.COST_SETTINGS,
    }


def test_the_serving_configuration_carries_the_key_the_ladder_and_the_cost_settings() -> None:
    settings = load_settings(Environment.TEST).model_copy(
        update={"inference_model": "a-model", "inference_service_tier": "priority"}
    )

    configuration = holds.serving_configuration(settings)

    assert (configuration["provider"], configuration["model"]) == ("deepinfra", "a-model")
    assert configuration["service_tier"] == "priority"
    assert configuration["ladder"]["internal"] == INTERNAL_EFFORT.value
    assert configuration["ladder"]["low"] == WIRE_EFFORT[ReasoningTemperature.LOW].value
    assert set(holds.COST_SETTINGS) <= set(configuration)
    # Settings the key already states, and secrets, are not repeated.
    assert "inference_api_key" not in configuration


def test_a_deployment_is_compared_with_the_record_it_holds() -> None:
    """`divergences` is what a deployed environment reports at startup: the same model, run
    under a configuration the record was not measured under, is named rather than assumed."""
    calibration = calibration_for(CHAT)
    assert calibration is not None
    declared = {
        name: getattr(load_settings(Environment.TEST), name) for name in holds.COST_SETTINGS
    }
    matched = load_settings(Environment.TEST).model_copy(
        update={"inference_model": CHAT.model, **declared}
    )
    record_inputs = {
        **calibration.inputs,
        "configuration": holds.serving_configuration(matched),
    }
    restated = holds.Calibration(
        key=calibration.key,
        measured_on=calibration.measured_on,
        evidence=calibration.evidence,
        inputs=record_inputs,
        turns=calibration.turns,
        post_turn=calibration.post_turn,
    )

    assert holds.divergences(restated, matched) == ()

    changed = matched.model_copy(
        update={"context_budget_tokens": matched.context_budget_tokens + 1}
    )
    [reported] = holds.divergences(restated, changed)
    assert reported.startswith("context_budget_tokens: measured ")
    assert "this deployment" in reported


def test_a_setting_the_deployment_no_longer_sets_is_reported_too() -> None:
    """A record measured under a setting this deployment has retired describes a turn this
    product can no longer reproduce: it is a difference, not agreement."""
    calibration = calibration_for(CHAT)
    assert calibration is not None
    settings = load_settings(Environment.TEST)
    declared = {name: getattr(settings, name) for name in holds.COST_SETTINGS}
    matched = settings.model_copy(update={"inference_model": CHAT.model, **declared})
    configuration = {
        **holds.serving_configuration(matched),
        "retired_output_cap_tokens": 4096,
    }
    restated = holds.Calibration(
        key=calibration.key,
        measured_on=calibration.measured_on,
        evidence=calibration.evidence,
        inputs={**calibration.inputs, "configuration": configuration},
        turns=calibration.turns,
        post_turn=calibration.post_turn,
    )

    [reported] = holds.divergences(restated, matched)

    assert reported == ("retired_output_cap_tokens: measured 4096, this deployment does not set it")


def test_a_record_that_names_no_configuration_is_reported_rather_than_compared() -> None:
    calibration = calibration_for(CHAT)
    assert calibration is not None
    without = holds.Calibration(
        key=calibration.key,
        measured_on=calibration.measured_on,
        evidence=calibration.evidence,
        inputs={},
        turns=calibration.turns,
        post_turn=calibration.post_turn,
    )

    assert holds.divergences(without, load_settings(Environment.TEST)) == (
        "the record names no configuration to compare this deployment against",
    )


def test_a_shape_is_priced_by_the_model_price() -> None:
    price = _price()
    shape = TokenShape(input_tokens=1000, cached_input_tokens=500, output_tokens=200)
    assert shape.cost_usd(price) == price.cost_usd(
        input_tokens=1000, cached_input_tokens=500, output_tokens=200
    )


def test_a_calibration_file_is_found_by_its_models_key() -> None:
    path = calibration_path(CHAT)
    assert path.name == "deepseek-ai--DeepSeek-V4-Flash-0731.json"
    assert json.loads(path.read_text(encoding="utf-8"))["model"] == CHAT.model
