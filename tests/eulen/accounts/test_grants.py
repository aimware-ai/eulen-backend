"""Plans staff give free: what a grant is, what refuses one, and every way one ends (§19.7).

The rules are the founders' (2026-12-28), and each is a claim about rows: a grant is the plan's
own entitlement with nobody paying; it never sits on top of a plan a card or an institution pays
for; it ends at once when revoked, by itself when its date passes, and is replaced by any plan the
person comes to hold; and an account has an open `plan_grants` row exactly while its status is
`granted`.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import grants
from eulen.accounts.entitlements import MATRIX, effective_tier, entitlements_for, is_dormant
from eulen.accounts.events.outbox import EventType, OutboundEvent
from eulen.accounts.grants import GrantRefusedError, Refusal, UnknownAccountError
from eulen.accounts.institutions import (
    HeldSeat,
    InstitutionSeat,
    cover,
    lock_ended,
    pause_ended,
    provision,
    redeem,
    renew,
    seats_ended,
)
from eulen.accounts.jobs import (
    GRANT_SWEEP_INTERVAL,
    SWEEP_GRANTS,
    ensure_accounts_schedules,
    sweep_expired_grants,
)
from eulen.accounts.models import Exam, User
from eulen.accounts.service import soft_delete
from eulen.accounts.subscriptions import (
    PAYING_STATUSES,
    BillingInterval,
    EntitlementSnapshot,
    GrantEndCause,
    PlanGrant,
    Subscription,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    pause,
    personal_plan_in_force,
    resolve,
    transition,
)
from eulen.data.base import Base
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork
from eulen.security.jobs import CONTEXT_DATABASE
from tests.eulen.accounts.institution_terms import EVIDENCE, OPERATOR, contract

pytestmark = pytest.mark.usefixtures("database")

STAFF = "staff@aimware.test"
WHY = "Ticket T-88: a term's access for a competition winner"


@pytest.fixture
async def student(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


async def _grant(
    database: Database,
    user_id: uuid.UUID,
    *,
    tier: Tier = Tier.PRO,
    expires_at: datetime | None = None,
    operator: str = STAFF,
    reason: str = WHY,
    stripe_customer_asked: str | None = None,
    now: datetime | None = None,
) -> bool:
    async with database.session() as session:
        return await grants.grant(
            session,
            user_id,
            tier=tier,
            expires_at=expires_at,
            operator=operator,
            reason=reason,
            stripe_customer_asked=stripe_customer_asked,
            now=now or datetime.now(UTC),
        )


async def _revoke(database: Database, user_id: uuid.UUID) -> bool:
    async with database.session() as session:
        return await grants.revoke(
            session, user_id, operator=STAFF, reason="Ticket T-90", now=datetime.now(UTC)
        )


async def _plan(database: Database, user_id: uuid.UUID) -> Subscription:
    async with database.session() as session:
        subscription = await resolve(session, user_id)
        session.expunge_all()
        return subscription


async def _grants(database: Database, user_id: uuid.UUID) -> list[PlanGrant]:
    """Every grant the account was given, oldest first."""
    async with database.session() as session:
        rows = list(reversed(await grants.history(session, user_id)))
        session.expunge_all()
        return rows


async def _reasons(database: Database, user_id: uuid.UUID) -> list[object]:
    async with database.session() as session:
        rows = await session.scalars(
            select(EntitlementSnapshot.reason)
            .where(EntitlementSnapshot.user_id == user_id)
            .order_by(EntitlementSnapshot.created_at)
        )
        return list(rows)


async def _card_plan(
    database: Database,
    user_id: uuid.UUID,
    status: SubscriptionStatus = SubscriptionStatus.ACTIVE,
    *,
    ends_at_period_end: bool = False,
) -> None:
    """The account pays for Plus with its own card: `cus_1`, `sub_1`."""
    async with database.session() as session:
        await transition(
            session,
            user_id,
            tier=Tier.PLUS,
            status=status,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            billing_interval=BillingInterval.MONTH,
            stripe_customer_id="cus_1",
            stripe_subscription_id="sub_1",
            current_period_end=datetime.now(UTC) + timedelta(days=20),
            ends_at_period_end=ends_at_period_end,
        )


async def _seat(database: Database, user_id: uuid.UUID, *, days: float = 30) -> uuid.UUID:
    """The account is on a Plus seat paid for `days` more days. The institution's id."""
    now = datetime.now(UTC)
    async with database.session() as session:
        provisioned = await provision(
            session, **contract(days=days), name="University of Jordan", tier=Tier.PLUS, seats=1
        )
        seat = await redeem(session, key=provisioned.keys[0], user_id=user_id, now=now)
        assert seat is not None
        await cover(
            session,
            user_id,
            HeldSeat(seat=seat, institution=provisioned.institution),
            reason=TransitionReason.SEAT_REDEEMED,
            at=now,
        )
        return provisioned.institution.id


async def _seat_term_passed(database: Database, user_id: uuid.UUID) -> None:
    """Move the account's seat past its term, as time passing would, before any sweep runs: the
    seat's date and the plan's, which `cover` set to the same instant."""
    passed = datetime.now(UTC) - timedelta(minutes=1)
    async with database.session() as session:
        await session.execute(
            update(InstitutionSeat)
            .where(InstitutionSeat.redeemed_by_user_id == user_id)
            .values(paid_through=passed)
        )
        await session.execute(
            update(Subscription)
            .where(Subscription.user_id == user_id)
            .values(current_period_end=passed)
        )


async def _row_counts(database: Database) -> dict[str, int]:
    async with database.session() as session:
        return {
            name: int(await session.scalar(select(func.count()).select_from(table)) or 0)
            for name, table in Base.metadata.tables.items()
        }


# ------------------------------------------------------------------ what a grant is ---


@pytest.mark.parametrize("tier", [Tier.PLUS, Tier.PRO, Tier.MAX])
def test_a_granted_plan_is_entitled_exactly_as_the_paid_plan_is(tier: Tier) -> None:
    """Every limit and feature is resolved from `effective_tier`, so equal there is equal
    everywhere: credits, searches, Deep Research runs, Council, tasks."""
    granted = Subscription(user_id=uuid.uuid4(), tier=tier, status=SubscriptionStatus.GRANTED)
    paid = Subscription(user_id=uuid.uuid4(), tier=tier, status=SubscriptionStatus.ACTIVE)

    assert effective_tier(granted) is effective_tier(paid) is tier
    assert entitlements_for(granted) == entitlements_for(paid) == MATRIX[tier]
    assert not is_dormant(granted)


def test_a_granted_plan_is_not_one_a_card_pays_for() -> None:
    """`granted` is entitled and not paying: no invoice moves it and no checkout is refused by
    it, even with a Stripe subscription id on the row."""
    granted = Subscription(
        user_id=uuid.uuid4(),
        tier=Tier.PRO,
        status=SubscriptionStatus.GRANTED,
        stripe_subscription_id="sub_old",
    )

    assert SubscriptionStatus.GRANTED not in PAYING_STATUSES
    assert not personal_plan_in_force(granted)


async def test_a_grant_puts_an_idle_account_on_the_plan_until_its_date(
    database: Database, student: uuid.UUID
) -> None:
    until = datetime.now(UTC) + timedelta(days=90)

    assert await _grant(database, student, tier=Tier.MAX, expires_at=until) is True

    plan = await _plan(database, student)
    assert (plan.tier, plan.status) == (Tier.MAX, SubscriptionStatus.GRANTED)
    assert plan.current_period_end == until
    assert plan.billing_interval is None
    assert plan.ends_at_period_end is False
    assert (plan.stripe_customer_id, plan.stripe_subscription_id) == (None, None)
    [row] = await _grants(database, student)
    assert (row.tier, row.expires_at, row.granted_by, row.reason) == (Tier.MAX, until, STAFF, WHY)
    assert (row.ended_at, row.end_cause, row.ended_by, row.end_reason) == (None, None, None, None)
    assert await _reasons(database, student) == [TransitionReason.GRANTED]


async def test_a_grant_announces_a_plan_change_and_nothing_about_money(
    database: Database, student: uuid.UUID
) -> None:
    """Track A is told the plan changed, in the pinned shape; nothing says anyone paid."""
    await _grant(database, student, tier=Tier.PLUS)

    async with database.session() as session:
        events = (await session.scalars(select(OutboundEvent))).all()
        assert [event.event_type for event in events] == [EventType.USER_PLAN_CHANGED.value]
        assert events[0].payload["data"] == {
            "user_id": str(student),
            "previous_plan": "idle",
            "new_plan": "plus",
            "from_status": "active",
            "to_status": "granted",
            "reason": "granted",
        }


async def test_a_permanent_grant_has_no_date(database: Database, student: uuid.UUID) -> None:
    await _grant(database, student, expires_at=None)

    assert (await _plan(database, student)).current_period_end is None


async def test_a_paused_account_can_be_granted_and_loses_its_dead_subscription(
    database: Database, student: uuid.UUID
) -> None:
    """A paused account keeps the id of the subscription that ended. The grant clears it, so a
    late event about that subscription matches nothing, and keeps the customer."""
    await _card_plan(database, student)
    async with database.session() as session:
        await pause(session, student, reason=TransitionReason.CANCELLED, at=datetime.now(UTC))

    assert await _grant(database, student, stripe_customer_asked="cus_1") is True

    plan = await _plan(database, student)
    assert (plan.tier, plan.status) == (Tier.PRO, SubscriptionStatus.GRANTED)
    assert (plan.stripe_customer_id, plan.stripe_subscription_id) == ("cus_1", None)
    assert plan.billing_interval is None


async def test_a_grant_is_of_a_paid_plan_and_ends_in_the_future(
    database: Database, student: uuid.UUID
) -> None:
    with pytest.raises(ValueError, match="Plus, Pro or Max"):
        await _grant(database, student, tier=Tier.IDLE)
    with pytest.raises(ValueError, match="in the future"):
        await _grant(database, student, expires_at=datetime.now(UTC) - timedelta(seconds=1))

    assert await _grants(database, student) == []


async def test_an_unknown_or_deleted_account_cannot_be_granted(
    database: Database, student: uuid.UUID
) -> None:
    with pytest.raises(UnknownAccountError):
        await _grant(database, uuid.uuid4())
    async with database.session() as session:
        user = await session.get(User, student)
        assert user is not None
        await soft_delete(session, user, datetime.now(UTC))

    with pytest.raises(UnknownAccountError):
        await _grant(database, student)
    with pytest.raises(UnknownAccountError):
        await _revoke(database, student)


# ---------------------------------------------------------------- what refuses one ---


@pytest.mark.parametrize(
    ("status", "ends_at_period_end"),
    [
        (SubscriptionStatus.ACTIVE, False),
        (SubscriptionStatus.PAST_DUE, False),
        (SubscriptionStatus.ACTIVE, True),
    ],
)
async def test_a_card_plan_in_force_refuses_a_grant(
    database: Database,
    student: uuid.UUID,
    status: SubscriptionStatus,
    ends_at_period_end: bool,
) -> None:
    """Paid, being retried, or set to end: the card is still paying for a plan the grant would
    hide."""
    await _card_plan(database, student, status, ends_at_period_end=ends_at_period_end)
    before = await _plan(database, student)

    with pytest.raises(GrantRefusedError) as refused:
        await _grant(database, student, stripe_customer_asked="cus_1")

    assert refused.value.refusal is Refusal.CARD_PLAN_IN_FORCE
    after = await _plan(database, student)
    assert (after.tier, after.status, after.stripe_subscription_id) == (
        before.tier,
        before.status,
        "sub_1",
    )
    assert await _grants(database, student) == []


async def test_a_seat_still_paid_for_refuses_a_grant(
    database: Database, student: uuid.UUID
) -> None:
    await _seat(database, student)

    with pytest.raises(GrantRefusedError) as refused:
        await _grant(database, student)

    assert refused.value.refusal is Refusal.SEAT_IN_FORCE
    assert (await _plan(database, student)).status is SubscriptionStatus.INSTITUTIONAL
    assert await _grants(database, student) == []


async def test_a_seat_whose_term_has_passed_does_not_refuse_a_grant(
    database: Database, student: uuid.UUID
) -> None:
    """Nobody pays for it any more, whether or not the seat sweep has paused it yet."""
    await _seat(database, student)
    await _seat_term_passed(database, student)

    assert await _grant(database, student) is True
    assert (await _plan(database, student)).status is SubscriptionStatus.GRANTED


async def test_a_customer_stripe_was_not_asked_about_refuses_a_grant(
    database: Database, student: uuid.UUID
) -> None:
    """The caller asked Stripe about no customer, and one is on file under the lock: a checkout
    began meanwhile, and what Stripe holds for it is unknown."""
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.IDLE,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CANCELLED,
            at=datetime.now(UTC),
            stripe_customer_id="cus_new",
        )

    with pytest.raises(GrantRefusedError) as refused:
        await _grant(database, student, stripe_customer_asked=None)

    assert refused.value.refusal is Refusal.CUSTOMER_CHANGED
    assert await _grants(database, student) == []


# ------------------------------------------------------- repeating and replacing ---


async def test_the_same_grant_again_changes_and_records_nothing(
    database: Database, student: uuid.UUID
) -> None:
    until = datetime.now(UTC) + timedelta(days=30)
    await _grant(database, student, expires_at=until)

    assert await _grant(database, student, expires_at=until, operator="other@aimware.test") is False

    [row] = await _grants(database, student)
    assert (row.granted_by, row.ended_at) == (STAFF, None)
    assert await _reasons(database, student) == [TransitionReason.GRANTED]


async def test_a_new_grant_replaces_the_open_one(database: Database, student: uuid.UUID) -> None:
    await _grant(database, student, tier=Tier.PLUS)
    until = datetime.now(UTC) + timedelta(days=14)

    changed = await _grant(
        database,
        student,
        tier=Tier.MAX,
        expires_at=until,
        operator="lead@aimware.test",
        reason="Ticket T-91: raised to Max",
    )

    assert changed is True
    old, new = await _grants(database, student)
    assert old.ended_at is not None
    assert (old.end_cause, old.ended_by, old.end_reason) == (
        GrantEndCause.REPLACED.value,
        "lead@aimware.test",
        "Ticket T-91: raised to Max",
    )
    assert (new.tier, new.expires_at, new.ended_at) == (Tier.MAX, until, None)
    plan = await _plan(database, student)
    assert (plan.tier, plan.status, plan.current_period_end) == (
        Tier.MAX,
        SubscriptionStatus.GRANTED,
        until,
    )
    assert await _reasons(database, student) == [
        TransitionReason.GRANTED,
        TransitionReason.GRANTED,
    ]


async def test_a_new_date_for_the_same_plan_replaces_the_grant_and_moves_the_period(
    database: Database, student: uuid.UUID
) -> None:
    """The plan itself did not change, so the plan history gains nothing; the grants do."""
    await _grant(database, student, expires_at=datetime.now(UTC) + timedelta(days=7))
    later = datetime.now(UTC) + timedelta(days=60)

    assert await _grant(database, student, expires_at=later) is True

    old, new = await _grants(database, student)
    assert old.end_cause == GrantEndCause.REPLACED.value
    assert (new.expires_at, new.ended_at) == (later, None)
    assert (await _plan(database, student)).current_period_end == later
    assert await _reasons(database, student) == [TransitionReason.GRANTED]


# ------------------------------------------------------------------- revoking ---


async def test_revoking_returns_the_account_to_idle_at_once_and_touches_nothing_else(
    database: Database, student: uuid.UUID
) -> None:
    """Access ends now. What the account holds stays exactly as it was: only the plan, its
    history and the event that announces it are written."""
    await _grant(database, student, tier=Tier.MAX, expires_at=datetime.now(UTC) + timedelta(days=9))
    async with database.session() as session:
        session.add(
            Exam(
                user_id=student,
                title="Anatomy final",
                on_date=date(2027, 1, 20),
                timezone="Asia/Amman",
                updated_at=datetime.now(UTC),
            )
        )
    before = await _row_counts(database)

    assert await _revoke(database, student) is True

    plan = await _plan(database, student)
    assert (plan.tier, plan.status) == (Tier.IDLE, SubscriptionStatus.ACTIVE)
    assert plan.current_period_end is None
    assert effective_tier(plan) is Tier.IDLE
    [row] = await _grants(database, student)
    assert row.ended_at is not None
    assert (row.end_cause, row.ended_by, row.end_reason) == (
        GrantEndCause.REVOKED.value,
        STAFF,
        "Ticket T-90",
    )
    assert (await _reasons(database, student))[-1] is TransitionReason.GRANT_REVOKED
    after = await _row_counts(database)
    changed = {name for name in after if after[name] != before[name]}
    assert changed == {"entitlement_snapshots", "outbound_events"}
    assert after["exams"] == 1


async def test_revoking_where_no_grant_is_open_changes_nothing(
    database: Database, student: uuid.UUID
) -> None:
    await _card_plan(database, student)

    assert await _revoke(database, student) is False

    assert (await _plan(database, student)).stripe_subscription_id == "sub_1"
    assert await _reasons(database, student) == [TransitionReason.CHECKOUT]


async def test_revoking_twice_revokes_once(database: Database, student: uuid.UUID) -> None:
    await _grant(database, student)

    assert await _revoke(database, student) is True
    assert await _revoke(database, student) is False

    assert len(await _grants(database, student)) == 1
    assert await _reasons(database, student) == [
        TransitionReason.GRANTED,
        TransitionReason.GRANT_REVOKED,
    ]


# -------------------------------------------------------------------- expiring ---


async def _sweep(database: Database) -> int:
    return await sweep_expired_grants({CONTEXT_DATABASE: database})


async def _expire_now(database: Database, user_id: uuid.UUID) -> None:
    """Move the open grant's date into the past, as time passing would."""
    async with database.session() as session:
        await session.execute(
            update(PlanGrant)
            .where(PlanGrant.user_id == user_id, PlanGrant.ended_at.is_(None))
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )


async def test_the_sweep_ends_a_grant_whose_date_has_passed_and_no_other(
    database: Database, student: uuid.UUID
) -> None:
    async with database.session() as session:
        others = [User(email=f"{uuid.uuid4().hex}@example.edu.jo") for _ in range(2)]
        session.add_all(others)
        await session.flush()
        running, permanent = (user.id for user in others)
    await _grant(database, student, expires_at=datetime.now(UTC) + timedelta(days=1))
    await _grant(database, running, expires_at=datetime.now(UTC) + timedelta(days=1))
    await _grant(database, permanent, expires_at=None)
    await _expire_now(database, student)

    assert await _sweep(database) == 1

    plan = await _plan(database, student)
    assert (plan.tier, plan.status, plan.current_period_end) == (
        Tier.IDLE,
        SubscriptionStatus.ACTIVE,
        None,
    )
    [row] = await _grants(database, student)
    assert row.ended_at is not None
    assert (row.end_cause, row.ended_by, row.end_reason) == (
        GrantEndCause.EXPIRED.value,
        None,
        None,
    )
    assert (await _reasons(database, student))[-1] is TransitionReason.GRANT_EXPIRED
    for untouched in (running, permanent):
        assert (await _plan(database, untouched)).status is SubscriptionStatus.GRANTED
    assert await _sweep(database) == 0


async def test_one_grant_that_cannot_be_ended_does_not_keep_the_rest_from_ending(
    database: Database,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The sweep reads accounts in the order of their ids, so a failure that stopped it would
    stop it at the same account on every run, and nobody after that account would ever lose an
    expired grant. The account that fails is skipped, named in the log, and the job still fails,
    as the seat sweep leaves one seat that fails behind (`billing.seats`)."""
    async with database.session() as session:
        others = [User(email=f"{uuid.uuid4().hex}@example.edu.jo") for _ in range(2)]
        session.add_all(others)
        await session.flush()
        stuck, *rest = sorted([student, *(user.id for user in others)])
    for user_id in (stuck, *rest):
        await _grant(database, user_id, expires_at=datetime.now(UTC) + timedelta(days=1))
        await _expire_now(database, user_id)
    expire = grants._expire

    async def all_but_the_first(session: AsyncSession, user_id: uuid.UUID, now: datetime) -> bool:
        if user_id == stuck:
            raise RuntimeError("this one cannot be ended")
        return await expire(session, user_id, now)

    monkeypatch.setattr(grants, "_expire", all_but_the_first)

    with (
        caplog.at_level(logging.ERROR, logger="eulen.accounts.grants"),
        pytest.raises(grants.GrantSweepError) as raised,
    ):
        await _sweep(database)

    assert (raised.value.ended, raised.value.failed) == (2, 1)
    [record] = [entry for entry in caplog.records if entry.name == "eulen.accounts.grants"]
    assert record.__dict__["user_id"] == str(stuck)
    assert record.exc_info is not None
    for user_id in rest:
        assert (await _plan(database, user_id)).status is SubscriptionStatus.ACTIVE
    assert (await _plan(database, stuck)).status is SubscriptionStatus.GRANTED
    [row] = await _grants(database, stuck)
    assert row.ended_at is None

    monkeypatch.undo()
    assert await _sweep(database) == 1


async def test_the_sweep_schedules_its_next_run_and_is_seeded_at_startup(
    database: Database,
) -> None:
    now = datetime.now(UTC)
    await ensure_accounts_schedules(database, now)
    async with database.session() as session:
        seeded = (await session.scalars(select(DueWork).where(DueWork.kind == SWEEP_GRANTS))).one()
        assert seeded.next_run_at <= now
        await session.delete(seeded)

    await _sweep(database)

    async with database.session() as session:
        successor = (
            await session.scalars(select(DueWork).where(DueWork.kind == SWEEP_GRANTS))
        ).one()
        assert successor.reference == SWEEP_GRANTS
        assert successor.next_run_at >= now + GRANT_SWEEP_INTERVAL - timedelta(seconds=5)


# ------------------------------------------------------- a seat behind the grant ---


async def _granted_over_a_lapsed_seat_since_renewed(
    database: Database, user_id: uuid.UUID
) -> uuid.UUID:
    """The account's seat ran out, staff granted it a plan, and the institution then renewed:
    the seat is paid for again, behind the grant. The seat's id."""
    institution_id = await _seat(database, user_id)
    await _seat_term_passed(database, user_id)
    await _grant(database, user_id, tier=Tier.MAX, expires_at=datetime.now(UTC) + timedelta(days=5))
    async with database.session() as session:
        renewed = await renew(
            session,
            institution_id,
            paid_through=datetime.now(UTC) + timedelta(days=200),
            actor=OPERATOR,
            evidence=EVIDENCE,
            at=datetime.now(UTC),
        )
        assert renewed is not None
    plan = await _plan(database, user_id)
    assert plan.status is SubscriptionStatus.GRANTED, "a renewal leaves a granted plan alone"
    assert plan.institution_seat_id is not None
    return plan.institution_seat_id


async def test_a_revoked_grant_returns_the_account_to_the_seat_it_still_holds(
    database: Database, student: uuid.UUID
) -> None:
    seat_id = await _granted_over_a_lapsed_seat_since_renewed(database, student)

    assert await _revoke(database, student) is True

    plan = await _plan(database, student)
    assert (plan.tier, plan.status) == (Tier.PLUS, SubscriptionStatus.INSTITUTIONAL)
    assert plan.institution_seat_id == seat_id
    async with database.session() as session:
        seat = await session.get(InstitutionSeat, seat_id)
        assert seat is not None
        assert plan.current_period_end == seat.paid_through
    assert (await _reasons(database, student))[-1] is TransitionReason.SEAT_RESUMED
    assert (await _grants(database, student))[-1].end_cause == GrantEndCause.REVOKED.value


async def test_an_expired_grant_returns_the_account_to_the_seat_it_still_holds(
    database: Database, student: uuid.UUID
) -> None:
    await _granted_over_a_lapsed_seat_since_renewed(database, student)
    await _expire_now(database, student)

    assert await _sweep(database) == 1

    plan = await _plan(database, student)
    assert (plan.tier, plan.status) == (Tier.PLUS, SubscriptionStatus.INSTITUTIONAL)
    assert (await _reasons(database, student))[-1] is TransitionReason.SEAT_RESUMED
    assert (await _grants(database, student))[-1].end_cause == GrantEndCause.EXPIRED.value


async def _swept(database: Database) -> None:
    """What the seat sweep does to a holder whose term ran out and who gave no card to fall back
    on (`billing.seats`): the pause the kernel keeps for it."""
    now = datetime.now(UTC)
    async with database.session() as session:
        [term] = await seats_ended(session, now=now, limit=10)
        ended = await lock_ended(session, term, now=now)
        assert ended is not None
        await pause_ended(session, ended)


def _standing(plan: Subscription) -> tuple[object, ...]:
    """Everything on the plan's row that says where the account stands."""
    return (
        plan.tier,
        plan.status,
        plan.billing_interval,
        plan.current_period_end,
        plan.ends_at_period_end,
        plan.institution_seat_id,
        plan.stripe_subscription_id,
    )


@pytest.mark.parametrize("ends", [GrantEndCause.REVOKED, GrantEndCause.EXPIRED])
async def test_a_grant_that_ends_over_a_lapsed_seat_leaves_the_holder_for_the_renewal_to_resume(
    database: Database, student: uuid.UUID, ends: GrantEndCause
) -> None:
    """Staff bridge the gap between an institution's terms with a grant, and the grant ends
    before the renewal lands. The holder is left exactly where the seat sweep had left them,
    paused on the seat, so the renewal resumes them as it would have had nobody granted
    anything. Left on Idle they would never be resumed, and a new key would be refused for
    the seat they still hold."""
    institution_id = await _seat(database, student)
    await _seat_term_passed(database, student)
    await _swept(database)
    paused = await _plan(database, student)
    assert (paused.tier, paused.status) == (Tier.PLUS, SubscriptionStatus.PAUSED)
    assert paused.institution_seat_id is not None

    await _grant(database, student, tier=Tier.MAX, expires_at=datetime.now(UTC) + timedelta(days=5))
    if ends is GrantEndCause.REVOKED:
        assert await _revoke(database, student) is True
    else:
        await _expire_now(database, student)
        assert await _sweep(database) == 1

    plan = await _plan(database, student)
    assert _standing(plan) == _standing(paused)
    assert effective_tier(plan) is Tier.IDLE
    assert (await _reasons(database, student))[-1] is (
        TransitionReason.GRANT_REVOKED
        if ends is GrantEndCause.REVOKED
        else TransitionReason.GRANT_EXPIRED
    )
    assert (await _grants(database, student))[-1].end_cause == ends.value

    async with database.session() as session:
        renewed = await renew(
            session,
            institution_id,
            paid_through=datetime.now(UTC) + timedelta(days=200),
            actor=OPERATOR,
            evidence=EVIDENCE,
            at=datetime.now(UTC),
        )
        assert renewed is not None
    resumed = await _plan(database, student)
    assert (resumed.tier, resumed.status) == (Tier.PLUS, SubscriptionStatus.INSTITUTIONAL)
    assert resumed.institution_seat_id == paused.institution_seat_id
    assert (await _reasons(database, student))[-1] is TransitionReason.SEAT_RESUMED


async def test_a_grant_given_before_the_seat_sweep_ran_ends_as_the_sweep_would_have_left_it(
    database: Database, student: uuid.UUID
) -> None:
    """The term had passed and the sweep had not yet paused the holder when staff granted the
    plan. The grant's end does what the sweep never got to: paused, at the seat's tier, the
    seat still named."""
    await _seat(database, student)
    await _seat_term_passed(database, student)
    seat_id = (await _plan(database, student)).institution_seat_id
    await _grant(database, student, tier=Tier.MAX)

    assert await _revoke(database, student) is True

    plan = await _plan(database, student)
    assert (plan.tier, plan.status, plan.billing_interval) == (
        Tier.PLUS,
        SubscriptionStatus.PAUSED,
        BillingInterval.YEAR,
    )
    assert plan.institution_seat_id == seat_id
    async with database.session() as session:
        seat = await session.get(InstitutionSeat, seat_id)
        assert seat is not None
        assert plan.current_period_end == seat.paid_through


# ------------------------------------------------- another plan takes its place ---


async def test_any_plan_that_takes_a_grants_place_closes_it_as_replaced(
    database: Database, student: uuid.UUID
) -> None:
    """The invariant's other half, held in `transition`: whatever moves the plan off `granted`
    — here a checkout's first activation — closes the open grant in the same transaction."""
    await _grant(database, student)

    await _card_plan(database, student)

    [row] = await _grants(database, student)
    assert row.ended_at is not None
    assert (row.end_cause, row.ended_by, row.end_reason) == (
        GrantEndCause.REPLACED.value,
        None,
        "Replaced by another plan (checkout).",
    )
    assert (await _plan(database, student)).status is SubscriptionStatus.ACTIVE


async def test_a_key_redeemed_on_a_grant_replaces_it(
    database: Database, student: uuid.UUID
) -> None:
    await _grant(database, student, tier=Tier.MAX)

    await _seat(database, student)

    [row] = await _grants(database, student)
    assert (row.end_cause, row.ended_by, row.end_reason) == (
        GrantEndCause.REPLACED.value,
        None,
        "Replaced by another plan (seat_redeemed).",
    )
    plan = await _plan(database, student)
    assert (plan.tier, plan.status) == (Tier.PLUS, SubscriptionStatus.INSTITUTIONAL)


async def test_an_account_has_an_open_grant_exactly_while_it_is_granted(
    database: Database, student: uuid.UUID
) -> None:
    """Asked of the tables after every kind of move, the way a migration check would."""
    mismatched = text(
        "SELECT count(*) FROM subscriptions s FULL JOIN "
        "(SELECT user_id FROM plan_grants WHERE ended_at IS NULL) g USING (user_id) "
        "WHERE (s.status = 'granted') IS DISTINCT FROM (g.user_id IS NOT NULL)"
    )

    async def holds() -> bool:
        async with database.session() as session:
            return int(await session.scalar(mismatched) or 0) == 0

    await _grant(database, student)
    assert await holds()
    await _grant(database, student, tier=Tier.MAX)
    assert await holds()
    await _revoke(database, student)
    assert await holds()
    await _grant(database, student)
    await _card_plan(database, student)
    assert await holds()
    async with database.session() as session:
        await pause(session, student, reason=TransitionReason.CANCELLED, at=datetime.now(UTC))
    await _grant(database, student, stripe_customer_asked="cus_1")
    await _expire_now(database, student)
    await _sweep(database)
    assert await holds()


async def test_only_one_grant_can_be_open_for_an_account(
    database: Database, student: uuid.UUID
) -> None:
    """The database's own refusal, behind the code's."""
    await _grant(database, student)

    with pytest.raises(Exception, match="uq_plan_grants_user_id"):
        async with database.session() as session:
            session.add(PlanGrant(user_id=student, tier=Tier.PLUS, granted_by=STAFF, reason=WHY))


# -------------------------------------------------------------------- deletion ---


async def test_deleting_an_account_ends_its_grant(database: Database, student: uuid.UUID) -> None:
    """A deleted account's plan ends with it, and no open grant is left where staff cannot
    reach it."""
    await _grant(database, student)

    async with database.session() as session:
        user = await session.get(User, student)
        assert user is not None
        await soft_delete(session, user, datetime.now(UTC))

    plan = await _plan(database, student)
    assert (plan.tier, plan.status) == (Tier.IDLE, SubscriptionStatus.ACTIVE)
    [row] = await _grants(database, student)
    assert row.ended_at is not None
    assert (row.end_cause, row.ended_by, row.end_reason) == (
        GrantEndCause.REVOKED.value,
        None,
        grants.DELETED,
    )


async def test_deleting_an_account_granted_over_a_lapsed_seat_leaves_it_paused_on_the_seat(
    database: Database, student: uuid.UUID
) -> None:
    """Where a deleted account whose seat ran out stands with no grant at all: paused on the
    seat, which deletion does not take from it, and with no grant left open."""
    await _seat(database, student)
    await _seat_term_passed(database, student)
    seat_id = (await _plan(database, student)).institution_seat_id
    await _grant(database, student, tier=Tier.MAX)

    async with database.session() as session:
        user = await session.get(User, student)
        assert user is not None
        await soft_delete(session, user, datetime.now(UTC))

    plan = await _plan(database, student)
    assert (plan.tier, plan.status, plan.institution_seat_id) == (
        Tier.PLUS,
        SubscriptionStatus.PAUSED,
        seat_id,
    )
    [row] = await _grants(database, student)
    assert (row.end_cause, row.ended_by, row.end_reason) == (
        GrantEndCause.REVOKED.value,
        None,
        grants.DELETED,
    )
    assert (await _reasons(database, student))[-1] is TransitionReason.GRANT_REVOKED
