"""Tinybird: the append-only cost-ledger stream, and the nightly reconciliation read
(§4.5, §25.2).

**Two sinks, and they are not redundant** (§25.2). Postgres holds one `credit_ledger`
row per metered action — transactional, per student, and the record a support
conversation or a refund reads. Tinybird holds one row per **model call**, carrying its
`purpose`, its token counts and its real dollar cost, which is what makes §18.9's
platform-cost register summable item by item rather than an inventory. Neither is a copy
of the other, and the nightly reconciliation compares the part they share.

**Why this exists at all**, in §25.2's own words: Eulen's credit model "currently has no
verification mechanism at all" — it rests on an assumed token baseline, assumed
reasoning multipliers and an entirely assumed Elicit amortization, and nothing separates
internal traffic from student traffic in the cost picture without this. The ledger is
what converts every one of those assumptions into a measurement at the recalibration
trigger.

**Platform-borne calls reach this stream and no bucket** (§18.9). A weekly recap
generation, a readiness probe that touches the inference endpoint, a citation-enforcement
regeneration — each has a `purpose`, none has a student, and none is charged to one.
`user_id` is therefore nullable here and non-null in Postgres, which is the same
distinction stated twice.

**An unconfigured Tinybird is a skipped sink, never a failed request** (§32.44).
Measuring cost must not be able to stop a student's turn: the Postgres ledger is the
transactional record either way, and a dropped analytics row costs a gap in an aggregate
rather than an unmetered action. Ingestion failures are logged and swallowed for exactly
that reason, and the reconciliation is what notices the gap.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final

import httpx2

from config.base import AppSettings

logger = logging.getLogger(__name__)

EVENTS_PATH: Final = "/v0/events"
"""Tinybird's high-frequency append endpoint. NDJSON in, one row per line."""

QUERY_PATH: Final = "/v0/sql"
"""Tinybird's SQL endpoint, used only by the nightly reconciliation.

Never on a user-facing path. §4.5 is explicit that Tinybird is not queried where there
is a hard latency budget; the Dashboard reads pre-materialised rollups instead (§17.1).
"""

INGEST_TIMEOUT: Final = 5.0
QUERY_TIMEOUT: Final = 30.0
"""Timeouts, split because the two calls have opposite shapes: an append that must never
delay a turn, and a nightly aggregate that may legitimately take a while."""


@dataclass(frozen=True, slots=True)
class CostEvent:
    """One model call, as §25.2 requires it recorded.

    Deliberately built from primitives rather than from the metering types. `analytics`
    and `accounts` are both functional areas, and `accounts` already imports this
    package's outbox — so a type flowing the other way would make the two mutually
    dependent for the sake of a serialization detail.
    """

    occurred_at: datetime
    purpose: str
    """§9.4's closed enum, as its wire value. The column every item in §18.9's register
    is summed by."""

    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    real_cost_usd: Decimal

    user_id: str | None = None
    """The student this call is attributed to, or null for a platform-borne call
    (§18.9)."""

    reservation_id: str | None = None
    """The turn this call settles against (§18.6). Null exactly when `user_id` is."""

    action: str | None = None
    """The metered action that caused the call, where there was one."""

    def as_row(self) -> dict[str, Any]:
        """The NDJSON row.

        `real_cost_usd` is serialised as a **string**, not a float. These are figures
        like `0.0000287`, and the whole point of the ledger is that they sum to
        something trustworthy across millions of rows — round-tripping them through a
        binary float on the way into an analytics store would introduce exactly the
        drift the sum exists to measure.
        """
        return {
            "occurred_at": self.occurred_at.isoformat(),
            "purpose": self.purpose,
            "user_id": self.user_id,
            "reservation_id": self.reservation_id,
            "action": self.action,
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "output_tokens": self.output_tokens,
            "real_cost_usd": str(self.real_cost_usd),
        }


@dataclass(frozen=True, slots=True)
class DailyTotals:
    """One day's user-attributed totals, as one side of the reconciliation."""

    day: date
    calls: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    real_cost_usd: Decimal


class CostLedgerStream:
    """The Tinybird half of §25.2's ledger.

    Configuration is checked at construction and never again per call, so an
    unconfigured deployment costs one boolean on the hot path rather than a repeated
    lookup — and so `is_configured` can answer honestly without a round trip, which is
    the distinction §32.44 keeps between "not configured" and "configured but failing".
    """

    def __init__(
        self,
        client: httpx2.AsyncClient,
        *,
        api_url: str | None,
        token: str | None,
        datasource: str,
    ) -> None:
        self._client = client
        self._api_url = api_url.rstrip("/") if api_url else None
        self._token = token
        self._datasource = datasource

    @property
    def is_configured(self) -> bool:
        """Whether both the endpoint and the token were supplied. No I/O."""
        return self._api_url is not None and self._token is not None

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    async def record(self, *events: CostEvent) -> bool:
        """Append cost events. Returns whether they were sent.

        **Never raises.** An analytics append is not allowed to fail a student's turn:
        §25.2 exists to measure the cost of work, not to gate it. A failure is logged
        without the payload — the rows carry a `user_id` and §25.1 redacts at the
        logging boundary rather than at call sites — and the nightly reconciliation is
        what turns a persistent failure into a visible discrepancy rather than a silent
        one.
        """
        if not events:
            return False
        if not self.is_configured:
            return False

        body = "\n".join(json.dumps(event.as_row(), separators=(",", ":")) for event in events)
        try:
            response = await self._client.post(
                f"{self._api_url}{EVENTS_PATH}",
                params={"name": self._datasource},
                content=body.encode("utf-8"),
                headers=self._headers(),
                timeout=INGEST_TIMEOUT,
            )
            response.raise_for_status()
        except (httpx2.HTTPError, httpx2.InvalidURL) as error:
            logger.warning(
                "Cost-ledger append failed",
                extra={"analytics_error": type(error).__name__, "event_count": len(events)},
            )
            return False
        return True

    async def daily_totals(self, day: date) -> DailyTotals | None:
        """The stream's own totals for one day, for reconciliation (§25.2).

        Restricted to **user-attributed** rows. Platform-borne calls exist only in this
        stream, so including them would guarantee a discrepancy against Postgres on
        every run and make the check useless — a reconciliation that never agrees is a
        reconciliation nobody reads.

        Returns `None` when Tinybird is not configured or does not answer, which the
        caller reports as an unreconciled day rather than as a reconciled one.
        """
        if not self.is_configured:
            return None

        query = (
            "SELECT count() AS calls, "
            "sum(input_tokens) AS input_tokens, "
            "sum(cached_input_tokens) AS cached_input_tokens, "
            "sum(output_tokens) AS output_tokens, "
            "sum(toDecimal128(real_cost_usd, 10)) AS real_cost_usd "
            f"FROM {self._datasource} "
            f"WHERE toDate(occurred_at) = toDate('{day.isoformat()}') "
            "AND user_id IS NOT NULL "
            "FORMAT JSON"
        )
        try:
            response = await self._client.get(
                f"{self._api_url}{QUERY_PATH}",
                params={"q": query},
                headers=self._headers(),
                timeout=QUERY_TIMEOUT,
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx2.HTTPError, httpx2.InvalidURL, ValueError) as error:
            logger.warning(
                "Cost-ledger reconciliation query failed",
                extra={"analytics_error": type(error).__name__},
            )
            return None

        rows = payload.get("data") if isinstance(payload, dict) else None
        if not rows:
            return DailyTotals(
                day=day,
                calls=0,
                input_tokens=0,
                cached_input_tokens=0,
                output_tokens=0,
                real_cost_usd=Decimal(0),
            )
        row = rows[0]
        return DailyTotals(
            day=day,
            calls=int(row.get("calls") or 0),
            input_tokens=int(row.get("input_tokens") or 0),
            cached_input_tokens=int(row.get("cached_input_tokens") or 0),
            output_tokens=int(row.get("output_tokens") or 0),
            real_cost_usd=Decimal(str(row.get("real_cost_usd") or "0")),
        )


def build_cost_ledger_stream(settings: AppSettings, http: httpx2.AsyncClient) -> CostLedgerStream:
    """§25.2's Tinybird sink. Unconfigured is a skipped sink, never a failed request."""
    return CostLedgerStream(
        http,
        api_url=settings.analytics_api_url,
        token=settings.analytics_token,
        datasource=settings.analytics_cost_ledger_datasource,
    )
