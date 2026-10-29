"""The durable outbox behind §11.6's memory event log.

**A memory event is written in the transaction that made the change, and sent after it.**
The log is an append-only Tinybird datasource, outside any transaction, so an event sent
from inside one would stand when the change it describes rolled back — and the send, an HTTP
call, would hold the student's account lock (`memory.service.add` takes it) for as long as the
sink took to answer. Each event is instead a row here, inserted beside the change and kept or
discarded with it; `drain` sends committed rows in batches from a scheduled job
(`analytics.jobs.deliver_memory_events`), so no write path ever waits on the sink.

**At least once, and bounded.** A batch the sink refused stays, due again after
`retry.retry_delay`'s backoff; a delivered batch is deleted, which is the whole of its
acknowledgement. A crash between the append and the delete sends that batch twice — an
analytics copy may count a transition twice, the live store (`user_memories`) never does.
A row still undelivered after `MAX_ATTEMPTS` is given up with an error log, so a sink that
rejects it forever costs one alert rather than a table that grows without end.

**An unconfigured sink drains to nothing** (§32.44): the rows due are deleted unsent, which is
exactly what became of an event before this table existed. Nothing reads them back:
Tinybird is never the live store (§11.6), and this table is only the queue in front of it.

**It carries no content**, for the reason `streams.MemoryEvent` gives: a student's hard delete
(§4.6) must not leave a copy of what they deleted anywhere, including here.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy import Index, Integer, delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from eulen.accounts.events.retry import retry_delay
from eulen.accounts.events.streams import MemoryEvent, TinybirdStream
from eulen.data.base import Base

logger = logging.getLogger(__name__)

BATCH: Final = 500
"""Events one drain sends, as one NDJSON append.

Tinybird's events endpoint takes many rows per request, so a batch is one round trip; bounded
so that one drain holds its claimed rows for a single request's time and a backlog is cleared
by successive passes (`analytics.jobs.DRAIN_FOLLOW_UP`), not by one unbounded transaction.
"""

MAX_ATTEMPTS: Final = 20
"""Sends a row may fail before it is given up.

Under `retry.retry_delay` — thirty seconds doubling to a six-hour ceiling — twenty attempts
span about three days: longer than any outage worth waiting out, and short enough that a sink
refusing a row for good is noticed as an alert rather than as a queue that never empties.
"""


class PendingMemoryEvent(Base):
    """One memory transition not yet in the event log (§11.6).

    **Not a user-scoped table, and no foreign key to `users`, deliberately** (founder decision
    2026-10-22). A key would make every insert here take `FOR KEY SHARE` on the student's
    `users` row, and that row is what `lock_account` holds `FOR UPDATE` while the judge makes
    room (`memory.service.make_room`). A panel edit holding the fact's row lock and then
    recording its event would wait on the account lock while the judge, holding it, waited on
    the fact: a deadlock, measured in `tests/eulen/memory/test_ceiling.py`. The row carries ids
    only and is deleted once sent, so the key would protect nothing. Without the key the column
    is not §4.2's `user_id` — "this row is that student's data" — but `subject_user_id`: the
    account an event is *about*, as `account_exports.subject_user_id` is, so no user-scoped read
    reaches this queue and the convention's name keeps meaning what it says.
    """

    __tablename__ = "memory_event_outbox"
    __table_args__ = (
        Index("ix_memory_event_outbox_subject_user_id", "subject_user_id"),
        Index("ix_memory_event_outbox_next_attempt_at", "next_attempt_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    subject_user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """The account whose memory changed — the fact's own `user_id`, copied in the transaction
    that changed it. Sent to the log as the event's `user_id` (`streams.MemoryEvent`)."""

    occurred_at: Mapped[datetime] = mapped_column(nullable=False)
    """When the transition happened — the event's own time, kept across every retry."""

    memory_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """The fact it happened to. No foreign key: a deleted fact's event outlives the fact."""

    action: Mapped[str] = mapped_column(nullable=False)
    category: Mapped[str] = mapped_column(nullable=False)
    actor: Mapped[str] = mapped_column(nullable=False)
    """`streams.MemoryEvent`'s fields, as the log will carry them."""

    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)
    """Sends that failed. Zero for a row no drain has tried yet."""

    next_attempt_at: Mapped[datetime] = mapped_column(nullable=False)
    """When a drain may next take this row: `occurred_at` at first, then the backoff."""

    def as_event(self) -> MemoryEvent:
        return MemoryEvent(
            occurred_at=self.occurred_at,
            user_id=str(self.subject_user_id),
            memory_id=str(self.memory_id),
            action=self.action,
            category=self.category,
            actor=self.actor,
        )


def record(
    session: AsyncSession,
    *,
    occurred_at: datetime,
    subject_user_id: uuid.UUID,
    memory_id: uuid.UUID,
    action: str,
    category: str,
    actor: str,
) -> None:
    """Owe the log one transition, in `session`'s transaction. Does not flush or commit.

    Committed with the change, or discarded with it: the row exists exactly when the
    transition does.
    """
    session.add(
        PendingMemoryEvent(
            occurred_at=occurred_at,
            subject_user_id=subject_user_id,
            memory_id=memory_id,
            action=action,
            category=category,
            actor=actor,
            next_attempt_at=occurred_at,
        )
    )


@dataclass(frozen=True, slots=True)
class MemoryDrain:
    """What one drain did with the rows it took."""

    claimed: int = 0
    delivered: int = 0
    dropped: int = 0
    """Deleted unsent because no sink is configured (§32.44)."""

    retrying: int = 0
    abandoned: int = 0
    """Given up after `MAX_ATTEMPTS`."""


async def drain(session: AsyncSession, stream: TinybirdStream, now: datetime) -> MemoryDrain:
    """Send one batch of due events. Does not commit; the caller owns the transaction.

    The batch is taken `FOR UPDATE SKIP LOCKED`, oldest first, so two drains running at once
    send disjoint rows; the locks are this table's alone and are held for one append.
    """
    rows = list(
        (
            await session.execute(
                select(PendingMemoryEvent)
                .where(PendingMemoryEvent.next_attempt_at <= now)
                .order_by(PendingMemoryEvent.occurred_at, PendingMemoryEvent.id)
                .limit(BATCH)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return MemoryDrain()
    if not stream.is_configured:
        await _remove(session, rows)
        return MemoryDrain(claimed=len(rows), dropped=len(rows))
    if await stream.append(*(row.as_event() for row in rows)):
        await _remove(session, rows)
        return MemoryDrain(claimed=len(rows), delivered=len(rows))

    exhausted = [row for row in rows if row.attempts + 1 >= MAX_ATTEMPTS]
    for row in rows:
        row.attempts += 1
        row.next_attempt_at = now + retry_delay(row.attempts)
    if exhausted:
        await _remove(session, exhausted)
        # `error`: the one outcome here a person must look at — every other failure retries
        # itself. Ids and counts only; the row carries nothing more and the log needs nothing
        # more to find the sink's own record of why.
        logger.error(
            "Memory events were given up after repeated failed sends",
            extra={"abandoned_count": len(exhausted), "max_attempts": MAX_ATTEMPTS},
        )
    await session.flush()
    return MemoryDrain(
        claimed=len(rows), retrying=len(rows) - len(exhausted), abandoned=len(exhausted)
    )


async def _remove(session: AsyncSession, rows: list[PendingMemoryEvent]) -> None:
    await session.execute(
        delete(PendingMemoryEvent).where(PendingMemoryEvent.id.in_([row.id for row in rows])),
        execution_options={"synchronize_session": False},
    )
    for row in rows:
        session.expunge(row)


__all__ = [
    "BATCH",
    "MAX_ATTEMPTS",
    "MemoryDrain",
    "PendingMemoryEvent",
    "drain",
    "record",
]
