"""How a turn's outcome follows from what the provider said (§9.3, §18.5, §20.5, §26.3).

Three facts the turn derives and used to ignore — the finish reason, whether an answer
arrived at all, and which refusal caused a failure. The harness evaluation proved all three
against the previous behaviour (`dossier/deepseek-harness.md` §1, F1 and F2): the finish reason
was carried by the client and read by nothing, so an answer cut off at the output bound was
stored and reported as a complete one, and the recorded production `402` was indistinguishable
from a malformed request in every log and every stored row.

The end-to-end half of these — the release, the persisted column, the event order — runs where
a Postgres and a Redis are fixtures. What is here is the mapping, so that a change to it fails
in under a second rather than in a container.
"""

from __future__ import annotations

from eulen.accounts.errors import ErrorCode
from eulen.chat import streaming
from eulen.chat.streaming import EventKind
from eulen.chat.turn import TurnRecord, error_code_for, translate
from eulen.inference.client import (
    ContextWindowExceededError,
    EmptyCompletionError,
    Finished,
    ProviderRefusal,
    ProviderRejectedRequestError,
    ProviderTimeoutError,
    Usage,
    WireContractViolationError,
)
from eulen.inference.wire import Message

USAGE = Usage(input_tokens=800, cached_input_tokens=0, output_tokens=700)


# ------------------------------------------------------- which failure is which code ---


def test_only_the_context_overflow_gets_its_own_code() -> None:
    """§26.3's additive code, and the reason the other refusals do not get one.

    A retry cannot fix a prompt that does not fit, so the client has to be able to stop
    offering one. Every other provider failure — a spend limit, a bad parameter, a timeout, an
    answer that never came — is §20.5's retryable failure, and telling the four apart is the
    log's job rather than the client's vocabulary.
    """
    assert error_code_for(ContextWindowExceededError(400)) is ErrorCode.CONTEXT_OVERFLOW
    assert error_code_for(ProviderTimeoutError("late")) is ErrorCode.PROVIDER_UNAVAILABLE
    assert (
        error_code_for(
            ProviderRejectedRequestError(
                402, "spend limit", refusal=ProviderRefusal.QUOTA, provider_request_id="r"
            )
        )
        is ErrorCode.PROVIDER_UNAVAILABLE
    )
    assert error_code_for(EmptyCompletionError(USAGE)) is ErrorCode.PROVIDER_UNAVAILABLE
    assert error_code_for(WireContractViolationError("no usage")) is ErrorCode.PROVIDER_UNAVAILABLE


def test_the_overflow_is_still_a_rejected_request_to_every_existing_caller() -> None:
    """A subclass rather than a sibling, so "the provider understood and refused" still holds."""
    assert isinstance(ContextWindowExceededError(400), ProviderRejectedRequestError)


# ------------------------------------------------------------- what the record keeps ---


def test_the_finish_reason_is_recorded_from_the_terminal_event() -> None:
    """`Finished` produces no client event, and its reason is the one thing worth keeping.

    That reason is what the turn's outcome is derived from — `length` means the answer was cut
    off — and it is what `Generation.finish_reason` stores, so a truncation is answerable by a
    query after the fact rather than only by whoever watched the stream.
    """
    record = TurnRecord()

    produced = translate(
        Finished(
            message=Message.assistant("half an answ"),
            finish_reason="length",
            provider_request_id="cmpl-7",
        ),
        record,
    )

    assert produced == []
    assert record.finish_reason == "length"
    assert record.provider_request_id == "cmpl-7"


# ---------------------------------------------------- the event that explains a stop ---


def test_a_truncated_answer_is_told_apart_from_a_finished_one() -> None:
    """§7.5: the client is told the answer stopped early, and nothing else about why.

    **Not terminal.** What the student has is a real answer that stopped early: it is stored,
    it is charged for, the generation still ends `complete`, and `done` still follows. The
    event exists so a sentence that ends mid-word is explained rather than left as the
    unexplained stop the competitive research names as this category's sharpest complaint.
    """
    event = streaming.truncated()

    assert event.kind is EventKind.TRUNCATED
    assert event.data == {}
    assert event.kind not in streaming.TERMINAL
    assert event.sse().startswith("event: truncated\n")
