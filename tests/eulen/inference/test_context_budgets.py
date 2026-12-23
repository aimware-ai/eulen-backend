"""§8.4's assembler at the edges of its budget, and the profile's fixed sentences.

The priority order is only proven where it has to choose: a budget that holds region A and
the turn and almost nothing else. What gives there is, in order, region B, the passages from
the lowest rank, and history from the oldest — never region A and never the turn.
"""

from __future__ import annotations

from eulen.accounts.models import Language, Role
from eulen.inference.audience import STANCES, Audience
from eulen.inference.context import (
    Assembly,
    Profile,
    Turn,
    assemble,
    ensure_floor_fits,
)
from eulen.inference.wire import Message

TURN = Turn(content="what is mitosis?")


def _floor() -> int:
    return ensure_floor_fits(language=Language.EN, turn=TURN, budget=10**6)


def _assemble(budget: int, **overrides: object) -> Assembly:
    parameters: dict[str, object] = {
        "language": Language.EN,
        "profile": Profile(),
        "memories": (),
        "history_messages": (),
        "turn": TURN,
        "budget": budget,
    }
    parameters.update(overrides)
    return assemble(**parameters)  # type: ignore[arg-type]


def test_the_profile_states_what_was_given_in_a_fixed_order() -> None:
    stated = Profile(
        display_name="Layla",
        audience=Audience(role=Role.STUDENT, major="Biology", university="JU"),
        residence="Amman",
    ).lines()

    assert stated == (
        "They want to be called Layla. Use it where a person would, not in every answer.",
        STANCES[Role.STUDENT],
        "They are in Biology at JU.",
        "They are based in Amman.",
    )


def test_at_the_floor_everything_evictable_gives_way() -> None:
    history = tuple(Message.user(f"earlier question {index}") for index in range(4))

    assembled = _assemble(
        _floor(),
        profile=Profile(display_name="Layla", audience=Audience(major="Biology")),
        memories=("prefers worked examples",),
        history_messages=history,
        grounding=lambda count: "[passages] " + "evidence " * 50 * count,
        passage_count=3,
    )

    assert len(assembled.messages) == 2  # region A and the turn, and nothing else
    assert assembled.dropped_passages == 3
    assert assembled.dropped_memories == 1
    assert assembled.dropped_history_messages == len(history)


def test_grounding_that_renders_nothing_emits_no_block_and_drops_nothing() -> None:
    """Nothing rendered at the full count is nothing to place — not passages trimmed for room,
    so none are counted as dropped."""
    assembled = _assemble(10**6, grounding=lambda count: None, passage_count=2)

    assert assembled.dropped_passages == 0
    assert len(assembled.messages) == 2
