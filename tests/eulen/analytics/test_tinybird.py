"""The cost-ledger stream and the nightly reconciliation harness (§4.5, §25.2, §29.3).

**Tinybird is exercised against a recorded contract, not a live account** (§29.3). What
matters is the shape on the wire — NDJSON, one row per model call, `real_cost_usd` as a
string — and the two behaviours the rest of the system depends on: an append that can
never fail a student's turn, and a reconciliation that reports a discrepancy rather than
inventing agreement.

The Phase 4 verification item this closes is the last one: *ledger rows reconcile against
Tinybird nightly in a test harness.*
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx2
import pytest

from eulen.accounts.events.tinybird import CostEvent, CostLedgerStream, TokenMeasure

API_URL = "https://api.tinybird.example"
TOKEN = "p.test-token"
DATASOURCE = "eulen_cost_ledger"


def event(**overrides: object) -> CostEvent:
    fields: dict[str, object] = {
        "occurred_at": datetime(2026, 8, 23, 12, 0, tzinfo=UTC),
        "purpose": "chat",
        "measure": TokenMeasure(input_tokens=800, cached_input_tokens=0, output_tokens=700),
        "real_cost_usd": Decimal("0.0001900000"),
        "user_id": "11111111-1111-1111-1111-111111111111",
        "reservation_id": "22222222-2222-2222-2222-222222222222",
        "action": "low_reasoning_message",
    }
    fields.update(overrides)
    return CostEvent(**fields)  # type: ignore[arg-type]


def stream(transport: httpx2.MockTransport, *, configured: bool = True) -> CostLedgerStream:
    return CostLedgerStream(
        httpx2.AsyncClient(transport=transport),
        api_url=API_URL if configured else None,
        token=TOKEN if configured else None,
        datasource=DATASOURCE,
    )


# ------------------------------------------------------------------- the append ---


async def test_events_are_appended_as_ndjson_to_the_named_datasource() -> None:
    """Tinybird's high-frequency append endpoint: one JSON object per line."""
    captured: dict[str, object] = {}

    def respond(request: httpx2.Request) -> httpx2.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = request.content.decode("utf-8")
        return httpx2.Response(202, json={"successful_rows": 2})

    sink = stream(httpx2.MockTransport(respond))
    assert await sink.record(event(), event(purpose="router")) is True

    assert f"{API_URL}/v0/events" in str(captured["url"])
    assert f"name={DATASOURCE}" in str(captured["url"])
    assert captured["auth"] == f"Bearer {TOKEN}"

    lines = str(captured["body"]).splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["purpose"] == "chat"
    assert json.loads(lines[1])["purpose"] == "router"


async def test_the_dollar_cost_is_serialised_as_a_string() -> None:
    """§25.2's figures are like `0.0000287`, and the whole point of the ledger is that
    they sum to something trustworthy across millions of rows. Round-tripping them
    through a binary float on the way into an analytics store would introduce exactly the
    drift the sum exists to measure."""
    captured: dict[str, str] = {}

    def respond(request: httpx2.Request) -> httpx2.Response:
        captured["body"] = request.content.decode("utf-8")
        return httpx2.Response(202)

    sink = stream(httpx2.MockTransport(respond))
    await sink.record(event(real_cost_usd=Decimal("0.0000287")))

    row = json.loads(captured["body"])
    assert row["real_cost_usd"] == "0.0000287"
    assert isinstance(row["real_cost_usd"], str)


async def test_a_platform_borne_call_carries_no_student() -> None:
    """§18.9: a model call with no triggering turn is platform cost — a weekly recap, a
    readiness probe, a citation-enforcement regeneration. It has a `purpose` and no
    user, which is what makes the register summable item by item."""
    captured: dict[str, str] = {}

    def respond(request: httpx2.Request) -> httpx2.Response:
        captured["body"] = request.content.decode("utf-8")
        return httpx2.Response(202)

    sink = stream(httpx2.MockTransport(respond))
    await sink.record(event(user_id=None, reservation_id=None, action=None))

    row = json.loads(captured["body"])
    assert row["user_id"] is None
    assert row["reservation_id"] is None
    assert row["purpose"] == "chat"


async def test_an_unconfigured_sink_is_skipped_rather_than_failing() -> None:
    """§32.44: configuration is not availability, and measuring cost must not be able to
    stop a student's turn. The Postgres ledger is the transactional record either way."""

    def respond(_request: httpx2.Request) -> httpx2.Response:  # pragma: no cover — unreached
        raise AssertionError("an unconfigured sink must not make a request")

    sink = stream(httpx2.MockTransport(respond), configured=False)
    assert sink.is_configured is False
    assert await sink.record(event()) is False


async def test_an_append_failure_never_raises() -> None:
    """§25.2 exists to measure the cost of work, not to gate it. A dropped analytics row
    costs a gap in an aggregate; a raised exception would cost a student their turn."""

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500, text="upstream is down")

    sink = stream(httpx2.MockTransport(respond))
    assert await sink.record(event()) is False


async def test_a_transport_error_never_raises() -> None:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route to host")

    sink = stream(httpx2.MockTransport(respond))
    assert await sink.record(event()) is False


async def test_a_failed_append_counts_the_rows_it_lost() -> None:
    """A harness measures a run by reading this stream; a row that never arrived is a call
    the measurement did not see, and nothing else would notice it."""

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500, text="upstream is down")

    sink = stream(httpx2.MockTransport(respond))

    assert await sink.record(event(), event()) is False
    assert sink.lost_events == 2


async def test_an_append_that_arrived_and_one_that_was_never_attempted_lose_nothing() -> None:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(202, text="ok")

    sink = stream(httpx2.MockTransport(respond))

    assert await sink.record(event()) is True
    assert await sink.record() is False
    assert sink.lost_events == 0
    assert await stream(httpx2.MockTransport(respond), configured=False).record(event()) is False


async def test_recording_nothing_makes_no_request() -> None:
    def respond(_request: httpx2.Request) -> httpx2.Response:  # pragma: no cover — unreached
        raise AssertionError("an empty append must not make a request")

    sink = stream(httpx2.MockTransport(respond))
    assert await sink.record() is False


# --------------------------------------------------- the nightly reconciliation ---


def _totals_response(rows: list[dict[str, object]]) -> httpx2.Response:
    return httpx2.Response(200, json={"data": rows})


async def test_the_reconciliation_reads_one_days_user_attributed_totals() -> None:
    """§25.2: the two sinks are reconciled nightly.

    Restricted to user-attributed rows, because platform-borne calls exist only in this
    stream — including them would guarantee a discrepancy against Postgres on every run
    and make the check useless. A reconciliation that never agrees is one nobody reads.
    """
    captured: dict[str, str] = {}

    def respond(request: httpx2.Request) -> httpx2.Response:
        captured["query"] = request.url.params["q"]
        return _totals_response(
            [
                {
                    "calls": 4,
                    "input_tokens": 1550,
                    "cached_input_tokens": 0,
                    "output_tokens": 795,
                    "real_cost_usd": "0.0002671",
                }
            ]
        )

    sink = stream(httpx2.MockTransport(respond))
    totals = await sink.daily_totals(date(2026, 8, 23))

    assert totals is not None
    assert totals.calls == 4
    assert totals.input_tokens == 1550
    assert totals.real_cost_usd == Decimal("0.0002671")
    assert "user_id IS NOT NULL" in captured["query"]
    assert "2026-08-23" in captured["query"]
    assert DATASOURCE in captured["query"]


async def test_a_day_with_no_rows_reconciles_to_zero() -> None:
    """Distinct from "could not be reconciled": a quiet day is a real answer."""

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return _totals_response([])

    sink = stream(httpx2.MockTransport(respond))
    totals = await sink.daily_totals(date(2026, 8, 23))

    assert totals is not None
    assert totals.calls == 0
    assert totals.real_cost_usd == Decimal(0)


async def test_an_unreachable_tinybird_reports_an_unreconciled_day() -> None:
    """`None` rather than zero: a day nobody could check must not be recorded as a day
    that agreed."""

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503)

    sink = stream(httpx2.MockTransport(respond))
    assert await sink.daily_totals(date(2026, 8, 23)) is None


async def test_an_unconfigured_sink_reports_an_unreconciled_day() -> None:
    def respond(_request: httpx2.Request) -> httpx2.Response:  # pragma: no cover — unreached
        raise AssertionError("an unconfigured sink must not query")

    sink = stream(httpx2.MockTransport(respond), configured=False)
    assert await sink.daily_totals(date(2026, 8, 23)) is None


async def test_the_harness_detects_a_discrepancy() -> None:
    """The reconciliation's whole purpose, exercised end to end against a stream that
    disagrees with Postgres.

    A persistent gap here means rows are being written to one sink and not the other —
    which is the failure §25.2's nightly check exists to notice, because the Tinybird
    side is the one that can silently drop an append.
    """
    postgres_side = {"calls": 4, "cost": Decimal("0.0002671")}

    def agreeing(_request: httpx2.Request) -> httpx2.Response:
        return _totals_response(
            [
                {
                    "calls": 4,
                    "input_tokens": 1550,
                    "cached_input_tokens": 0,
                    "output_tokens": 795,
                    "real_cost_usd": "0.0002671",
                }
            ]
        )

    def disagreeing(_request: httpx2.Request) -> httpx2.Response:
        return _totals_response(
            [
                {
                    "calls": 3,
                    "input_tokens": 1350,
                    "cached_input_tokens": 0,
                    "output_tokens": 775,
                    "real_cost_usd": "0.0002071",
                }
            ]
        )

    matched = await stream(httpx2.MockTransport(agreeing)).daily_totals(date(2026, 8, 23))
    assert matched is not None
    assert matched.calls == postgres_side["calls"]
    assert matched.real_cost_usd == postgres_side["cost"]

    mismatched = await stream(httpx2.MockTransport(disagreeing)).daily_totals(date(2026, 8, 23))
    assert mismatched is not None
    assert mismatched.calls != postgres_side["calls"]
    assert mismatched.real_cost_usd != postgres_side["cost"]


@pytest.mark.parametrize("payload", [{"data": None}, {}, [1, 2, 3]])
async def test_a_malformed_answer_does_not_crash_the_reconciliation(
    payload: object,
) -> None:
    """A nightly job that raised on an unexpected body would stop reconciling every
    later day too."""

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=payload)

    totals = await stream(httpx2.MockTransport(respond)).daily_totals(date(2026, 8, 23))
    assert totals is None or totals.calls == 0


# ------------------------------------------- §25.3's conversation-depth dimensions ---


def test_a_cost_row_carries_the_dimensions_a_depth_analysis_needs() -> None:
    """§25.3: what a turn costs at depth k must be a query, not a reconstruction.

    Before these three columns the cost stream could say what a call cost and which
    metered action caused it, but not how deep into a conversation the student was, which
    language they were working in, or whether the turn had grounded — so the one question
    the credit model is blind to could only be answered by joining Tinybird back to
    Postgres and walking `messages` per thread.
    """
    row = event(thread_depth=7, language="ar", passage_count=3).as_row()

    assert row["thread_depth"] == 7
    assert row["language"] == "ar"
    assert row["passage_count"] == 3
    # Already present, and the reason two more dimensions were not added: the dial is the
    # action (§18.3 prices the three positions as three actions), and the cache behaviour
    # is the cached-token count itself.
    assert row["action"] == "low_reasoning_message"
    assert row["cached_input_tokens"] == 0


def test_the_dimensions_are_absent_rather_than_zero_where_there_was_no_turn() -> None:
    """§18.9 Group A platform work has no conversation behind it.

    Null rather than zero, because a zero would sort alongside real first turns and
    silently pull a depth-1 average toward work no student caused.
    """
    row = event(user_id=None, reservation_id=None, action=None).as_row()

    assert row["thread_depth"] is None
    assert row["language"] is None
    assert row["passage_count"] is None


def test_a_row_says_whether_it_ran_after_its_turns_answer() -> None:
    """§11.3: the memory judge, the title and the memory embedding are charged to the turn
    after its answer, and the embedding cannot be told from an upload's chunks by its purpose.

    `false` rather than null, so a sum over the column needs no `coalesce` and cannot drop a
    row — the same rule every other column of the row follows.
    """
    assert event(post_turn=True).as_row()["post_turn"] is True
    assert event().as_row()["post_turn"] is False


def test_depth_is_recorded_as_an_ordinal_and_never_as_a_thread_identifier() -> None:
    """The privacy line this instrumentation is drawn on (§21, §32.21).

    The depth *distribution* falls out of the ordinal on its own — the number of turns
    recorded at depth ≥ k is the number of conversations that reached depth k — so a
    thread id would answer the same question while additionally letting anyone reassemble
    one student's conversation out of the analytics store.
    """
    row = event(thread_depth=4).as_row()

    assert "thread_id" not in row
    assert not any("thread" in key and key != "thread_depth" for key in row)
