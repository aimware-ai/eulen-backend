"""The ledger: open actions, priced lines, and the arithmetic of charging them exactly
(§18.5, §18.6, §18.9, §25.2, §32.155).

Against real rows, because the properties that matter are about rows: an action is opened
with nothing taken for it; a line is written once however often its job retries; a
settlement charges exactly the sum of the student's lines; a release charges nothing and
makes every line it had Eulen's; and what a release before §32.155 left held is found and
emptied once. The bucket half is `test_credits.py`'s.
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
    CreditLedgerEntry,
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


async def _open(
    database: Database,
    user_id: uuid.UUID,
    *,
    action: Action = Action.REASONING_MESSAGE,
    from_overage: bool = False,
) -> ledger.Reservation:
    """An action as its admission leaves it: open, with nothing taken for it (§32.155).

    The admission itself is `test_admission.py`'s subject; here the ledger is handed an open
    action and asked what its lines, settlement and release do to it.
    """
    async with database.session() as session:
        return await ledger.open_reservation(
            session,
            reservation_id=uuid.uuid4(),
            user_id=user_id,
            action=action,
            from_overage=from_overage,
        )


async def _older(
    database: Database,
    user_id: uuid.UUID,
    *,
    status: LedgerStatus,
    held: str = "0",
    retained: str | None = None,
    retention_charged: str | None = None,
    retention_closed_at: datetime | None = None,
) -> uuid.UUID:
    """A row as a release before §32.155 left it, which nothing writes any more: a hold taken
    before the work, and a settled turn's retention for its post-turn work."""
    reservation_id = uuid.uuid4()
    settled = status is LedgerStatus.SETTLED
    async with database.session() as session:
        session.add(
            CreditLedgerEntry(
                user_id=user_id,
                reservation_id=reservation_id,
                action=Action.REASONING_MESSAGE,
                pool=Pool.GENERAL,
                status=status,
                credit_usd=CREDIT_USD,
                held_credits=Decimal(held),
                from_overage=False,
                charged_credits=Decimal(1) if settled else None,
                settled_at=NOW if settled else None,
                retained_credits=None if retained is None else Decimal(retained),
                retention_charged_credits=None
                if retention_charged is None
                else Decimal(retention_charged),
                retention_closed_at=retention_closed_at,
            )
        )
    return reservation_id


async def _entry(database: Database, reservation_id: uuid.UUID) -> CreditLedgerEntry:
    async with database.session() as session:
        entry = await ledger.entry_for(session, reservation_id)
        assert entry is not None
        session.expunge(entry)
        return entry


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


# ------------------------------------------------------------- the open action ---


@pytest.mark.parametrize("from_overage", [False, True])
async def test_an_open_action_records_its_pool_and_its_ledger_and_takes_nothing(
    database: Database, student: uuid.UUID, from_overage: bool
) -> None:
    """§32.155: the row is `reserved` from its first write and holds nothing. Which ledger
    pays is decided as it is admitted and written with it."""
    reservation = await _open(
        database, student, action=Action.WEB_SEARCH_CALL, from_overage=from_overage
    )

    entry = await _entry(database, reservation.id)
    assert entry.status is LedgerStatus.RESERVED
    assert entry.credit_usd == CREDIT_USD
    assert entry.pool is Pool.WEB_SEARCH
    assert entry.held_credits == Decimal(0)
    assert entry.from_overage is from_overage
    assert entry.charged_credits is None
    assert entry.settled_at is None
    assert reservation.pool is Pool.WEB_SEARCH
    assert reservation.from_overage is from_overage
    assert reservation.created_at == entry.created_at


async def test_only_an_open_action_is_read_back_as_one(
    database: Database, student: uuid.UUID
) -> None:
    """A job that did not admit an action reads it back by id, and a closed or unknown one
    reads as nothing to charge."""
    reservation = await _open(database, student)
    async with database.session() as session:
        found = await ledger.reservation_for(session, reservation.id)
        await ledger.release(session, reservation=reservation, at=NOW)
        closed = await ledger.reservation_for(session, reservation.id)
        unknown = await ledger.reservation_for(session, uuid.uuid4())

    assert found == reservation
    assert closed is None
    assert unknown is None


# ------------------------------------------------------------------- the lines ---


async def test_a_line_is_written_once_however_often_it_is_delivered(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _open(database, student)
    line = _line(reservation, "1.25", step_key="the-answer")

    async with database.session() as session:
        first = await ledger.write_lines(session, [line])
    async with database.session() as session:
        again = await ledger.write_lines(session, [line])

    assert first == frozenset({"the-answer"})
    assert again == frozenset()


# -------------------------------------------------------------- the settlement ---


async def test_an_action_is_charged_the_sum_of_its_student_lines(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _open(database, student)
    async with database.session() as session:
        await ledger.write_lines(session, [_line(reservation, "1.2"), _line(reservation, "0.3")])
        settlement = await ledger.settle(session, reservation=reservation, at=NOW)

    assert settlement is not None
    assert settlement.reservation_id == reservation.id
    assert settlement.charged_credits == Decimal("1.5")
    assert settlement.real_cost_usd == Decimal("1.5") * CREDIT_USD
    assert settlement.absorbed_usd == 0
    entry = await _entry(database, reservation.id)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == Decimal("1.5")
    assert entry.settled_at == NOW
    assert entry.uncovered_credits is None
    assert entry.usage_input_tokens == 200
    assert entry.usage_output_tokens == 100


async def test_an_action_that_cost_its_student_nothing_settles_at_zero(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _open(database, student)
    async with database.session() as session:
        settlement = await ledger.settle(session, reservation=reservation, at=NOW)

    assert settlement is not None
    assert settlement.charged_credits == 0
    assert (await _entry(database, reservation.id)).status is LedgerStatus.SETTLED


async def test_eulens_lines_are_absorbed_not_charged(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _open(database, student)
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
        settlement = await ledger.settle(session, reservation=reservation, at=NOW)

    assert settlement is not None
    assert settlement.charged_credits == Decimal(1)
    assert settlement.absorbed_usd == Decimal(2) * CREDIT_USD


async def test_settling_twice_changes_nothing(database: Database, student: uuid.UUID) -> None:
    reservation = await _open(database, student)
    async with database.session() as session:
        await ledger.write_lines(session, [_line(reservation, "1")])
        first = await ledger.settle(session, reservation=reservation, at=NOW)
    async with database.session() as session:
        await ledger.write_lines(session, [_line(reservation, "3")])
        second = await ledger.settle(session, reservation=reservation, at=NOW)

    assert first is not None
    assert second is None
    assert (await _entry(database, reservation.id)).charged_credits == Decimal(1)


# ------------------------------------------------------------------ the release ---


async def test_a_release_charges_nothing_and_makes_every_line_eulens(
    database: Database, student: uuid.UUID
) -> None:
    reservation = await _open(database, student)
    async with database.session() as session:
        await ledger.write_lines(session, [_line(reservation, "1.5")])
        closed = await ledger.release(session, reservation=reservation, at=NOW)
    async with database.session() as session:
        absorbed = await ledger.absorbed_since(session, student, since=NOW - timedelta(days=1))
    async with database.session() as session:
        again = await ledger.release(session, reservation=reservation, at=NOW)

    assert closed is True
    assert again is False
    entry = await _entry(database, reservation.id)
    assert entry.status is LedgerStatus.RELEASED
    assert entry.charged_credits == 0
    assert entry.real_cost_usd == 0
    assert entry.absorbed_usd == Decimal("1.5") * CREDIT_USD
    assert entry.unaccounted_credits is None
    assert absorbed == Decimal("1.5")


async def test_a_settled_action_is_not_released(database: Database, student: uuid.UUID) -> None:
    reservation = await _open(database, student)
    async with database.session() as session:
        await ledger.write_lines(session, [_line(reservation, "1")])
        await ledger.settle(session, reservation=reservation, at=NOW)
        released = await ledger.release(session, reservation=reservation, at=NOW)

    assert released is False
    entry = await _entry(database, reservation.id)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == Decimal(1)


async def test_a_swept_release_records_what_its_calls_in_flight_could_have_cost(
    database: Database, student: uuid.UUID
) -> None:
    """§24.3.1: nothing is held, so what a dead process may have spent is what each call it
    had in flight could cost at most, written before the call left."""
    reservation = await _open(database, student)
    quiet = await _open(database, student)
    async with database.session() as session:
        for bound in ("2.5", "4"):
            await ledger.open_exposure(
                session,
                identifier=uuid.uuid4(),
                user_id=student,
                reservation_id=reservation.id,
                credits_bound=Decimal(bound),
                absorbed=False,
            )
    async with database.session() as session:
        await ledger.release(session, reservation=reservation, at=NOW, unaccounted=True)
        await ledger.release(session, reservation=quiet, at=NOW, unaccounted=True)
        still_exposed = await ledger.exposed(session, student)

    assert (await _entry(database, reservation.id)).unaccounted_credits == Decimal("6.5")
    assert (await _entry(database, quiet.id)).unaccounted_credits is None
    assert still_exposed == 0


# --------------------------------------------- what purchased credits did not cover ---


async def test_what_purchased_credits_could_not_cover_is_written_on_the_action_and_counted(
    database: Database, student: uuid.UUID
) -> None:
    """§32.155: a charge takes purchased credits below zero by some amount, and that amount is
    money Eulen paid. The 31-day ceiling counts it, where the part
    the credits did pay for is the student's own and is not counted."""
    reservation = await _open(database, student, from_overage=True)
    since = NOW - timedelta(days=31)
    async with database.session() as session:
        await ledger.write_lines(session, [_line(reservation, "5")])
        await ledger.settle(session, reservation=reservation, at=NOW)
        paid_by_the_student = await ledger.cost_since(session, student, since=since)
    async with database.session() as session:
        await ledger.record_uncovered(session, reservation.id, Decimal("1.25"))
    async with database.session() as session:
        await ledger.record_uncovered(session, reservation.id, Decimal("0.75"))
    async with database.session() as session:
        counted = await ledger.cost_since(session, student, since=since)
        dated = await ledger.ceiling_costs(session, student, since=since)
        with pytest.raises(LookupError):
            await ledger.record_uncovered(session, uuid.uuid4(), Decimal(1))

    assert paid_by_the_student == 0
    assert (await _entry(database, reservation.id)).uncovered_credits == Decimal(2)
    assert counted == Decimal(2)
    assert dated.total == counted
    assert dated.dated == ((NOW, Decimal(2)),)


# ------------------------------------------------- what an older release still holds ---


async def test_only_actions_an_older_release_left_holding_credits_are_found(
    database: Database, student: uuid.UUID
) -> None:
    """An open action with a hold, and a settled turn whose retention is still open. Not an
    action admitted since, which holds nothing; and not one that older release closed itself,
    whose row keeps the size of the hold it was refunded."""
    held = await _older(database, student, status=LedgerStatus.RESERVED, held="20")
    retaining = await _older(
        database, student, status=LedgerStatus.SETTLED, held="20", retained="3"
    )
    await _open(database, student)
    await _older(
        database,
        student,
        status=LedgerStatus.SETTLED,
        held="20",
        retained="3",
        retention_closed_at=NOW,
    )
    await _older(database, student, status=LedgerStatus.SETTLED, held="20")
    await _older(database, student, status=LedgerStatus.RELEASED, held="20")
    await _older(database, student, status=LedgerStatus.PENDING, held="20")

    async with database.session() as session:
        found = await ledger.legacy_holds(session)

    assert set(found) == {held, retaining}


async def test_an_older_hold_is_given_up_whole_and_a_retention_less_what_it_paid_for(
    database: Database, student: uuid.UUID
) -> None:
    held = await _older(database, student, status=LedgerStatus.RESERVED, held="20")
    retaining = await _older(
        database, student, status=LedgerStatus.SETTLED, retained="3", retention_charged="1.25"
    )
    overdrawn = await _older(
        database, student, status=LedgerStatus.SETTLED, retained="1", retention_charged="2"
    )
    later = NOW + timedelta(minutes=3)

    async with database.session() as session:
        amounts = {}
        for reservation_id in (held, retaining, overdrawn):
            entry = await ledger.entry_for(session, reservation_id, lock=True)
            assert entry is not None
            amounts[reservation_id] = (
                ledger.take_legacy_hold(entry, later),
                ledger.take_legacy_hold(entry, later),
            )
    async with database.session() as session:
        left = await ledger.legacy_holds(session)

    assert amounts[held] == (Decimal(20), Decimal(0))
    assert amounts[retaining] == (Decimal("1.75"), Decimal(0))
    assert amounts[overdrawn] == (Decimal(0), Decimal(0))
    assert left == []
    assert (await _entry(database, held)).held_credits == 0
    assert (await _entry(database, held)).status is LedgerStatus.RESERVED
    assert (await _entry(database, retaining)).retention_closed_at == later
    assert (await _entry(database, overdrawn)).retention_closed_at == later


async def test_a_closed_action_and_one_admitted_since_give_up_nothing(
    database: Database, student: uuid.UUID
) -> None:
    released = await _older(database, student, status=LedgerStatus.RELEASED, held="20")
    waiting = await _older(database, student, status=LedgerStatus.PENDING, held="20")
    admitted = await _open(database, student)

    async with database.session() as session:
        amounts = []
        for reservation_id in (released, waiting, admitted.id):
            entry = await ledger.entry_for(session, reservation_id, lock=True)
            assert entry is not None
            amounts.append(ledger.take_legacy_hold(entry, NOW))

    assert amounts == [Decimal(0), Decimal(0), Decimal(0)]
    assert (await _entry(database, released)).held_credits == Decimal(20)


async def test_an_admission_still_waiting_for_its_hold_is_released_holding_nothing(
    database: Database, student: uuid.UUID
) -> None:
    """The bucket never gave it its hold, so nothing was taken and nothing is returned. Only
    such a row is closed this way: an action that started is somebody's to close."""
    waiting = await _older(database, student, status=LedgerStatus.PENDING, held="20")
    running = await _open(database, student)

    async with database.session() as session:
        await ledger.close_unanswered(session, waiting, NOW)
        await ledger.close_unanswered(session, running.id, NOW)

    closed = await _entry(database, waiting)
    assert closed.status is LedgerStatus.RELEASED
    assert closed.held_credits == 0
    assert closed.settled_at == NOW
    assert (await _entry(database, running.id)).status is LedgerStatus.RESERVED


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


async def test_in_flight_counts_open_actions_inside_the_lease(
    database: Database, student: uuid.UUID
) -> None:
    open_one = await _open(database, student)
    closed = await _open(database, student)
    uploads = [
        await _open(database, student, action=Action.ATTACHMENT_PROCESSING) for _ in range(2)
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
