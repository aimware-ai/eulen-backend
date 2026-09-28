"""The company-wide spend fuse: a daily dollar ceiling per billing account (§18.9, §25.3).

**What it is for, precisely.** A student's own spending is already bounded exactly: every
action is held before it runs, charged what it cost, and drawn from windows sized so a paid
tier's worst month costs at most half its price (§18.1). What those bounds cannot see is
spend that no student's window pays for, or that escaped metering — a retry loop in a
worker, a platform job run too wide, a defect that calls a vendor outside the metered path,
an evaluation left running, or simply more students at once than a vendor contract was
bought for. This fuse is the backstop for all of those, and it is deliberately blunt: it
counts every priced line for an account, whoever it is attributed to, and when an account's
UTC day reaches its ceiling it stops Eulen calling that account until the day turns.

**It trips before the money is spent, not after the invoice.** Every call site that reaches
a billed account asks `closed` first — the retrieval pacer for every content vendor, the
fetch ladder's meter for the hosted scraper and browser, the diagram render, uploads for OCR
and transcription, and the metered inference path for the model provider — and a closed
account degrades exactly as an absent one does (§32.44): a rung reports that it paced itself
out, a turn fails honestly and releases its hold.

**It warns before it trips.** Crossing half an account's ceiling logs a warning and crossing
four-fifths logs an error, which Sentry turns into an event (`OPERATIONS.md` §4); reaching it
logs an error naming the account. Each is logged once, by the write that crossed it.

**Infrastructure posture: it fails open.** A broker that cannot be reached leaves the fuse
unable to count, and the pacing gate beside it makes the same trade for the same reason
(§21.4): the vendor-side limits configured in `OPERATIONS.md` §7 are the layer that holds
when this one cannot. Metering itself never waits on the fuse — recording spend is not
allowed to gate the work it records (§32.44).

**Counted in micro-dollars.** An integer `INCRBY` is exact and atomic; a floating counter
would drift, and a Lua script would buy nothing an atomic increment does not already give.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Final

from eulen.data.redis import KeyRole, RedisConnection, namespaced_key

logger = logging.getLogger(__name__)

SEGMENT: Final = "spend"

MICRO: Final = Decimal(1_000_000)
"""Micro-dollars per dollar: the counter's unit."""

WARN_SHARE: Final = Decimal("0.5")
ALARM_SHARE: Final = Decimal("0.8")

RETENTION: Final = timedelta(days=3)
"""How long a day's counter outlives its day: long enough to read yesterday's total the
morning after, short enough that the keyspace holds only what is useful."""


class UnknownSpendAccountError(ValueError):
    """A ceiling was configured for an account nothing bills under.

    A boot failure rather than a silent no-op, for the reason `DISABLED_RETRIEVAL_PROVIDERS`
    gives: an operator who believed a ceiling was in force for a misspelt account would be
    running without one.
    """

    def __init__(self, unknown: frozenset[str], known: frozenset[str]) -> None:
        super().__init__(
            f"Spend ceilings name accounts nothing bills under: {sorted(unknown)}. "
            f"Known accounts: {sorted(known)}."
        )


def micros(usd: Decimal) -> int:
    """`usd` in whole micro-dollars, rounded up — a ceiling is never under-counted."""
    return int((usd * MICRO).to_integral_value(rounding=ROUND_CEILING))


class SpendFuse:
    """Per-account, per-UTC-day spend against a configured ceiling."""

    def __init__(
        self,
        connection: RedisConnection,
        ceilings: Mapping[str, Decimal],
        *,
        accounts: frozenset[str],
    ) -> None:
        unknown = frozenset(ceilings) - accounts
        if unknown:
            raise UnknownSpendAccountError(unknown, accounts)
        self._connection = connection
        self._ceilings = {account: micros(usd) for account, usd in ceilings.items()}

    def ceiling(self, account: str) -> Decimal | None:
        """The account's daily ceiling in dollars, or `None` where none is configured."""
        limit = self._ceilings.get(account)
        return None if limit is None else Decimal(limit) / MICRO

    def _key(self, account: str, at: datetime) -> str:
        return namespaced_key(KeyRole.CREDIT_BUCKET, SEGMENT, account, at.strftime("%Y%m%d"))

    async def spend(self, account: str, usd: Decimal, at: datetime) -> None:
        """Count `usd` against `account`'s day, and log any threshold the count crossed.

        Never raises: recording spend must not fail the work that incurred it.
        """
        amount = micros(usd)
        if amount <= 0 or not self._connection.is_configured:
            return
        key = self._key(account, at)
        try:
            client = self._connection.client
            total = int(await client.incrby(key, amount))
            if total == amount:
                await client.expire(key, int((RETENTION).total_seconds()))
        except Exception:
            logger.warning(
                "Spend could not be counted against the fuse",
                exc_info=True,
                extra={"spend_account": account},
            )
            return
        limit = self._ceilings.get(account)
        if limit is None:
            return
        before = total - amount
        extra = {
            "spend_account": account,
            "spend_today_usd": str(Decimal(total) / MICRO),
            "spend_ceiling_usd": str(Decimal(limit) / MICRO),
        }
        if before < limit <= total:
            logger.error("A spend fuse has tripped; the account is closed for the day", extra=extra)
        elif before < limit * ALARM_SHARE <= total:
            logger.error("An account has spent four-fifths of its daily ceiling", extra=extra)
        elif before < limit * WARN_SHARE <= total:
            logger.warning("An account has spent half of its daily ceiling", extra=extra)

    async def closed(self, account: str, at: datetime) -> bool:
        """Whether `account` has reached its ceiling for `at`'s UTC day.

        `False` where no ceiling is configured and where the broker cannot be read — the
        fuse fails open (see this module's docstring).
        """
        limit = self._ceilings.get(account)
        if limit is None or not self._connection.is_configured:
            return False
        try:
            raw = await self._connection.client.get(self._key(account, at))
        except Exception:
            logger.warning(
                "The spend fuse could not be read; the call proceeds",
                exc_info=True,
                extra={"spend_account": account},
            )
            return False
        return raw is not None and int(raw) >= limit


__all__ = ["SpendFuse", "UnknownSpendAccountError", "micros"]
