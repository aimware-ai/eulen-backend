"""§4.5's append-only Tinybird streams, and the one mechanism all four share.

§4.5 names four streams and Phase 12 is where the last three arrive:

| Stream | Carries | Architecture |
|---|---|---|
| Cost ledger | One row per model call, with `purpose` and `activity` | §25.2, `tinybird.py` |
| Memory event log | A fact created, edited, superseded or deleted | §11.6 |
| Retrieval telemetry | Per-turn source states, latencies, result counts | §10.11 |
| Usage rollups | Per-window credit consumption, feeding §23's `usage.window_summary` | §18.1 |

**One mechanism, four datasources.** `TinybirdStream` is the whole of the append side:
NDJSON to `/v0/events`, one row per line, never raising. Four classes doing the same POST
four ways would be four places for the failure posture to drift, and the failure posture
is the part that matters — see below.

**Tinybird is never the system of record** (§4.5, §11.6). The memory panel reads and
writes Postgres; `retrieval_events` is a Postgres table; the credit buckets are Redis
mirrored to Postgres. Every stream here is a *copy* for aggregation, which is exactly why
a failed append is logged and swallowed: a dropped analytics row costs a gap in an
aggregate, and an append that could fail a turn would cost the student their answer.

**An unconfigured Tinybird is a skipped sink, never an error** (§32.44). That is the
ordinary state of a development deployment, and every one of these streams has a durable
counterpart that is unaffected by it.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Final, Protocol

import httpx2

from config.base import AppSettings

logger = logging.getLogger(__name__)

EVENTS_PATH: Final = "/v0/events"
"""Tinybird's high-frequency append endpoint. NDJSON in, one row per line."""

INGEST_TIMEOUT: Final = 5.0
"""Seconds one append may take. Short: no student's turn waits on an analytics row."""


class StreamRow(Protocol):
    """Anything one of these streams can append."""

    def as_row(self) -> dict[str, Any]:
        """The row, as JSON-serialisable primitives."""
        ...


class TinybirdStream:
    """One append-only datasource.

    Configuration is checked at construction and never again per call, so an unconfigured
    deployment costs one boolean on the hot path — and so `is_configured` answers honestly
    without a round trip, which is the distinction §32.44 keeps between "not configured"
    and "configured but failing".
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

    @property
    def datasource(self) -> str:
        return self._datasource

    async def append(self, *rows: StreamRow) -> bool:
        """Append rows. Returns whether they were sent, and **never raises**.

        Never raising is the contract, not an implementation detail: every caller of every
        stream in this module is on a path where the durable write has already happened,
        and an exception here would convert "the measurement was lost" into "the thing
        being measured failed".
        """
        if not rows or not self.is_configured:
            return False
        body = "\n".join(json.dumps(row.as_row(), separators=(",", ":")) for row in rows)
        try:
            response = await self._client.post(
                f"{self._api_url}{EVENTS_PATH}",
                params={"name": self._datasource},
                content=body.encode("utf-8"),
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=INGEST_TIMEOUT,
            )
            response.raise_for_status()
        except (httpx2.HTTPError, httpx2.InvalidURL) as error:
            # The payload is deliberately absent from the log line. These rows carry user
            # ids and, in the memory log, a fact's category; §25.1 redacts at the logging
            # boundary and a call site that logged the body would be handing it content
            # the boundary would then have to strip back out.
            logger.warning(
                "Analytics append failed",
                extra={
                    "analytics_datasource": self._datasource,
                    "analytics_error": type(error).__name__,
                    "row_count": len(rows),
                },
            )
            return False
        return True


@dataclass(frozen=True, slots=True)
class MemoryEvent:
    """One memory-lifecycle transition (§11.6, `EULEN_MEMORY_ARCHITECTURE.md` §2.8).

    **Carries no content.** The fact's text lives in `user_memories`, which is the live
    store; this log answers "what happened to this student's memory and when", which is
    what an audit of §11.3's LLM-mediated lifecycle needs. Streaming the text as well
    would put a student's remembered facts into an analytics store that §11.6 explicitly
    says is never the live one — a second copy nobody would think to delete when the
    student presses delete (§4.6's hard delete).
    """

    occurred_at: datetime
    user_id: str
    memory_id: str
    action: str
    """`created`, `edited`, `superseded` or `deleted` — §11.6's own four."""

    category: str
    """§11.2's category. Kept because §8.5's precedence is applied by category, so a
    drift in what gets remembered shows up here before it shows up in an answer."""

    actor: str
    """`student` or `system`.

    §4.6 makes the distinction load-bearing: a student's delete is a real `DELETE` and a
    system supersession sets a status, and they are "a different operation with a different
    actor". A log that could not tell them apart could not audit either.
    """

    def as_row(self) -> dict[str, Any]:
        return {
            "occurred_at": self.occurred_at.isoformat(),
            "user_id": self.user_id,
            "memory_id": self.memory_id,
            "action": self.action,
            "category": self.category,
            "actor": self.actor,
        }


@dataclass(frozen=True, slots=True)
class RetrievalTelemetry:
    """One source's outcome on one turn (§10.11, §25.3).

    The same rows `retrieval_events` holds in Postgres, streamed for aggregation. §25.3
    monitors the *distribution* of these states, which is a question about millions of
    turns rather than about one — and the whole point of §10.11's five states is that the
    distribution shifting is how a quietly failing source is noticed at all.
    """

    occurred_at: datetime
    generation_id: str
    source: str
    rung: int
    state: str
    latency_ms: int | None
    result_count: int
    not_checked_reason: str | None

    def as_row(self) -> dict[str, Any]:
        return {
            "occurred_at": self.occurred_at.isoformat(),
            "generation_id": self.generation_id,
            "source": self.source,
            "rung": self.rung,
            "state": self.state,
            "latency_ms": self.latency_ms,
            "result_count": self.result_count,
            "not_checked_reason": self.not_checked_reason,
        }


@dataclass(frozen=True, slots=True)
class UsageRollup:
    """One student's window state at a moment (§4.5, §18.1, §23.2).

    Feeds two things and no others: §17's Dashboard aggregates and §23.2's
    `usage.window_summary` event. It carries **remaining and capacity, never a name, an
    email or a plan price** — Track A receives usage and health, and revenue is
    deliberately not in its vocabulary (§23.2).
    """

    occurred_at: datetime
    user_id: str
    tier: str
    pool: str
    remaining_5h: Decimal
    remaining_5d: Decimal
    capacity_5h: Decimal
    capacity_5d: Decimal

    def as_row(self) -> dict[str, Any]:
        return {
            "occurred_at": self.occurred_at.isoformat(),
            "user_id": self.user_id,
            "tier": self.tier,
            "pool": self.pool,
            # Strings, not floats — the same discipline §25.2's cost rows follow. These
            # are exact credit quantities and a binary float is what turns a sum over
            # millions of rows into an approximation of itself.
            "remaining_5h": str(self.remaining_5h),
            "remaining_5d": str(self.remaining_5d),
            "capacity_5h": str(self.capacity_5h),
            "capacity_5d": str(self.capacity_5d),
        }


@dataclass(frozen=True, slots=True)
class AnalyticsStreams:
    """The three streams Phase 12 adds, assembled once per process.

    The cost ledger is deliberately not here: it is built by `build_cost_ledger_stream`
    beside metering, because §0.3 puts it on the path a model call already takes and it
    carries a read side these three do not.
    """

    memory: TinybirdStream
    retrieval: TinybirdStream
    usage: TinybirdStream


_registered: AnalyticsStreams | None = None
"""The process's streams, registered once at startup.

**A process-level registry rather than a collaborator threaded through every write path**,
following `eulen/data/__init__.py`'s health registration and
`eulen/inference/runtime.py`'s inference registration. The two producers below —
`memory/service.py` and `knowledge/events.py` — are called from a request handler, a
worker job and a scheduled sweep, and each of those reaches them through a different
runtime. Threading an optional stream through all three would put a nullable analytics
parameter on the signature of every memory mutation in the product, for a sink whose
entire failure mode is "the row was not recorded".

The registry is process-global and is emptied between tests by the suite's own fixture,
exactly as the health registry is.
"""


def register_streams(streams: AnalyticsStreams | None) -> None:
    """Make `streams` the process's analytics sinks. `None` unregisters them."""
    global _registered
    _registered = streams


def registered_streams() -> AnalyticsStreams | None:
    """The process's streams, or `None` where none were registered."""
    return _registered


async def record_memory_event(
    *,
    occurred_at: datetime,
    user_id: str,
    memory_id: str,
    action: str,
    category: str,
    actor: str,
) -> bool:
    """Append one memory-lifecycle transition (§11.6, §4.5).

    A no-op when no streams are registered, which is the state of every unit test and of a
    deployment with no Tinybird — and the correct one: `user_memories` is the live store
    (§11.6 is explicit that Tinybird never is), so the log is an audit trail rather than a
    record anything reads back.
    """
    streams = _registered
    if streams is None:
        return False
    return await streams.memory.append(
        MemoryEvent(
            occurred_at=occurred_at,
            user_id=user_id,
            memory_id=memory_id,
            action=action,
            category=category,
            actor=actor,
        )
    )


async def record_retrieval_events(*rows: RetrievalTelemetry) -> bool:
    """Append one turn's source outcomes (§10.11, §4.5).

    The same rows `retrieval_events` already holds in Postgres. Streaming them is what
    makes §25.3's capability-state *distribution* a question anybody can ask — the
    Postgres table answers "what did this turn consult", and the distribution is a
    question about millions of turns.
    """
    streams = _registered
    if streams is None:
        return False
    return await streams.retrieval.append(*rows)


def build_streams(settings: AppSettings, http: httpx2.AsyncClient) -> AnalyticsStreams:
    """§4.5's remaining three sinks. Unconfigured is a skipped sink, never a failure."""
    return AnalyticsStreams(
        memory=TinybirdStream(
            http,
            api_url=settings.analytics_api_url,
            token=settings.analytics_token,
            datasource=settings.analytics_memory_events_datasource,
        ),
        retrieval=TinybirdStream(
            http,
            api_url=settings.analytics_api_url,
            token=settings.analytics_token,
            datasource=settings.analytics_retrieval_datasource,
        ),
        usage=TinybirdStream(
            http,
            api_url=settings.analytics_api_url,
            token=settings.analytics_token,
            datasource=settings.analytics_usage_rollup_datasource,
        ),
    )


__all__ = [
    "EVENTS_PATH",
    "INGEST_TIMEOUT",
    "AnalyticsStreams",
    "MemoryEvent",
    "RetrievalTelemetry",
    "StreamRow",
    "TinybirdStream",
    "UsageRollup",
    "build_streams",
    "record_memory_event",
    "record_retrieval_events",
    "register_streams",
    "registered_streams",
]
