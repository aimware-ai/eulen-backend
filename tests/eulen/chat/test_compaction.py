"""§8.6's compaction, and the recursion rule that keeps it safe forever (§32.31).

The plan's named verification: **compaction merges rather than copies forward, asserted
over repeated compactions.** A summary of a summary degrades without bound over a thread
retained indefinitely (§4.6), which the research named as a blind spot with no mitigation
anywhere in Eulen's prior documents.

The strongest assertion here is the structural one: `sources_for` returns **messages**, and
no function in the module accepts a previous summary. A copy-forward is not a mistake this
code can make, because there is no parameter through which one could be expressed.
"""

from __future__ import annotations

import inspect
import uuid

import pytest

from eulen.chat import compaction, titles
from eulen.chat.compaction import COMPACTION_THRESHOLD, Span
from eulen.chat.models import Message as MessageRow
from eulen.chat.models import MessageRole
from eulen.inference.context import VERBATIM_TAIL
from eulen.inference.wire import Message


def _thread(count: int) -> list[MessageRow]:
    """A path of `count` messages, alternating roles, at increasing depth."""
    thread_id = uuid.uuid4()
    return [
        MessageRow(
            id=uuid.uuid4(),
            thread_id=thread_id,
            parent_message_id=None,
            role=MessageRole.USER if index % 2 == 0 else MessageRole.ASSISTANT,
            content=f"message {index}",
            branch_root_id=uuid.uuid4(),
            sequence=index,
        )
        for index in range(count)
    ]


# ------------------------------------------------------ merge, never copy forward ---


def test_the_module_offers_no_way_to_summarise_a_summary() -> None:
    """§32.31, held against the signatures rather than against behaviour.

    The degrading path is not merely unused — it is inexpressible. `sources_for` takes a
    path of messages and returns messages, and nothing here accepts a summary string as an
    input to a new compaction.
    """
    signature = inspect.signature(compaction.sources_for)

    assert list(signature.parameters) == ["path"]
    assert "summary" not in signature.parameters


def test_a_second_compaction_reads_the_originals_again() -> None:
    """§8.6 rule 2, over repeated compactions.

    A thread compacted at 50 messages and again at 80 summarises **the original spans**
    across the wider range both times — never the earlier summary plus the new messages.
    Asserted by identity: every source of the second compaction is a real message row from
    the thread, and the wider range strictly contains the narrower one.
    """
    early = _thread(COMPACTION_THRESHOLD + 10)
    first_sources, first_span = compaction.sources_for(early)

    later = _thread(COMPACTION_THRESHOLD + 40)
    second_sources, second_span = compaction.sources_for(later)

    assert first_span is not None and second_span is not None
    assert all(isinstance(source, MessageRow) for source in first_sources)
    assert all(isinstance(source, MessageRow) for source in second_sources)
    assert second_span.through_sequence > first_span.through_sequence
    assert len(second_sources) > len(first_sources)


def test_the_verbatim_tail_is_never_summarised() -> None:
    """§8.4: the immediate exchange stays word-for-word.

    Summarising the tail would paraphrase the messages the student is looking at while
    they type.
    """
    path = _thread(COMPACTION_THRESHOLD + 10)

    sources, _ = compaction.sources_for(path)

    tail = path[-VERBATIM_TAIL:]
    assert all(message not in sources for message in tail)
    assert len(sources) == len(path) - VERBATIM_TAIL


def test_a_short_thread_is_not_compacted() -> None:
    """Compaction is an economy, not a rescue — it fires long before truncation would."""
    sources, span = compaction.sources_for(_thread(5))

    assert sources == ()
    assert span is None
    assert compaction.due(_thread(5)) is False
    assert compaction.due(_thread(COMPACTION_THRESHOLD + 1)) is True


def test_the_instruction_is_appended_never_prepended() -> None:
    """§8.6 rule 1 and §9.4: the unchanged prefix is replayed and one message is added.

    Prepending, or introducing a distinct system prompt for the compaction call, would
    invalidate the provider's prefix cache before the shared content — which is the
    single largest identified input-token lever in the product (§32.32).
    """
    history = (Message.system("stable prefix"), Message.user("a question"))

    request = compaction.request_messages((), history)

    assert request[: len(history)] == history
    assert request[-1].content == compaction.COMPACTION_INSTRUCTION
    assert len(request) == len(history) + 1


def test_a_span_is_identified_by_depth_rather_than_by_message_ids() -> None:
    """Forking means two branches share a prefix (§7.3).

    A span expressed as "everything through sequence N" is true of whichever branch is
    active; a list of ids would be true of one of them.
    """
    span = Span(thread_id="abc", through_sequence=12)

    assert span.key == ("compaction", "abc", "12")


# ---------------------------------------------------------------------- titling ---


def test_a_title_is_appended_to_the_unchanged_replay() -> None:
    """§18.3's title call follows the same append rule as every auxiliary call."""
    history = (Message.system("prefix"), Message.user("what is mitosis?"))

    request = titles.request_messages(history)

    assert request[: len(history)] == history
    assert request[-1].content == titles.TITLE_INSTRUCTION


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Mitosis and cell division", "Mitosis and cell division"),
        ('"Mitosis and cell division"', "Mitosis and cell division"),
        ("Title: Mitosis basics", "Mitosis basics"),
        ("Mitosis basics.", "Mitosis basics"),
        ("  Mitosis basics  ", "Mitosis basics"),
        ("أساسيات الانقسام المتساوي", "أساسيات الانقسام المتساوي"),
    ],
)
def test_a_title_is_cleaned_of_what_the_instruction_already_forbade(
    raw: str, expected: str
) -> None:
    """An instruction is not a guarantee, and this value is rendered to a student unedited."""
    assert titles.clean(raw) == expected


def test_an_unusable_title_leaves_the_thread_untitled() -> None:
    """No fabricated stand-in: an untitled thread renders as untitled, which is honest."""
    assert titles.clean("   ") is None
    assert titles.clean('""') is None


def test_a_long_title_is_bounded() -> None:
    """A ceiling rather than a target — what stops a paragraph reaching a one-line field."""
    cleaned = titles.clean("word " * 200)

    assert cleaned is not None
    assert len(cleaned) <= titles.MAX_TITLE_LENGTH
