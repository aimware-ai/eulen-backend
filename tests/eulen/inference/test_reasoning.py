"""§9.5's dial, §32.34's asymmetric mapping, and the tier gate that guards it."""

from __future__ import annotations

import pytest

from eulen.accounts.entitlements import MATRIX, ReasoningCeiling, permits_reasoning
from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import MESSAGE_ACTION, Action
from eulen.accounts.models import DEFAULT_REASONING_TEMPERATURE, ReasoningTemperature
from eulen.accounts.subscriptions import Tier
from eulen.inference.reasoning import (
    INTERNAL_EFFORT,
    LADDER,
    UNREASONED_PURPOSES,
    WIRE_EFFORT,
    MissingReasoningTemperatureError,
    ReasoningEffort,
    ReasoningRung,
    effort_for,
)


def test_the_dial_has_exactly_the_three_decided_positions() -> None:
    """Low / Medium / High. A fourth would be a product decision, not a code change."""
    assert {member.value for member in ReasoningTemperature} == {"low", "medium", "high"}


def test_eulen_never_sends_a_no_reasoning_state() -> None:
    """The hard requirement: no reasoning level at which the model does not think.

    Not under `none`, not under `off`, not under any equivalent — and not on the internal
    rung either. The route offers such a state; this product does not use it, and the
    assertion is against the enum rather than against a mapping so that a future member
    cannot reintroduce it without failing here.
    """
    forbidden = {"none", "off", "disabled", "zero"}

    assert not forbidden & {member.value for member in ReasoningEffort}
    assert INTERNAL_EFFORT.value not in forbidden
    assert not forbidden & {effort.value for effort in LADDER.values()}


SCALE = ("none", "low", "medium", "high", "max")
"""The route's states in ascending order, restricted to the ones the ladder ranges over.

`minimal` and `xhigh` are real states on the route and are deliberately outside this
scale: they sit between Eulen's rungs, and including them would make "one step above"
mean something the ladder does not claim.
"""

NAMESAKE = {
    ReasoningRung.OFF: "none",
    ReasoningRung.LOW: "low",
    ReasoningRung.MEDIUM: "medium",
    ReasoningRung.HIGH: "high",
}
"""The wire state each rung is *named after* — which is not the one it maps to."""


def test_every_rung_sits_one_step_above_the_wire_state_of_the_same_name() -> None:
    """§9.5's one-step-ahead ladder, as arithmetic rather than as prose.

    Off→`low`, Low→`medium`, Medium→`high`, High→`max`. Asserted as a *uniform* offset, so
    an edit that moved one rung and left the others would fail even though each individual
    mapping still looked plausible on its own — which is exactly how a shifted ladder
    decays back into four unrelated choices.
    """
    offsets = {
        SCALE.index(LADDER[rung].value) - SCALE.index(namesake)
        for rung, namesake in NAMESAKE.items()
    }

    assert offsets == {1}, "every rung is exactly one wire state above its namesake"


def test_the_ladder_maps_each_rung_to_a_distinct_wire_state() -> None:
    """Four rungs, four behaviours. Two rungs sharing a state would be a dial position a
    student pays more for and cannot tell apart (§18.3)."""
    assert len(set(LADDER.values())) == len(LADDER) == 4


def test_the_dial_is_the_ladder_minus_its_internal_rung() -> None:
    """The user-facing subset is derived, never restated.

    A second literal table would be a second place the mapping lives, and the day the two
    disagree is the day a student's setting means something other than what the ladder
    says.
    """
    assert WIRE_EFFORT == {
        ReasoningTemperature.LOW: ReasoningEffort.MEDIUM,
        ReasoningTemperature.MEDIUM: ReasoningEffort.HIGH,
        ReasoningTemperature.HIGH: ReasoningEffort.MAX,
    }
    assert set(WIRE_EFFORT.values()) == set(LADDER.values()) - {INTERNAL_EFFORT}


def test_the_internal_rung_is_cheaper_than_anything_a_student_can_select() -> None:
    """What "reasoning is pure waste on a classifier" buys once `none` is off the table.

    A router still costs something; it costs strictly less than any turn a student pays
    for, which is what keeps `w_aux` small (§18.3, §32.68).
    """
    order = [member.value for member in ReasoningEffort]

    assert all(
        order.index(INTERNAL_EFFORT.value) < order.index(effort.value)
        for effort in WIRE_EFFORT.values()
    )


def test_the_internal_rung_is_not_exposed_to_users() -> None:
    """§9.5: the off rung appears in no preference and no stored column.

    `ReasoningTemperature` is what `users.reasoning_default` stores and what
    `PATCH /v1/me/preferences` accepts, so a rung absent from it is a rung no client can
    name and no student can be put on.
    """
    assert ReasoningRung.OFF.value not in {member.value for member in ReasoningTemperature}
    assert len(ReasoningTemperature) == len(ReasoningRung) - 1


def test_the_three_named_internal_purposes_run_on_the_internal_rung() -> None:
    """§9.5 and §32.34 name router, memory lifecycle and title generation, and only those.

    Reasoning is pure waste on a classifier, so `off` is both cheaper and more correct.
    """
    assert {Purpose.ROUTER, Purpose.MEMORY_LIFECYCLE, Purpose.TITLE} == UNREASONED_PURPOSES


@pytest.mark.parametrize("purpose", sorted(UNREASONED_PURPOSES))
def test_an_internal_purpose_ignores_the_dial_entirely(purpose: Purpose) -> None:
    assert effort_for(purpose, None) is INTERNAL_EFFORT
    assert effort_for(purpose, ReasoningTemperature.HIGH) is INTERNAL_EFFORT


@pytest.mark.parametrize("temperature", list(ReasoningTemperature))
def test_a_chat_turn_runs_at_the_students_own_setting(
    temperature: ReasoningTemperature,
) -> None:
    assert effort_for(Purpose.CHAT, temperature) is WIRE_EFFORT[temperature]


def test_a_reasoned_purpose_without_a_temperature_is_a_programming_error() -> None:
    """Defaulting to `off` here would silently serve a Medium student the cheapest answer.

    Compaction and skill suggestion are deliberately outside `UNREASONED_PURPOSES` — the
    architecture names three purposes and this is what stops a fourth being added by
    whoever next writes a call site without a temperature to hand.
    """
    with pytest.raises(MissingReasoningTemperatureError):
        effort_for(Purpose.COMPACTION, None)


# ------------------------------------------------------------------ the tier gate ---


def test_idle_may_select_low_and_medium_but_not_high() -> None:
    """§9.5: on Idle, High is visible but locked, and the server refuses it."""
    idle = MATRIX[Tier.IDLE]

    assert idle.reasoning_ceiling is ReasoningCeiling.MEDIUM
    assert permits_reasoning(idle, ReasoningTemperature.LOW)
    assert permits_reasoning(idle, ReasoningTemperature.MEDIUM)
    assert not permits_reasoning(idle, ReasoningTemperature.HIGH)


@pytest.mark.parametrize("tier", [Tier.MACH, Tier.ESCAPE])
def test_paid_tiers_get_the_full_range(tier: Tier) -> None:
    entitlements = MATRIX[tier]

    assert all(permits_reasoning(entitlements, temperature) for temperature in ReasoningTemperature)


def test_the_default_position_is_within_every_tiers_ceiling() -> None:
    """A default a tier could not select would refuse a student's very first turn."""
    assert all(permits_reasoning(row, DEFAULT_REASONING_TEMPERATURE) for row in MATRIX.values())


# -------------------------------------------------------------- the metered action ---


def test_each_dial_position_is_its_own_metered_action() -> None:
    """§18.3 prices the three separately, so the dial selects among actions.

    A dial that modified one action's weight would make the published weights of §26.2's
    capabilities endpoint incomplete — a client could not name a turn's cost before the
    student committed to it (§18.8).
    """
    assert MESSAGE_ACTION == {
        ReasoningTemperature.LOW: Action.LOW_REASONING_MESSAGE,
        ReasoningTemperature.MEDIUM: Action.MEDIUM_REASONING_MESSAGE,
        ReasoningTemperature.HIGH: Action.HIGH_REASONING_MESSAGE,
    }
    assert len(set(MESSAGE_ACTION.values())) == len(ReasoningTemperature)
