"""What a client is told when it comes back to a generation that has ended (§7.5).

**This is the path most clients actually take.** A generation's buffer expires an hour after it
ends, and a dropped connection reattaches through `conductor.follow_generation`, which publishes
the outcome from the row (`_terminal`) rather than re-deriving it — so the code a client saw live
and the code it reads back afterwards are the same one. And it can only publish an outcome it
recognises as an end (`_ENDED`): one it does not would leave the client following a stream that
no longer exists.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import cast

import pytest

from eulen.accounts.errors import ErrorCode
from eulen.accounts.ledger import Purpose
from eulen.chat import streaming
from eulen.chat.conductor import _ENDED, _terminal, follow_generation
from eulen.chat.models import (
    ANSWERED,
    Generation,
    GenerationStatus,
    Message,
    MessageRole,
    was_answered,
)
from eulen.chat.runtime import ChatRuntime
from eulen.chat.streaming import KEEP_ALIVE, Event, EventKind


def _generation(status: GenerationStatus, *, code: str | None = None) -> Generation:
    return Generation(
        message_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        status=status,
        purpose=Purpose.CHAT,
        reasoning_effort="low",
        error_code=code,
    )


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (ErrorCode.EMPTY_RESPONSE.value, ErrorCode.EMPTY_RESPONSE.value),
        (ErrorCode.PROVIDER_UNAVAILABLE.value, ErrorCode.PROVIDER_UNAVAILABLE.value),
        # A code recorded by a newer build still reaches the client verbatim; a client that
        # does not know it falls back to its own generic failure copy.
        ("a_code_this_build_does_not_know", "a_code_this_build_does_not_know"),
        (None, ErrorCode.PROVIDER_UNAVAILABLE.value),
    ],
    ids=["empty", "provider", "unknown", "unrecorded"],
)
def test_a_failed_generation_is_told_by_its_stored_code(code: str | None, expected: str) -> None:
    """`None` is a real state — the column is null on every row written before the code
    existed — and it falls back to the provider-failure code, which is what those turns
    meant."""
    event = _terminal(_generation(GenerationStatus.FAILED, code=code))

    assert event.kind is EventKind.ERROR
    assert event.data == {"code": expected}


def test_an_answer_that_ran_out_of_room_is_told_so_after_its_buffer_expired() -> None:
    """The live stream ended a `length` stop on `output_truncated` (`TurnRunner.run`); the row
    carries no error code, because nothing failed, so the status is what says it."""
    event = _terminal(_generation(GenerationStatus.TRUNCATED))

    assert event.kind is EventKind.ERROR
    assert event.data == {"code": ErrorCode.OUTPUT_TRUNCATED.value}


@pytest.mark.parametrize(
    "status",
    [
        GenerationStatus.COMPLETE,
        GenerationStatus.TRUNCATED,
        GenerationStatus.FAILED,
        GenerationStatus.CANCELLED,
    ],
)
def test_every_terminal_status_is_an_end_a_late_reattachment_is_told(
    status: GenerationStatus,
) -> None:
    """Missing one here is a client following an expired stream for ever."""
    assert status in _ENDED


async def test_a_turn_whose_end_was_never_published_still_ends_for_whoever_follows_it() -> None:
    """The outcome is written before the event that announces it, so a worker that dies between
    the two leaves a stream with no end. A follower is told the outcome from the row instead of
    waiting on it for ever."""
    generation = _generation(GenerationStatus.STREAMING)

    class Buffer:
        async def follow(self, _key: str, *, after: str | None) -> AsyncGenerator[Event | None]:
            assert after is None
            yield streaming.delta("Half an")
            yield None
            generation.status = GenerationStatus.FAILED
            while True:
                await asyncio.sleep(0)
                yield None

    class Session:
        async def get(self, _model: object, _identifier: uuid.UUID) -> Generation:
            return generation

        def expunge(self, _row: object) -> None:
            return None

    @asynccontextmanager
    async def session() -> AsyncIterator[Session]:
        yield Session()

    runtime = cast(
        ChatRuntime, SimpleNamespace(database=SimpleNamespace(session=session), hub=Buffer())
    )

    async with asyncio.timeout(5):
        followed = [
            frame
            async for frame in follow_generation(
                runtime, uuid.uuid4(), after=None, reasoning=False, budget=False
            )
        ]

    assert followed == [
        streaming.delta("Half an").sse(),
        KEEP_ALIVE,
        streaming.error(ErrorCode.PROVIDER_UNAVAILABLE.value).sse(),
    ]


def test_a_truncated_turn_was_answered_so_its_follow_up_jobs_run() -> None:
    """Memory extraction, the title and the day's activity follow an *answered* turn (§11.3),
    and a truncated one was: delivered, stored and charged (founder, 2026-10-17)."""
    assistant = Message(
        thread_id=uuid.uuid4(),
        role=MessageRole.ASSISTANT,
        content="An answer that ran",
        branch_root_id=uuid.uuid4(),
        sequence=2,
    )

    assert GenerationStatus.TRUNCATED in ANSWERED
    assert was_answered(GenerationStatus.TRUNCATED, assistant.content)
    assert not was_answered(GenerationStatus.FAILED, assistant.content)
