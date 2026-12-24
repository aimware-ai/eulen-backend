"""§11.6's memory event log, sent after the commit from a durable outbox.

What the outbox exists to guarantee, each held against a real Postgres:

- **An event leaves only once its change has committed**, and leaves from a scheduled drain,
  never from the write path — so no memory write waits on Tinybird under the student's lock,
  and no event describes a change that rolled back (`tests/eulen/memory/test_memory.py`
  holds the write side).
- **At least once, bounded.** A refused batch is kept and retried with backoff; a delivered
  one is deleted; a row that keeps failing is given up with an error after `MAX_ATTEMPTS`.
- **An unconfigured sink is a skipped sink** (§32.44): the rows due are dropped unsent, as an
  event was before the outbox existed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.events import memory_outbox
from eulen.accounts.events.memory_outbox import PendingMemoryEvent
from eulen.accounts.events.retry import retry_delay
from eulen.accounts.events.streams import AnalyticsStreams, TinybirdStream
from eulen.accounts.models import User
from eulen.analytics import jobs as analytics_jobs
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork
from tests.eulen.analytics.test_jobs import collaborators, context

API = "https://tinybird.example"


class Sink:
    """A Tinybird events endpoint that answers `status` and keeps every body it was sent."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.bodies: list[list[dict[str, Any]]] = []

    def stream(self, *, configured: bool = True) -> TinybirdStream:
        def answer(request: httpx2.Request) -> httpx2.Response:
            self.bodies.append([json.loads(line) for line in request.content.splitlines()])
            return httpx2.Response(self.status, json={})

        client = httpx2.AsyncClient(transport=httpx2.MockTransport(answer))
        return TinybirdStream(
            client,
            api_url=API if configured else None,
            token="token" if configured else None,
            datasource="eulen_memory_events",
        )


async def student(session: AsyncSession) -> uuid.UUID:
    user = User(email=f"{uuid.uuid4().hex[:8]}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user.id


async def owed(
    database: Database, user_id: uuid.UUID, *actions: str, at: datetime | None = None
) -> None:
    """Commit one pending event per action, a second apart, in that order."""
    start = at or datetime.now(UTC) - timedelta(minutes=1)
    async with database.session() as session:
        for offset, action in enumerate(actions):
            memory_outbox.record(
                session,
                occurred_at=start + timedelta(seconds=offset),
                subject_user_id=user_id,
                memory_id=uuid.uuid4(),
                action=action,
                category="preference",
                actor="student",
            )


async def pending(database: Database) -> list[PendingMemoryEvent]:
    async with database.session() as session:
        found = await session.execute(
            select(PendingMemoryEvent).order_by(PendingMemoryEvent.occurred_at)
        )
        return list(found.scalars().all())


async def test_committed_events_go_as_one_append_oldest_first_and_are_then_forgotten(
    database: Database, session: AsyncSession
) -> None:
    user_id = await student(session)
    await session.commit()
    await owed(database, user_id, "created", "edited", "deleted")
    sink = Sink()

    async with database.session() as drainer:
        result = await memory_outbox.drain(drainer, sink.stream(), datetime.now(UTC))

    assert (result.claimed, result.delivered) == (3, 3)
    [body] = sink.bodies
    assert [row["action"] for row in body] == ["created", "edited", "deleted"]
    assert set(body[0]) == {"occurred_at", "user_id", "memory_id", "action", "category", "actor"}
    assert body[0]["user_id"] == str(user_id)
    assert await pending(database) == []


async def test_a_refused_batch_stays_and_is_not_due_again_until_its_backoff_has_passed(
    database: Database, session: AsyncSession
) -> None:
    user_id = await student(session)
    await session.commit()
    await owed(database, user_id, "created")
    now = datetime.now(UTC)
    refusing = Sink(status=503)

    async with database.session() as drainer:
        result = await memory_outbox.drain(drainer, refusing.stream(), now)

    assert (result.claimed, result.retrying, result.delivered) == (1, 1, 0)
    [row] = await pending(database)
    assert row.attempts == 1
    assert row.next_attempt_at == now + retry_delay(1)

    accepting = Sink()
    async with database.session() as drainer:
        early = await memory_outbox.drain(drainer, accepting.stream(), now + timedelta(seconds=1))
    async with database.session() as drainer:
        due = await memory_outbox.drain(drainer, accepting.stream(), now + retry_delay(1))

    assert (early.claimed, due.delivered) == (0, 1)
    assert await pending(database) == []


async def test_a_row_that_keeps_failing_is_given_up_with_an_error(
    database: Database, session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    """Bounded: a sink that refuses a row for good costs one alert, never a table that grows
    without end."""
    user_id = await student(session)
    await session.commit()
    await owed(database, user_id, "created", "edited")
    async with database.session() as writer:
        first = (
            await writer.execute(
                select(PendingMemoryEvent).order_by(PendingMemoryEvent.occurred_at).limit(1)
            )
        ).scalar_one()
        first.attempts = memory_outbox.MAX_ATTEMPTS - 1

    with caplog.at_level(logging.ERROR, logger=memory_outbox.__name__):
        async with database.session() as drainer:
            result = await memory_outbox.drain(
                drainer, Sink(status=500).stream(), datetime.now(UTC)
            )

    assert (result.abandoned, result.retrying) == (1, 1)
    [kept] = await pending(database)
    assert (kept.action, kept.attempts) == ("edited", 1)
    assert any("given up" in record.getMessage() for record in caplog.records)


async def test_an_unconfigured_sink_drops_what_is_due_unsent(
    database: Database, session: AsyncSession
) -> None:
    """§32.44: the ordinary state of a development deployment, and exactly what became of an
    event before the outbox existed — never a queue nobody will ever drain."""
    user_id = await student(session)
    await session.commit()
    await owed(database, user_id, "created", "superseded")
    sink = Sink()

    async with database.session() as drainer:
        result = await memory_outbox.drain(
            drainer, sink.stream(configured=False), datetime.now(UTC)
        )

    assert (result.claimed, result.dropped) == (2, 2)
    assert sink.bodies == []
    assert await pending(database) == []


async def test_two_drains_never_send_the_same_row(
    database: Database, session: AsyncSession
) -> None:
    """`SKIP LOCKED`: a drain running beside another takes only what that one does not hold."""
    user_id = await student(session)
    await session.commit()
    await owed(database, user_id, "created", "edited")
    sink = Sink()

    async with database.session() as holder:
        held = await memory_outbox.drain(holder, Sink(status=503).stream(), datetime.now(UTC))
        async with database.session() as other:
            beside = await memory_outbox.drain(other, sink.stream(), datetime.now(UTC))

    assert (held.claimed, beside.claimed) == (2, 0)
    assert sink.bodies == []


async def test_recording_an_event_takes_no_lock_on_the_students_account(
    database: Database, session: AsyncSession
) -> None:
    """The outbox has no key to `users`, so recording an event never waits on the row
    `lock_account` holds — the wait that deadlocked a panel edit against the judge making
    room. Recorded and committed while another transaction holds the account lock."""
    user_id = await student(session)
    await session.commit()

    async with database.session() as judge:
        await judge.execute(select(User.id).where(User.id == user_id).with_for_update())
        await asyncio.wait_for(owed(database, user_id, "edited"), timeout=10)

    assert [row.action for row in await pending(database)] == ["edited"]


# ------------------------------------------------------------------------ the job ---


def with_memory_sink(jobs: analytics_jobs.AnalyticsJobs, stream: TinybirdStream) -> Any:
    return context(
        analytics_jobs.AnalyticsJobs(
            database=jobs.database,
            storage=jobs.storage,
            streams=AnalyticsStreams(
                memory=stream, retrieval=jobs.streams.retrieval, usage=jobs.streams.usage
            ),
            sender=jobs.sender,
            credits=jobs.credits,
            account_rows=jobs.account_rows,
            redis=jobs.redis,
        )
    )


async def scheduled_references(database: Database) -> set[str | None]:
    async with database.session() as session:
        found = await session.execute(
            select(DueWork.reference).where(DueWork.kind == analytics_jobs.DELIVER_MEMORY_EVENTS)
        )
        return set(found.scalars().all())


async def test_the_drain_job_schedules_itself_first_and_sends_what_is_owed(
    database: Database, session: AsyncSession, database_settings: Any
) -> None:
    user_id = await student(session)
    await session.commit()
    await owed(database, user_id, "created")
    sink = Sink()

    result = await analytics_jobs.deliver_memory_events(
        with_memory_sink(collaborators(database, database_settings), sink.stream())
    )

    assert result == "1/1"
    assert await scheduled_references(database) == {analytics_jobs.DELIVER_MEMORY_EVENTS}
    assert await pending(database) == []


async def test_a_full_batch_is_followed_at_once(
    database: Database,
    session: AsyncSession,
    database_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backlog clears at a batch a second, not a batch per interval."""
    monkeypatch.setattr(memory_outbox, "BATCH", 2)
    user_id = await student(session)
    await session.commit()
    await owed(database, user_id, "created", "edited", "deleted")

    result = await analytics_jobs.deliver_memory_events(
        with_memory_sink(collaborators(database, database_settings), Sink().stream())
    )

    assert result == "2/2"
    references = await scheduled_references(database)
    assert analytics_jobs.DELIVER_MEMORY_EVENTS in references
    assert len(references) == 2
    async with database.session() as reader:
        assert await reader.scalar(select(func.count()).select_from(PendingMemoryEvent)) == 1
