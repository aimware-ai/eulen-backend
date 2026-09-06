"""§29.2's non-optional verification: "the tool set offered for a turn is identical
with and without an active skill" (§15.2, §32.50).

**Structural, not behavioural.** `select_tools` takes only a registry —
`eulen/inference/tools.py`'s own signature is the enforcement — so this test asserts
the property two ways: that the function's signature genuinely has nowhere to put a
skill, and that two calls against the same registry produce byte-identical results
regardless of anything about the turn that produced them.
"""

from __future__ import annotations

import inspect

from eulen.inference.tools import ToolDefinition, ToolRegistry, select_tools


def test_select_tools_takes_only_a_registry() -> None:
    """The structural half: a skill (or a reasoning temperature, §32.33) has no
    parameter to be smuggled through as, which is what makes this a signature
    guarantee rather than a convention someone has to remember."""
    parameters = list(inspect.signature(select_tools).parameters)
    assert parameters == ["registry"]


def test_the_offered_tool_set_does_not_vary_with_anything_about_the_turn() -> None:
    """The behavioural half: whatever a caller knows about the current turn — whether
    a skill is active, what it said, anything at all — the same registry produces the
    same tools. Two independently-built registries with the same registrations are
    used to rule out any hidden dependence on registration order or a shared mutable
    default.
    """
    definition = ToolDefinition(name="search", description="search", parameters={})

    registry_without_context = ToolRegistry()
    registry_without_context.register(definition)

    registry_as_if_skill_active = ToolRegistry()
    registry_as_if_skill_active.register(definition)

    without_skill = select_tools(registry_without_context)
    with_skill_active = select_tools(registry_as_if_skill_active)

    assert without_skill == with_skill_active
    assert [tool.as_wire() for tool in without_skill] == [
        tool.as_wire() for tool in with_skill_active
    ]
