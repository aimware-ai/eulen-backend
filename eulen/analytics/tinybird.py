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
reasoning multipliers and an entirely assumed Deep Research amortization, and nothing separates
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

**Every row carries `activity` as well as `purpose`** (§32.72, §4.5). The second
dimension is what makes §18.9's register — product cost and the eight Group D development
activities alike — one `GROUP BY` on one stream rather than two systems. See
`eulen/analytics/activity.py` for why it is a dimension and not a `purpose`.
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
from eulen.analytics.activity import Activity, ActivityMisattributedError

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

    thread_depth: int | None = None
    """How deep into its conversation the turn that caused this call sat (§25.3).

    1-based; `None` for a call with no turn behind it. Every call a turn makes carries the
    same value, so a depth aggregate sums the turn's whole cost rather than its generation
    alone -- which matters, because the auxiliary work is 23% of a long conversation's cost
    and settles on a different path from the answer.
    """

    language: str | None = None
    """The student's interface language, for §22.1.1's cost dimension."""

    passage_count: int | None = None
    """Retrieved passages in region B on this turn; `0` ungrounded, `None` where no turn."""

    activity: Activity = Activity.PRODUCT
    """§32.72's second dimension: which piece of work this spend belongs to.

    Defaulted to `product` rather than required, because that is what every call on the
    request path is and there are far more of those than there will ever be development
    runs. The default is safe in the one direction that matters: a call that forgets to
    say is counted as product cost, which overstates the product and understates
    development — the direction that cannot make a margin look better than it is.
    """

    def __post_init__(self) -> None:
        """Refuse a student-attributed row that claims a development activity (§32.72).

        **This is the acceptance criterion "no student turn can carry any other value",
        implemented rather than documented.** A `user_id` means a student's turn caused
        this call; a Group D activity means it was development spend with no student at
        all. A row asserting both is not a row with a wrong label — it is two mutually
        exclusive facts, and it would corrupt §18.9's register in the one way that cannot
        be corrected afterwards, because by the time anyone reads the aggregate the row
        is already in an append-only store.

        Raising here rather than in each recording path is deliberate: this is the one
        place every row passes through, so no future caller can route around it.
        """
        if self.user_id is not None and self.activity is not Activity.PRODUCT:
            raise ActivityMisattributedError(
                f"A cost row attributed to a student cannot carry activity "
                f"{self.activity.value!r}. §18.9 Group D spend has no student, and "
                "§32.72 makes `product` the only value a request-path call may carry."
            )

    def as_row(self) -> dict[str, Any]:
        """The NDJSON row.

        `real_cost_usd` is serialised as a **string**, not a float. These are figures
        like `0.0000287`, and the whole point of the ledger is that they sum to
        something trustworthy across millions of rows — round-tripping them through a
        binary float on the way into an analytics store would introduce exactly the
        drift the sum exists to measure.

        **One row shape, whichever path produced it** (§32.72). The in-application
        platform-call path and the offline development-spend recorder both build a
        `CostEvent` and both serialise through here, so a reader cannot tell which wrote
        a row and no aggregate has to union two sources.
        """
        return {
            "occurred_at": self.occurred_at.isoformat(),
            "purpose": self.purpose,
            "activity": self.activity.value,
            "user_id": self.user_id,
            "reservation_id": self.reservation_id,
            "action": self.action,
            "thread_depth": self.thread_depth,
            "language": self.language,
            "passage_count": self.passage_count,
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


@dataclass(frozen=True, slots=True)
class ActivityTotals:
    """One `activity`'s spend over a window — §18.9's register, as a number (§32.72).

    Carries the same measures the register is stated in. Nothing here is per-user: a
    Group D activity has no student, and the `product` row aggregates every student
    together, so a per-user breakdown would be a different question answered by the
    Postgres ledger.
    """

    activity: Activity
    calls: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    real_cost_usd: Decimal


@dataclass(frozen=True, slots=True)
class AuxiliaryShare:
    """What the auxiliary work around real turns actually cost (§18.3, §33.1 item 2).

    The raw material for `w_aux`'s first calibration, kept as measured quantities rather
    than as a coefficient: turning dollars into credits needs the baseline that *defines*
    a credit (§18.3), which is metering's to state and not this stream's.
    """

    turns: int
    """Distinct reservations seen in the window — the denominator."""

    auxiliary_calls: int
    """How many auxiliary calls those turns caused. Reported beside the cost because a
    coefficient that moved because the *number* of auxiliary calls changed is a different
    finding from one that moved because each got more expensive."""

    auxiliary_cost_usd: Decimal
    primary_cost_usd: Decimal
    """Everything that was not auxiliary — the turns' own generations. Carried so the
    overhead can be read as a ratio as well as an absolute, which is the form §18.3's
    "effective messages per window" question is actually asked in."""


@dataclass(frozen=True, slots=True)
class DepthBand:
    """What turns at one conversation depth cost (§25.3, §18.3).

    One row per depth, which is what makes both questions answerable from the same
    aggregate: the **cost** question reads `cost_usd / turns`, and the **distribution**
    question reads `turns` as a survival curve -- the turns recorded at depth k are
    exactly the conversations that reached depth k, so `turns[k] / turns[1]` is the
    fraction of conversations that got at least that far.

    That second reading is the reason depth is stored as an ordinal and not a thread id
    (`accounts/ledger.TurnDimensions`): the distribution falls out without anything in the
    analytics store being able to reassemble a student's conversation.
    """

    depth: int
    turns: int
    """Distinct reservations at this depth -- conversations that reached it."""

    calls: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    cost_usd: Decimal

    @property
    def cost_per_turn_usd(self) -> Decimal:
        return self.cost_usd / self.turns if self.turns else Decimal(0)

    @property
    def cached_share(self) -> float:
        """How much of this depth's input the prefix cache served.

        The measure §8.2's region-B placement is judged by: a grounded turn invalidates
        everything after region B, and this is where that shows up as money.
        """
        total = self.input_tokens + self.cached_input_tokens
        return self.cached_input_tokens / total if total else 0.0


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
        rows = await self._rows(query)
        if rows is None:
            return None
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

    async def activity_totals(self, *, since: date, until: date) -> tuple[ActivityTotals, ...]:
        """§18.9's register over a window, one row per `activity` (§32.72).

        **This is what turns the register from an inventory into a number.** Every Group D
        activity is summable on its own and against the others, and `product` sits beside
        them on the same stream — so "what did the product cost" and "what did developing
        it cost" are one `GROUP BY` apart, which is the specific property §32.72 ruled out
        a per-activity datasource in order to keep.

        `until` is inclusive, because the caller thinks in whole days and a half-open
        upper bound on a date is the kind of off-by-one nobody notices in an aggregate.

        Returns an empty tuple when Tinybird is not configured or does not answer, which
        a caller reports as "no measurement" rather than as "no spend". The two are not
        the same fact and a zero would assert the wrong one.
        """
        if not self.is_configured:
            return ()

        query = (
            "SELECT activity, count() AS calls, "
            "sum(input_tokens) AS input_tokens, "
            "sum(cached_input_tokens) AS cached_input_tokens, "
            "sum(output_tokens) AS output_tokens, "
            "sum(toDecimal128(real_cost_usd, 10)) AS real_cost_usd "
            f"FROM {self._datasource} "
            f"WHERE toDate(occurred_at) >= toDate('{since.isoformat()}') "
            f"AND toDate(occurred_at) <= toDate('{until.isoformat()}') "
            "GROUP BY activity ORDER BY activity FORMAT JSON"
        )
        rows = await self._rows(query)
        if rows is None:
            return ()

        totals: list[ActivityTotals] = []
        for row in rows:
            name = str(row.get("activity") or "")
            if name not in set(Activity):
                # A value this deployment does not know is a row written by a newer
                # build, not a value to coerce into `product`. Skipping it keeps the
                # register honest about what it can classify; folding it into a known
                # member would silently misattribute somebody else's spend.
                logger.warning("Unrecognised cost activity skipped", extra={"activity": name})
                continue
            totals.append(
                ActivityTotals(
                    activity=Activity(name),
                    calls=int(row.get("calls") or 0),
                    input_tokens=int(row.get("input_tokens") or 0),
                    cached_input_tokens=int(row.get("cached_input_tokens") or 0),
                    output_tokens=int(row.get("output_tokens") or 0),
                    real_cost_usd=Decimal(str(row.get("real_cost_usd") or "0")),
                )
            )
        return tuple(totals)

    async def auxiliary_share(
        self, *, since: date, until: date, auxiliary_purposes: frozenset[str]
    ) -> AuxiliaryShare | None:
        """`w_aux`'s measured input: auxiliary spend against the turns that caused it
        (§18.3, §33.1 item 2).

        §18.3 initialises the auxiliary coefficient at 0.4 credits and §33.1 item 2 says
        it is "measured directly from §25.2's ledger as soon as real traffic exists".
        This is that measurement's raw material, and it is available from this stream
        alone: every auxiliary call carries the **triggering turn's** `reservation_id`
        (§18.6), so grouping the stream by purpose over a set of reservations separates
        what a turn's own generation cost from what the work around it cost.

        Restricted to user-attributed rows, because `w_aux` is a coefficient on a
        student's turn. A platform-borne call has no turn to be an overhead *of*.

        Returns `None` when Tinybird is not configured or does not answer — an
        unmeasured coefficient, not a measured zero.
        """
        if not self.is_configured:
            return None

        auxiliary = ", ".join(f"'{purpose}'" for purpose in sorted(auxiliary_purposes))
        query = (
            "SELECT countDistinct(reservation_id) AS turns, "
            f"sumIf(toDecimal128(real_cost_usd, 10), purpose IN ({auxiliary})) "
            "AS auxiliary_cost_usd, "
            f"sumIf(toDecimal128(real_cost_usd, 10), purpose NOT IN ({auxiliary})) "
            "AS primary_cost_usd, "
            f"countIf(purpose IN ({auxiliary})) AS auxiliary_calls "
            f"FROM {self._datasource} "
            f"WHERE toDate(occurred_at) >= toDate('{since.isoformat()}') "
            f"AND toDate(occurred_at) <= toDate('{until.isoformat()}') "
            "AND user_id IS NOT NULL AND reservation_id IS NOT NULL "
            "FORMAT JSON"
        )
        rows = await self._rows(query)
        if rows is None:
            return None
        row = rows[0] if rows else {}
        return AuxiliaryShare(
            turns=int(row.get("turns") or 0),
            auxiliary_calls=int(row.get("auxiliary_calls") or 0),
            auxiliary_cost_usd=Decimal(str(row.get("auxiliary_cost_usd") or "0")),
            primary_cost_usd=Decimal(str(row.get("primary_cost_usd") or "0")),
        )

    async def depth_bands(
        self, *, since: date, until: date, language: str | None = None
    ) -> tuple[DepthBand, ...]:
        """Cost and volume per conversation depth (§25.3).

        **The measurement §18.3's flat per-turn weight cannot see.** A turn's cost grows
        with the history it re-transmits, so what a turn costs at depth 40 is not what it
        costs at depth 1 -- and the credit model charges the same for both. This is the
        query that says by how much, and how often it happens.

        Every call a turn made carries the turn's depth, including the auxiliary work that
        settles after it (§11.3), so a band sums a turn's whole cost rather than its
        generation alone. That matters at depth: auxiliary is a fifth of a long
        conversation's cost and reaches this stream by a different path from the answer.

        Returns an empty tuple when Tinybird is not configured or does not answer -- an
        unmeasured distribution, never an empty one presented as measured.
        """
        if not self.is_configured:
            return ()

        clause = f"AND language = '{language}' " if language is not None else ""
        query = (
            "SELECT thread_depth AS depth, countDistinct(reservation_id) AS turns, "
            "count() AS calls, sum(input_tokens) AS input_tokens, "
            "sum(cached_input_tokens) AS cached_input_tokens, "
            "sum(output_tokens) AS output_tokens, "
            "sum(toDecimal128(real_cost_usd, 10)) AS cost_usd "
            f"FROM {self._datasource} "
            f"WHERE toDate(occurred_at) >= toDate('{since.isoformat()}') "
            f"AND toDate(occurred_at) <= toDate('{until.isoformat()}') "
            "AND user_id IS NOT NULL AND thread_depth IS NOT NULL "
            f"{clause}"
            "GROUP BY depth ORDER BY depth FORMAT JSON"
        )
        rows = await self._rows(query)
        if not rows:
            return ()
        return tuple(
            DepthBand(
                depth=int(row["depth"]),
                turns=int(row.get("turns") or 0),
                calls=int(row.get("calls") or 0),
                input_tokens=int(row.get("input_tokens") or 0),
                cached_input_tokens=int(row.get("cached_input_tokens") or 0),
                output_tokens=int(row.get("output_tokens") or 0),
                cost_usd=Decimal(str(row.get("cost_usd") or "0")),
            )
            for row in rows
        )

    async def _rows(self, query: str) -> list[dict[str, Any]] | None:
        """Run one aggregate and return its rows, or `None` where it could not be run.

        Shared by the three read paths above rather than repeated in each, because the
        failure posture is the same in all three and is the part that is easy to get
        subtly different: a query that could not run must be distinguishable from one
        that ran and found nothing (§32.44), and a read that raised would turn a missing
        measurement into a failed job.
        """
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
                "Cost-ledger aggregate failed",
                extra={"analytics_error": type(error).__name__},
            )
            return None
        data = payload.get("data") if isinstance(payload, dict) else None
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def build_cost_ledger_stream(settings: AppSettings, http: httpx2.AsyncClient) -> CostLedgerStream:
    """§25.2's Tinybird sink. Unconfigured is a skipped sink, never a failed request."""
    return CostLedgerStream(
        http,
        api_url=settings.analytics_api_url,
        token=settings.analytics_token,
        datasource=settings.analytics_cost_ledger_datasource,
    )
