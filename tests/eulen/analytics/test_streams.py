"""§4.5's three remaining append-only streams, and the registry that connects them.

**Tinybird is never the system of record** (§4.5, §11.6). Every stream here is a copy for
aggregation with a durable counterpart in Postgres, which is exactly why a failed append
is logged and swallowed: a dropped analytics row costs a gap in an aggregate, and an append
that could fail a turn would cost the student their answer.

**The registry is a process-level registration rather than a threaded collaborator**, for
the reason `analytics/streams.py` records: the two producers are reached from a request
handler, a worker job and a scheduled sweep through three different runtimes, and a
nullable analytics parameter on every memory mutation would be the price of a sink whose
entire failure mode is a missing row.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx2
import pytest

from eulen.analytics import streams


@pytest.fixture(autouse=True)
def unregistered() -> Any:
    """Empty the process-level registry around each test.

    The same discipline the suite applies to §25.5's health registry: a registration that
    survived a test would carry into the next one.
    """
    streams.register_streams(None)
    yield
    streams.register_streams(None)


def capturing() -> tuple[httpx2.MockTransport, list[tuple[str, str]]]:
    """A transport recording `(datasource, body)` for every append."""
    seen: list[tuple[str, str]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        seen.append((request.url.params.get("name", ""), request.content.decode("utf-8")))
        return httpx2.Response(202, json={"successful_rows": 1})

    return httpx2.MockTransport(respond), seen


def built(transport: httpx2.MockTransport, *, configured: bool = True) -> streams.AnalyticsStreams:
    client = httpx2.AsyncClient(transport=transport)

    def one(datasource: str) -> streams.TinybirdStream:
        return streams.TinybirdStream(
            client,
            api_url="https://api.tinybird.example" if configured else None,
            token="p.test" if configured else None,
            datasource=datasource,
        )

    return streams.AnalyticsStreams(
        memory=one("eulen_memory_events"),
        retrieval=one("eulen_retrieval_events"),
        usage=one("eulen_usage_rollups"),
    )


# ---------------------------------------------------------------- the row shapes ---


def test_a_memory_event_carries_the_transition_and_never_the_fact() -> None:
    """§11.6's log answers "what happened to this student's memory and when".

    Streaming the text as well would put a student's remembered facts into a store that is
    never the live one — a second copy nobody would think to delete when the student
    presses delete (§4.6's hard delete).
    """
    row = streams.MemoryEvent(
        occurred_at=datetime(2026, 9, 6, tzinfo=UTC),
        user_id="11111111-1111-1111-1111-111111111111",
        memory_id="22222222-2222-2222-2222-222222222222",
        action="deleted",
        category="profile_fact",
        actor="student",
    ).as_row()

    assert set(row) == {
        "occurred_at",
        "user_id",
        "memory_id",
        "action",
        "category",
        "actor",
    }
    assert "content" not in row


def test_the_memory_log_distinguishes_the_student_from_the_system() -> None:
    """§4.6: a student's delete is a real `DELETE` and a system supersession sets a status,
    and they are "a different operation with a different actor"."""
    assert (
        streams.MemoryEvent(
            occurred_at=datetime.now(UTC),
            user_id="u",
            memory_id="m",
            action="superseded",
            category="profile_fact",
            actor="system",
        ).as_row()["actor"]
        == "system"
    )


def test_retrieval_telemetry_carries_the_skipped_rungs_reason() -> None:
    """§10.11's `not_checked` is a state with a cause, and a distribution missing it would
    show a stable mix while the descent quietly stopped consulting anything."""
    row = streams.RetrievalTelemetry(
        occurred_at=datetime.now(UTC),
        generation_id="g",
        source="web_search",
        rung=4,
        state="not_checked",
        latency_ms=None,
        result_count=0,
        not_checked_reason="not_entitled",
    ).as_row()

    assert row["state"] == "not_checked"
    assert row["not_checked_reason"] == "not_entitled"


def test_a_usage_rollup_serialises_credits_as_strings() -> None:
    """The same discipline §25.2's cost rows follow: these are exact credit quantities and a
    binary float turns a sum over millions of rows into an approximation of itself."""
    row = streams.UsageRollup(
        occurred_at=datetime.now(UTC),
        user_id="u",
        tier="mach",
        pool="general",
        remaining_5h=Decimal("123.4500"),
        remaining_5d=Decimal("456.7800"),
        capacity_5h=Decimal("200"),
        capacity_5d=Decimal("800"),
    ).as_row()

    quantities = [value for key, value in row.items() if key.startswith(("remaining", "capacity"))]

    assert row["remaining_5h"] == "123.4500"
    assert all(isinstance(value, str) for value in quantities)


# ------------------------------------------------------------------- the appends ---


async def test_rows_are_appended_as_ndjson_to_the_named_datasource() -> None:
    """One mechanism, four datasources — and the datasource is a query parameter, so two
    streams over one client cannot cross."""
    transport, seen = capturing()
    assembled = built(transport)

    await assembled.memory.append(
        streams.MemoryEvent(
            occurred_at=datetime.now(UTC),
            user_id="u",
            memory_id="m",
            action="created",
            category="preference",
            actor="student",
        )
    )
    await assembled.usage.append(
        streams.UsageRollup(
            occurred_at=datetime.now(UTC),
            user_id="u",
            tier="idle",
            pool="web_search",
            remaining_5h=Decimal(1),
            remaining_5d=Decimal(2),
            capacity_5h=Decimal(3),
            capacity_5d=Decimal(4),
        )
    )

    assert [datasource for datasource, _ in seen] == [
        "eulen_memory_events",
        "eulen_usage_rollups",
    ]
    assert json.loads(seen[0][1])["action"] == "created"


async def test_several_rows_go_in_one_request_as_separate_lines() -> None:
    """NDJSON: one row per line, which is what Tinybird's high-frequency endpoint takes."""
    transport, seen = capturing()
    rows = tuple(
        streams.RetrievalTelemetry(
            occurred_at=datetime.now(UTC),
            generation_id="g",
            source=source,
            rung=index,
            state="ok",
            latency_ms=12,
            result_count=3,
            not_checked_reason=None,
        )
        for index, source in enumerate(("book_library", "academic", "web_search"))
    )

    await built(transport).retrieval.append(*rows)

    assert len(seen[0][1].splitlines()) == 3


async def test_an_unconfigured_stream_appends_nothing_and_reports_it() -> None:
    """A skipped sink, never a failure (§32.44)."""
    transport, seen = capturing()

    assembled = built(transport, configured=False)

    assert assembled.memory.is_configured is False
    assert (
        await assembled.memory.append(
            streams.MemoryEvent(
                occurred_at=datetime.now(UTC),
                user_id="u",
                memory_id="m",
                action="created",
                category="preference",
                actor="student",
            )
        )
        is False
    )
    assert seen == []


async def test_an_unreachable_stream_is_swallowed_rather_than_raised() -> None:
    """Never raising is the contract: every caller is on a path where the durable write has
    already happened, and an exception would turn "the measurement was lost" into "the
    thing being measured failed"."""

    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("unreachable", request=request)

    assembled = built(httpx2.MockTransport(refuse))

    assert (
        await assembled.usage.append(
            streams.UsageRollup(
                occurred_at=datetime.now(UTC),
                user_id="u",
                tier="mach",
                pool="general",
                remaining_5h=Decimal(1),
                remaining_5d=Decimal(1),
                capacity_5h=Decimal(1),
                capacity_5d=Decimal(1),
            )
        )
        is False
    )


async def test_appending_nothing_is_not_a_request() -> None:
    transport, seen = capturing()

    assert await built(transport).memory.append() is False
    assert seen == []


# ------------------------------------------------------------------ the registry ---


async def test_the_producers_are_no_ops_until_the_process_registers_its_streams() -> None:
    """The state of every unit test and of a deployment with no Tinybird — and the correct
    one: `user_memories` and `retrieval_events` are the live stores either way."""
    assert streams.registered_streams() is None
    assert (
        await streams.record_memory_event(
            occurred_at=datetime.now(UTC),
            user_id="u",
            memory_id="m",
            action="created",
            category="preference",
            actor="student",
        )
        is False
    )
    assert await streams.record_retrieval_events() is False


async def test_a_registered_process_streams_what_its_write_paths_produce() -> None:
    """The registration is what connects §11.6's and §10.11's write paths to their sinks
    without a nullable parameter on every memory mutation."""
    transport, seen = capturing()
    streams.register_streams(built(transport))

    await streams.record_memory_event(
        occurred_at=datetime.now(UTC),
        user_id="u",
        memory_id="m",
        action="edited",
        category="preference",
        actor="student",
    )
    await streams.record_retrieval_events(
        streams.RetrievalTelemetry(
            occurred_at=datetime.now(UTC),
            generation_id="g",
            source="book_library",
            rung=1,
            state="ok",
            latency_ms=5,
            result_count=2,
            not_checked_reason=None,
        )
    )

    assert [datasource for datasource, _ in seen] == [
        "eulen_memory_events",
        "eulen_retrieval_events",
    ]
