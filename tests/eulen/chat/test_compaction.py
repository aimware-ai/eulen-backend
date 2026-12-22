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
import threading
import uuid
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from eulen.accounts.ledger import Purpose
from eulen.accounts.models import Language
from eulen.chat import compaction, titles
from eulen.chat.compaction import (
    CACHE_SEGMENT,
    COMPACTION_THRESHOLD,
    COMPACTION_TOKENS,
    CURRENT_SEGMENT,
    SUMMARY_TTL,
    Span,
    SummaryCache,
)
from eulen.chat.models import Message as MessageRow
from eulen.chat.models import MessageRole, Thread
from eulen.chat.service import wire_history
from eulen.chat.turn import Prepared, TurnRunner
from eulen.inference import context as assembly
from eulen.inference.client import Completion, InferenceRequest, ProviderError, Usage
from eulen.inference.context import VERBATIM_TAIL
from eulen.inference.reasoning import effort_for
from eulen.inference.tokens import count_text
from eulen.inference.wire import Message
from eulen.knowledge.silos import Silo
from eulen.memory.service import Lexing
from tests.eulen.inference.conftest import LEVELS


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


def _long_messages(count: int, words: int) -> list[MessageRow]:
    rows = _thread(count)
    for row in rows:
        row.content = "word " * words
    return rows


def test_a_few_long_messages_are_compacted_before_they_are_dropped() -> None:
    """Counting messages alone let thirty long ones pass the whole context budget, and the
    assembler then dropped the oldest with no summary standing in for them."""
    rows = _long_messages(20, COMPACTION_TOKENS // 10)

    assert len(rows) < COMPACTION_THRESHOLD
    sources, span = compaction.sources_for(rows)

    assert sources == tuple(rows[:-VERBATIM_TAIL])
    assert span is not None


def test_text_that_could_not_be_compacted_does_not_ask_for_it() -> None:
    """The tail is never summarised, so however long it is it cannot make a thread due: every
    later turn would pay for a compaction that shortens nothing."""
    rows = _thread(20)
    for row in rows[-VERBATIM_TAIL:]:
        row.content = "word " * COMPACTION_TOKENS

    assert compaction.due(rows) is False
    assert compaction.due(rows[-VERBATIM_TAIL:]) is False


def test_the_text_is_weighed_in_tokens_and_not_in_bytes() -> None:
    """Past the byte count that settles it cheaply, the tokens decide."""
    rows = _long_messages(20, COMPACTION_TOKENS // 40)
    older = sum(len(row.content) for row in rows[:-VERBATIM_TAIL])

    assert older > COMPACTION_TOKENS
    assert compaction.due(rows) is False


async def test_a_long_thread_is_never_counted_on_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Counting a long thread takes long enough to stall every other request of the process."""
    counted_on: set[int] = set()

    def counting(text: str) -> int:
        counted_on.add(threading.get_ident())
        return count_text(text)

    monkeypatch.setattr(compaction, "count_text", counting)

    _, _, pending = await _plan(_long_messages(20, COMPACTION_TOKENS // 10), _summaries())

    assert pending is not None
    assert counted_on
    assert threading.get_ident() not in counted_on


async def test_a_summary_restarts_the_weighing() -> None:
    """What a held summary covers no longer counts, so a long thread is compacted once per
    stretch of new text and not on every turn."""
    rows = _long_messages(24, COMPACTION_TOKENS // 10)
    summaries = _summaries()
    await summaries.set(
        Span(thread_id=str(rows[0].thread_id), through_sequence=rows[14].sequence), "held"
    )

    summary, covered, pending = await _plan(rows, summaries)

    assert (summary, covered, pending) == ("held", 15, None)


def test_the_instruction_is_appended_never_prepended() -> None:
    """§8.6 rule 1 and §9.4: the unchanged prefix is replayed and one message is added.

    Prepending, or introducing a distinct system prompt for the compaction call, would
    invalidate the provider's prefix cache before the shared content — which is the
    single largest identified input-token lever in the product (§32.32).
    """
    history = (Message.system("stable prefix"), Message.user("a question"))

    request = compaction.request_messages(history)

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


# ------------------------------------------------------ what a turn does with it ---
#
# §8.6's wiring, and the reason this file grew: `due`, `sources_for`, `request_messages`,
# `SummaryCache` and `Purpose.COMPACTION` were complete and unreachable — a decided feature
# (decision 15, §32.31) that no live turn consulted. These tests hold the turn's side: which
# summary it sends, how much of the history that summary replaces, and when it re-summarises.


class _StubCache:
    """A `Cache` without Redis: the two calls `SummaryCache` makes, over a dict."""

    def __init__(self) -> None:
        self.values: dict[tuple[str, ...], tuple[str, timedelta]] = {}

    async def get(self, *parts: str) -> str | None:
        entry = self.values.get(tuple(parts))
        return None if entry is None else entry[0]

    async def set(self, *parts: str, value: str, ttl: timedelta) -> None:
        self.values[tuple(parts)] = (value, ttl)


def _summaries() -> SummaryCache:
    return SummaryCache(_StubCache())  # type: ignore[arg-type]


def _runner(summaries: SummaryCache) -> TurnRunner:
    """A runner carrying only the collaborator the plan reads."""
    return TurnRunner(
        database=None,  # type: ignore[arg-type]
        metered=None,  # type: ignore[arg-type]
        stream=None,  # type: ignore[arg-type]
        knowledge=None,  # type: ignore[arg-type]
        context_budget=262_144,
        memory_lexing=Lexing(english="english", arabic="arabic"),
        summaries=summaries,
    )


async def _plan(
    rows: list[MessageRow], summaries: SummaryCache
) -> tuple[str | None, int, compaction.Pending | None]:
    """The turn's compaction plan for a thread whose last row is the turn's own message."""
    return await _runner(summaries)._compaction_plan(
        thread_id=str(rows[0].thread_id),
        path=rows,
        history=rows[:-1],
        label=None,
        carried={},
    )


async def test_a_summary_is_found_by_its_thread_rather_than_by_its_span() -> None:
    """A span's key moves as a thread grows, so a lookup by the current head would miss every
    turn and recompute the whole conversation each time."""
    summaries = _summaries()
    span = Span(thread_id="t", through_sequence=40)

    assert await summaries.latest("t") is None
    await summaries.set(span, "the summary")

    assert await summaries.latest("t") == (span, "the summary")
    assert await summaries.get(Span(thread_id="t", through_sequence=41)) is None


@pytest.mark.parametrize("recorded", ["40", "later"])
async def test_a_pointer_that_names_no_summary_is_not_a_summary(recorded: str) -> None:
    """The pointer is a hint: unparseable, or naming a summary that has expired, it says only
    that there is nothing to reuse — and the cost of believing it wrongly is one call."""
    stub = _StubCache()
    await stub.set(CACHE_SEGMENT, "t", CURRENT_SEGMENT, value=recorded, ttl=SUMMARY_TTL)

    assert await SummaryCache(stub).latest("t") is None  # type: ignore[arg-type]


async def test_a_short_thread_compacts_nothing_and_carries_no_summary() -> None:
    summary, covered, pending = await _plan(_thread(10), _summaries())

    assert (summary, covered, pending) == (None, 0, None)


async def test_a_long_thread_asks_for_a_compaction_of_everything_but_the_tail() -> None:
    rows = _thread(COMPACTION_THRESHOLD + 5)

    summary, covered, pending = await _plan(rows, _summaries())

    assert (summary, covered) == (None, 0)
    assert pending is not None
    assert pending.span.through_sequence == rows[-VERBATIM_TAIL - 1].sequence
    assert pending.covers == len(rows) - VERBATIM_TAIL


async def test_a_summary_already_held_is_sent_instead_of_recomputed() -> None:
    """The economy: the call happens when the span moves, and not once per turn."""
    rows = _thread(COMPACTION_THRESHOLD + 20)
    summaries = _summaries()
    boundary = rows[20]
    await summaries.set(
        Span(thread_id=str(rows[0].thread_id), through_sequence=boundary.sequence), "held"
    )

    summary, covered, pending = await _plan(rows, summaries)

    assert summary == "held"
    assert covered == 21  # every wire message through the boundary row, inclusive
    assert pending is None  # what is left of the thread does not justify another call


async def test_the_messages_beyond_a_held_summary_bring_it_back_to_compaction() -> None:
    """Merge, never copy-forward, at the level a turn sees it: the new span re-reads from the
    thread's *first* message, not from the boundary the held summary stopped at."""
    rows = _thread(COMPACTION_THRESHOLD + 40)
    summaries = _summaries()
    await summaries.set(
        Span(thread_id=str(rows[0].thread_id), through_sequence=rows[20].sequence), "held"
    )

    summary, covered, pending = await _plan(rows, summaries)

    assert (summary, covered) == ("held", 21)
    assert pending is not None
    assert pending.span.through_sequence == rows[-VERBATIM_TAIL - 1].sequence
    assert pending.covers == len(rows) - VERBATIM_TAIL


async def test_a_summary_whose_boundary_is_not_on_this_lineage_is_not_reused() -> None:
    """A fork (§7.3) makes a span that was true of one branch name a row another never had.

    Covering from a boundary that is not here would drop messages the summary never
    described, so the summary is simply not reused — at the cost of one call."""
    rows = _thread(COMPACTION_THRESHOLD + 20)
    summaries = _summaries()
    await summaries.set(Span(thread_id=str(rows[0].thread_id), through_sequence=9_999), "stale")

    summary, covered, pending = await _plan(rows, summaries)

    assert (summary, covered) == (None, 0)
    assert pending is not None  # the thread is long enough on its own account


class _RecordingTurn:
    """A `MeteredTurn` double for the compaction call: records the request, answers once."""

    def __init__(
        self, content: str = "a summary", *, fails: bool = False, finish_reason: str = "stop"
    ) -> None:
        self.requests: list[InferenceRequest] = []
        self.levels = LEVELS
        self._content = content
        self._fails = fails
        self._finish_reason = finish_reason

    async def complete(self, request: InferenceRequest, **_: object) -> Completion:
        self.requests.append(request)
        if self._fails:
            raise ProviderError("the provider refused the compaction")
        return Completion(
            message=Message.assistant(self._content),
            usage=Usage(input_tokens=10, cached_input_tokens=0, output_tokens=3),
            finish_reason=self._finish_reason,
            provider_request_id=None,
        )


async def _no_queue() -> None:
    return None


def _prepared(
    rows: list[MessageRow], pending: compaction.Pending | None, **overrides: Any
) -> Prepared:
    """The smallest `Prepared` the compaction call reads: dialogue, dial and the pending."""
    prepared = Prepared(
        thread=Thread(id=rows[0].thread_id, user_id=uuid.uuid4()),
        user_message_id=rows[-1].id,
        assistant_message_id=uuid.uuid4(),
        generation_id=uuid.uuid4(),
        language=Language.EN,
        profile=assembly.Profile(),
        history=wire_history(rows[:-1]),
        content="the question",
        memories=(),
        embedding=None,
        silo=Silo(university_id=None, major_id=None),
        scope=None,
        course_terms=None,
        campus=None,
        place=None,
        guidance=None,
        user_id=uuid.uuid4(),
        dial="max",
        depth=1,
        compaction=pending,
    )
    return replace(prepared, **overrides)


async def test_the_compaction_call_carries_the_turn_s_own_dial() -> None:
    """`effort_for` refuses a reasoned purpose with no temperature, and compaction is one.

    `reasoning.UNREASONED_PURPOSES` names exactly router, memory lifecycle and titling, and
    says why compaction is deliberately absent: summarisation is not classification. A call
    built with `None` would therefore raise for every thread long enough to need compacting —
    the reason the dial is asserted here rather than assumed.
    """
    rows = _thread(COMPACTION_THRESHOLD + 5)
    summaries = _summaries()
    _, _, pending = await _plan(rows, summaries)
    assert pending is not None
    turn = _RecordingTurn()

    compacted = await _runner(summaries)._compact(
        turn,  # type: ignore[arg-type]
        _prepared(rows, pending),
        pending,
        _no_queue,
    )

    request = turn.requests[0]
    assert request.purpose is Purpose.COMPACTION
    assert request.effort == effort_for(Purpose.COMPACTION, "max", LEVELS) == "max"
    assert request.messages[-1].content == compaction.COMPACTION_INSTRUCTION
    assert request.messages[: pending.covers] == compacted.history[: pending.covers]
    assert compacted.summary == "a summary"
    assert compacted.summarised_prefix == pending.covers
    assert compacted.compaction is None
    assert await summaries.get(pending.span) == "a summary"


async def test_a_compaction_that_fails_leaves_the_turn_uncollapsed() -> None:
    """Losing the economy is a cost; losing the answer to keep it would be a defect."""
    rows = _thread(COMPACTION_THRESHOLD + 5)
    summaries = _summaries()
    _, _, pending = await _plan(rows, summaries)
    assert pending is not None

    compacted = await _runner(summaries)._compact(
        _RecordingTurn(fails=True),  # type: ignore[arg-type]
        _prepared(rows, pending),
        pending,
        _no_queue,
    )

    assert compacted.summary is None
    assert compacted.summarised_prefix == 0
    assert compacted.compaction is None  # not retried inside this turn


async def test_a_compaction_that_answered_nothing_is_not_stored() -> None:
    """Fail-closed on an empty summary (§8.6): nothing derived from nothing, and a
    `[earlier in this conversation]` block with no content under it is worse than the
    history it would have replaced."""
    rows = _thread(COMPACTION_THRESHOLD + 5)
    summaries = _summaries()
    _, _, pending = await _plan(rows, summaries)
    assert pending is not None

    compacted = await _runner(summaries)._compact(
        _RecordingTurn("   \n"),  # type: ignore[arg-type]
        _prepared(rows, pending),
        pending,
        _no_queue,
    )

    assert compacted.summary is None
    assert await summaries.get(pending.span) is None


async def test_a_compaction_cut_off_at_its_output_bound_is_not_stored() -> None:
    """A summary that stopped mid-thought would stand in for every message it covers, and for
    the thirty days it is cached; the turn answers from its history uncollapsed instead."""
    rows = _thread(COMPACTION_THRESHOLD + 5)
    summaries = _summaries()
    _, _, pending = await _plan(rows, summaries)
    assert pending is not None

    compacted = await _runner(summaries)._compact(
        _RecordingTurn("Notes: the student is revising the Krebs cy", finish_reason="length"),  # type: ignore[arg-type]
        _prepared(rows, pending),
        pending,
        _no_queue,
    )

    assert compacted.summary is None
    assert compacted.summarised_prefix == 0
    assert compacted.compaction is None
    assert await summaries.get(pending.span) is None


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


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Mitosis\nand cell\ndivision", "Mitosis and cell division"),
        ("Mitosis\tbasics", "Mitosis basics"),
        ("Title:\x00Mitosis basics", "Mitosis basics"),
        ("\x1b[31mMitosis\x1b[0m basics", "Mitosis basics"),
        (
            "Title:\x1b]8;;https://example.com\x1b\\Mitosis\x1b]8;;\x1b\\",
            "Mitosis",
        ),
        ("\u202eMitosis and cell division", "Mitosis and cell division"),
        ("\u2066Mitosis\u2069 basics", "Mitosis basics"),
        ("Zero\u200bwidth padding", "Zerowidth padding"),
        ("\ufeffMitosis basics", "Mitosis basics"),
    ],
)
def test_a_title_is_stripped_of_what_a_one_line_field_cannot_carry(raw: str, expected: str) -> None:
    """The value is rendered to a student unedited, on one line.

    Control characters by category (so NUL, ESC and the C1 block go), escape sequences whole
    (an introducer removed alone leaves `[31m` behind as text), and the bidirectional
    overrides and isolates — whose only effect here is making a human read something other
    than what is stored.
    """
    assert titles.clean(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "أساسيات\u200f الانقسام المتساوي",  # RIGHT-TO-LEFT MARK
        "أساسيات\u200e basics",  # LEFT-TO-RIGHT MARK
        "الانقسام\u200c المتساوي",  # ZERO WIDTH NON-JOINER
        "الانقسام\u200d المتساوي",  # ZERO WIDTH JOINER
        "أساسيات\u061c الانقسام",  # ARABIC LETTER MARK
        "محمد\u0640\u0640\u0640",  # tatweel, drawn
    ],
)
def test_a_title_keeps_the_marks_the_students_scripts_need(raw: str) -> None:
    """Refusing valid data is a defect (§22.1's equal languages).

    The reference implementation strips every directional control; two Arabic answers in the
    recorded runs contain the marks above, and removing them would corrupt exactly the
    material the bilingual rule exists for — silently, since the damage is invisible by
    definition.
    """
    assert titles.clean(raw) == raw
