"""The institution lifecycle after provisioning: per-seat terms, lapse, renewal, and the
history that records them (§19.6, §32.100, §32.101).

Each property here is one a founder decision of 2026-10-22 rests on, and each fails in a
way nobody would see until a student did:

- **A seat ends at its own paid-through date.** Provisioning states the term, a key past
  it cannot be redeemed, and a lapse moves nobody already on a seat.
- **`lapsed` is reversible.** A renewal returns the institution to `active`, extends every
  seat, and puts back the holders the end of their seat had paused — and never touches a
  holder who is paying for a plan of their own.
- **Every change is on the record.** An `institution_events` row in the transaction of the
  change, naming the operator and their evidence; the database refuses one that does not.

Against real Postgres, because the renewal is a multi-table update and the history's
guarantees are check constraints — both are the database's to keep.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from eulen.accounts.institutions import (
    DesignationConflictError,
    HeldSeat,
    Institution,
    InstitutionEvent,
    InstitutionEventKind,
    InstitutionSeat,
    InstitutionStatus,
    ProvisionedSeats,
    Renewal,
    cover,
    designate_admin,
    held_seat,
    lapse,
    provision,
    record_signal,
    redeem,
    renew,
)
from eulen.accounts.models import User
from eulen.accounts.subscriptions import (
    BillingInterval,
    EntitlementSnapshot,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    pause,
    resolve,
    transition,
)
from eulen.data.engine import Database
from tests.conftest import until_waiting_on_a_lock
from tests.eulen.accounts.institution_terms import EVIDENCE, OPERATOR, contract

# ------------------------------------------------------------------------ helpers ---


async def _account(database: Database, email: str = "s@example.edu.jo") -> uuid.UUID:
    async with database.session() as session:
        user = User(email=email)
        session.add(user)
        await session.flush()
        return user.id


async def _institution(
    database: Database,
    *,
    seats: int = 2,
    days: float = 30,
    stripe_customer_id: str | None = None,
) -> ProvisionedSeats:
    async with database.session() as session:
        provisioned = await provision(
            session,
            **contract(days=days),
            name="University of Jordan",
            tier=Tier.PLUS,
            seats=seats,
            stripe_customer_id=stripe_customer_id,
        )
        session.expunge_all()
        return provisioned


async def _on_seat(database: Database, key: str, user_id: uuid.UUID) -> uuid.UUID:
    """Redeem `key` for the account and put it on the seat, the way the redeem route does."""
    now = datetime.now(UTC)
    async with database.session() as session:
        seat = await redeem(session, key=key, user_id=user_id, now=now)
        assert seat is not None
        institution = await session.get(Institution, seat.institution_id)
        assert institution is not None
        await cover(
            session,
            user_id,
            HeldSeat(seat=seat, institution=institution),
            reason=TransitionReason.SEAT_REDEEMED,
            at=now,
        )
        return seat.id


async def _events(database: Database, institution_id: uuid.UUID) -> list[InstitutionEvent]:
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(InstitutionEvent)
                    .where(InstitutionEvent.institution_id == institution_id)
                    .order_by(InstitutionEvent.at, InstitutionEvent.created_at)
                )
            )
            .scalars()
            .all()
        )
        session.expunge_all()
        return list(rows)


async def _seats(database: Database, institution_id: uuid.UUID) -> list[InstitutionSeat]:
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(InstitutionSeat).where(InstitutionSeat.institution_id == institution_id)
                )
            )
            .scalars()
            .all()
        )
        session.expunge_all()
        return list(rows)


async def _status(database: Database, institution_id: uuid.UUID) -> InstitutionStatus:
    async with database.session() as session:
        institution = await session.get(Institution, institution_id)
        assert institution is not None
        return institution.status


# ------------------------------------------------------------------- provisioning ---


async def test_provisioning_records_the_term_on_every_seat_and_in_the_history(
    database: Database,
) -> None:
    """§32.101: the contract's term end is stated at provisioning, carried by every seat, and
    the history opens with who provisioned it and on what evidence — the row an audit of
    the institution starts from."""
    terms = contract(days=200)
    async with database.session() as session:
        provisioned = await provision(
            session, **terms, name="Yarmouk University", tier=Tier.MAX, seats=3
        )
        institution_id = provisioned.institution.id

    seats = await _seats(database, institution_id)
    assert len(seats) == 3
    assert {seat.paid_through for seat in seats} == {terms["paid_through"]}
    assert all(seat.notice_raised_for is None for seat in seats)

    events = await _events(database, institution_id)
    assert len(events) == 1
    opened = events[0]
    assert opened.kind is InstitutionEventKind.PROVISIONED
    assert opened.from_status is None
    assert opened.to_status is InstitutionStatus.ACTIVE
    assert opened.paid_through == terms["paid_through"]
    assert (opened.actor, opened.evidence) == (OPERATOR, EVIDENCE)
    assert opened.stripe_event_id is None


async def test_a_term_that_has_already_ended_is_refused(database: Database) -> None:
    """A seat pool born expired could not be redeemed at all — a typo in the date, caught
    before it becomes a contract nobody can use."""
    async with database.session() as session:
        with pytest.raises(ValueError, match="not yet passed"):
            await provision(session, **contract(days=-1), name="Late U", tier=Tier.PLUS, seats=5)


async def test_a_stripe_customer_names_one_institution(database: Database) -> None:
    """The webhook path attributes an event to the institution whose customer it names
    (§32.101), so two institutions on one customer would make that attribution ambiguous."""
    await _institution(database, stripe_customer_id="cus_institution")

    async with database.session() as session:
        with pytest.raises(ValueError, match="another institution"):
            await provision(
                session,
                **contract(),
                name="Second U",
                tier=Tier.PLUS,
                seats=5,
                stripe_customer_id="cus_institution",
            )


async def test_a_students_stripe_customer_cannot_become_an_institutions(
    database: Database,
) -> None:
    """An event for an institution's customer never reaches a student's plan, so a customer
    already on a student's account would make that student's own subscription events vanish
    into the institution's history."""
    student = await _account(database)
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_student",
            stripe_subscription_id="sub_student",
        )

    async with database.session() as session:
        with pytest.raises(ValueError, match="student's"):
            await provision(
                session,
                **contract(),
                name="Borrowed U",
                tier=Tier.PLUS,
                seats=5,
                stripe_customer_id="cus_student",
            )


# ------------------------------------------------------------------------- redeem ---


async def test_a_key_past_its_seats_term_is_refused(database: Database) -> None:
    """§32.101: a student who claimed a seat past its paid-through date would be on a plan
    nobody pays for, ended by the next sweep — so the key is refused, with the one outcome
    every refused key gets (§21.2)."""
    provisioned = await _institution(database, days=10)
    student = await _account(database)

    async with database.session() as session:
        late = datetime.now(UTC) + timedelta(days=11)
        assert await redeem(session, key=provisioned.keys[0], user_id=student, now=late) is None

    async with database.session() as session:
        in_term = await redeem(
            session, key=provisioned.keys[0], user_id=student, now=datetime.now(UTC)
        )
    assert in_term is not None


# -------------------------------------------------------------------------- lapse ---


async def test_a_lapse_is_recorded_with_its_operator_and_evidence(database: Database) -> None:
    """§32.100: the lapse authority is the operator surface, and institutional money may be
    paid by transfer or in cash — so the record of the human decision is what an audit has."""
    provisioned = await _institution(database)
    institution_id = provisioned.institution.id

    async with database.session() as session:
        outcome = await lapse(
            session,
            institution_id,
            actor="finance@aimware.test",
            evidence="Invoice INV-7 unpaid at 60 days",
            at=datetime.now(UTC),
        )
        assert outcome is not None
        assert outcome.changed is True

    assert await _status(database, institution_id) is InstitutionStatus.LAPSED
    lapsed = [
        e
        for e in await _events(database, institution_id)
        if e.kind is not InstitutionEventKind.PROVISIONED
    ]
    assert len(lapsed) == 1
    assert lapsed[0].kind is InstitutionEventKind.LAPSED
    assert (lapsed[0].from_status, lapsed[0].to_status) == (
        InstitutionStatus.ACTIVE,
        InstitutionStatus.LAPSED,
    )
    assert lapsed[0].actor == "finance@aimware.test"
    assert lapsed[0].evidence == "Invoice INV-7 unpaid at 60 days"


async def test_lapsing_twice_records_one_lapse(database: Database) -> None:
    """An operator's retry after a timeout must not write a second row claiming a second
    lapse that never happened."""
    provisioned = await _institution(database)
    institution_id = provisioned.institution.id

    changes: list[bool] = []
    for _ in range(2):
        async with database.session() as session:
            outcome = await lapse(
                session, institution_id, actor=OPERATOR, evidence=EVIDENCE, at=datetime.now(UTC)
            )
            assert outcome is not None
            changes.append(outcome.changed)

    assert changes == [True, False]
    kinds = [event.kind for event in await _events(database, institution_id)]
    assert kinds.count(InstitutionEventKind.LAPSED) == 1


async def test_lapsing_an_unknown_institution_finds_nothing(database: Database) -> None:
    async with database.session() as session:
        assert (
            await lapse(
                session, uuid.uuid4(), actor=OPERATOR, evidence=EVIDENCE, at=datetime.now(UTC)
            )
            is None
        )


async def test_a_lapse_stops_new_redemptions_and_moves_nobody_on_a_seat(
    database: Database,
) -> None:
    """The founder's decision of 2026-10-22: lapsing stops new redemptions at once, and a
    seat already redeemed runs to its own paid-through date — a late renewal must cut nobody
    off mid-term."""
    provisioned = await _institution(database)
    holder = await _account(database, "holder@example.edu.jo")
    newcomer = await _account(database, "newcomer@example.edu.jo")
    await _on_seat(database, provisioned.keys[0], holder)
    async with database.session() as session:
        before = await resolve(session, holder)
        before_state = (before.tier, before.status, before.current_period_end)

    async with database.session() as session:
        await lapse(
            session,
            provisioned.institution.id,
            actor=OPERATOR,
            evidence=EVIDENCE,
            at=datetime.now(UTC),
        )

    async with database.session() as session:
        refused = await redeem(
            session, key=provisioned.keys[1], user_id=newcomer, now=datetime.now(UTC)
        )
        assert refused is None
        after = await resolve(session, holder)
        assert (after.tier, after.status, after.current_period_end) == before_state
    assert before_state[1] is SubscriptionStatus.INSTITUTIONAL


# ------------------------------------------------------------------------ renewal ---


async def test_a_renewal_extends_every_seat_and_resumes_only_what_the_seat_covers(
    database: Database,
) -> None:
    """§32.101's renewal, against all four kinds of seat an institution can have.

    An unredeemed seat is extended, so it stays claimable for the new term. A holder on the
    seat has their displayed term moved. A holder the seat's end had paused is put back on
    it — §19.5's resume, recorded as `SEAT_RESUMED`. A holder paying for a plan of their own
    is left exactly as they were: a seat and a personal plan are two payers.
    """
    provisioned = await _institution(database, seats=4, days=30)
    institution_id = provisioned.institution.id
    on_seat = await _account(database, "on-seat@example.edu.jo")
    paused = await _account(database, "paused@example.edu.jo")
    personal = await _account(database, "personal@example.edu.jo")
    await _on_seat(database, provisioned.keys[0], on_seat)
    await _on_seat(database, provisioned.keys[1], paused)
    await _on_seat(database, provisioned.keys[2], personal)

    async with database.session() as session:
        await pause(session, paused, reason=TransitionReason.SEAT_LAPSED, at=datetime.now(UTC))
        await transition(
            session,
            personal,
            tier=Tier.MAX,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            billing_interval=BillingInterval.MONTH,
            stripe_customer_id="cus_personal",
            stripe_subscription_id="sub_personal",
            current_period_end=datetime.now(UTC) + timedelta(days=12),
        )
        personal_before = await resolve(session, personal)
        personal_state = (
            personal_before.tier,
            personal_before.status,
            personal_before.current_period_end,
            personal_before.stripe_subscription_id,
        )

    renewed_to = datetime.now(UTC) + timedelta(days=400)
    async with database.session() as session:
        outcome = await renew(
            session,
            institution_id,
            paid_through=renewed_to,
            actor=OPERATOR,
            evidence="Renewal PO 2027",
            at=datetime.now(UTC),
        )
        assert outcome is not None
        assert (outcome.changed, outcome.reinstated, outcome.holders_resumed) == (True, False, 1)

    assert {seat.paid_through for seat in await _seats(database, institution_id)} == {renewed_to}

    async with database.session() as session:
        stays = await resolve(session, on_seat)
        assert stays.status is SubscriptionStatus.INSTITUTIONAL
        assert stays.current_period_end == renewed_to

        resumed = await resolve(session, paused)
        assert (resumed.tier, resumed.status) == (Tier.PLUS, SubscriptionStatus.INSTITUTIONAL)
        assert resumed.current_period_end == renewed_to

        untouched = await resolve(session, personal)
        assert (
            untouched.tier,
            untouched.status,
            untouched.current_period_end,
            untouched.stripe_subscription_id,
        ) == personal_state

        reasons = (
            (
                await session.execute(
                    select(EntitlementSnapshot.reason)
                    .where(EntitlementSnapshot.user_id == paused)
                    .order_by(EntitlementSnapshot.created_at)
                )
            )
            .scalars()
            .all()
        )
    assert reasons[-1] is TransitionReason.SEAT_RESUMED

    renewed = [
        e for e in await _events(database, institution_id) if e.kind is InstitutionEventKind.RENEWED
    ]
    assert len(renewed) == 1
    assert renewed[0].paid_through == renewed_to
    assert (renewed[0].from_status, renewed[0].to_status) == (
        InstitutionStatus.ACTIVE,
        InstitutionStatus.ACTIVE,
    )
    assert renewed[0].evidence == "Renewal PO 2027"


async def test_a_renewal_leaves_a_plan_bought_at_the_same_moment_alone(
    database: Database,
) -> None:
    """The seat's end had paused the holder, and their own purchase is being recorded while
    the institution renews. The renewal waits for it and finds nobody paused: the plan the
    student has just paid for stays theirs, and the seat waits behind it."""
    provisioned = await _institution(database, seats=1)
    holder = await _account(database)
    await _on_seat(database, provisioned.keys[0], holder)
    async with database.session() as session:
        await pause(session, holder, reason=TransitionReason.SEAT_LAPSED, at=datetime.now(UTC))

    async def renewal() -> Renewal | None:
        async with database.session() as session:
            return await renew(
                session,
                provisioned.institution.id,
                paid_through=datetime.now(UTC) + timedelta(days=400),
                actor=OPERATOR,
                evidence=EVIDENCE,
                at=datetime.now(UTC),
            )

    async with database.session() as session:
        await transition(
            session,
            holder,
            tier=Tier.MAX,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_personal",
            stripe_subscription_id="sub_personal",
        )
        renewing = asyncio.create_task(renewal())
        await until_waiting_on_a_lock(database)

    outcome = await renewing
    assert outcome is not None
    assert outcome.holders_resumed == 0
    async with database.session() as session:
        plan = await resolve(session, holder)
        assert (plan.tier, plan.status) == (Tier.MAX, SubscriptionStatus.ACTIVE)
        assert plan.stripe_subscription_id == "sub_personal"


async def test_a_renewal_reinstates_a_lapsed_institution(database: Database) -> None:
    """§32.100: `lapsed` is reversible — a returning customer is renewed, not re-provisioned,
    and its keys become redeemable again for the new term."""
    provisioned = await _institution(database)
    institution_id = provisioned.institution.id
    async with database.session() as session:
        await lapse(
            session, institution_id, actor=OPERATOR, evidence=EVIDENCE, at=datetime.now(UTC)
        )

    async with database.session() as session:
        outcome = await renew(
            session,
            institution_id,
            paid_through=datetime.now(UTC) + timedelta(days=365),
            actor=OPERATOR,
            evidence="Paid by transfer TRX-19",
            at=datetime.now(UTC),
        )
        assert outcome is not None
        assert outcome.reinstated is True

    assert await _status(database, institution_id) is InstitutionStatus.ACTIVE
    last = (await _events(database, institution_id))[-1]
    assert last.kind is InstitutionEventKind.RENEWED
    assert (last.from_status, last.to_status) == (
        InstitutionStatus.LAPSED,
        InstitutionStatus.ACTIVE,
    )

    student = await _account(database)
    async with database.session() as session:
        seat = await redeem(
            session, key=provisioned.keys[0], user_id=student, now=datetime.now(UTC)
        )
    assert seat is not None


async def test_a_renewal_to_a_date_that_has_passed_is_refused(database: Database) -> None:
    provisioned = await _institution(database)
    async with database.session() as session:
        with pytest.raises(ValueError, match="not yet passed"):
            await renew(
                session,
                provisioned.institution.id,
                paid_through=datetime.now(UTC) - timedelta(minutes=1),
                actor=OPERATOR,
                evidence=EVIDENCE,
                at=datetime.now(UTC),
            )


async def test_a_renewal_that_would_shorten_the_term_is_refused(database: Database) -> None:
    """A renewal that ended a running seat early would cut its holder off on a typo."""
    provisioned = await _institution(database, days=90)
    async with database.session() as session:
        with pytest.raises(ValueError, match="extends the term"):
            await renew(
                session,
                provisioned.institution.id,
                paid_through=datetime.now(UTC) + timedelta(days=30),
                actor=OPERATOR,
                evidence=EVIDENCE,
                at=datetime.now(UTC),
            )

    seats = await _seats(database, provisioned.institution.id)
    assert all(seat.paid_through > datetime.now(UTC) + timedelta(days=80) for seat in seats)


async def test_repeating_a_renewal_changes_and_records_nothing(database: Database) -> None:
    """A retried request is safe: the second renewal to the term an active institution
    already holds is not a second renewal."""
    provisioned = await _institution(database)
    institution_id = provisioned.institution.id
    renewed_to = datetime.now(UTC) + timedelta(days=365)

    outcomes = []
    for _ in range(2):
        async with database.session() as session:
            outcome = await renew(
                session,
                institution_id,
                paid_through=renewed_to,
                actor=OPERATOR,
                evidence=EVIDENCE,
                at=datetime.now(UTC),
            )
            assert outcome is not None
            outcomes.append(outcome.changed)

    assert outcomes == [True, False]
    kinds = [event.kind for event in await _events(database, institution_id)]
    assert kinds.count(InstitutionEventKind.RENEWED) == 1


async def test_renewing_an_unknown_institution_finds_nothing(database: Database) -> None:
    async with database.session() as session:
        assert (
            await renew(
                session,
                uuid.uuid4(),
                paid_through=datetime.now(UTC) + timedelta(days=30),
                actor=OPERATOR,
                evidence=EVIDENCE,
                at=datetime.now(UTC),
            )
            is None
        )


# -------------------------------------------------------------------- held seats ---


async def test_a_held_seat_is_the_accounts_own_and_still_paid_for(database: Database) -> None:
    """`held_seat` is what refuses a second key, resumes a seat when a personal plan ends,
    and decides who a renewal resumes — so each of its four answers is asserted."""
    provisioned = await _institution(database, days=30)
    owner = await _account(database, "owner@example.edu.jo")
    other = await _account(database, "other@example.edu.jo")
    nobody = await _account(database, "nobody@example.edu.jo")
    seat_id = await _on_seat(database, provisioned.keys[0], owner)

    async with database.session() as session:
        # Pointing another account's row at the owner's seat, which no route ever does: the
        # seat is held by whoever redeemed it, not by whichever row names it.
        await transition(
            session,
            other,
            tier=Tier.PLUS,
            status=SubscriptionStatus.INSTITUTIONAL,
            reason=TransitionReason.SEAT_REDEEMED,
            at=datetime.now(UTC),
            institution_seat_id=seat_id,
        )

    now = datetime.now(UTC)
    async with database.session() as session:
        assert await held_seat(session, await resolve(session, nobody), now=now) is None
        assert await held_seat(session, await resolve(session, other), now=now) is None
        later = now + timedelta(days=31)
        assert await held_seat(session, await resolve(session, owner), now=later) is None
        held = await held_seat(session, await resolve(session, owner), now=now)
        assert held is not None
        assert held.seat.id == seat_id
        assert held.institution.id == provisioned.institution.id


async def test_a_lapsed_institutions_seat_is_still_held_until_its_date(
    database: Database,
) -> None:
    """A lapse stops new redemptions and nothing else, so a redeemed seat is still held — and
    still what a student falls back to — until its own paid-through date."""
    provisioned = await _institution(database, days=30)
    owner = await _account(database)
    await _on_seat(database, provisioned.keys[0], owner)
    async with database.session() as session:
        await lapse(
            session,
            provisioned.institution.id,
            actor=OPERATOR,
            evidence=EVIDENCE,
            at=datetime.now(UTC),
        )

    async with database.session() as session:
        held = await held_seat(session, await resolve(session, owner), now=datetime.now(UTC))
    assert held is not None
    assert held.institution.status is InstitutionStatus.LAPSED


# ------------------------------------------------------------------- the history ---


async def test_a_stripe_signal_cannot_be_recorded_as_an_operators_action(
    database: Database,
) -> None:
    """`record_signal` carries Stripe's reports only; an operator's action carries an actor
    and evidence and goes through `lapse` or `renew`."""
    provisioned = await _institution(database)
    async with database.session() as session:
        institution = await session.get(Institution, provisioned.institution.id)
        assert institution is not None
        with pytest.raises(ValueError, match="operator's action"):
            await record_signal(
                session,
                institution,
                InstitutionEventKind.LAPSED,
                stripe_event_id="evt_not_an_operator",
                stripe_invoice_id=None,
                at=datetime.now(UTC),
            )


async def test_the_history_refuses_an_operators_row_without_its_operator_or_evidence(
    database: Database,
) -> None:
    """The check constraint, not the code path, is the guarantee: a row written by anything
    — a future caller, a hand-written repair — still has to say who acted and on what."""
    provisioned = await _institution(database)
    for actor, evidence in (("ops@aimware.test", None), (None, "Receipt 4")):
        with pytest.raises(IntegrityError, match="operator_attributed"):
            async with database.session() as session:
                session.add(
                    InstitutionEvent(
                        institution_id=provisioned.institution.id,
                        kind=InstitutionEventKind.LAPSED,
                        from_status=InstitutionStatus.ACTIVE,
                        to_status=InstitutionStatus.LAPSED,
                        actor=actor,
                        evidence=evidence,
                        at=datetime.now(UTC),
                    )
                )
                await session.flush()


async def test_the_history_refuses_a_stripe_report_without_its_event(
    database: Database,
) -> None:
    """A Stripe report is recorded once per event (`stripe_event_id` is unique), which is
    only a guarantee if every report names its event."""
    provisioned = await _institution(database)
    with pytest.raises(IntegrityError, match="stripe_attributed"):
        async with database.session() as session:
            session.add(
                InstitutionEvent(
                    institution_id=provisioned.institution.id,
                    kind=InstitutionEventKind.INVOICE_PAYMENT_FAILED,
                    from_status=InstitutionStatus.ACTIVE,
                    to_status=InstitutionStatus.ACTIVE,
                    at=datetime.now(UTC),
                )
            )
            await session.flush()

    async with database.session() as session:
        count = await session.scalar(
            select(func.count(InstitutionEvent.id)).where(
                InstitutionEvent.kind == InstitutionEventKind.INVOICE_PAYMENT_FAILED
            )
        )
    assert count == 0


# -------------------------------------------------------------- the one admin ---


async def test_provisioning_refuses_an_admin_who_administers_another_institution(
    database: Database,
) -> None:
    """One account administers at most one institution, from whichever side it is set: the
    dashboard resolves the caller's institution from the account alone (§19.6)."""
    admin = await _account(database, "registrar@ju.edu.jo")
    async with database.session() as session:
        await provision(
            session, **contract(), name="First", tier=Tier.PLUS, seats=1, admin_user_id=admin
        )

    with pytest.raises(ValueError, match="already administers another institution"):
        async with database.session() as session:
            await provision(
                session, **contract(), name="Second", tier=Tier.PLUS, seats=1, admin_user_id=admin
            )

    async with database.session() as session:
        names = (await session.execute(select(Institution.name))).scalars().all()
    assert names == ["First"]


async def test_two_designations_of_one_account_at_once_leave_it_one_institution(
    database: Database,
) -> None:
    """Each designation locks only its own institution, so without the lock on the account
    two operators racing could both find it free and both write. The second waits on the
    first, reads its committed designation, and is refused."""
    await _account(database, "registrar@ju.edu.jo")
    first = (await _institution(database)).institution.id
    second = (await _institution(database)).institution.id

    async def racing_designation() -> None:
        async with database.session() as session:
            await designate_admin(
                session,
                second,
                email="registrar@ju.edu.jo",
                actor=OPERATOR,
                evidence=EVIDENCE,
                at=datetime.now(UTC),
            )

    async with database.session() as session:
        outcome = await designate_admin(
            session,
            first,
            email="registrar@ju.edu.jo",
            actor=OPERATOR,
            evidence=EVIDENCE,
            at=datetime.now(UTC),
        )
        assert outcome is not None
        assert outcome.changed is True
        racing = asyncio.create_task(racing_designation())
        await until_waiting_on_a_lock(database)

    with pytest.raises(DesignationConflictError, match="already administers"):
        await racing

    async with database.session() as session:
        admins = dict(
            (await session.execute(select(Institution.id, Institution.admin_user_id)))
            .tuples()
            .all()
        )
    assert admins[first] is not None
    assert admins[second] is None


async def _designate(database: Database, institution_id: uuid.UUID, email: str) -> None:
    async with database.session() as session:
        outcome = await designate_admin(
            session,
            institution_id,
            email=email,
            actor=OPERATOR,
            evidence=EVIDENCE,
            at=datetime.now(UTC),
        )
        assert outcome is not None
        assert outcome.changed is True


async def test_a_designation_records_the_admin_it_made_and_the_one_it_replaced(
    database: Database,
) -> None:
    """The founders' decision of 2026-12-12: the history says who, not only that. The first
    designation of an institution with no admin names the account and no predecessor; a move
    names both, so the record answers "who could see the seat list, and since when" on its
    own."""
    registrar = await _account(database, "registrar@ju.edu.jo")
    dean = await _account(database, "dean@ju.edu.jo")
    institution_id = (await _institution(database)).institution.id

    await _designate(database, institution_id, "registrar@ju.edu.jo")
    await _designate(database, institution_id, "dean@ju.edu.jo")

    provisioned, first, moved = await _events(database, institution_id)
    assert provisioned.kind is InstitutionEventKind.PROVISIONED
    assert (provisioned.admin_user_id, provisioned.previous_admin_user_id) == (None, None)
    assert first.kind is InstitutionEventKind.ADMIN_DESIGNATED
    assert (first.admin_user_id, first.previous_admin_user_id) == (registrar, None)
    assert moved.kind is InstitutionEventKind.ADMIN_DESIGNATED
    assert (moved.admin_user_id, moved.previous_admin_user_id) == (dean, registrar)


async def test_provisioning_with_an_admin_records_it_as_the_first_designation(
    database: Database,
) -> None:
    """Provisioning that names the admin is the institution's first designation, so its row
    names the account; there is no previous admin at provisioning. Without one, it names
    nobody."""
    admin = await _account(database, "registrar@ju.edu.jo")
    async with database.session() as session:
        with_admin = await provision(
            session, **contract(), name="First", tier=Tier.PLUS, seats=1, admin_user_id=admin
        )
        without = await provision(session, **contract(), name="Second", tier=Tier.PLUS, seats=1)

    (named,) = await _events(database, with_admin.institution.id)
    (unnamed,) = await _events(database, without.institution.id)
    assert named.kind is InstitutionEventKind.PROVISIONED
    assert (named.admin_user_id, named.previous_admin_user_id) == (admin, None)
    assert (unnamed.admin_user_id, unnamed.previous_admin_user_id) == (None, None)


async def test_a_provisioning_cannot_name_a_previous_admin(database: Database) -> None:
    """The check constraint: an institution being provisioned has had no admin to replace."""
    admin = await _account(database, "registrar@ju.edu.jo")
    provisioned = await _institution(database)
    with pytest.raises(IntegrityError, match="admins_only_on_designation"):
        async with database.session() as session:
            session.add(
                InstitutionEvent(
                    institution_id=provisioned.institution.id,
                    kind=InstitutionEventKind.PROVISIONED,
                    to_status=InstitutionStatus.ACTIVE,
                    actor=OPERATOR,
                    evidence=EVIDENCE,
                    at=datetime.now(UTC),
                    previous_admin_user_id=admin,
                )
            )
            await session.flush()


async def test_only_a_designation_may_name_admins_in_the_history(database: Database) -> None:
    """The check constraint, not the code path: a lapse, a renewal or a Stripe report that
    named an admin would be claiming a grant that never happened."""
    admin = await _account(database, "registrar@ju.edu.jo")
    provisioned = await _institution(database)
    for column in ("admin_user_id", "previous_admin_user_id"):
        with pytest.raises(IntegrityError, match="admins_only_on_designation"):
            async with database.session() as session:
                session.add(
                    InstitutionEvent(
                        institution_id=provisioned.institution.id,
                        kind=InstitutionEventKind.LAPSED,
                        from_status=InstitutionStatus.ACTIVE,
                        to_status=InstitutionStatus.LAPSED,
                        actor=OPERATOR,
                        evidence=EVIDENCE,
                        at=datetime.now(UTC),
                        **{column: admin},
                    )
                )
                await session.flush()


async def test_removing_a_former_admin_clears_the_historys_reference_to_them(
    database: Database,
) -> None:
    """`ON DELETE SET NULL`, as `institution_exports` has: deletion is soft today (§4.6), but
    an audit row must never be what stops an account being removed. Proved with a raw delete
    of the replaced admin — the current one is still held by `institutions.admin_user_id`."""
    await _account(database, "registrar@ju.edu.jo")
    dean = await _account(database, "dean@ju.edu.jo")
    institution_id = (await _institution(database)).institution.id
    await _designate(database, institution_id, "registrar@ju.edu.jo")
    await _designate(database, institution_id, "dean@ju.edu.jo")
    async with database.session() as session:
        await session.execute(
            text("DELETE FROM users WHERE email = :email"), {"email": "registrar@ju.edu.jo"}
        )

    _, first, moved = await _events(database, institution_id)
    assert (first.admin_user_id, first.previous_admin_user_id) == (None, None)
    assert (moved.admin_user_id, moved.previous_admin_user_id) == (dean, None)
    assert moved.kind is InstitutionEventKind.ADMIN_DESIGNATED
