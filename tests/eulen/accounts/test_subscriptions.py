"""Plan transitions, the audit trail, and the pause that loses nothing (§19.2, §19.5,
§32.58).

The verification item this module exists for is the sharpest one in Phase 4: **downgrade
→ re-upgrade restores entitlements exactly, with nothing deleted in between.** That is a
claim about what the database still contains, so it is asserted against rows rather than
against a resolver's answer.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from eulen.accounts.entitlements import effective_tier, entitlements_for, is_dormant
from eulen.accounts.events.outbox import EventType, OutboundEvent
from eulen.accounts.models import Role, User
from eulen.accounts.subscriptions import (
    EntitlementSnapshot,
    Subscription,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    pause,
    resolve,
    transition,
)
from eulen.data.engine import Database

pytestmark = pytest.mark.usefixtures("database")


@pytest.fixture
async def student(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


async def _snapshots(database: Database, user_id: uuid.UUID) -> list[EntitlementSnapshot]:
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(EntitlementSnapshot)
                    .where(EntitlementSnapshot.user_id == user_id)
                    .order_by(EntitlementSnapshot.at, EntitlementSnapshot.created_at)
                )
            )
            .scalars()
            .all()
        )
        session.expunge_all()
        return list(rows)


async def _plan_events(database: Database) -> list[OutboundEvent]:
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(OutboundEvent).where(
                        OutboundEvent.event_type == EventType.USER_PLAN_CHANGED.value
                    )
                )
            )
            .scalars()
            .all()
        )
        session.expunge_all()
        return list(rows)


# ------------------------------------------------------------------- resolution ---


async def test_an_account_with_no_row_is_on_idle(database: Database, student: uuid.UUID) -> None:
    """§19.2: no plan *is* Idle. A caller that had to handle an absent subscription would
    be a caller that can forget to."""
    async with database.session() as session:
        subscription = await resolve(session, student)

    assert subscription.tier is Tier.IDLE
    assert subscription.status is SubscriptionStatus.ACTIVE


async def test_resolving_creates_no_row(database: Database, student: uuid.UUID) -> None:
    """A `GET /v1/me` must not create a billing row as a side effect of being read — and
    the resolver runs on every authenticated request."""
    async with database.session() as session:
        await resolve(session, student)

    async with database.session() as session:
        rows = (
            (await session.execute(select(Subscription).where(Subscription.user_id == student)))
            .scalars()
            .all()
        )
    assert rows == []


# ------------------------------------------------------------------ transitions ---


async def test_a_transition_writes_the_plan_the_snapshot_and_the_event(
    database: Database, student: uuid.UUID
) -> None:
    """§19.5 makes the transition auditable and §23.3 requires the event to be written in
    the transaction that caused it — an event that survived a rolled-back plan change
    would tell Track A about a plan the student is not on."""
    at = datetime.now(UTC)
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=at,
            stripe_customer_id="cus_test",
        )

    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.tier is Tier.PLUS
    assert subscription.stripe_customer_id == "cus_test"

    snapshots = await _snapshots(database, student)
    assert len(snapshots) == 1
    assert snapshots[0].from_tier is Tier.IDLE
    assert snapshots[0].to_tier is Tier.PLUS
    assert snapshots[0].reason is TransitionReason.CHECKOUT
    assert snapshots[0].at == at

    events = await _plan_events(database)
    assert len(events) == 1
    # The published `user.plan_changed` keys (§4 of `docs/integration-eulen.md`), not the
    # snapshot columns' `from_tier`/`to_tier`.
    assert events[0].payload["data"]["previous_plan"] == "idle"
    assert events[0].payload["data"]["new_plan"] == "plus"


CONTRACT = Path(__file__).resolve().parents[3] / "docs" / "integration-eulen.md"


def test_the_published_plan_names_are_exactly_the_plans_eulen_sends() -> None:
    """`user.plan_changed` sends `Tier`'s values (§32.111), so the pinned contract Track A
    reads must list exactly those for both fields — no plan Eulen cannot send, none it
    sends left out — and `previous_plan` alone may be null, for an account's first plan."""
    (row,) = [
        line
        for line in CONTRACT.read_text(encoding="utf-8").splitlines()
        if line.startswith("| `user.plan_changed` |")
    ]
    shape = re.search(r'"previous_plan": (?P<previous>[^,]+), "new_plan": (?P<new>[^}]+)\}', row)
    assert shape is not None, row

    def plans(union: str) -> set[str]:
        return set(re.findall(r'"([a-z]+)"', union))

    sent = {tier.value for tier in Tier}
    assert plans(shape["previous"]) == sent
    assert plans(shape["new"]) == sent
    assert "null" in shape["previous"]
    assert "null" not in shape["new"]


def test_the_published_roles_are_exactly_the_roles_eulen_has() -> None:
    """`user.registered` carries the account's role (§32.128), so the pinned contract Track A reads
    must list exactly `Role`'s values, and null for an account that has not chosen one yet."""
    (row,) = [
        line
        for line in CONTRACT.read_text(encoding="utf-8").splitlines()
        if line.startswith("| `user.registered` |")
    ]
    shape = re.search(r'"role": (?P<role>[^,]+),', row)
    assert shape is not None, row

    assert set(re.findall(r'"([a-z]+)"', shape["role"])) == {role.value for role in Role}
    assert "null" in shape["role"]


async def test_a_redelivered_transition_records_once(
    database: Database, student: uuid.UUID
) -> None:
    """§19.2 assumes at-least-once delivery, so the same webhook arrives here twice. The
    second must not write a second snapshot saying the plan changed from Plus to Plus."""
    at = datetime.now(UTC)
    for _ in range(3):
        async with database.session() as session:
            await transition(
                session,
                student,
                tier=Tier.PLUS,
                status=SubscriptionStatus.ACTIVE,
                reason=TransitionReason.CHECKOUT,
                at=at,
            )

    assert len(await _snapshots(database, student)) == 1
    assert len(await _plan_events(database)) == 1


async def test_two_first_transitions_of_one_account_both_land(
    database: Database, student: uuid.UUID
) -> None:
    """Two events for one account can be in flight at the same moment, and both are its
    first: a subscription's creation and the invoice that paid for it, each in its own
    worker. Neither may be lost to the other.

    `subscriptions.user_id` refuses the second insert, so the loser has to re-read the row
    the winner committed and carry on — inside a savepoint, so the refused insert is the
    only thing the conflict takes with it. Raised instead, a delivery that raced its own
    sibling would fail, retry against the same committed row, and take the bounded retries
    to say nothing new. The account ends with one plan and one audit row, whatever order
    the two arrived in.

    The interleaving is made explicit rather than hoped for: the winner holds its
    transaction open while the loser reaches its insert, so the two really are in flight at
    once — the waiter is parked on the unique index by Postgres itself, not by timing.
    """
    at = datetime.now(UTC)

    async def second() -> None:
        async with database.session() as session:
            await transition(
                session,
                student,
                tier=Tier.PLUS,
                status=SubscriptionStatus.ACTIVE,
                reason=TransitionReason.RENEWAL,
                at=at,
            )

    async with database.session() as winner:
        await transition(
            winner,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=at,
            stripe_customer_id="cus_race",
        )
        loser = asyncio.create_task(second())
        # Give the loser time to reach its insert, where it parks against this transaction's
        # uncommitted row. It cannot finish before the commit below while it is parked.
        for _ in range(50):
            await asyncio.sleep(0.01)
            if loser.done():
                break
    # The commit is what releases the waiter, which then meets the unique constraint.
    await loser

    async with database.session() as session:
        rows = (
            (await session.execute(select(Subscription).where(Subscription.user_id == student)))
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert rows[0].tier is Tier.PLUS
    # One transition, whichever delivery wrote it: the second found the plan already where
    # its event said it should be, which is a redelivery rather than a change.
    assert len(await _snapshots(database, student)) == 1


async def test_a_status_only_move_still_records(database: Database, student: uuid.UUID) -> None:
    """§19.5's pause is frequently a *status* change that leaves the tier alone — a
    past-due Plus subscriber is still on Plus. A snapshot comparing only tiers would show
    nothing happened on the transition the section is actually about."""
    at = datetime.now(UTC)
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=at,
        )
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.PAST_DUE,
            reason=TransitionReason.PAYMENT_FAILED,
            at=at + timedelta(days=30),
        )

    snapshots = await _snapshots(database, student)
    assert len(snapshots) == 2
    assert snapshots[1].from_status is SubscriptionStatus.ACTIVE
    assert snapshots[1].to_status is SubscriptionStatus.PAST_DUE
    assert snapshots[1].from_tier is snapshots[1].to_tier


async def test_identifiers_are_carried_forward_not_cleared_by_omission(
    database: Database, student: uuid.UUID
) -> None:
    """A downgrade webhook that omitted the customer id would otherwise orphan a
    student's Stripe history on the way to Idle, and their payment record would split
    across two customers that nothing in Stripe rejoins."""
    at = datetime.now(UTC)
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.MAX,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=at,
            stripe_customer_id="cus_kept",
            stripe_subscription_id="sub_kept",
        )
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.IDLE,
            status=SubscriptionStatus.PAUSED,
            reason=TransitionReason.CANCELLED,
            at=at + timedelta(days=1),
        )

    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.stripe_customer_id == "cus_kept"
    assert subscription.stripe_subscription_id == "sub_kept"


# ------------------------------------------ downgrade, resume, and nothing lost ---


async def test_pause_keeps_the_tier(database: Database, student: uuid.UUID) -> None:
    """§19.5: the tier is kept, not reset. That is the whole mechanism behind "resume
    picks everything back up exactly where it was" — the row still says which plan the
    student had, so re-activating is a status change rather than a reconstruction."""
    at = datetime.now(UTC)
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.MAX,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=at,
        )
    async with database.session() as session:
        paused = await pause(
            session, student, reason=TransitionReason.PAYMENT_FAILED, at=at + timedelta(days=30)
        )

    assert paused.tier is Tier.MAX
    assert paused.status is SubscriptionStatus.PAUSED
    assert effective_tier(paused) is Tier.IDLE
    assert is_dormant(paused) is True


async def test_downgrade_then_re_upgrade_restores_entitlements_exactly(
    database: Database, student: uuid.UUID
) -> None:
    """Phase 4's verification item, and §19.5's promise: **paused, resumable on
    re-upgrade — nothing is lost.**

    The entitlements after the resume are the same object the student had before the
    pause, and the audit trail records all three moves rather than only the ones that
    changed the tier.
    """
    at = datetime.now(UTC)
    async with database.session() as session:
        original = await transition(
            session,
            student,
            tier=Tier.MAX,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=at,
        )
        before = entitlements_for(original)

    async with database.session() as session:
        await pause(
            session, student, reason=TransitionReason.PAYMENT_FAILED, at=at + timedelta(days=30)
        )

    async with database.session() as session:
        dormant = await resolve(session, student)
    assert entitlements_for(dormant).council is False
    assert dormant.tier is Tier.MAX  # nothing was rewritten

    async with database.session() as session:
        resumed = await transition(
            session,
            student,
            tier=Tier.MAX,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.RENEWAL,
            at=at + timedelta(days=31),
        )

    assert entitlements_for(resumed) is before
    assert is_dormant(resumed) is False

    reasons = [snapshot.reason for snapshot in await _snapshots(database, student)]
    assert reasons == [
        TransitionReason.CHECKOUT,
        TransitionReason.PAYMENT_FAILED,
        TransitionReason.RENEWAL,
    ]


async def test_nothing_is_deleted_in_between(database: Database, student: uuid.UUID) -> None:
    """§32.58: dormancy is computed at use time, never materialised by a destructive
    write.

    Asserted as the absence of a change: the plan row's identity, its Stripe identifiers
    and its interval all survive the pause untouched, because a resume must be exact
    rather than reconstructed.
    """
    at = datetime.now(UTC)
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.MAX,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=at,
            stripe_customer_id="cus_intact",
            stripe_subscription_id="sub_intact",
        )
    async with database.session() as session:
        before = await resolve(session, student)
        identity = (before.id, before.stripe_customer_id, before.stripe_subscription_id)

    async with database.session() as session:
        await pause(session, student, reason=TransitionReason.CANCELLED, at=at + timedelta(days=1))

    async with database.session() as session:
        after = await resolve(session, student)

    assert (after.id, after.stripe_customer_id, after.stripe_subscription_id) == identity
    assert after.tier is Tier.MAX


async def test_the_audit_trail_is_append_only(database: Database, student: uuid.UUID) -> None:
    """§19.5 requires the pause and the resume to be auditable, which means the record
    has to survive the thing it records."""
    at = datetime.now(UTC)
    moves = (
        (Tier.PLUS, SubscriptionStatus.ACTIVE, TransitionReason.CHECKOUT),
        (Tier.MAX, SubscriptionStatus.ACTIVE, TransitionReason.UPGRADE),
        (Tier.MAX, SubscriptionStatus.PAUSED, TransitionReason.CANCELLED),
        (Tier.MAX, SubscriptionStatus.ACTIVE, TransitionReason.RENEWAL),
    )
    for index, (tier, status, reason) in enumerate(moves):
        async with database.session() as session:
            await transition(
                session,
                student,
                tier=tier,
                status=status,
                reason=reason,
                at=at + timedelta(days=index),
            )

    snapshots = await _snapshots(database, student)
    assert len(snapshots) == len(moves)
    assert [snapshot.to_tier for snapshot in snapshots] == [move[0] for move in moves]
