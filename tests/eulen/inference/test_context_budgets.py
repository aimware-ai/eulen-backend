"""§8.4's assembler at the edges of its budget, and the profile's fixed sentences.

The priority order is only proven where it has to choose: a budget that holds region A and
the turn and almost nothing else. What gives there is, in order, the catalog (in the one
degenerate case its docstring names), region B, the passages from the lowest rank, and history
from the oldest — never region A and never the turn.
"""

from __future__ import annotations

from eulen.accounts.models import Language
from eulen.inference.context import (
    Assembly,
    Profile,
    Turn,
    assemble,
    ensure_floor_fits,
    strip_deleted,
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
    assert Profile(role="student", major="Biology", university="JU", residence="Amman").lines() == (
        "They are a student.",
        "Studying Biology at JU.",
        "Based in Amman.",
    )
    assert Profile(major="Biology").lines() == ("Studying Biology.",)
    assert Profile(university="JU").lines() == ("At JU.",)


def test_at_the_floor_everything_evictable_gives_way() -> None:
    catalog = Message.user("[skills] " + "a skill description " * 40)
    history = tuple(Message.user(f"earlier question {index}") for index in range(4))

    assembled = _assemble(
        _floor(),
        catalog=catalog,
        profile=Profile(display_name="Layla", major="Biology"),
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


def test_the_assembly_serialises_to_its_wire_payload() -> None:
    payload = _assemble(10**6).payload(attachment_byte_budget=65_536)

    assert [message["role"] for message in payload] == ["system", "user"]


def test_deleted_messages_never_reach_the_assembler() -> None:
    kept, deleted = Message.user("kept"), Message.user("deleted")

    assert strip_deleted((kept, deleted), (False, True)) == (kept,)
