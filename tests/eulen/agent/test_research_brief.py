"""The notes a Deep Research report is written with, besides its passages (§12.3)."""

from __future__ import annotations

from eulen.agent.deep_research import BRIEF_TOKENS, DeepResearchPlan, research_brief
from eulen.inference.tokens import count_text
from eulen.inference.wire import Message, ToolCall


def _round(note: str) -> list[Message]:
    """One round as the transcript holds it: instruction, search, result, closing note."""
    call = ToolCall(id="1", name="search", arguments='{"query": "cortisol"}')
    return [
        Message.user("Continue researching."),
        Message.assistant("Let me look.", tool_calls=(call,)),
        Message.tool_result(tool_call_id="1", content="a long result nobody needs twice"),
        Message.assistant(note),
    ]


def test_the_notes_carry_the_angles_and_what_each_round_concluded() -> None:
    brief = research_brief(
        DeepResearchPlan(angles=["effect on sleep", "dosage"]),
        [*_round("Sleep is well covered."), *_round("Dosage is still thin:\nno trials found.")],
    )

    assert brief is not None
    assert "- effect on sleep\n- dosage" in brief
    assert "- Round 1: Sleep is well covered." in brief
    assert "- Round 2: Dosage is still thin: no trials found." in brief
    assert "Let me look" not in brief
    assert "nobody needs twice" not in brief


def test_a_run_that_planned_and_noted_nothing_has_no_notes() -> None:
    assert research_brief(DeepResearchPlan(), []) is None


def test_the_notes_stay_within_what_the_run_holds_for_them() -> None:
    """The earliest rounds go first, and the angles stay."""
    plan = DeepResearchPlan(angles=[f"angle {index}" for index in range(5)])
    transcript = [
        message for index in range(6) for message in _round(f"Round note {index}. " + "نص " * 900)
    ]

    brief = research_brief(plan, transcript)

    assert brief is not None
    assert count_text(brief) <= BRIEF_TOKENS
    assert "- angle 4" in brief
    assert "Round note 5." in brief
    assert "Round note 0." not in brief


def test_text_with_braces_in_it_is_carried_as_written() -> None:
    brief = research_brief(DeepResearchPlan(angles=["the set {x : x > 0}"]), [])

    assert brief is not None
    assert "the set {x : x > 0}" in brief
