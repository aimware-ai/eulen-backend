"""§29.2's non-optional verification: "the tool set offered for a turn is identical
with and without an active skill" (§15.2, §32.50).

Held three ways. **Structurally**: `select_tools` takes only a registry, so a skill has no
parameter to arrive through. **On the one surface that offers tools at all** — Deep Research's
rounds — the offered set is built the same whatever the run's active skills are, and loading a
skill changes what the report follows, never what the run may call. **By construction of what a
skill is**: `services.skills.fold` turns skills into text and nothing else, so the only thing a
skill can add to a request is words in the student's own turn.
"""

from __future__ import annotations

import inspect

from eulen.agent.checkpoint import RunCheckpoint
from eulen.agent.research_tools import LOAD_SKILL_TOOL_DEFINITION, build_skill_tool
from eulen.agent.toolloop import ToolRunSet
from eulen.inference.tools import select_tools
from eulen.services import skills


def test_select_tools_takes_only_a_registry() -> None:
    """The structural half: a skill (or a reasoning temperature, §32.33) has no
    parameter to be smuggled through as, which is what makes this a signature
    guarantee rather than a convention someone has to remember."""
    parameters = list(inspect.signature(select_tools).parameters)
    assert parameters == ["registry"]


def _one_per_category() -> list[str]:
    return skills.identifiers(skills.recall(skill.id for skill in skills.LIBRARY))


def test_a_research_runs_tools_are_the_same_with_every_skill_active_or_none() -> None:
    """The run's tool set is declared from its own executions, and the skill tool's declaration
    does not read the run's active skills — so a run with every category filled is offered
    exactly what a run with none is."""
    none_active = ToolRunSet((build_skill_tool(RunCheckpoint()),))
    all_active = ToolRunSet((build_skill_tool(RunCheckpoint(skills=_one_per_category())),))

    assert none_active.definitions == all_active.definitions == (LOAD_SKILL_TOOL_DEFINITION,)
    assert [tool.as_wire() for tool in select_tools(none_active._registry)] == [
        tool.as_wire() for tool in select_tools(all_active._registry)
    ]


async def test_loading_a_skill_changes_what_the_report_follows_and_nothing_the_run_may_call() -> (
    None
):
    state = RunCheckpoint()
    execution = build_skill_tool(state)
    before = execution.definition

    answer = await execution.run({"skill": "apa"})

    assert state.skills == ["apa"]
    assert "the report will follow it" in answer
    assert execution.definition == before


def test_a_skill_is_text_folded_into_the_students_turn_and_nothing_else() -> None:
    """What a skill can contribute to a request is the string `fold` returns: the student's own
    words with an instruction ahead of them. It carries no role, no tool and no setting."""
    content = "Explain entropy."
    for skill in skills.LIBRARY:
        folded = skills.fold((skill,), content)
        assert isinstance(folded, str)
        assert folded == f"{skill.body}\n\n{content}"
