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

from eulen.accounts.errors import ErrorCode
from eulen.accounts.metering import CreditLedgerEntry
from eulen.agent.models import CouncilSession, DeepResearchRun
from eulen.chat.models import Generation, TurnRequest
from eulen.kit import requests
from eulen.kit.envelopes import INTERNAL, fault
from eulen.kit.models import KitRequest, KitRequestStatus
from eulen.kit.runners import NOT_MADE

FAILURES_SHOWN: Final = 10

_BROKEN: Final = (
    ErrorCode.PROVIDER_UNAVAILABLE.value,
    fault(ErrorCode.PROVIDER_UNAVAILABLE.value).code,
    ErrorCode.EMPTY_RESPONSE.value,
    ErrorCode.OUTPUT_TRUNCATED.value,
    INTERNAL,
    NOT_MADE,
)
"""How work fails that had no row of its own to say that it had begun (a draft, a card set)."""

_FAILED: Final = (KitRequest.status == KitRequestStatus.FAILED) & (
    KitRequest.error_code.in_(_BROKEN)
    | KitRequest.error_code.is_(None)
    | KitRequest.turn_request_id.is_not(None)
    | KitRequest.deep_research_run_id.is_not(None)
    | KitRequest.council_session_id.is_not(None)
)
"""A failure: Eulen took the request on and did not answer it. One that was refused before any work
began (wait, the allowance is used up, a value that cannot be honoured) is a request and not a
failure. Its caller was told, and its row keeps the code under its reference."""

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
            func.count().filter(_FAILED),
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
        .where(*mine, _FAILED)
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
