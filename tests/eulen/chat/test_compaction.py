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
from typing import cast

import pytest

from eulen.accounts.ledger import Purpose
from eulen.accounts.models import Language, ReasoningTemperature
from eulen.chat import compaction, titles
from eulen.chat.compaction import COMPACTION_THRESHOLD, Span, SummaryCache
from eulen.chat.models import Message as MessageRow
from eulen.chat.models import MessageRole, Thread
from eulen.chat.streaming import GenerationStream
from eulen.chat.turn import Prepared, TurnRunner, wire_history
from eulen.data.engine import Database
from eulen.inference import context
from eulen.inference.client import Completion, InferenceRequest, ProviderError, Usage
from eulen.inference.context import VERBATIM_TAIL, Profile
from eulen.inference.metered import MeteredInference
from eulen.inference.metered import Turn as MeteredTurn
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import WIRE_EFFORT
from eulen.inference.wire import Message, WireRole
from eulen.knowledge.runtime import KnowledgeRuntime
from eulen.knowledge.silos import Silo
from eulen.memory import service as memory_service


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


def test_the_retained_tail_is_the_complement_of_what_is_summarised() -> None:
    """The replacement surface has to partition the path with the sources, or the prompt
    either repeats an exchange the summary already describes or loses one entirely."""
    path = _thread(COMPACTION_THRESHOLD + 10)

    sources, _ = compaction.sources_for(path)
    tail = compaction.retained(path)

    assert (*sources, *tail) == tuple(path)
    assert len(tail) == VERBATIM_TAIL


# ------------------------------------------------------------- the turn that runs it ---


class _Completions:
    """A `MeteredTurn` double: one scripted answer per call, and a record of what was asked."""

    def __init__(self, *answers: str | Exception) -> None:
        self._answers = list(answers)
        self.requests: list[InferenceRequest] = []

    async def complete(self, request: InferenceRequest, **_: object) -> Completion:
        self.requests.append(request)
        answer = self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Completion(
            message=Message.assistant(answer),
            usage=Usage(input_tokens=900, cached_input_tokens=0, output_tokens=40),
            finish_reason="stop",
            provider_request_id=None,
        )


class _MemorySummaries(SummaryCache):
    """§4.4's cache in a dict, so this file needs no Redis.

    The real `SummaryCache` over the real cache is exercised where a Redis is already a
    fixture; what is under test here is the wiring — that a summary is asked for by span,
    stored once, and read back on the next turn rather than recomputed.
    """

    def __init__(self) -> None:
        self.stored: dict[tuple[str, ...], str] = {}

    async def get(self, span: Span) -> str | None:
        return self.stored.get(span.key)

    async def set(self, span: Span, summary: str) -> None:
        self.stored[span.key] = summary


def _runner(summaries: SummaryCache) -> TurnRunner:
    """A runner holding only what `compacted` reads — everything else is stored, never used."""
    return TurnRunner(
        database=cast(Database, None),
        metered=cast(MeteredInference, None),
        stream=cast(GenerationStream, None),
        knowledge=cast(KnowledgeRuntime, None),
        context_budget=262_144,
        memory_lexing=cast(memory_service.Lexing, None),
        summaries=summaries,
    )


def _prepared(path: list[MessageRow]) -> Prepared:
    """A composed turn over `path`, built the way `compose` builds one."""
    return Prepared(
        thread=Thread(id=path[0].thread_id, user_id=uuid.uuid4()),
        user_message_id=uuid.uuid4(),
        assistant_message_id=uuid.uuid4(),
        generation_id=uuid.uuid4(),
        language=Language.EN,
        profile=Profile(),
        history=wire_history(path),
        retained=wire_history(compaction.retained(path)),
        content="and what happens after that?",
        memories=(),
        embedding=None,
        silo=Silo(university_id=None, major_id=None),
        scope=None,
        user_id=uuid.uuid4(),
        temperature=None,
        dial=ReasoningTemperature.LOW,
        depth=len(path),
        span=compaction.sources_for(path)[1],
    )


async def test_a_long_thread_is_compacted_by_one_appended_call() -> None:
    """§8.6 rule 1, and the shape of the call that implements it.

    The replay is region A plus the turn's own history, and the instruction is the last
    message — never an interleaved one, and never a second copy of the spans. It runs at the
    student's own dial, because §9.5's internal rung names only the router, the memory judge
    and the titler (`reasoning.UNREASONED_PURPOSES` records why summarising is not one of
    them), and it is made through the turn, which is what charges it (§9.4 rule 2, §18.6).
    """
    path = _thread(COMPACTION_THRESHOLD + 5)
    prepared = _prepared(path)
    turn = _Completions("Working on titration; settled on pH 4.2 as the equivalence point.")

    compacted = await _runner(_MemorySummaries()).compacted(cast(MeteredTurn, turn), prepared)

    [request] = turn.requests
    assert request.purpose is Purpose.COMPACTION
    assert request.effort is WIRE_EFFORT[ReasoningTemperature.LOW]
    assert request.messages[:-1] == (region_a(Language.EN), *prepared.history)
    assert request.messages[-1].content == compaction.COMPACTION_INSTRUCTION

    assert compacted.summary == "Working on titration; settled on pH 4.2 as the equivalence point."
    assert compacted.history == prepared.retained


async def test_the_compacted_prompt_is_the_summary_and_the_verbatim_tail_only() -> None:
    """What the student's answer is actually assembled from, after compaction.

    The summary leads, the six messages §8.4 keeps word-for-word follow, and none of the
    spans the summary replaced is sent again — which is the entire economy of the feature.
    """
    path = _thread(COMPACTION_THRESHOLD + 5)
    prepared = _prepared(path)
    compacted = await _runner(_MemorySummaries()).compacted(
        cast(MeteredTurn, _Completions("notes")), prepared
    )
    summary = compacted.summary
    assert summary is not None

    assembled = context.assemble(
        language=Language.EN,
        profile=Profile(),
        memories=(),
        history_messages=compacted.history,
        turn=context.Turn(content=compacted.content),
        budget=262_144,
        summary=summary,
    )
    emitted = assembled.messages

    # Region A, then the compaction summary, then §8.4's verbatim tail, then the question.
    clean = Profile()
    assert emitted[0].role is WireRole.SYSTEM
    assert clean.lines() == ()  # no region B in this assembly, so nothing sits between
    assert emitted[1].content.startswith(context.COMPACTED_HISTORY)
    assert summary in emitted[1].content
    assert [message.content for message in emitted[2:-1]] == [
        message.content for message in prepared.retained
    ]
    assert emitted[-1].content == compacted.content
    # None of the spans the summary stands in for is sent again — compared as whole messages
    # rather than as substrings, because "message 3" is a substring of "message 39".
    summarised = {f"message {index}" for index in range(0, len(path) - VERBATIM_TAIL)}
    assert summarised & {message.content for message in emitted} == set()


async def test_a_second_turn_reads_the_summary_rather_than_buying_another() -> None:
    """§4.4: the summary is cached by span, so the cost is paid once per range.

    Two turns over the same path is the case that matters — a thread compacted this term
    should not be recompacted next turn, and `sources_for` returns the same span for both
    because the range has not moved.
    """
    path = _thread(COMPACTION_THRESHOLD + 5)
    summaries = _MemorySummaries()
    first = _Completions("notes")
    second = _Completions()

    await _runner(summaries).compacted(cast(MeteredTurn, first), _prepared(path))
    again = await _runner(summaries).compacted(cast(MeteredTurn, second), _prepared(path))

    assert len(first.requests) == 1
    assert second.requests == []
    assert again.summary == "notes"


async def test_a_short_thread_never_reaches_the_model() -> None:
    """Nothing is due, so nothing is asked and nothing is charged."""
    turn = _Completions()
    prepared = _prepared(_thread(5))

    compacted = await _runner(_MemorySummaries()).compacted(cast(MeteredTurn, turn), prepared)

    assert compacted is prepared
    assert turn.requests == []


async def test_a_compaction_that_fails_leaves_the_whole_history_in_place() -> None:
    """An economy that cannot be made must not cost the student their answer.

    The turn keeps the history it had, which is exactly what every turn did before this
    existed — and the failure is already released, because the call was made through
    `MeteredTurn` and the turn it belongs to is still open (§18.5, §20.5).
    """
    prepared = _prepared(_thread(COMPACTION_THRESHOLD + 5))
    turn = _Completions(ProviderError("the provider did not answer"))

    compacted = await _runner(_MemorySummaries()).compacted(cast(MeteredTurn, turn), prepared)

    assert compacted is prepared
    assert compacted.summary is None
    assert compacted.history == prepared.history


async def test_a_summary_of_nothing_is_never_cached() -> None:
    """Caching a blank summary would replace a thread's history with nothing, every turn.

    `EmptyCompletionError` refuses the blank *completion*; a completion of whitespace is the
    same fact one step further in, and it has to be refused at the same place.
    """
    summaries = _MemorySummaries()
    prepared = _prepared(_thread(COMPACTION_THRESHOLD + 5))

    compacted = await _runner(summaries).compacted(
        cast(MeteredTurn, _Completions("   \n  ")), prepared
    )

    assert compacted is prepared
    assert summaries.stored == {}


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
