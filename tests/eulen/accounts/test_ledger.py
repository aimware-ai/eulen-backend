"""The ledger: holds, priced lines, and the arithmetic of charging them exactly (§18.5,
§18.6, §18.9, §25.2).

Against real rows, because the properties that matter are about rows: a line is written
once however often its job retries; a settlement charges exactly the sum of the student's
lines and moves the bucket by the difference from the hold; a release hands back the whole
hold and makes every line it had Eulen's. The bucket half is `test_credits.py`'s.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from eulen.accounts import ledger
from eulen.accounts.ledger import (
    AUXILIARY_PURPOSES,
    POST_TURN_PURPOSES,
    Line,
    ModelCall,
    Purpose,
)
from eulen.accounts.metering import (
    ACTION_POOL,
    AbsorbedCause,
    Action,
    Attribution,
    LedgerStatus,
    LineKind,
    Pool,
)
from eulen.accounts.models import User
from eulen.accounts.pricing.units import CREDIT_USD
from eulen.data.engine import Database

pytestmark = pytest.mark.usefixtures("database")

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
async def student(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


async def _hold(
    database: Database,
    user_id: uuid.UUID,
    amount: str,
    *,
    action: Action = Action.REASONING_MESSAGE,
) -> ledger.Reservation:
    """An action's hold in the state its bucket debit leaves it, which these tests start from.

    Two phases, because that is what an admission is: the row is written `pending` and only
    its hold's movement makes it `reserved` (`eulen.accounts.credits.reserve`). The debit
    itself is `test_credits.py`'s subject; here the ledger is handed an already-held action
    and asked what its lines, settlement and release do to it.
    """
    async with database.session() as session:
        reservation = await ledger.open_reservation(
            session,
            reservation_id=uuid.uuid4(),
            user_id=user_id,
            action=action,
            held_credits=Decimal(amount),
        )
        await ledger.admit(session, reservation.id, from_overage=False)
        return reservation


def _line(
    reservation: ledger.Reservation,
    amount: str,
    *,
    attribution: Attribution = Attribution.STUDENT,
    cause: AbsorbedCause | None = None,
    step_key: str | None = None,
) -> Line:
    value = Decimal(amount)
    return Line(
        reservation_id=reservation.id,
        user_id=reservation.user_id,
        step_key=step_key or uuid.uuid4().hex,
        kind=LineKind.MODEL_CALL,
        attribution=attribution,
        cause=cause,
        purpose=Purpose.CHAT.value,
        price_version="0123456789ab",
        usd=value * CREDIT_USD,
        credits=value,
        occurred_at=NOW,
        input_tokens=100,
        cached_input_tokens=0,
        output_tokens=50,
    )


# ------------------------------------------------------------------ vocabulary ---


def test_every_action_draws_exactly_one_pool_and_only_web_search_the_quota() -> None:
    assert set(ACTION_POOL) == set(Action)
    assert {action for action, pool in ACTION_POOL.items() if pool is Pool.WEB_SEARCH} == {
        Action.WEB_SEARCH_CALL
    }


def test_one_message_action_covers_every_reasoning_level() -> None:
    """The level is a column on the ledger line, not part of the action (founder,
    2026-11-07), so a model with other levels is not a migration."""
    assert [action for action in Action if action.value.endswith("_message")] == [
        Action.REASONING_MESSAGE
    ]
    line = Line(
        reservation_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        step_key="s",
        kind=LineKind.MODEL_CALL,
        attribution=Attribution.STUDENT,
        cause=None,
        purpose=Purpose.CHAT.value,
        price_version="v",
        usd=Decimal(0),
        credits=Decimal(0),
        occurred_at=datetime.now(UTC),
        reasoning_level="max",
    )
    assert line.row()["reasoning_level"] == "max"


def test_post_turn_work_is_auxiliary_work() -> None:
    assert POST_TURN_PURPOSES <= AUXILIARY_PURPOSES
    assert Purpose.CHAT not in AUXILIARY_PURPOSES


def test_a_platform_line_names_its_cause_and_only_a_platform_line_does() -> None:
    reservation = ledger.Reservation(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        action=Action.REASONING_MESSAGE,
        pool=Pool.GENERAL,
        credits=Decimal(3),
        from_overage=False,
    )
    with pytest.raises(ValueError, match="cause"):
        _line(reservation, "1", attribution=Attribution.PLATFORM)
    with pytest.raises(ValueError, match="cause"):
        _line(reservation, "1", cause=AbsorbedCause.FAILED_ACTION)


def test_a_model_call_has_its_own_step_key() -> None:
    first = ModelCall(purpose=Purpose.CHAT, model_requested="m", occurred_at=NOW)
    second = ModelCall(purpose=Purpose.CHAT, model_requested="m", occurred_at=NOW)
    assert first.step_key != second.step_key


# ------------------------------------------------------------------- the hold ---


async def test_a_hold_records_the_fixed_credit_and_its_pool(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _hold(database, student, "5", action=Action.WEB_SEARCH_CALL)

    async with database.session() as session:
        entry = await ledger.entry_for(session, reservation.id)
    assert entry is not None
    assert entry.status is LedgerStatus.RESERVED
    assert entry.credit_usd == CREDIT_USD
    assert entry.pool is Pool.WEB_SEARCH
    assert entry.held_credits == Decimal(5)


async def test_a_top_up_adds_to_the_hold_only_while_it_is_open(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _hold(database, student, "3")
    async with database.session() as session:
        extended = await ledger.extend_hold(session, reservation.id, Decimal(4))
    assert extended.credits == Decimal(7)

    async with database.session() as session:
        await ledger.settle(session, reservation=extended, retained_credits=Decimal(0), at=NOW)
    async with database.session() as session:
        with pytest.raises(LookupError):
            await ledger.extend_hold(session, extended.id, Decimal(1))
        with pytest.raises(ValueError, match="positive"):
            await ledger.extend_hold(session, extended.id, Decimal(0))


# ------------------------------------------------------------------- the lines ---


async def test_a_line_is_written_once_however_often_it_is_delivered(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _hold(database, student, "3")
    line = _line(reservation, "1.25", step_key="the-answer")

    async with database.session() as session:
        first = await ledger.write_lines(session, [line])
    async with database.session() as session:
        again = await ledger.write_lines(session, [line])

    assert first == frozenset({"the-answer"})
    assert again == frozenset()


# -------------------------------------------------------------- the settlement ---


async def test_a_cheaper_action_returns_the_difference(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _hold(database, student, "5")
    async with database.session() as session:
        await ledger.write_lines(session, [_line(reservation, "1.2"), _line(reservation, "0.3")])
        settlement = await ledger.settle(
            session, reservation=reservation, retained_credits=Decimal(0), at=NOW
        )

    assert settlement is not None
    assert settlement.charged_credits == Decimal("1.5")
    assert settlement.returned_credits == Decimal("3.5")
    assert settlement.debited_credits == 0
    assert settlement.overrun_credits == 0
    assert settlement.real_cost_usd == Decimal("1.5") * CREDIT_USD


async def test_a_dearer_action_is_charged_the_difference_and_it_is_recorded(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _hold(database, student, "3")
    async with database.session() as session:
        await ledger.write_lines(session, [_line(reservation, "4.75")])
        settlement = await ledger.settle(
            session, reservation=reservation, retained_credits=Decimal(0), at=NOW
        )
        entry = await ledger.entry_for(session, reservation.id)

    assert settlement is not None
    assert settlement.charged_credits == Decimal("4.75")
    assert settlement.returned_credits == 0
    assert settlement.debited_credits == Decimal("1.75")
    assert settlement.overrun_credits == Decimal("1.75")
    assert entry is not None and entry.overrun_credits == Decimal("1.75")


async def test_eulens_lines_are_absorbed_not_charged(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _hold(database, student, "5")
    async with database.session() as session:
        await ledger.write_lines(
            session,
            [
                _line(reservation, "1"),
                _line(
                    reservation,
                    "2",
                    attribution=Attribution.PLATFORM,
                    cause=AbsorbedCause.CITATION_REGENERATION,
                ),
            ],
        )
        settlement = await ledger.settle(
            session, reservation=reservation, retained_credits=Decimal(0), at=NOW
        )

    assert settlement is not None
    assert settlement.charged_credits == Decimal(1)
    assert settlement.absorbed_usd == Decimal(2) * CREDIT_USD


async def test_a_retention_is_kept_back_from_the_hold(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _hold(database, student, "5")
    other = await _hold(database, student, "1")
    async with database.session() as session:
        await ledger.write_lines(session, [_line(reservation, "2")])
        settlement = await ledger.settle(
            session, reservation=reservation, retained_credits=Decimal(1), at=NOW
        )

    assert settlement is not None
    assert settlement.retained_credits == Decimal(1)
    assert settlement.returned_credits == Decimal(2)
    async with database.session() as session:
        with pytest.raises(ValueError, match="never negative"):
            await ledger.settle(session, reservation=other, retained_credits=Decimal(-1), at=NOW)


async def test_settling_twice_changes_nothing(database: Database, student: uuid.UUID) -> None:
    reservation = await _hold(database, student, "3")
    async with database.session() as session:
        await ledger.write_lines(session, [_line(reservation, "1")])
        first = await ledger.settle(
            session, reservation=reservation, retained_credits=Decimal(0), at=NOW
        )
    async with database.session() as session:
        second = await ledger.settle(
            session, reservation=reservation, retained_credits=Decimal(0), at=NOW
        )

    assert first is not None
    assert second is None


# ------------------------------------------------------------------ the release ---


async def test_a_release_returns_the_whole_hold_and_makes_every_line_eulens(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _hold(database, student, "4")
    async with database.session() as session:
        await ledger.write_lines(session, [_line(reservation, "1.5")])
        returned = await ledger.release(session, reservation=reservation, at=NOW)
        entry = await ledger.entry_for(session, reservation.id)
    async with database.session() as session:
        absorbed = await ledger.absorbed_since(session, student, since=NOW - timedelta(days=1))
    async with database.session() as session:
        again = await ledger.release(session, reservation=reservation, at=NOW)

    assert returned == Decimal(4)
    assert again == 0
    assert entry is not None
    assert entry.status is LedgerStatus.RELEASED
    assert entry.charged_credits == 0
    assert entry.absorbed_usd == Decimal("1.5") * CREDIT_USD
    assert absorbed == Decimal("1.5")


# ---------------------------------------------------------------- the retention ---


async def test_post_turn_work_draws_the_retention_first_then_the_source(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _hold(database, student, "5")
    async with database.session() as session:
        await ledger.settle(session, reservation=reservation, retained_credits=Decimal(1), at=NOW)
    async with database.session() as session:
        within = await ledger.charge_retention(
            session, reservation_id=reservation.id, amount=Decimal("0.6")
        )
    async with database.session() as session:
        beyond = await ledger.charge_retention(
            session, reservation_id=reservation.id, amount=Decimal("0.7")
        )

    assert within is not None and within.debited_credits == 0
    assert beyond is not None and beyond.debited_credits == Decimal("0.3")


async def test_closing_a_retention_returns_its_remainder_once(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _hold(database, student, "5")
    async with database.session() as session:
        await ledger.settle(session, reservation=reservation, retained_credits=Decimal(1), at=NOW)
        await ledger.charge_retention(
            session, reservation_id=reservation.id, amount=Decimal("0.25")
        )
    async with database.session() as session:
        due = await ledger.retentions_due(session, settled_before=NOW + timedelta(hours=1))
    async with database.session() as session:
        closed = await ledger.close_retention(session, reservation_id=reservation.id, at=NOW)
    async with database.session() as session:
        again = await ledger.close_retention(session, reservation_id=reservation.id, at=NOW)
        after = await ledger.charge_retention(
            session, reservation_id=reservation.id, amount=Decimal("0.5")
        )

    assert reservation.id in due
    assert closed is not None and closed.charged_credits == Decimal("0.75")
    assert again is None
    # Work landing after the retention closed is still the student's, debited in full.
    assert after is not None and after.debited_credits == Decimal("0.5")


async def test_an_unsettled_turn_has_no_retention_to_charge(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _hold(database, student, "5")
    async with database.session() as session:
        charge = await ledger.charge_retention(
            session, reservation_id=reservation.id, amount=Decimal(1)
        )
    assert charge is None


# ---------------------------------------------------------------- the account's lock ---


async def test_locking_an_account_says_whether_it_is_still_open(
    database: Database, student: uuid.UUID
) -> None:
    async with database.session() as session:
        assert await ledger.lock_account(session, student)

        user = await session.get(User, student)
        assert user is not None
        user.deleted_at = NOW
        await session.flush()

        assert not await ledger.lock_account(session, student)
        assert not await ledger.lock_account(session, uuid.uuid4())


# ------------------------------------------------------------ in flight, stranded ---


async def test_in_flight_counts_open_holds_inside_the_lease(
    database: Database, student: uuid.UUID
) -> None:
    open_one = await _hold(database, student, "1")
    closed = await _hold(database, student, "1")
    uploads = [
        await _hold(database, student, "1", action=Action.ATTACHMENT_PROCESSING) for _ in range(2)
    ]
    async with database.session() as session:
        await ledger.release(session, reservation=closed, at=NOW)
    async with database.session() as session:
        counted = await ledger.in_flight(
            session, student, uploads=False, since=datetime.now(UTC) - timedelta(hours=1)
        )
        files = await ledger.in_flight(
            session, student, uploads=True, since=datetime.now(UTC) - timedelta(hours=1)
        )
        after_lease = await ledger.in_flight(
            session, student, uploads=False, since=datetime.now(UTC) + timedelta(hours=1)
        )
        stranded = await ledger.stranded(
            session, reserved_before=datetime.now(UTC) + timedelta(hours=1)
        )
        fresh = await ledger.stranded(
            session, reserved_before=datetime.now(UTC) - timedelta(hours=1)
        )

    assert counted == 1
    assert files == len(uploads)
    assert after_lease == 0
    assert set(stranded) == {open_one.id, *(upload.id for upload in uploads)}
    assert fresh == []
