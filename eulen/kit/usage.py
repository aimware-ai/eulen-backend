"""What a person's Eulen Kit keys were used for (§16.7): the least that answers "is it working,
and what is it costing me?", and never a word of what was asked or answered.

Counted from `kit_requests`, and charged amounts from the ledger row of the work each request
caused, so what is shown is what was charged. **A share is of the plan's own allowance**, the one
`GET /v1/usage` shows the rest of: messages and everything a request generates. Web searches draw
on a pool of their own, are admitted one by one, and carry no reference to the request that made
them, so they are on `GET /v1/usage` and not here.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Final
from zoneinfo import ZoneInfo

from sqlalchemy import Date, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.metering import CreditLedgerEntry
from eulen.agent.models import CouncilSession, DeepResearchRun
from eulen.chat.models import Generation, TurnRequest
from eulen.kit import requests
from eulen.kit.models import KitRequest, KitRequestStatus

FAILURES_SHOWN: Final = 10

_SETTLED_AT_ONCE: Final = 200
"""How many unfinished requests one read brings up to date. Far more than an account can have
running, so it bounds the read and leaves nothing out in practice."""


@dataclass(slots=True)
class Tally:
    """Requests, how many of them failed, and the credits they were charged."""

    requests: int = 0
    failures: int = 0
    credits: Decimal = Decimal(0)

    def add(self, other: Tally) -> None:
        self.requests += other.requests
        self.failures += other.failures
        self.credits += other.credits


@dataclass(frozen=True, slots=True)
class Used:
    """One period's use, in each of the ways it is shown."""

    total: Tally
    keys: dict[uuid.UUID, Tally]
    experiences: dict[str, Tally]
    days: dict[date, Tally]
    """Every day of the period, oldest first, the empty ones included."""

    failures: Sequence[KitRequest]
    """The latest, newest first."""


async def used(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    days: int,
    timezone: ZoneInfo,
    now: datetime,
    key_id: uuid.UUID | None = None,
) -> Used:
    """What the account's keys, or the one `key_id`, did in the last `days` days, today included.
    A day is the person's own, by `timezone`."""
    today = now.astimezone(timezone).date()
    first = today - timedelta(days=days - 1)
    since = datetime(first.year, first.month, first.day, tzinfo=timezone)
    mine = [KitRequest.user_id == user_id, KitRequest.created_at >= since]
    if key_id is not None:
        mine.append(KitRequest.kit_key_id == key_id)

    running = await session.scalars(
        select(KitRequest)
        .where(*mine, KitRequest.status == KitRequestStatus.RUNNING)
        .order_by(KitRequest.created_at)
        .limit(_SETTLED_AT_ONCE)
    )
    await requests.settle(session, running.all())

    paid = func.coalesce(
        KitRequest.reservation_id,
        Generation.reservation_id,
        DeepResearchRun.reservation_id,
        CouncilSession.reservation_id,
    )
    day = cast(func.timezone(timezone.key, KitRequest.created_at), Date)
    rows = await session.execute(
        select(
            KitRequest.kit_key_id,
            KitRequest.experience,
            day,
            func.count(),
            func.count().filter(KitRequest.status == KitRequestStatus.FAILED),
            func.coalesce(func.sum(CreditLedgerEntry.charged_credits), 0),
        )
        .outerjoin(TurnRequest, TurnRequest.id == KitRequest.turn_request_id)
        .outerjoin(Generation, Generation.id == TurnRequest.generation_id)
        .outerjoin(DeepResearchRun, DeepResearchRun.id == KitRequest.deep_research_run_id)
        .outerjoin(CouncilSession, CouncilSession.id == KitRequest.council_session_id)
        .outerjoin(
            CreditLedgerEntry,
            (CreditLedgerEntry.reservation_id == paid) & (CreditLedgerEntry.user_id == user_id),
        )
        .where(*mine)
        .group_by(KitRequest.kit_key_id, KitRequest.experience, day)
    )
    total = Tally()
    keys: dict[uuid.UUID, Tally] = {}
    experiences: dict[str, Tally] = {}
    by_day = {first + timedelta(days=offset): Tally() for offset in range(days)}
    for key, experience, on, count, failed, charged in rows.tuples():
        tally = Tally(count, failed, charged or Decimal(0))
        for place in (
            total,
            keys.setdefault(key, Tally()),
            experiences.setdefault(experience, Tally()),
            by_day[on],
        ):
            place.add(tally)

    failures = await session.scalars(
        select(KitRequest)
        .where(*mine, KitRequest.status == KitRequestStatus.FAILED)
        .order_by(KitRequest.created_at.desc(), KitRequest.id.desc())
        .limit(FAILURES_SHOWN)
    )
    return Used(
        total=total,
        keys=keys,
        experiences=experiences,
        days=by_day,
        failures=failures.all(),
    )


__all__ = ["FAILURES_SHOWN", "Tally", "Used", "used"]
