"""`tools.reconcile_balances`: the movement ledger against the mirror rows (§25.2, §4.4).

The ledger's rows are what make an effect owed; the mirror rows are what an account holds.
What is pinned here is how the command reads the two side by side — a landed effect
reconciles, a stuck one is owed by its own `op_id`, a row whose columns contradict its state
is a finding, every ledger's residual is a fact rather than a failure — and that it never
reports agreement it did not measure.

Postgres is real throughout, and the first test lands its effects through the real outbox and
Redis: a reconciliation that only ever read rows a test wrote by hand would prove that it
agrees with the test, not with the code that writes the ledger. The rest write rows by hand
because the states they pin — a contradiction, a movement with no mirror under it — are the
ones the writer exists never to produce.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, update

from config.base import AppSettings
from eulen.accounts.credits import CreditService
from eulen.accounts.jobs import SWEEP_INTERVAL
from eulen.accounts.metering import (
    BalanceMovement,
    CreditBucket,
    MovementState,
    OverageBalance,
    Pool,
    WebSearchQuota,
    Window,
)
from eulen.accounts.models import User
from eulen.data.engine import AFTER_COMMIT, Database
from tests.eulen.accounts.test_credits import metering, metering_settings, student
from tools import reconcile_balances as tool

__all__ = ["metering", "metering_settings", "student"]  # fixtures this module requests


@pytest.fixture
def reconciled_here(monkeypatch: pytest.MonkeyPatch, database_settings: AppSettings) -> None:
    """Point the command at the suite's database rather than the `local` profile's."""
    monkeypatch.setattr(tool, "load_settings", lambda _environment: database_settings)


async def _account(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


def _movement(
    user_id: uuid.UUID,
    op_id: str,
    amount: str,
    *,
    state: MovementState = MovementState.APPLIED,
    pool: Pool | None = None,
    from_overage: bool | None = True,
    age: timedelta = timedelta(0),
    landed: bool | None = None,
) -> BalanceMovement:
    """A movement row, queued `age` ago, with `applied_at` set where `state` says it landed
    unless `landed` says otherwise."""
    queued = datetime.now(UTC) - age
    if landed is None:
        landed = state is MovementState.APPLIED
    return BalanceMovement(
        op_id=op_id,
        user_id=user_id,
        pool=pool,
        from_overage=from_overage,
        amount=Decimal(amount),
        state=state,
        effective_at=queued,
        created_at=queued,
        applied_at=queued if landed else None,
    )


def _window(
    table: type[CreditBucket | WebSearchQuota], user_id: uuid.UUID, window: Window, balance: str
) -> CreditBucket | WebSearchQuota:
    return table(
        user_id=user_id,
        window=window,
        balance=Decimal(balance),
        capacity=Decimal("500"),
        refill_per_second=Decimal("0.01"),
        last_refill_at=datetime.now(UTC),
    )


async def _seed(database: Database, *rows: object) -> None:
    async with database.session() as session:
        session.add_all(rows)


async def _ledger(database: Database) -> list[tuple[str, str, datetime | None, Decimal]]:
    async with database.session() as session:
        rows = (await session.execute(select(BalanceMovement))).scalars().all()
        return sorted((row.op_id, row.state.value, row.applied_at, row.amount) for row in rows)


@pytest.mark.usefixtures("reconciled_here")
async def test_a_landed_effect_reconciles_and_a_stuck_one_is_owed_until_it_lands(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """**The two halves the command compares, written by the code that writes them.**

    A grant that landed is an applied row and an overage mirror that agree, so its residual
    is zero. A grant whose process died after its commit is a `pending` row the sweeper has
    not reached; once it has waited past the tolerance it is owed, by its own `op_id`, and
    the command fails. The sweep lands it, and the account reconciles again with both
    effects behind its balance.
    """
    now = datetime.now(UTC)
    async with database.session() as session:
        await metering.movements.queue(
            session,
            op_id="grant:cs_landed",
            user_id=student,
            pool=None,
            amount=Decimal("120"),
            from_overage=True,
            at=now,
        )

    status, payload = await tool.run(None, tool.DEFAULT_MAX_AGE_MINUTES)

    assert status == tool.EXIT_OK
    [account] = payload["accounts"]
    assert account["overage"] == {
        "mirror": "120.000000",
        "movements": "120.000000",
        "movements_applied": 1,
        "residual": "0.000000",
    }
    # A grant moves no window. Whatever window rows its apply created hold only what the
    # tier grants, which is a residual and never a movement.
    assert all(
        window["movements_applied"] == 0 and window["residual"] == window["mirror"]
        for window in account["windows"]
    )

    async with database.session() as session:
        await metering.movements.queue(
            session,
            op_id="grant:cs_stuck",
            user_id=student,
            pool=None,
            amount=Decimal("30"),
            from_overage=True,
            at=now,
        )
        # The after-commit apply a killed process never ran (`test_movements._owed`).
        session.info.pop(AFTER_COMMIT, None)
    async with database.session() as session:
        await session.execute(
            update(BalanceMovement)
            .where(BalanceMovement.op_id == "grant:cs_stuck")
            .values(created_at=now - timedelta(minutes=tool.DEFAULT_MAX_AGE_MINUTES + 5))
        )

    status, payload = await tool.run(None, tool.DEFAULT_MAX_AGE_MINUTES)

    assert status == tool.EXIT_DIVERGED
    assert payload["reconciled"] is False
    assert [entry["op_id"] for entry in payload["owed"]] == ["grant:cs_stuck"]
    assert payload["pending_total"] == 1

    assert await metering.movements.sweep(datetime.now(UTC)) == 1
    status, payload = await tool.run(None, tool.DEFAULT_MAX_AGE_MINUTES)

    assert status == tool.EXIT_OK
    assert (payload["owed"], payload["pending_total"]) == ([], 0)
    [account] = payload["accounts"]
    assert account["overage"] == {
        "mirror": "150.000000",
        "movements": "150.000000",
        "movements_applied": 2,
        "residual": "0.000000",
    }


async def test_only_a_movement_pending_past_the_tolerance_is_owed(database: Database) -> None:
    """A queue younger than the sweep's cadence is the system working; the same queue a
    quarter of an hour later is the finding. Both are on the report: the overdue rows oldest
    first, each by its `op_id`, and the pending total whether or not any of it is overdue."""
    account = await _account(database)
    await _seed(
        database,
        _movement(account, "grant:recent", "4", state=MovementState.PENDING),
        _movement(
            account, "grant:older", "50", state=MovementState.PENDING, age=timedelta(minutes=40)
        ),
        _movement(
            account,
            "settle:old",
            "-6",
            state=MovementState.PENDING,
            pool=Pool.GENERAL,
            from_overage=False,
            age=timedelta(minutes=20),
        ),
        _movement(account, "grant:landed", "10", age=timedelta(hours=2)),
    )

    overdue, pending = await tool.owed(database, 15, None)

    assert pending == 3
    assert [entry["op_id"] for entry in overdue] == ["grant:older", "settle:old"]
    older, old = overdue
    assert (older["user_id"], older["pool"], older["from_overage"], older["amount"]) == (
        str(account),
        None,
        True,
        "50.000000",
    )
    assert float(older["age_minutes"]) >= 40
    assert (old["pool"], old["from_overage"], old["amount"]) == ("general", False, "-6.000000")

    overdue, pending = await tool.owed(database, 30, None)

    assert [entry["op_id"] for entry in overdue] == ["grant:older"]
    assert pending == 3


@pytest.mark.usefixtures("reconciled_here")
async def test_a_row_whose_columns_contradict_its_state_is_a_finding(database: Database) -> None:
    """`applied_at` is set exactly when an effect landed, so it is null on `pending` and on
    `refused` — a refusal is a decision, not a landing — and set on `applied`. A row that
    disagrees is what a half-finished flip leaves behind. A window effect that names no pool
    is the other bookkeeping finding: the apply would land it on a pair it never touched.

    The consistent rows beside them, an applied grant and a refused hold, are not findings.
    """
    account = await _account(database)
    await _seed(
        database,
        _movement(account, "grant:never-landed", "5", landed=False),
        _movement(account, "grant:landed-early", "5", state=MovementState.PENDING, landed=True),
        _movement(
            account,
            "hold:refused-landed",
            "-3",
            state=MovementState.REFUSED,
            pool=Pool.GENERAL,
            from_overage=None,
            landed=True,
        ),
        _movement(account, "settle:no-pool", "2", from_overage=False),
        _movement(account, "grant:fine", "5"),
        _movement(
            account,
            "hold:refused",
            "-3",
            state=MovementState.REFUSED,
            pool=Pool.GENERAL,
            from_overage=None,
        ),
    )

    problems = {problem["op_id"]: problem for problem in await tool.inconsistent(database, None)}

    assert {op_id: problem["reason"] for op_id, problem in problems.items()} == {
        "grant:never-landed": "state is applied but applied_at is null",
        "grant:landed-early": "state is pending but applied_at is set",
        "hold:refused-landed": "state is refused but applied_at is set",
        "settle:no-pool": "from_overage is false but no pool names the window pair to move",
    }
    assert problems["grant:never-landed"]["applied_at"] is None
    assert problems["hold:refused-landed"]["applied_at"] is not None
    assert problems["hold:refused-landed"]["state"] == "refused"

    status, payload = await tool.run(None, tool.DEFAULT_MAX_AGE_MINUTES)

    assert status == tool.EXIT_DIVERGED
    assert {problem["op_id"] for problem in payload["inconsistent"]} == set(problems)
    assert payload["owed"] == []


@pytest.mark.usefixtures("reconciled_here")
async def test_a_contradiction_alone_in_the_ledger_is_a_finding_not_unmeasured(
    database: Database,
) -> None:
    """A refused row lands nothing, so a ledger holding only that row has no applied sum and
    no queue — and its contradiction is still a finding. Folding it into "nothing to
    reconcile" would hide the one row there is to look at."""
    account = await _account(database)
    await _seed(
        database,
        _movement(
            account,
            "hold:refused-landed",
            "-3",
            state=MovementState.REFUSED,
            pool=Pool.GENERAL,
            from_overage=None,
            landed=True,
        ),
    )

    status, payload = await tool.run(None, tool.DEFAULT_MAX_AGE_MINUTES)

    assert status == tool.EXIT_DIVERGED
    assert [problem["op_id"] for problem in payload["inconsistent"]] == ["hold:refused-landed"]


@pytest.mark.usefixtures("reconciled_here")
async def test_each_ledger_is_its_mirror_beside_its_applied_movements(database: Database) -> None:
    """**The residual is a fact, not a finding.**

    The ledger starts at the deploy that introduced it, with history as-is, so a residual is
    what an account already held plus what the refill clock has granted since. Every applied
    effect on the overage ledger is in its sum — a grant that named no pool and an action's
    draw that kept its pool alike — and each window row carries its pool's applied effects.
    A pending effect and a refused one have landed nothing, so neither is in any sum.

    A negative residual is the drift direction §4.4 calls dangerous, and it is reported
    beside the account rather than failing the command on its own.
    """
    account = await _account(database)
    await _seed(
        database,
        OverageBalance(user_id=account, balance=Decimal("10")),
        _window(CreditBucket, account, Window.FIVE_HOURS, "80"),
        _window(CreditBucket, account, Window.FIVE_DAYS, "460"),
        _window(WebSearchQuota, account, Window.FIVE_HOURS, "20"),
        _window(WebSearchQuota, account, Window.FIVE_DAYS, "20"),
        _movement(account, "grant:a", "50"),
        _movement(account, "settle:overage", "-20", pool=Pool.GENERAL),
        _movement(account, "settle:w1", "-15", pool=Pool.GENERAL, from_overage=False),
        _movement(account, "settle:w2", "-5", pool=Pool.GENERAL, from_overage=False),
        _movement(account, "grant:queued", "100", state=MovementState.PENDING),
        _movement(
            account,
            "hold:refused",
            "-7",
            state=MovementState.REFUSED,
            pool=Pool.GENERAL,
            from_overage=None,
        ),
    )

    status, payload = await tool.run(None, tool.DEFAULT_MAX_AGE_MINUTES)

    assert status == tool.EXIT_OK
    assert payload["reconciled"] is True
    assert (payload["owed"], payload["inconsistent"], payload["pending_total"]) == ([], [], 1)
    [row] = payload["accounts"]
    assert row["overage"] == {
        "mirror": "10.000000",
        "movements": "30.000000",
        "movements_applied": 2,
        "residual": "-20.000000",
    }
    windows = {(window["pool"], window["window"]): window for window in row["windows"]}
    assert set(windows) == {
        ("general", "5h"),
        ("general", "5d"),
        ("web_search", "5h"),
        ("web_search", "5d"),
    }
    five_hours = windows[("general", "5h")]
    assert (
        five_hours["mirror"],
        five_hours["movements"],
        five_hours["movements_applied"],
        five_hours["residual"],
        five_hours["capacity"],
    ) == ("80.000000", "-20.000000", 2, "100.000000", "500.000000")
    assert windows[("general", "5d")]["residual"] == "480.000000"
    search = windows[("web_search", "5h")]
    assert (search["movements"], search["movements_applied"], search["residual"]) == (
        "0.000000",
        0,
        "20.000000",
    )
    assert row["movements_only"] == []


@pytest.mark.usefixtures("reconciled_here")
async def test_a_movement_with_no_mirror_under_it_is_listed_beside_the_account(
    database: Database,
) -> None:
    """The apply creates the mirror it lands on, so an applied effect with no mirror row
    should not exist. When one does, the effect is real and the account has nothing to show
    for it — listed on its own rather than cancelled against a mirror that is not there."""
    account = await _account(database)
    await _seed(
        database,
        _movement(account, "settle:search", "-2", pool=Pool.WEB_SEARCH, from_overage=False),
        _movement(account, "grant:b", "9"),
    )

    status, payload = await tool.run(None, tool.DEFAULT_MAX_AGE_MINUTES)

    assert status == tool.EXIT_OK
    [row] = payload["accounts"]
    assert (row["overage"], row["windows"]) == (None, [])
    assert row["movements_only"] == [
        {
            "from_overage": False,
            "pool": "web_search",
            "movements": "-2.000000",
            "movements_applied": 1,
        },
        {"from_overage": True, "pool": None, "movements": "9.000000", "movements_applied": 1},
    ]


@pytest.mark.usefixtures("reconciled_here")
async def test_one_account_is_reported_alone(database: Database) -> None:
    """`--user` scopes every half of the report — the sums, the owed rows, the contradictions
    and the mirrors — so an operator looking at one student sees nothing of another's."""
    mine, theirs = await _account(database), await _account(database)
    for account in (mine, theirs):
        await _seed(
            database,
            OverageBalance(user_id=account, balance=Decimal("5")),
            _window(CreditBucket, account, Window.FIVE_HOURS, "100"),
            _window(WebSearchQuota, account, Window.FIVE_HOURS, "10"),
            _movement(account, f"grant:{account}", "5"),
            _movement(
                account,
                f"grant:stuck:{account}",
                "1",
                state=MovementState.PENDING,
                age=timedelta(hours=1),
            ),
            _movement(account, f"grant:never-landed:{account}", "1", landed=False),
        )

    status, payload = await tool.run(mine, tool.DEFAULT_MAX_AGE_MINUTES)

    assert status == tool.EXIT_DIVERGED
    assert [row["user_id"] for row in payload["accounts"]] == [str(mine)]
    assert [entry["op_id"] for entry in payload["owed"]] == [f"grant:stuck:{mine}"]
    assert [problem["op_id"] for problem in payload["inconsistent"]] == [
        f"grant:never-landed:{mine}"
    ]
    assert payload["pending_total"] == 1
    [row] = payload["accounts"]
    assert row["overage"]["movements_applied"] == 2
    assert {(window["pool"], window["window"]) for window in row["windows"]} == {
        ("general", "5h"),
        ("web_search", "5h"),
    }


@pytest.mark.usefixtures("reconciled_here")
async def test_nothing_to_compare_is_unmeasured_not_reconciled(database: Database) -> None:
    """Exit 0 says the two halves agree, and a ledger with no applied or pending movement has
    no half to compare — a mirror alone, or a refusal that moved nothing, is not one. So the
    answer is "unmeasured", and its message says what was empty: the whole ledger, or the one
    account an operator asked about while the rest of the ledger is busy."""
    idle, busy = await _account(database), await _account(database)
    await _seed(
        database,
        OverageBalance(user_id=idle, balance=Decimal("40")),
        _movement(
            idle,
            "hold:refused",
            "-3",
            state=MovementState.REFUSED,
            pool=Pool.GENERAL,
            from_overage=None,
        ),
    )

    status, payload = await tool.run(None, tool.DEFAULT_MAX_AGE_MINUTES)

    assert status == tool.EXIT_UNMEASURED
    assert "reconciled" not in payload
    assert payload["error"].startswith(
        "The movement ledger holds no applied or pending movement, so there is nothing"
    )

    await _seed(database, _movement(busy, "grant:c", "5"))

    status, payload = await tool.run(idle, tool.DEFAULT_MAX_AGE_MINUTES)

    assert status == tool.EXIT_UNMEASURED
    assert payload["error"].startswith(
        "The movement ledger holds no applied or pending movement for this account,"
    )
    assert (await tool.run(busy, tool.DEFAULT_MAX_AGE_MINUTES))[0] == tool.EXIT_OK


@pytest.mark.usefixtures("reconciled_here")
async def test_the_reconciliation_changes_nothing(database: Database) -> None:
    """It reports and changes nothing: an owed effect stays owed for the sweeper, and a
    contradiction stays where an operator can read it. A command that "fixed" either would
    be a second writer of the ledger with none of the writer's guarantees."""
    account = await _account(database)
    await _seed(
        database,
        _movement(account, "grant:stuck", "1", state=MovementState.PENDING, age=timedelta(hours=1)),
        _movement(account, "grant:never-landed", "1", landed=False),
    )
    before = await _ledger(database)

    status, _ = await tool.run(None, tool.DEFAULT_MAX_AGE_MINUTES)

    assert status == tool.EXIT_DIVERGED
    assert await _ledger(database) == before


def test_the_default_tolerance_is_three_sweeps() -> None:
    """The default explains itself as three of the sweeper's passes; held to the sweeper's
    actual cadence, so the explanation cannot drift from the number."""
    assert timedelta(minutes=tool.DEFAULT_MAX_AGE_MINUTES) == 3 * SWEEP_INTERVAL


def test_the_cli_prints_the_report_and_exits_with_its_status(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[tuple[uuid.UUID | None, int]] = []

    async def run(user: uuid.UUID | None, max_age_minutes: int) -> tuple[int, dict[str, Any]]:
        calls.append((user, max_age_minutes))
        return tool.EXIT_DIVERGED, {"reconciled": False}

    monkeypatch.setattr(tool, "run", run)
    account = uuid.uuid4()

    assert tool.main(["--user", str(account), "--max-age-minutes", "30"]) == tool.EXIT_DIVERGED
    assert json.loads(capsys.readouterr().out) == {"reconciled": False}
    assert tool.main([]) == tool.EXIT_DIVERGED
    assert calls == [(account, 30), (None, tool.DEFAULT_MAX_AGE_MINUTES)]
