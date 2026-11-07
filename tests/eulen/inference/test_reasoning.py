"""§9.5's reasoning levels: exactly the served model's, the internal level, and the tier gate."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from config import Environment, load_settings
from eulen.accounts.entitlements import (
    MATRIX,
    ReasoningCeiling,
    permits_reasoning,
    permitted_levels,
)
from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import Action
from eulen.accounts.subscriptions import Tier
from eulen.inference.reasoning import (
    NONE,
    UNREASONED_PURPOSES,
    MissingReasoningLevelError,
    ReasoningLevels,
    UnsupportedReasoningLevelError,
    effort_for,
    reasoning_levels,
)

LEVELS = reasoning_levels(load_settings(Environment.TEST))


def test_the_levels_are_exactly_the_served_models() -> None:
    """DeepSeek's `deepseek-flash` accepts none, low, high and max (founder, 2026-11-07).

    `medium` and `xhigh` are accepted on the wire and silently run as `high`, so neither may be
    offered: an option that behaves like another is a dial that lies.
    """
    assert LEVELS.levels == ("none", "low", "high", "max")
    assert not {"medium", "xhigh", "minimal", "off"} & set(LEVELS.levels)
    assert LEVELS.default == "high"
    assert LEVELS.internal == "low"
    assert LEVELS.thinking == ("low", "high", "max")
    assert NONE == "none"


def test_a_level_outside_the_set_is_refused_never_aliased() -> None:
    with pytest.raises(UnsupportedReasoningLevelError):
        LEVELS.require("medium")
    assert LEVELS.require("max") == "max"


def test_a_stored_level_resolves_to_itself_or_to_the_default() -> None:
    """Null is a student who never chose; an unsupported level is one the model no longer
    accepts. Both read as the default, and neither is mapped onto a neighbour."""
    assert LEVELS.resolve(None) == "high"
    assert LEVELS.resolve("low") == "low"
    assert LEVELS.resolve("none") == "none"
    assert LEVELS.resolve("medium") == "high"


def test_a_set_whose_named_levels_it_does_not_hold_is_refused() -> None:
    with pytest.raises(UnsupportedReasoningLevelError):
        ReasoningLevels(levels=("low", "high"), default="max", internal="low")
    with pytest.raises(ValueError):
        ReasoningLevels(levels=("low", "low"), default="low", internal="low")
    with pytest.raises(ValueError):
        ReasoningLevels(levels=(), default="low", internal="low")


def test_another_model_is_a_configuration_change() -> None:
    """A model with different levels needs no code: the set follows configuration."""
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "inference_reasoning_levels": ["minimal", "medium", "high"],
            "inference_default_reasoning_level": "medium",
            "inference_internal_reasoning_level": "minimal",
        }
    )
    levels = reasoning_levels(settings)
    assert levels.levels == ("minimal", "medium", "high")
    assert effort_for(Purpose.CHAT, "medium", levels) == "medium"
    assert effort_for(Purpose.ROUTER, None, levels) == "minimal"


@pytest.mark.parametrize(
    ("variable", "value", "reason"),
    [
        ("INFERENCE_REASONING_LEVELS", '["low", "high", "ultra"]', "no bound"),
        ("INFERENCE_DEFAULT_REASONING_LEVEL", "medium", "not in inference_reasoning_levels"),
        ("INFERENCE_INTERNAL_REASONING_LEVEL", "minimal", "not in inference_reasoning_levels"),
        ("INFERENCE_STREAM_DEADLINE_SECONDS_BY_LEVEL", '{"ultra": 10}', "unlisted levels"),
    ],
)
def test_the_configuration_refuses_a_level_set_some_call_could_not_be_sent_under(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str, reason: str
) -> None:
    """Every level needs an output cap, because every call carries `max_tokens`; the default
    and internal levels must be levels; a deadline must name one."""
    monkeypatch.setenv(variable, value)
    with pytest.raises(ValidationError, match=reason):
        load_settings(Environment.TEST)


# ---------------------------------------------------------------- the internal level ---


def test_the_three_named_internal_purposes_run_at_the_internal_level() -> None:
    assert {Purpose.ROUTER, Purpose.MEMORY_LIFECYCLE, Purpose.TITLE} == UNREASONED_PURPOSES


@pytest.mark.parametrize("purpose", sorted(UNREASONED_PURPOSES))
def test_an_internal_purpose_ignores_the_students_level(purpose: Purpose) -> None:
    for level in LEVELS.levels:
        assert effort_for(purpose, level, LEVELS) == LEVELS.internal
    assert effort_for(purpose, None, LEVELS) == LEVELS.internal


@pytest.mark.parametrize("level", ["none", "low", "high", "max"])
def test_a_chat_turn_runs_at_the_students_own_level(level: str) -> None:
    assert effort_for(Purpose.CHAT, level, LEVELS) == level


def test_a_reasoned_purpose_without_a_level_is_a_programming_error() -> None:
    with pytest.raises(MissingReasoningLevelError):
        effort_for(Purpose.CHAT, None, LEVELS)


def test_a_reasoned_purpose_at_an_unsupported_level_is_refused() -> None:
    with pytest.raises(UnsupportedReasoningLevelError):
        effort_for(Purpose.CHAT, "medium", LEVELS)


# ---------------------------------------------------------------------- the tier gate ---


def test_idle_may_select_every_level_but_the_most_intensive() -> None:
    idle = MATRIX[Tier.IDLE]
    assert idle.reasoning_ceiling is ReasoningCeiling.BELOW_HIGHEST
    assert permitted_levels(idle, LEVELS) == ("none", "low", "high")
    assert not permits_reasoning(idle, "max", LEVELS)
    assert permits_reasoning(idle, "high", LEVELS)


@pytest.mark.parametrize("tier", [Tier.MACH, Tier.ESCAPE])
def test_paid_tiers_get_the_full_range(tier: Tier) -> None:
    assert MATRIX[tier].reasoning_ceiling is ReasoningCeiling.ALL
    assert permitted_levels(MATRIX[tier], LEVELS) == LEVELS.levels


def test_the_default_level_is_within_every_tiers_ceiling() -> None:
    for tier in Tier:
        assert permits_reasoning(MATRIX[tier], LEVELS.default, LEVELS), tier


def test_a_single_level_model_leaves_idle_that_level() -> None:
    single = ReasoningLevels(levels=("high",), default="high", internal="high")
    assert permitted_levels(MATRIX[Tier.IDLE], single) == ("high",)


def test_one_metered_action_covers_every_level() -> None:
    """The level is recorded on the ledger line, not encoded in the action, so a model change
    is not a migration (founder, 2026-11-07)."""
    assert [action for action in Action if "reasoning" in action.value] == [
        Action.REASONING_MESSAGE
    ]


# ------------------------------------------------ what every call site actually passes ---


def _effort_for_call_sites() -> list[tuple[str, int, str, bool]]:
    """Every `effort_for(...)` call in `eulen/`, as (file, line, purpose, passes_none).

    Read from the AST rather than by importing and exercising each module, because the
    condition this guards is *syntactic*: it is about what a call site writes, and half the
    call sites live inside functions that need a database, a provider and a subscription to
    reach.
    """
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[3] / "eulen"
    found: list[tuple[str, int, str, bool]] = []
    for source in sorted(root.rglob("*.py")):
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            if not (isinstance(function, ast.Name) and function.id == "effort_for"):
                continue
            if len(node.args) != 3:
                continue
            purpose = node.args[0]
            if not (isinstance(purpose, ast.Attribute) and isinstance(purpose.value, ast.Name)):
                continue
            passes_none = isinstance(node.args[1], ast.Constant) and node.args[1].value is None
            found.append(
                (
                    source.relative_to(root.parent).as_posix(),
                    node.lineno,
                    purpose.attr,
                    passes_none,
                )
            )
    return found


def test_the_ast_walk_finds_the_call_sites_it_is_supposed_to_guard() -> None:
    """A guard on the guard: a walk that silently matched nothing would pass forever."""
    sites = _effort_for_call_sites()

    assert len(sites) >= 10, sites
    assert {file for file, _line, _purpose, _none in sites} >= {
        "eulen/chat/turn.py",
        "eulen/agent/tasks.py",
        "eulen/knowledge/routing.py",
    }


def test_no_reasoned_purpose_is_called_without_a_level() -> None:
    """`effort_for` raises on a reasoned purpose with no level, and two call sites once did it.

    `eulen/agent/tasks.py` passed `None` for `Purpose.AGENT_TASK`, which is not in
    `UNREASONED_PURPOSES`, so the request was never constructed and both task shapes raised
    after the credits had been reserved. What was wrong was the call, so this asserts on calls.
    """
    offenders = [
        (file, line, purpose)
        for file, line, purpose, passes_none in _effort_for_call_sites()
        if passes_none and Purpose(purpose.lower()) not in UNREASONED_PURPOSES
    ]

    assert offenders == [], (
        "these call sites pass no level for a purpose that requires one, so every one of "
        f"them raises at request construction: {offenders}"
    )
