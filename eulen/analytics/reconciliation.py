"""The nightly reconciliation of the cost ledger's two halves (§25.2).

`ledger_lines` in Postgres is the system of record: every cost a student's action caused,
priced and attributed, written in the same transaction that charged for it. The Tinybird
stream is the analytical copy, appended after the ledger commits and allowed to fail
without failing the work (§0.3, §32.44). An append that failed, or a line written by a path
that forgot to stream it, makes the two disagree — and nothing else would ever notice.

**Same population, so they must agree exactly.** The stream's side is restricted to
user-attributed rows (`CostLedgerStream.daily_totals`); every one of those is a ledger line,
and every ledger line belongs to a student. Attribution is deliberately not compared: a
release re-attributes a line in Postgres after it was streamed as the student's, and both
sides still count it once.

**A day is reconciled once it is over**, with a margin for appends still in flight: the job
runs after `RECONCILIATION_DELAY` past midnight UTC and checks the day before.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.events.tinybird import CostLedgerStream, DailyTotals
from eulen.accounts.metering import COST_SCALE, LedgerLine

logger = logging.getLogger(__name__)

RECONCILIATION_DELAY: Final = timedelta(hours=2)
"""How long after a day ends before it is reconciled — room for the last appends of the
day to land, which are sent after their ledger write commits."""

_USD_QUANTUM: Final = Decimal(1).scaleb(-COST_SCALE)


@dataclass(frozen=True, slots=True)
class Reconciliation:
    """One day's two sides, and whether they agree."""

    day: date
    ledger: DailyTotals
    stream: DailyTotals | None
    """`None` where the stream could not be read — an unreconciled day, never a
    reconciled one."""

    @property
    def differences(self) -> tuple[str, ...]:
        """Every measure on which the two sides disagree, as readable lines."""
        if self.stream is None:
            return ()
        pairs = {
            "calls": (self.ledger.calls, self.stream.calls),
            "input_tokens": (self.ledger.input_tokens, self.stream.input_tokens),
            "cached_input_tokens": (
                self.ledger.cached_input_tokens,
                self.stream.cached_input_tokens,
            ),
            "output_tokens": (self.ledger.output_tokens, self.stream.output_tokens),
            "real_cost_usd": (
                self.ledger.real_cost_usd.quantize(_USD_QUANTUM),
                self.stream.real_cost_usd.quantize(_USD_QUANTUM),
            ),
        }
        return tuple(
            f"{name}: ledger {ours} vs stream {theirs}"
            for name, (ours, theirs) in pairs.items()
            if ours != theirs
        )

    @property
    def reconciled(self) -> bool:
        return self.stream is not None and not self.differences


async def ledger_totals(session: AsyncSession, day: date) -> DailyTotals:
    """The system of record's totals for one UTC day."""
    start = datetime.combine(day, time.min, tzinfo=UTC)
    row = (
        await session.execute(
            select(
                func.count(),
                func.coalesce(func.sum(LedgerLine.input_tokens), 0),
                func.coalesce(func.sum(LedgerLine.cached_input_tokens), 0),
                func.coalesce(func.sum(LedgerLine.output_tokens), 0),
                func.coalesce(func.sum(LedgerLine.usd), 0),
            ).where(
                LedgerLine.occurred_at >= start,
                LedgerLine.occurred_at < start + timedelta(days=1),
            )
        )
    ).one()
    return DailyTotals(
        day=day,
        calls=int(row[0]),
        input_tokens=int(row[1]),
        cached_input_tokens=int(row[2]),
        output_tokens=int(row[3]),
        real_cost_usd=Decimal(row[4]),
    )


async def reconcile(session: AsyncSession, stream: CostLedgerStream, day: date) -> Reconciliation:
    """Compare one day's two halves, and log the verdict — at `error` where they disagree,
    because a cost the stream lost is one every §25.3 metric and §18.9 register understates.

    The stream is asked first, while `session` has opened nothing: no connection waits on it.
    """
    streamed = await stream.daily_totals(day)
    result = Reconciliation(day=day, ledger=await ledger_totals(session, day), stream=streamed)
    if result.stream is None:
        logger.warning(
            "Cost ledger not reconciled: the stream could not be read",
            extra={"reconciliation_day": day.isoformat()},
        )
    elif result.differences:
        logger.error(
            "Cost ledger halves disagree",
            extra={
                "reconciliation_day": day.isoformat(),
                "reconciliation_differences": list(result.differences),
            },
        )
    else:
        logger.info(
            "Cost ledger reconciled",
            extra={"reconciliation_day": day.isoformat(), "ledger_lines": result.ledger.calls},
        )
    return result


def next_run(now: datetime) -> datetime:
    """When the next day becomes reconcilable: the coming midnight UTC plus the delay."""
    today = datetime.combine(now.astimezone(UTC).date(), time.min, tzinfo=UTC)
    candidate = today + RECONCILIATION_DELAY
    return candidate if candidate > now else candidate + timedelta(days=1)


__all__ = [
    "RECONCILIATION_DELAY",
    "Reconciliation",
    "ledger_totals",
    "next_run",
    "reconcile",
]
