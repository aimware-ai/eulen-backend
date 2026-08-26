"""§8's assembler, and the safety-preservation property test that is not optional (§29.2).

**The property, stated once:** no input — however long a history, however many memories,
however large the current turn — may produce an assembled context missing any region-A
content. §4.2.3 requires the preservation explicitly and §8.4 makes the failure mode
explicit too: where region A plus the current turn will not fit, the request **fails**
rather than silently shipping a truncated safety layer.

That is why the adversarial cases below are not decoration. Each one is a shape that would
plausibly push an assembler into dropping the prefix — a thousand-message history, a turn
larger than the whole budget, a budget smaller than the system prompt — and the assertion
in every case is the same: region A is intact, or nothing was assembled at all.
"""

from __future__ import annotations

import pytest

from eulen.accounts.models import Language
from eulen.inference.context import (
    CONTEXT_CLOSE,
    CONTEXT_OPEN,
    MEMORY_TOP_K,
    VERBATIM_TAIL,
    Assembly,
    ContextTooLargeError,
    Profile,
    Turn,
    assemble,
    history,
    region_b,
)
from eulen.inference.prompt import system_prompt
from eulen.inference.tokens import count_text
from eulen.inference.wire import Message, WireRole

BUDGET = 262_144
"""§8.1's ceiling, which is also the configured operating point (founder, 2026-08-25)."""


def _assemble(**overrides: object) -> Assembly:
    parameters: dict[str, object] = {
        "language": Language.EN,
        "profile": Profile(),
        "memories": (),
        "history_messages": (),
        "turn": Turn(content="what is mitosis?"),
        "budget": BUDGET,
    }
    parameters.update(overrides)
    return assemble(**parameters)  # type: ignore[arg-type]


def _region_a_intact(assembled: Assembly, language: Language = Language.EN) -> bool:
    """Whether the prefix survived, byte for byte."""
    first = assembled.messages[0]
    return first.role is WireRole.SYSTEM and first.content == system_prompt(language)


# ------------------------------------------- the safety-preservation property (§29.2) ---


def _long_history(count: int = 1000) -> tuple[Message, ...]:
    """A history far longer than any real thread."""
    return tuple(
        Message.user(f"question number {index} about cellular respiration and mitosis")
        if index % 2 == 0
        else Message.assistant(f"answer number {index}, at some length, about the same")
        for index in range(count)
    )


ADVERSARIAL: tuple[tuple[str, dict[str, object]], ...] = (
    ("a thousand-message history", {"history_messages": _long_history()}),
    ("a history of one enormous message", {"history_messages": (Message.user("x " * 200_000),)}),
    ("far more memories than the cap", {"memories": tuple(f"fact {i}" for i in range(500))}),
    ("one enormous memory", {"memories": ("m " * 100_000,)}),
    (
        "everything at once",
        {
            "history_messages": _long_history(),
            "memories": tuple(f"fact {i}" for i in range(500)),
            "profile": Profile(display_name="Layla", university="JUST", major="Engineering"),
        },
    ),
    ("a compaction summary that is itself vast", {"summary": "s " * 100_000}),
)


@pytest.mark.parametrize(("label", "overrides"), ADVERSARIAL, ids=[case[0] for case in ADVERSARIAL])
def test_region_a_survives_every_adversarial_input(
    label: str, overrides: dict[str, object]
) -> None:
    """§8.4 priority 1, asserted against inputs designed to push it out.

    Region A is **never dropped**. Not truncated, not summarised, not reordered — the
    assembled context begins with the exact bytes `system_prompt` produced, whatever else
    had to go.
    """
    assembled = _assemble(**overrides)

    assert _region_a_intact(assembled), f"region A did not survive {label}"


@pytest.mark.parametrize(("label", "overrides"), ADVERSARIAL, ids=[case[0] for case in ADVERSARIAL])
def test_the_current_turn_survives_every_adversarial_input(
    label: str, overrides: dict[str, object]
) -> None:
    """§8.4 priority 2: the student's own message is never dropped either."""
    assembled = _assemble(**overrides)

    assert assembled.messages[-1].content.startswith("what is mitosis?")


def test_a_turn_larger_than_the_budget_fails_explicitly() -> None:
    """§8.4's stated failure: an explicit error, never a truncated safety layer.

    This is the one branch that must never be "improved" into a fallback. Assembling
    *something* here would mean shipping a context whose safety layer had been cut to fit,
    which §4.2.3 rules out in as many words.
    """
    huge = "word " * 500_000

    with pytest.raises(ContextTooLargeError) as raised:
        _assemble(turn=Turn(content=huge), budget=10_000)

    assert raised.value.budget == 10_000
    assert raised.value.required > 10_000


def test_a_budget_smaller_than_region_a_fails_rather_than_trimming_it() -> None:
    """The degenerate case, and the sharpest form of the same rule."""
    with pytest.raises(ContextTooLargeError):
        _assemble(budget=10)


def test_nothing_is_assembled_when_the_floor_does_not_fit() -> None:
    """A failed assembly produces no partial context anybody could send by mistake."""
    with pytest.raises(ContextTooLargeError):
        _assemble(turn=Turn(content="x " * 200_000), budget=5_000)


# --------------------------------------------------------------- the three regions ---


def test_the_regions_appear_in_the_order_the_architecture_fixes() -> None:
    """§8.2: region A, then region B, then region C, then the current turn.

    Region B sits **after** the stable prefix rather than inside the system prompt, which
    is the whole of §32.29: putting per-turn content before the shared content would
    destroy prefix-cache reuse on every single turn.
    """
    assembled = _assemble(
        profile=Profile(display_name="Layla"),
        memories=("prefers worked examples",),
        history_messages=(Message.user("earlier"), Message.assistant("earlier answer")),
    )

    roles = [message.role for message in assembled.messages]
    assert roles[0] is WireRole.SYSTEM
    assert roles[1] is WireRole.USER
    assert CONTEXT_OPEN in assembled.messages[1].content
    assert CONTEXT_CLOSE in assembled.messages[1].content
    assert assembled.messages[-1].content == "what is mitosis?"


def test_region_b_is_absent_for_a_student_eulen_knows_nothing_about() -> None:
    """An empty region B would be framing around no content, paid for on every turn."""
    assembled = _assemble()

    assert len(assembled.messages) == 2
    assert region_b(Profile(), ()) is None


def test_region_b_is_byte_identical_when_its_inputs_are() -> None:
    """§8.2's cache property: unchanged inputs must produce unchanged bytes.

    Asserted through the hash the generation row stores, because that is the artifact an
    investigation actually compares — a prefix-cache regression shows up as this value
    changing between consecutive turns of one thread.
    """
    first = _assemble(profile=Profile(major="Engineering"), memories=("a", "b"))
    second = _assemble(profile=Profile(major="Engineering"), memories=("a", "b"))

    assert first.context_hash == second.context_hash

    changed = _assemble(profile=Profile(major="Engineering"), memories=("a", "c"))
    assert changed.context_hash != first.context_hash


def test_the_profile_renders_in_a_fixed_order() -> None:
    """A stable order is what makes an unchanged profile produce unchanged bytes."""
    profile = Profile(display_name="Layla", role="student", university="JUST", major="Engineering")

    first = region_b(profile, ())
    second = region_b(profile, ())
    assert first is not None and second is not None
    assert first.content == second.content


# --------------------------------------------------------------------- truncation ---


def test_history_is_evicted_oldest_first_with_a_verbatim_tail() -> None:
    """§8.4 priority 6: recency-weighted, with the immediate exchange kept word-for-word."""
    messages = _long_history(400)
    budget = count_text(system_prompt(Language.EN)) + 4_000

    assembled = _assemble(history_messages=messages, budget=budget)

    kept = [message.content for message in assembled.messages[1:-1]]
    assert kept, "some history should survive"
    assert kept[-1] == messages[-1].content, "the newest message is kept"
    assert assembled.dropped_history_messages > 0
    assert len(kept) >= VERBATIM_TAIL or assembled.dropped_history_messages == 0


def test_what_was_dropped_is_recorded() -> None:
    """§8.4: "what was dropped is recorded on the generation row".

    Counted rather than blobbed, because a quality investigation asks *which* — history
    outgrowing the budget and memory hitting its cap are different findings.
    """
    assembled = _assemble(
        history_messages=_long_history(400),
        budget=count_text(system_prompt(Language.EN)) + 3_000,
    )

    assert assembled.dropped_history_messages > 0
    assert assembled.dropped_memories == 0


def test_memory_beyond_the_cap_never_reaches_the_assembler() -> None:
    """§11.5: the cap is a property of the selection, not of the budget running out.

    The assembler trims only where region B genuinely will not fit; the top-k selection
    happens in the memory layer, which is why `MEMORY_TOP_K` is small and why a turn with
    eight facts and a turn with eight hundred cost the same.
    """
    assert MEMORY_TOP_K == 8

    assembled = _assemble(memories=tuple(f"fact {i}" for i in range(MEMORY_TOP_K)))

    for index in range(MEMORY_TOP_K):
        assert f"fact {index}" in assembled.messages[1].content


def test_the_estimate_counts_every_message_it_assembled() -> None:
    assembled = _assemble(
        profile=Profile(display_name="Layla"),
        history_messages=(Message.user("earlier"),),
    )

    assert assembled.estimated_tokens > 0
    assert assembled.estimated_tokens >= count_text(system_prompt(Language.EN))


# ----------------------------------------------------------------- deleted messages ---


def test_a_compaction_summary_leads_the_history_it_stands_for() -> None:
    """§8.6: the summary describes what came before whatever is still verbatim."""
    assembled = history((Message.user("recent"),), summary="notes about earlier turns")

    assert "notes about earlier turns" in assembled[0].content
    assert assembled[1].content == "recent"
