"""The nightly reconciliation of the cost ledger's two halves (§25.2).

`ledger_lines` is the record; the Tinybird stream is its analytical copy, appended after the
ledger commits and allowed to fail without failing the work. The reconciliation is what
notices when it did: the same population on both sides — every line a student's action
caused, whatever its shape — must agree exactly, and a disagreement is an `error`.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import QueuePool, select

from eulen.accounts.events.tinybird import CostLedgerStream, DailyTotals
from eulen.accounts.ledger import Line, write_lines
from eulen.accounts.metering import Attribution, LineKind
from eulen.accounts.models import User
from eulen.accounts.pricing.units import CREDIT_USD
from eulen.analytics import jobs as analytics_jobs
from eulen.analytics import reconciliation
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork
from tests.eulen.analytics.test_activity import stream, totals_transport

DAY = date(2026, 9, 21)


def _levels(caplog: pytest.LogCaptureFixture) -> list[int]:
    return [record.levelno for record in caplog.records if record.name == reconciliation.__name__]


async def _student(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


def _line(user_id: uuid.UUID, at: datetime, *, tokens: int, charged: str) -> Line:
    value = Decimal(charged)
    return Line(
        reservation_id=uuid.uuid4(),
        user_id=user_id,
        step_key=uuid.uuid4().hex,
        kind=LineKind.MODEL_CALL,
        attribution=Attribution.STUDENT,
        cause=None,
        purpose="chat",
        price_version="0123456789ab",
        usd=value * CREDIT_USD,
        credits=value,
        occurred_at=at,
        input_tokens=tokens,
        cached_input_tokens=0,
        output_tokens=tokens // 2,
    )


async def _seed(database: Database) -> None:
    """Two lines on `DAY` and one on the day after, which the day's total must not count."""
    user_id = await _student(database)
    inside = datetime.combine(DAY, datetime.min.time(), tzinfo=UTC) + timedelta(hours=9)
    async with database.session() as session:
        await write_lines(
            session,
            [
                _line(user_id, inside, tokens=1000, charged="1.5"),
                _line(user_id, inside + timedelta(hours=14), tokens=200, charged="0.25"),
                _line(user_id, inside + timedelta(days=1), tokens=999, charged="9"),
            ],
        )


def _stream_row(**overrides: Any) -> dict[str, object]:
    row: dict[str, object] = {
        "calls": 2,
        "input_tokens": 1200,
        "cached_input_tokens": 0,
        "output_tokens": 600,
        "real_cost_usd": "0.00175",
    }
    row.update(overrides)
    return row


async def test_the_ledger_side_counts_the_utc_day_and_nothing_else(database: Database) -> None:
    await _seed(database)
    async with database.session() as session:
        totals = await reconciliation.ledger_totals(session, DAY)

    assert totals == DailyTotals(
        day=DAY,
        calls=2,
        input_tokens=1200,
        cached_input_tokens=0,
        output_tokens=600,
        real_cost_usd=Decimal("0.0017500000"),
    )


async def test_halves_that_agree_are_reconciled(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    await _seed(database)
    with caplog.at_level(logging.INFO):
        async with database.session() as session:
            result = await reconciliation.reconcile(
                session, stream(totals_transport([_stream_row()])), DAY
            )

    assert result.reconciled
    assert result.differences == ()
    assert _levels(caplog) == [logging.INFO]


async def test_no_connection_is_held_while_the_stream_is_read(database: Database) -> None:
    pool = database.engine.pool
    assert isinstance(pool, QueuePool)
    held: list[int] = []

    async def daily_totals(_: date) -> None:
        held.append(pool.checkedout())

    sink = cast(CostLedgerStream, SimpleNamespace(daily_totals=daily_totals))
    async with database.session() as session:
        await reconciliation.reconcile(session, sink, DAY)

    assert held == [0]


async def test_a_lost_append_is_named_at_error(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """One row the stream never received: the call count and the cost disagree, and each
    is named, so the gap can be found."""
    await _seed(database)
    missing = _stream_row(calls=1, input_tokens=1000, output_tokens=500, real_cost_usd="0.0015")
    with caplog.at_level(logging.INFO):
        async with database.session() as session:
            result = await reconciliation.reconcile(
                session, stream(totals_transport([missing])), DAY
            )

    assert not result.reconciled
    assert {line.split(":")[0] for line in result.differences} == {
        "calls",
        "input_tokens",
        "output_tokens",
        "real_cost_usd",
    }
    assert _levels(caplog) == [logging.ERROR]


async def test_an_unreadable_stream_is_an_unreconciled_day_not_a_reconciled_one(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    await _seed(database)
    with caplog.at_level(logging.INFO):
        async with database.session() as session:
            result = await reconciliation.reconcile(
                session, stream(totals_transport([]), configured=False), DAY
            )

    assert result.stream is None
    assert not result.reconciled
    assert result.differences == ()
    assert _levels(caplog) == [logging.WARNING]


def test_a_day_is_reconciled_once_it_has_ended_and_its_appends_have_landed() -> None:
    before = datetime(2026, 9, 22, 1, 0, tzinfo=UTC)
    after = datetime(2026, 9, 22, 3, 0, tzinfo=UTC)

    assert reconciliation.next_run(before) == datetime(2026, 9, 22, 2, 0, tzinfo=UTC)
    assert reconciliation.next_run(after) == datetime(2026, 9, 23, 2, 0, tzinfo=UTC)


async def test_the_nightly_job_reconciles_yesterday_and_schedules_tomorrow(
    database: Database, database_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.eulen.analytics.test_jobs import collaborators, context

    jobs = collaborators(database, database_settings)
    seen: list[date] = []

    async def reconcile(session: Any, sink: Any, day: date) -> reconciliation.Reconciliation:
        seen.append(day)
        ledger = await reconciliation.ledger_totals(session, day)
        return reconciliation.Reconciliation(day=day, ledger=ledger, stream=ledger)

    monkeypatch.setattr(reconciliation, "reconcile", reconcile)

    outcome = await analytics_jobs.reconcile_cost_ledger(context(jobs))

    expected = (datetime.now(UTC) - reconciliation.RECONCILIATION_DELAY).date() - timedelta(days=1)
    assert seen == [expected]
    assert outcome == f"{expected.isoformat()} reconciled"
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(DueWork).where(DueWork.kind == analytics_jobs.RECONCILE_COST_LEDGER)
                )
            )
            .scalars()
            .all()
        )
    # The successor row and nothing else: a reconciled day leaves no retry behind.
    assert [row.reference for row in rows] == [analytics_jobs.RECONCILE_COST_LEDGER]


async def test_a_day_the_stream_could_not_be_read_for_is_retried(
    database: Database, database_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The successor row advances to the next day whatever this run found, so an
    unreconciled day would never be looked at again — the retry is what makes it
    recoverable rather than lost."""
    from tests.eulen.analytics.test_jobs import collaborators, context

    jobs = collaborators(database, database_settings)
    started = datetime.now(UTC)
    seen: list[date] = []

    async def unreadable(session: Any, sink: Any, day: date) -> reconciliation.Reconciliation:
        seen.append(day)
        ledger = await reconciliation.ledger_totals(session, day)
        return reconciliation.Reconciliation(day=day, ledger=ledger, stream=None)

    monkeypatch.setattr(reconciliation, "reconcile", unreadable)

    outcome = await analytics_jobs.reconcile_cost_ledger(context(jobs))

    day = (datetime.now(UTC) - reconciliation.RECONCILIATION_DELAY).date() - timedelta(days=1)
    assert outcome == f"{day.isoformat()} unreconciled"
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(DueWork).where(DueWork.kind == analytics_jobs.RECONCILE_COST_LEDGER)
                )
            )
            .scalars()
            .all()
        )
    retry = f"{analytics_jobs.RECONCILE_COST_LEDGER}:{day.isoformat()}"
    assert {row.reference for row in rows} == {analytics_jobs.RECONCILE_COST_LEDGER, retry}
    [retrying] = [row for row in rows if row.reference == retry]
    assert abs(retrying.next_run_at - (started + analytics_jobs.RECONCILE_RETRY_INTERVAL)) < (
        timedelta(seconds=10)
    )

    # Dispatched later, the retry reconciles the day its reference names — not the day
    # that would be recomputed from the clock by the time the stream reads again.
    missed = day - timedelta(days=6)
    await analytics_jobs.reconcile_cost_ledger(
        context(jobs),
        _due_work_reference=f"{analytics_jobs.RECONCILE_COST_LEDGER}:{missed.isoformat()}",
    )
    assert seen == [day, missed]


async def test_a_reference_that_names_no_day_falls_back_to_the_recurring_day(
    database: Database, database_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reference written by anything other than the retry is not a day, and reconciling
    is read-only — so the fallback is the day the recurring row means, never a guess."""
    from tests.eulen.analytics.test_jobs import collaborators, context

    jobs = collaborators(database, database_settings)
    seen: list[date] = []

    async def reconcile(session: Any, sink: Any, day: date) -> reconciliation.Reconciliation:
        seen.append(day)
        ledger = await reconciliation.ledger_totals(session, day)
        return reconciliation.Reconciliation(day=day, ledger=ledger, stream=ledger)

    monkeypatch.setattr(reconciliation, "reconcile", reconcile)

    await analytics_jobs.reconcile_cost_ledger(
        context(jobs), _due_work_reference=f"{analytics_jobs.RECONCILE_COST_LEDGER}:not-a-day"
    )

    expected = (datetime.now(UTC) - reconciliation.RECONCILIATION_DELAY).date() - timedelta(days=1)
    assert seen == [expected]
