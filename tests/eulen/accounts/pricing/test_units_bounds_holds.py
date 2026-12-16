"""The credit, the hard bounds, and holds (§18.3, §18.5, §18.6).

**The credit is a fixed $0.001.** A charge rounds up to the micro-credit, a grant down, a hold
up to a whole credit — always in the company's favour, always negligible.

**Every call has a hard bound** — its input estimate inflated by the measured tolerance, plus
its full output cap — so a stepped action can hold exactly what its next step could cost.

**A hold is the 97th percentile of measured turns at current prices** (`HOLD_QUANTILE`), so it moves
with the catalog, and a model with no calibration is held at the sum of its calls' bounds instead.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from config import Environment, load_settings
from eulen.accounts.pricing import bounds, holds
from eulen.accounts.pricing.catalog import ModelKey, ModelKind, ModelPrice, default_catalog
from eulen.accounts.pricing.holds import (
    CalibrationError,
    HoldPolicy,
    TokenShape,
    calibration_for,
    calibration_path,
    held_quantile,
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
from eulen.accounts.reasoning import reasoning_levels

NOW = datetime(2026, 11, 7, tzinfo=UTC)
CHAT = ModelKey(provider="deepseek", model="deepseek-flash", service_tier="standard")
"""The catalogued chat model, whose price every hold below is computed at."""

MEASURED = ModelKey(
    provider="deepinfra", model="deepseek-ai/DeepSeek-V4-Flash-0731", service_tier="standard"
)
"""The one shipped calibration record — measured on the previous provider's route and kept as
the historical record it is (founder, 2026-11-07). Its turns are keyed by the levels that
ladder had; the hold arithmetic below is exercised against it at the served model's price."""


def _measured_price(scale: str = "1") -> ModelPrice:
    """`_price` under the record's own key, so `calibration_for` finds the record."""
    price = _price(scale)
    object.__setattr__(price, "key", MEASURED)
    return price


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


def test_every_reasoning_level_has_an_output_cap() -> None:
    """Every level the served model offers must be bounded, or a call at an uncapped level
    could not be bounded — and a stepped action could not hold for it."""
    settings = load_settings(Environment.TEST)
    levels = reasoning_levels(settings).levels
    assert levels == ("none", "low", "high", "max")
    caps = [bounds.output_cap(settings, level) for level in levels]
    assert caps == sorted(caps), "a more intensive level never has a lower cap"
    assert caps == [16_000, 16_000, 96_000, 128_000]
    with pytest.raises(ValueError):
        bounds.output_cap(settings, "medium")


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


def test_the_shipped_calibration_record_still_loads() -> None:
    """The historical record is kept and still parses, keyed by the levels it measured."""
    calibration = calibration_for(MEASURED)
    assert calibration is not None
    assert calibration.key == MEASURED
    assert set(calibration.turns) == {"low", "medium", "high"}
    assert all(len(shapes) == 108 for shapes in calibration.turns.values())
    assert set(calibration.post_turn) == set(calibration.turns)
    assert all(len(shapes) == 108 for shapes in calibration.post_turn.values())


def test_the_served_model_is_held_from_its_own_measured_record() -> None:
    """Measured on the served route on 2026-12-15 at every level the product offers (§32.109).
    A model with no record still has no calibration."""
    served = calibration_for(CHAT)
    assert served is not None
    assert served.key == CHAT
    assert set(served.turns) == set(reasoning_levels(load_settings(Environment.TEST)).levels)
    assert all(len(shapes) == 108 for shapes in served.turns.values())
    assert set(served.post_turn) == set(served.turns)
    assert all(len(shapes) == 108 for shapes in served.post_turn.values())
    assert calibration_for(ModelKey("deepseek", "a-later-model", "standard")) is None


def test_a_default_turn_fits_the_smallest_window() -> None:
    """A default turn and its retention fit Idle's five-hour window."""
    settings = load_settings(Environment.TEST)
    policy = HoldPolicy(settings)
    level = settings.inference_default_reasoning_level
    assert policy.turn(_price(), level) + policy.retention(_price(), level) <= Decimal(
        str(settings.credits_idle_5h)
    )


def test_the_quantile_is_the_nearest_rank() -> None:
    values = [Decimal(n) for n in range(1, 21)]
    assert quantile(values, Decimal("0.95")) == Decimal(19)
    assert quantile(values, Decimal("0.5")) == Decimal(10)
    assert quantile([Decimal(7)], Decimal("0.95")) == Decimal(7)
    with pytest.raises(ValueError):
        quantile([], Decimal("0.5"))


def test_a_hold_covers_ninety_five_percent_of_measured_turns() -> None:
    policy = HoldPolicy(load_settings(Environment.TEST))
    calibration = calibration_for(MEASURED)
    assert calibration is not None
    price = _price()
    for level, shapes in calibration.turns.items():
        hold = policy.turn_usd(price, level, calibration)
        costs = [shape.cost_usd(price) for shape in shapes]
        covered = sum(1 for cost in costs if cost <= hold)
        assert covered / len(costs) >= 0.95, level


def test_a_measured_turn_holds_the_most_skill_text_on_top_of_its_prediction() -> None:
    """§15.6: which skills an answer follows is settled after the hold is taken, so the hold
    carries the longest instruction it could be given — and the skill choice its router call
    carries, what it may bring back from earlier in its conversation and its conversation's work
    record, all of which the record's turns were measured without — at the uncached input
    price."""
    policy = HoldPolicy(load_settings(Environment.TEST))
    calibration = calibration_for(MEASURED)
    assert calibration is not None
    price = _price()
    skill_text = price.cost_usd(
        input_tokens=holds.TURN_SKILL_TOKENS
        + holds.TURN_CONTEXT_TOKENS
        + holds.TURN_WORK_RECORD_TOKENS
    )
    assert skill_text > price.cost_usd(input_tokens=holds.TURN_SKILL_TOKENS) > 0
    for level, shapes in calibration.turns.items():
        predicted = held_quantile([shape.cost_usd(price) for shape in shapes])
        assert policy.turn_usd(price, level, calibration) == predicted + skill_text, level
        assert policy.turn(_measured_price(), level) == hold_credits(predicted + skill_text)


def test_holds_follow_the_price_and_never_the_other_way_round() -> None:
    """P1: users absorb model-price changes. A price four times higher holds four times
    as much, from the same measured turns, with no re-measurement."""
    policy = HoldPolicy(load_settings(Environment.TEST))
    calibration = calibration_for(MEASURED)
    assert calibration is not None
    for scale in ("0.25", "0.5", "2", "4"):
        for level in calibration.turns:
            scaled = policy.turn_usd(_price(scale), level, calibration)
            base = policy.turn_usd(_price(), level, calibration)
            assert scaled == base * Decimal(scale), (scale, level)


def test_an_uncalibrated_model_is_held_at_its_calls_hard_bounds() -> None:
    """Larger, refunded all the same, and correct from the first turn."""
    settings = load_settings(Environment.TEST)
    policy = HoldPolicy(settings)
    price = _price()
    budget = settings.context_budget_tokens
    levels = reasoning_levels(settings)
    for level in levels.levels:
        answer = bounds.call_bound_usd(
            price,
            estimated_input_tokens=budget,
            max_output_tokens=bounds.output_cap(settings, level),
        )
        auxiliary = bounds.call_bound_usd(
            price,
            estimated_input_tokens=budget,
            max_output_tokens=bounds.output_cap(settings, levels.internal),
        )
        expected = answer + auxiliary * holds.TURN_AUXILIARY_CALLS
        assert policy.turn_usd(price, level, None) == expected


def test_a_level_the_record_never_measured_is_held_at_its_hard_bounds() -> None:
    """A record for the model that measured other levels says nothing about this one."""
    settings = load_settings(Environment.TEST)
    policy = HoldPolicy(settings)
    calibration = calibration_for(MEASURED)
    assert calibration is not None
    assert "max" not in calibration.turns
    assert policy.turn_usd(_price(), "max", calibration) == policy.turn_usd(_price(), "max", None)
    assert policy.turn_usd(_price(), "low", calibration) < policy.turn_usd(_price(), "low", None)


def test_an_uncalibrated_retention_bounds_every_call_it_pays_for() -> None:
    """The judge, the title, the message embedding, the fact's embedding and the store's
    occasional review (§11.3).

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
        max_output_tokens=bounds.output_cap(settings, reasoning_levels(settings).internal),
    )

    assert policy.retention_usd(_price(), "high", None) == bound * holds.POST_TURN_CALLS
    assert holds.POST_TURN_CALLS == 6


def test_a_retention_covers_the_measured_post_turn_work_at_its_own_level() -> None:
    policy = HoldPolicy(load_settings(Environment.TEST))
    calibration = calibration_for(MEASURED)
    assert calibration is not None
    price = _measured_price()
    for level, shapes in calibration.post_turn.items():
        retention = policy.retention_usd(price, level, calibration)
        costs = [shape.cost_usd(price) for shape in shapes]
        assert sum(1 for cost in costs if cost <= retention) / len(costs) >= 0.95, level
        assert policy.retention(price, level) == hold_credits(retention)


def test_a_turn_is_held_for_post_turn_work_at_its_own_level_not_the_costliest() -> None:
    """The work record's refresh runs at the turn's level (§8.6.1), so a turn at a lighter level
    keeps back less than one at `max`; pooled, every turn was held for `max`'s refreshes."""
    policy = HoldPolicy(load_settings(Environment.TEST))
    served = calibration_for(CHAT)
    assert served is not None
    held = {level: policy.retention(_price(), level) for level in served.post_turn}
    assert held["none"] < held["high"] < held["max"]


def test_the_typical_turn_is_the_median_and_below_the_hold() -> None:
    policy = HoldPolicy(load_settings(Environment.TEST))
    price = _measured_price()
    for level in ("low", "high"):
        typical = policy.typical_turn(price, level)
        assert typical is not None
        assert typical <= policy.turn(price, level)
    assert policy.typical_turn(price, "max") is None, "a level the record never measured"
    assert policy.typical_turn(_price(), "low") is not None, "the served model's record has it"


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
        "turns": {"low": [[1, 0, 1]], "high": [[1, 0, 1]]},
        "post_turn": {"low": [[1, 0, 1]], "high": [[1, 0, 1]]},
    }


@pytest.mark.parametrize(
    "change",
    [
        {"schema": holds.CALIBRATION_SCHEMA + 1},
        {"model": ""},
        {"turns": {}},
        {"turns": {"low": [[1, 0]]}},
        {"turns": {"low": [[-1, 0, 1]]}},
        {"turns": {"low": []}},
        {"post_turn": []},
        {"post_turn": {}},
        {"post_turn": {"low": []}},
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
        "reasoning_levels",
        *holds.COST_SETTINGS,
    }


def test_the_serving_configuration_carries_the_key_the_levels_and_the_cost_settings() -> None:
    settings = load_settings(Environment.TEST).model_copy(
        update={"inference_model": "a-model", "inference_service_tier": "priority"}
    )

    configuration = holds.serving_configuration(settings)

    assert (configuration["provider"], configuration["model"]) == ("deepseek", "a-model")
    assert configuration["service_tier"] == "priority"
    assert configuration["reasoning_levels"] == {
        "levels": ["none", "low", "high", "max"],
        "internal": "low",
    }
    assert set(holds.COST_SETTINGS) <= set(configuration)
    # Settings the key already states, and secrets, are not repeated.
    assert "inference_api_key" not in configuration


def test_a_deployment_is_compared_with_the_record_it_holds() -> None:
    """`divergences` is what a deployed environment reports at startup: the same model, run
    under a configuration the record was not measured under, is named rather than assumed."""
    calibration = calibration_for(MEASURED)
    assert calibration is not None
    declared = {
        name: getattr(load_settings(Environment.TEST), name) for name in holds.COST_SETTINGS
    }
    matched = load_settings(Environment.TEST).model_copy(
        update={"inference_model": MEASURED.model, **declared}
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
    calibration = calibration_for(MEASURED)
    assert calibration is not None
    settings = load_settings(Environment.TEST)
    declared = {name: getattr(settings, name) for name in holds.COST_SETTINGS}
    matched = settings.model_copy(update={"inference_model": MEASURED.model, **declared})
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
    calibration = calibration_for(MEASURED)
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
    path = calibration_path(MEASURED)
    assert path.name == "deepseek-ai--DeepSeek-V4-Flash-0731.json"
    assert json.loads(path.read_text(encoding="utf-8"))["model"] == MEASURED.model
