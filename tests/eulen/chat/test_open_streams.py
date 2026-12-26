"""What an open stream sends of a thread, and when it ends (§7.5, §7.9, §16.5.1).

A stream outlives the request that was let in, so who may read the thread is asked again as it
sends. These need neither Redis nor a database: the thread, its queue and its stored events are
stated here, and the routes decide what reaches the reader.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import Request
from fastapi.responses import StreamingResponse

from eulen.accounts import errors, standing
from eulen.accounts.dependencies import Principal
from eulen.chat import conductor, router, service, streaming
from eulen.chat.models import Generation, Thread
from eulen.chat.schemas import TurnsSnapshot
from eulen.chat.streaming import Event, EventKind

CREATOR, AUTHOR, MEMBER = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
REQUEST = cast(Request, None)


class Watched:
    """A shared thread somebody is watching."""

    def __init__(self) -> None:
        self.thread = Thread(id=uuid.uuid4(), user_id=CREATOR, shared_thread_id=uuid.uuid4())
        self.stored: list[Event] = []
        """The thread's activity, oldest first."""
        self.readable = True
        self.admitted = True
        self.changes: list[Event] = []
        """What lands while the snapshot is being read."""

        self.activity = self
        self.hub = self
        self.database = self

    @asynccontextmanager
    async def session(self) -> AsyncIterator[None]:
        yield None

    async def latest(self, _thread_id: str) -> str | None:
        return self.stored[-1].id if self.stored else None

    async def follow(self, _key: str, *, after: str | None) -> AsyncGenerator[Event | None]:
        for event in self.stored:
            if streaming.position(str(event.id)) > streaming.position(after or "0-0"):
                yield event

    async def read(self, _session: None, _thread: uuid.UUID, _user: uuid.UUID, **_: bool) -> Thread:
        if not self.readable:
            raise errors.not_found()
        return self.thread

    async def turns(self, _session: None, _thread_id: uuid.UUID) -> TurnsSnapshot:
        self.stored += self.changes
        return TurnsSnapshot(running=None, queue=())


@pytest.fixture
def watched(monkeypatch: pytest.MonkeyPatch) -> Watched:
    async def plan(_session: None, _user_id: uuid.UUID) -> None:
        return None

    thread = Watched()

    async def admitted(_session: None, _user_id: uuid.UUID) -> bool:
        return thread.admitted

    monkeypatch.setattr(standing, "admitted", admitted)
    monkeypatch.setattr(router, "runtime_of", lambda _request: thread)
    monkeypatch.setattr(service, "readable", thread.read)
    monkeypatch.setattr(conductor, "turns_of", thread.turns)
    monkeypatch.setattr(router, "resolve_subscription", plan)
    monkeypatch.setattr(
        router, "entitlements_for", lambda _plan: SimpleNamespace(study_group_membership=True)
    )
    return thread


def _reader(user_id: uuid.UUID) -> Principal:
    capabilities = SimpleNamespace(study_group_membership=True)
    return cast(
        Principal,
        SimpleNamespace(user_id=user_id, entitlements=SimpleNamespace(capabilities=capabilities)),
    )


def _event(kind: EventKind, identifier: str) -> Event:
    return Event(kind=kind, data={}, id=identifier)


def _frames(response: StreamingResponse) -> AsyncIterator[Any]:
    return aiter(response.body_iterator)


async def _sent(response: StreamingResponse) -> list[str]:
    """Which stored events reached the client, by id."""
    lines = [line async for frame in _frames(response) for line in frame.splitlines()]
    return [line.removeprefix("id: ") for line in lines if line.startswith("id: ")]


async def test_a_threads_activity_ends_with_its_readers_access(watched: Watched) -> None:
    """A thread taken back from a group keeps its id and is its creator's private one from then
    on, so somebody still watching is sent nothing more, the change that ended it included."""
    response = await router.thread_activity(REQUEST, _reader(MEMBER), watched.thread.id)
    watched.stored = [_event(EventKind.FOLLOW_UPS, "1-0"), _event(EventKind.TURNS, "2-0")]
    frames = _frames(response)

    assert "event: turns" in await anext(frames)
    assert "id: 1-0" in await anext(frames)
    watched.readable = False
    with pytest.raises(StopAsyncIteration):
        await anext(frames)


async def test_a_stream_ends_once_its_reader_is_shut_out(
    watched: Watched, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§5.8. Nothing they may read has changed; the account may no longer be used."""
    response = await router.thread_activity(REQUEST, _reader(MEMBER), watched.thread.id)
    watched.stored = [_event(EventKind.FOLLOW_UPS, "1-0"), _event(EventKind.TURNS, "2-0")]
    frames = _frames(response)

    assert "event: turns" in await anext(frames)
    watched.admitted = False
    assert "id: 1-0" in await anext(frames)  # asked at most once in the interval
    monkeypatch.setattr(streaming, "KEEP_ALIVE_SECONDS", 0)
    with pytest.raises(StopAsyncIteration):
        await anext(frames)


async def test_a_resumed_activity_stream_replays_no_snapshot_older_than_the_current_one(
    watched: Watched,
) -> None:
    """An older snapshot can hold words deleted, reworded or withdrawn since, which somebody let
    into the thread meanwhile never could have read."""
    watched.stored = [
        _event(EventKind.TURNS, "2-0"),
        _event(EventKind.FOLLOW_UPS, "3-0"),
        _event(EventKind.TURNS, "10-0"),
    ]
    response = await router.thread_activity(REQUEST, _reader(MEMBER), watched.thread.id, "1-0")
    watched.stored.append(_event(EventKind.TURNS, "11-0"))

    assert await _sent(response) == ["3-0", "11-0"]


async def test_a_change_that_lands_while_the_snapshot_is_read_is_not_missed(
    watched: Watched,
) -> None:
    watched.stored = [_event(EventKind.TURNS, "1-0")]
    watched.changes = [_event(EventKind.TURNS, "2-0")]

    response = await router.thread_activity(REQUEST, _reader(MEMBER), watched.thread.id)

    assert await _sent(response) == ["2-0"]


@pytest.mark.parametrize(
    ("reader", "received"),
    [(MEMBER, ["one"]), (AUTHOR, ["one", "two"]), (CREATOR, ["one", "two"])],
    ids=["member", "author", "creator"],
)
async def test_following_an_answer_ends_with_its_readers_access(
    watched: Watched, monkeypatch: pytest.MonkeyPatch, reader: uuid.UUID, received: list[str]
) -> None:
    """The answer's author and the thread's creator keep theirs: neither can lose it."""

    async def in_view(*_: object) -> tuple[Generation, Thread]:
        return Generation(id=uuid.uuid4(), user_id=AUTHOR), watched.thread

    async def answer(*_: object, **__: object) -> AsyncGenerator[str]:
        yield "one"
        watched.readable = False
        yield "two"

    monkeypatch.setattr(router, "KEEP_ALIVE_SECONDS", 0)
    monkeypatch.setattr(router, "_generation_in_view", in_view)
    monkeypatch.setattr(conductor, "follow_generation", answer)

    response = await router.reattach(REQUEST, _reader(reader), uuid.uuid4())

    assert [frame async for frame in _frames(response)] == received
