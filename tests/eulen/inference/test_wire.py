"""§9.3's wire contract, rule by rule (§29.2).

§29.2 lists the wire-contract tests as not optional, and each case below is one of the
named failure modes rather than a shape assertion for its own sake. The `null`-content
case has its own section because it is the one that is trivially shipped by accident and
discovered only downstream, a thread at a time.
"""

from __future__ import annotations

import pytest

from eulen.inference.wire import (
    ATTACHMENT_CLOSE,
    ATTACHMENT_OMITTED,
    ATTACHMENT_OPEN,
    ATTACHMENT_SHARED,
    Attachment,
    Message,
    ToolCall,
    WireContractError,
    WireRole,
    displaced_attachments,
    serialise,
)

BUDGET = 1_000


def _text(size: int) -> str:
    return "x" * size


# ------------------------------------------------- assistant content is never null ---


def test_a_provider_null_becomes_an_empty_string() -> None:
    """The rule §9.3 names as session-bricking.

    A `null` written into a durable session log breaks every later turn of that thread,
    and the provider returns one on any turn that produced only tool calls or only
    reasoning. Converting at the boundary is what makes the rest of the system unable to
    encounter it.
    """
    message = Message.assistant_from_provider(None)

    assert message.content == ""
    assert message.content is not None


def test_a_null_content_message_serialises_as_an_empty_string_not_a_null() -> None:
    """The same rule, one layer out: what actually goes back on the wire."""
    payload = serialise((Message.assistant_from_provider(None),), attachment_byte_budget=BUDGET)

    assert payload == [{"role": "assistant", "content": ""}]


def test_a_null_content_turn_with_tool_calls_keeps_both() -> None:
    """The realistic shape of the bug: a tool-calling turn has no content to speak of."""
    message = Message.assistant_from_provider(
        None, tool_calls=(ToolCall(id="call_1", name="search", arguments='{"q":"x"}'),)
    )
    payload = serialise((message,), attachment_byte_budget=BUDGET)

    assert payload[0]["content"] == ""
    assert payload[0]["tool_calls"][0]["id"] == "call_1"


# ------------------------------------------------------- reasoning_content round trip ---


def test_reasoning_content_round_trips_when_present() -> None:
    """§9.3: reasoning continuity breaks silently if it does not."""
    message = Message.assistant_from_provider("answer", reasoning_content="because")

    payload = serialise((message,), attachment_byte_budget=BUDGET)

    assert payload[0]["reasoning_content"] == "because"


def test_a_turn_with_no_reasoning_omits_the_key_rather_than_sending_null() -> None:
    """Absent and null are different messages, and only one of them is meant."""
    payload = serialise((Message.assistant_from_provider("answer"),), attachment_byte_budget=BUDGET)

    assert "reasoning_content" not in payload[0]


def test_empty_reasoning_is_carried_rather_than_dropped() -> None:
    """`None` is "no reasoning"; `""` is "reasoning that was empty". Not the same fact."""
    message = Message.assistant("answer", reasoning_content="")

    payload = serialise((message,), attachment_byte_budget=BUDGET)

    assert payload[0]["reasoning_content"] == ""


# --------------------------------------------------------------- tool result messages ---


def test_a_tool_result_is_its_own_role_message() -> None:
    """§9.3: never folded into a user turn, or tool-call semantics degrade."""
    payload = serialise(
        (Message.tool_result(tool_call_id="call_1", content="42"),),
        attachment_byte_budget=BUDGET,
    )

    assert payload == [{"role": "tool", "content": "42", "tool_call_id": "call_1"}]


def test_a_tool_result_without_its_call_id_is_refused_at_construction() -> None:
    """The provider cannot match a result to its request without it."""
    with pytest.raises(WireContractError):
        Message(role=WireRole.TOOL, content="42")


def test_only_an_assistant_message_may_carry_tool_calls() -> None:
    with pytest.raises(WireContractError):
        Message(
            role=WireRole.USER,
            content="hello",
            tool_calls=(ToolCall(id="c", name="n", arguments="{}"),),
        )


def test_attachments_belong_to_the_students_own_turn() -> None:
    """Placing them elsewhere would present uploaded content as Eulen's own."""
    with pytest.raises(WireContractError):
        Message(
            role=WireRole.ASSISTANT,
            content="here",
            attachments=(Attachment(id="a", label="notes.pdf", text="text"),),
        )


# ---------------------------------------------------------- the attachment byte budget ---


def test_an_attachment_inside_the_budget_is_rendered_in_full() -> None:
    attachment = Attachment(id="a", label="notes.pdf", text="lecture notes")
    payload = serialise(
        (Message.user("what does this say?", (attachment,)),), attachment_byte_budget=BUDGET
    )

    content = payload[0]["content"]
    assert ATTACHMENT_OPEN.format(label="notes.pdf") in content
    assert "lecture notes" in content
    assert ATTACHMENT_CLOSE.format(label="notes.pdf") in content


def test_the_budget_displaces_the_oldest_attachments_first() -> None:
    """§9.3: the newest attachment is the one the current question is about.

    A budget that dropped it in favour of a file from three days ago would be answering
    the wrong turn.
    """
    old = Attachment(id="old", label="week1.pdf", text=_text(600))
    new = Attachment(id="new", label="today.pdf", text=_text(600))
    messages = (
        Message.user("first question", (old,)),
        Message.user("second question", (new,)),
    )

    displaced = displaced_attachments(messages, byte_budget=BUDGET)

    assert displaced == {"old"}


def test_a_displaced_attachment_becomes_an_explicit_placeholder_not_a_hard_failure() -> None:
    """§9.3: a long thread with many attachments degrades rather than stopping."""
    old = Attachment(id="old", label="week1.pdf", text=_text(600))
    new = Attachment(id="new", label="today.pdf", text=_text(600))
    payload = serialise(
        (Message.user("first", (old,)), Message.user("second", (new,))),
        attachment_byte_budget=BUDGET,
    )

    assert ATTACHMENT_OMITTED.format(label="week1.pdf") in payload[0]["content"]
    assert _text(600) not in payload[0]["content"]
    assert _text(600) in payload[1]["content"]


def test_an_attachment_larger_than_the_whole_budget_is_displaced_on_its_own() -> None:
    """One oversized file must not empty the budget for everything after it."""
    huge = Attachment(id="huge", label="scan.pdf", text=_text(BUDGET * 2))
    small = Attachment(id="small", label="note.txt", text=_text(10))

    displaced = displaced_attachments((Message.user("q", (huge, small)),), byte_budget=BUDGET)

    assert displaced == {"huge"}


def test_the_budget_is_measured_in_utf8_bytes_not_characters() -> None:
    """§22.1 makes Arabic an equal language, and Arabic is two bytes a letter.

    A budget counted in characters would silently give Arabic attachments twice the
    payload of English ones, which is the sort of asymmetry that only shows up as a
    provider error on somebody else's thread.
    """
    arabic = Attachment(id="ar", label="ملاحظات.pdf", text="س" * 400)

    assert arabic.payload_bytes == 800


# ------------------------------------------------------ a shared attachment, once ---


def test_a_shared_attachment_is_counted_once_against_the_budget() -> None:
    """A fork shares its parent's messages, so the same file appears on more than one.

    Charging every copy spent the budget once per copy for one payload: two references to
    a 600-byte file did not fit a 1,000-byte budget, so the file was displaced from the
    whole thread even though one copy of it fits with room to spare.
    """
    shared = Attachment(id="shared", label="notes.pdf", text=_text(600))
    messages = (
        Message.user("first question", (shared,)),
        Message.user("second question", (shared,)),
    )

    assert displaced_attachments(messages, byte_budget=BUDGET) == frozenset()


def test_a_shared_attachment_is_rendered_once_where_it_is_newest() -> None:
    """Counted once, and read once: the payload goes on the message the turn is about.

    An edit or a regenerated answer references its source message's attachments rather
    than copying them, so one file sits on two messages. Rendering it on both spends its
    tokens twice — and makes the free copy of a tight budget cost what the budget does
    not have — so the copy that is not newest says where the content went instead.
    """
    shared = Attachment(id="shared", label="notes.pdf", text="lecture notes")
    messages = (
        Message.user("first question", (shared,)),
        Message.user("second question", (shared,)),
    )

    payload = serialise(messages, attachment_byte_budget=BUDGET)

    assert ATTACHMENT_SHARED.format(label="notes.pdf") in payload[0]["content"]
    assert "lecture notes" not in payload[0]["content"]
    assert "lecture notes" in payload[1]["content"]


def test_a_shared_attachment_flags_only_the_copies_before_its_newest() -> None:
    """Three references, one rendering: the placeholder marks the two that precede it."""
    shared = Attachment(id="shared", label="notes.pdf", text="lecture notes")
    messages = (
        Message.user("first", (shared,)),
        Message.user("second", (shared,)),
        Message.user("third", (shared,)),
        Message.user("unrelated"),
    )

    payload = serialise(messages, attachment_byte_budget=BUDGET)

    placeholder = ATTACHMENT_SHARED.format(label="notes.pdf")
    assert [placeholder in entry["content"] for entry in payload] == [True, True, False, False]
    assert "lecture notes" in payload[2]["content"]
    assert sum("lecture notes" in entry["content"] for entry in payload) == 1


def test_a_displaced_shared_attachment_says_so_on_every_message() -> None:
    """The budget's placeholder wins: the content is nowhere, so every copy must say that,
    rather than one of them claiming it is shown later."""
    shared = Attachment(id="shared", label="huge.pdf", text=_text(BUDGET * 2))
    messages = (
        Message.user("first", (shared,)),
        Message.user("second", (shared,)),
    )

    payload = serialise(messages, attachment_byte_budget=BUDGET)

    for entry in payload:
        assert ATTACHMENT_OMITTED.format(label="huge.pdf") in entry["content"]
        assert _text(BUDGET * 2) not in entry["content"]


def test_the_newest_occurrence_of_a_shared_attachment_decides_whether_it_fits() -> None:
    """The copy the walk meets first is the one the turn is about (§9.3)."""
    older = Attachment(id="shared", label="week1.pdf", text=_text(BUDGET + 1))
    newest = Attachment(id="shared", label="week1.pdf", text=_text(10))

    fitting = (Message.user("then", (older,)), Message.user("now", (newest,)))
    assert displaced_attachments(fitting, byte_budget=BUDGET) == frozenset()

    oversize = (Message.user("then", (newest,)), Message.user("now", (older,)))
    assert displaced_attachments(oversize, byte_budget=BUDGET) == {"shared"}


# ------------------------------------------------------------------- overall shape ---


def test_a_full_exchange_serialises_in_order_with_every_rule_applied() -> None:
    messages = (
        Message.system("stable prefix"),
        Message.user("question", (Attachment(id="a", label="f.pdf", text="body"),)),
        Message.assistant_from_provider(
            None,
            reasoning_content="thinking",
            tool_calls=(ToolCall(id="c1", name="search", arguments='{"q":"x"}'),),
        ),
        Message.tool_result(tool_call_id="c1", content="result"),
        Message.assistant_from_provider("answer"),
    )

    payload = serialise(messages, attachment_byte_budget=BUDGET)

    assert [entry["role"] for entry in payload] == [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
    ]
    assert all(isinstance(entry["content"], str) for entry in payload)
    assert payload[2]["reasoning_content"] == "thinking"
    assert payload[3]["tool_call_id"] == "c1"
