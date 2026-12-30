"""The gate that makes each paid plan's ceiling and Idle's one free session true (§32.107, §32.110).

Against a real ledger, because the guarantee is a statement about what the ledger holds:
failures Eulen absorbed, calls still in flight, the 31-day horizon, what purchased credits paid.

Since §32.155 an action takes nothing before its work, so what the gate asks as an action
starts is whether anything is left under the ceiling — or the `room` an action says its calls
will need — and each call is then cleared at its own worst case as it leaves
(`test_call_exposures`).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from config.base import AppSettings
from eulen.accounts import ledger
from eulen.accounts.copy import COST_CEILING_REACHED, COST_CEILING_REACHED_WITH_OVERAGE
from eulen.accounts.cost_ceiling import CEILING_PERIOD, ceiling_breakdown
from eulen.accounts.credits import (
    CEILING_RESOLUTION,
    Admission,
    CallClearance,
    CreditService,
    Recorded,
    Refusal,
    refusal_error,
)
from eulen.accounts.ledger import Reservation
from eulen.accounts.metering import (
    ACTION_POOL,
    AbsorbedCause,
    Action,
    Attribution,
    CreditLedgerEntry,
    LedgerLine,
    LedgerStatus,
    LineKind,
    Pool,
    Window,
)
from eulen.accounts.pricing.units import CREDIT_USD
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.data.engine import AFTER_COMMIT, Database
from tests.eulen.accounts.test_credits import (
    call,
    credits_of,
    drain,
    grant,
    metering,
    metering_settings,
    plan,
    student,
)

__all__ = ["metering", "metering_settings", "student"]


async def spent(
    database: Database,
    user: uuid.UUID,
    credits: Decimal,  # noqa: A002
    *,
    at: datetime,
    attribution: Attribution = Attribution.STUDENT,
    from_overage: bool = False,
    status: LedgerStatus = LedgerStatus.SETTLED,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    provider: str | None = "deepseek",
    kind: LineKind = LineKind.MODEL_CALL,
    action: Action = Action.ATTACHMENT_PROCESSING,
    created_at: datetime | None = None,
) -> None:
    """One finished action and its one cost line."""
    reservation = uuid.uuid4()
    async with database.session() as session:
        entry = CreditLedgerEntry(
            user_id=user,
            reservation_id=reservation,
            action=action,
            pool=ACTION_POOL[action],
            status=status,
            from_overage=from_overage,
        )
        if created_at is not None:
            entry.created_at = created_at
        session.add(entry)
        session.add(
            LedgerLine(
                reservation_id=reservation,
                step_key="seed",
                kind=kind,
                attribution=attribution,
                cause=AbsorbedCause.FAILED_ACTION if attribution is Attribution.PLATFORM else None,
                purpose="chat",
                provider=provider,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                price_version="seed",
                usd=credits * CREDIT_USD,
                credits=credits,
                occurred_at=at,
                user_id=user,
            )
        )


def cap(metering: CreditService, tier: Tier, now: datetime) -> Decimal:
    return ceiling_breakdown(metering.settings, tier, metering.model_price(now)).usage_cap_credits


async def start(
    metering: CreditService, subscription: Subscription, now: datetime, room: str = "0"
) -> Admission:
    """Ask to read a file: an action that needs `room` credits left under the ceiling."""
    return await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, room=Decimal(room)
    )


async def started(
    metering: CreditService, subscription: Subscription, now: datetime
) -> Reservation:
    admission = await start(metering, subscription, now)
    assert admission.reservation is not None
    return admission.reservation


@pytest.mark.parametrize("tier", [Tier.PLUS, Tier.MAX])
async def test_an_action_is_refused_once_nothing_is_left_under_the_ceiling(
    metering: CreditService, database: Database, student: uuid.UUID, tier: Tier
) -> None:
    """§32.107, §32.155: while anything is left an action starts, and what its calls can cost
    is asked as each leaves. With nothing left it is refused, told when the oldest cost leaves
    the period, and offered the credits that still pay."""
    now = datetime.now(UTC)
    await spent(database, student, cap(metering, tier, now) - Decimal(5), at=now)
    allowed = await start(metering, plan(student, tier), now)
    await spent(database, student, Decimal(5), at=now)

    refused = await start(metering, plan(student, tier), now)

    assert allowed.refusal is None
    assert refused.refusal is Refusal.COST_CEILING
    assert refused.reservation is None
    assert refused.reset_at == now + timedelta(days=31) + CEILING_RESOLUTION
    assert not refused.waits_for_reset
    error = refusal_error(refused)
    assert error.status_code == 429
    assert error.details == {
        "reset_at": refused.reset_at.isoformat(),
        "overage_available": True,
    }
    assert error.copy is COST_CEILING_REACHED_WITH_OVERAGE


async def message_refusal(
    metering: CreditService,
    database: Database,
    subscription: Subscription,
    now: datetime,
    room: str | None = "0",
) -> Admission | None:
    """What the composer is told, for a message that asks `room` under the ceiling as
    `reserve` is asked in these tests, or the least any message needs where there is none."""
    async with database.session() as session:
        return await metering.message_refusal(
            session, subscription, now=now, room=None if room is None else Decimal(room)
        )


async def test_a_message_is_said_to_be_refused_exactly_where_sending_it_would_be(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """What the composer says before the student writes is `reserve`'s own answer (§18.8), and
    asking it writes nothing."""
    now = datetime.now(UTC)
    subscription = plan(student, Tier.PLUS)
    assert await message_refusal(metering, database, subscription, now) is None
    await spent(database, student, cap(metering, Tier.PLUS, now), at=now)

    told = await message_refusal(metering, database, subscription, now)
    sent = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)

    assert told is not None
    assert told.refusal is sent.refusal is Refusal.COST_CEILING
    assert told.reset_at == sent.reset_at
    assert told.waits_for_reset is False


async def test_a_spent_window_is_said_before_the_message_with_when_it_has_something_again(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    subscription = plan(student, Tier.PLUS)
    await drain(metering, database, subscription, "124", at=now)

    told = await message_refusal(metering, database, subscription, now)
    sent = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)

    assert told is not None
    assert told.refusal is sent.refusal is Refusal.WINDOW_EXHAUSTED
    assert told.binding_window is sent.binding_window is Window.FIVE_HOURS
    assert told.reset_at == sent.reset_at == now + timedelta(milliseconds=2)
    assert told.pool is Pool.GENERAL
    assert told.waits_for_reset is True


async def test_a_message_is_said_to_be_refused_where_its_answer_has_no_room(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§32.108: a message is admitted only where the ceiling has room for its answer, and
    past the ceiling only where purchased credits can pay for that room. What the composer
    says follows the same rule; asked for no message in particular, it speaks for the least
    any message needs."""
    now = datetime.now(UTC)
    subscription = plan(student)
    least = metering.least_answer_room(now)
    assert least > Decimal(0)
    await spent(database, student, cap(metering, Tier.PLUS, now) - least / 2, at=now)

    for room, starts in ((str(least / 4), True), (str(least), False), (None, False)):
        told = await message_refusal(metering, database, subscription, now, room)
        assert (told is None) is starts
        if room is not None:
            sent = await metering.reserve(
                subscription, action=Action.REASONING_MESSAGE, now=now, room=Decimal(room)
            )
            assert (sent.refusal is None) is starts
            assert sent.refusal is (None if told is None else told.refusal)

    # Purchased credits pay past the ceiling only for the room they cover.
    await grant(metering, database, student, str(least / 2))
    assert await message_refusal(metering, database, subscription, now, None) is not None
    await grant(metering, database, student, str(least))
    assert await message_refusal(metering, database, subscription, now, None) is None


@pytest.mark.parametrize("blocked_by", ["a spent window", "the ceiling"])
async def test_a_message_purchased_credits_would_start_is_not_said_to_be_refused(
    metering: CreditService, database: Database, student: uuid.UUID, blocked_by: str
) -> None:
    """§18.7, §32.107: purchased credits start a message a spent window or the ceiling would
    refuse, so the composer says nothing."""
    now = datetime.now(UTC)
    subscription = plan(student)
    if blocked_by == "a spent window":
        await drain(metering, database, subscription, "124", at=now)
    else:
        await spent(database, student, cap(metering, Tier.PLUS, now), at=now)
    assert await message_refusal(metering, database, subscription, now) is not None
    await grant(metering, database, student, "3")

    told = await message_refusal(metering, database, subscription, now)
    sent = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)

    assert told is None
    assert sent.reservation is not None
    assert sent.reservation.from_overage


async def test_another_action_running_is_no_reason_given_before_a_message(
    metering: CreditService,
    metering_settings: AppSettings,
    database: Database,
    student: uuid.UUID,
) -> None:
    """It ends by itself, usually before the next message is written: on a paid plan at the
    concurrency limit, and on Idle while its one turn runs."""
    now = datetime.now(UTC)
    subscription = plan(student)
    for _ in range(metering_settings.metering_max_concurrent_actions):
        await metering.reserve(subscription, action=Action.LIBRARY_INDEXING, now=now)
    sent = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)

    assert sent.refusal is Refusal.TOO_MANY_ACTIONS
    assert await message_refusal(metering, database, subscription, now) is None


async def test_a_deployment_that_serves_no_model_has_nothing_to_say_before_a_message(
    metering: CreditService,
    metering_settings: AppSettings,
    database: Database,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    subscription = plan(student)
    await drain(metering, database, subscription, "124", at=now)
    assert await message_refusal(metering, database, subscription, now) is not None

    monkeypatch.setattr(
        metering, "_settings", metering_settings.model_copy(update={"inference_model": None})
    )

    assert await message_refusal(metering, database, subscription, now) is None


async def test_a_failure_eulen_absorbed_counts_against_the_ceiling(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A failed call is free to the student and was still paid for."""
    now = datetime.now(UTC)
    await spent(
        database,
        student,
        cap(metering, Tier.PLUS, now),
        at=now,
        attribution=Attribution.PLATFORM,
    )

    assert (await start(metering, plan(student), now)).refusal is Refusal.COST_CEILING


async def test_the_ceiling_rolls_with_31_days(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    await spent(
        database,
        student,
        cap(metering, Tier.PLUS, now),
        at=now - timedelta(days=31, seconds=1),
    )

    assert (await start(metering, plan(student), now)).refusal is None


async def test_what_purchased_credits_paid_for_does_not_count(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    await spent(database, student, cap(metering, Tier.PLUS, now), at=now, from_overage=True)

    assert (await start(metering, plan(student), now)).refusal is None


async def cleared(
    metering: CreditService,
    subscription: Subscription,
    action: Reservation,
    bound: str,
    now: datetime,
) -> CallClearance:
    """Ask for `bound` credits of work on `action`, as each billed call does before it leaves."""
    return await metering.open_call(
        subscription, reservation_id=action.id, bound=Decimal(bound), absorbed=False, now=now
    )


async def test_work_priced_before_it_is_bought_is_cleared_against_the_ceiling(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """The pages of a scan, the seconds of a recording, a billed read: their worst cost is
    known before they are bought, so the action clears it as it clears a model call, and what
    was cleared counts against whatever asks next until its cost is written (§32.108)."""
    now = datetime.now(UTC)
    subscription = plan(student)
    reservation = await started(metering, subscription, now)
    await spent(database, student, cap(metering, Tier.PLUS, now) - Decimal(15), at=now)

    assert not (await cleared(metering, subscription, reservation, "16", now)).allowed
    first = await cleared(metering, subscription, reservation, "15", now)
    assert first.allowed
    assert first.exposure is not None
    # Approved and not yet billed: the room is spoken for, so nothing else fits beside it.
    assert not (await cleared(metering, subscription, reservation, "1", now)).allowed
    await metering.conclude_call(
        reservation_id=reservation.id, exposure=first.exposure, billed=False
    )
    assert (await cleared(metering, subscription, reservation, "15", now)).allowed


async def test_purchased_credits_pay_past_the_ceiling_only_as_far_as_they_go(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§32.155: nothing is taken from purchased credits before the work, so the credits a
    student has left are compared with everything they are already owed. A call they cover
    leaves though the ceiling is reached; one they do not cover is Eulen's to pay, and the
    ceiling has no room for it."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await grant(metering, database, student, "4")
    await spent(database, student, cap(metering, Tier.PLUS, now), at=now)
    paid = await started(metering, subscription, now)
    assert paid.from_overage

    assert not (await cleared(metering, subscription, paid, "5", now)).allowed
    assert (await cleared(metering, subscription, paid, "3", now)).allowed
    assert not (await cleared(metering, subscription, paid, "2", now)).allowed  # 3 are owed
    assert (await cleared(metering, subscription, paid, "1", now)).allowed


async def test_what_purchased_credits_cannot_cover_takes_room_under_the_ceiling_at_once(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§32.155: with the windows spent and room left under the ceiling, an action paid from
    one purchased credit may cost more than that credit. The rest is counted under the ceiling
    from the moment it is cleared, not once the charge has landed."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await drain(metering, database, subscription, str(metering.settings.credits_plus_5h), at=now)
    await grant(metering, database, student, "1")
    await spent(database, student, cap(metering, Tier.PLUS, now) - Decimal(20), at=now)
    paid = await started(metering, subscription, now)
    assert paid.from_overage

    assert (await cleared(metering, subscription, paid, "15", now)).allowed  # 14 uncovered
    assert not (await cleared(metering, subscription, paid, "7", now)).allowed  # 21 would be
    assert (await cleared(metering, subscription, paid, "6", now)).allowed  # 20 exactly


async def test_past_the_ceiling_an_action_needs_its_room_in_credits_not_already_owed(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§32.155: an action the ceiling refuses starts on purchased credits only where they can
    pay for the room it asks, after what the student's other work is owed from them."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await grant(metering, database, student, "10")
    await spent(database, student, cap(metering, Tier.PLUS, now), at=now)

    assert (await start(metering, subscription, now, room="11")).refusal is Refusal.COST_CEILING
    first = await start(metering, subscription, now, room="10")
    assert first.reservation is not None
    assert first.reservation.from_overage
    assert (await cleared(metering, subscription, first.reservation, "8", now)).allowed
    assert (await start(metering, subscription, now, room="3")).refusal is Refusal.COST_CEILING
    assert (await start(metering, subscription, now, room="2")).refusal is None


async def test_a_call_eulen_absorbs_on_a_purchased_action_takes_room_under_the_ceiling(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§32.155: on an action the student's purchased credits pay for, a call Eulen absorbs is
    still Eulen's money. However much the student holds, it counts under the ceiling while it
    is in flight, so a second one does not leave on the room the first was given."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await drain(metering, database, subscription, str(metering.settings.credits_plus_5h), at=now)
    await grant(metering, database, student, "500")
    await spent(database, student, cap(metering, Tier.PLUS, now) - Decimal(10), at=now)
    paid = await started(metering, subscription, now)
    assert paid.from_overage

    async def absorbed(bound: str) -> bool:
        clearance = await metering.open_call(
            subscription, reservation_id=paid.id, bound=Decimal(bound), absorbed=True, now=now
        )
        return clearance.allowed

    assert await absorbed("8")
    assert not await absorbed("8")
    assert await absorbed("2")
    # The student's own call is theirs to pay, and what they hold covers it.
    assert (await cleared(metering, subscription, paid, "400", now)).allowed


async def test_a_settled_charge_purchased_credits_cannot_cover_counts_before_it_lands(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§32.155: what a charge takes purchased credits below zero by is written on its action
    when the charge lands. Between the settlement and the landing it is counted all the same,
    once, so the gap is not one another call leaves in."""
    now = datetime.now(UTC).replace(microsecond=0)
    subscription = plan(student)
    answer = call(10_000, 5_000, at=now)
    charge = credits_of(metering, answer)
    assert charge > Decimal(1)
    await spent(database, student, cap(metering, Tier.PLUS, now) - charge, at=now)
    other = await started(metering, subscription, now)
    await drain(metering, database, subscription, str(metering.settings.credits_plus_5h), at=now)
    await grant(metering, database, student, str(charge / 2))
    paid = await started(metering, subscription, now)
    assert paid.from_overage and not other.from_overage
    async with database.session() as session:
        await metering.settle(
            session, subscription, reservation=paid, calls=(Recorded(call=answer),), at=now
        )
        session.info.pop(AFTER_COMMIT, None)  # the process died before the charge landed

    # Half the charge is covered. The other half is Eulen's, and leaves half the room.
    assert not (await cleared(metering, subscription, other, str(charge * 3 / 4), now)).allowed

    assert await metering.movements.sweep(now) == 1
    assert not (await cleared(metering, subscription, other, str(charge * 3 / 4), now)).allowed
    assert (await cleared(metering, subscription, other, str(charge / 4), now)).allowed


async def test_an_action_worth_nothing_without_its_last_call_is_left_room_for_it(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Asked before it starts and again before each call on the way: a run whose report no longer
    fits has nothing to give for what it spends."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await spent(database, student, cap(metering, Tier.PLUS, now) - Decimal(20), at=now)

    async def begin(room: str) -> Admission:
        return await metering.reserve(
            subscription, action=Action.DEEP_RESEARCH, now=now, room=Decimal(room)
        )

    refused = await begin("21")
    begun = await begin("19")

    assert refused.refusal is Refusal.COST_CEILING
    assert refused.reset_at == now + timedelta(days=31) + CEILING_RESOLUTION
    assert begun.reservation is not None
    # The room is asked for, never taken: the windows are as they were.
    assert begun.usage.general.remaining_5h == begun.usage.general.capacity_5h

    async def leaves(bound: str) -> bool:
        assert begun.reservation is not None
        clearance = await metering.open_call(
            subscription,
            reservation_id=begun.reservation.id,
            bound=Decimal(bound),
            absorbed=False,
            now=now,
            leaving=Decimal(14),
        )
        return clearance.allowed

    assert await leaves("7") is False
    assert await leaves("5") is True


def idle(user: uuid.UUID) -> Subscription:
    return Subscription(user_id=user, tier=Tier.IDLE, status=SubscriptionStatus.ACTIVE)


async def turn(metering: CreditService, user: uuid.UUID, now: datetime) -> Admission:
    return await metering.reserve(idle(user), action=Action.REASONING_MESSAGE, now=now)


async def test_idles_session_is_one_chat_turn(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Founder, 2026-11-11: once a turn is answered, everything that costs anything meets the
    paywall: another turn, a file, a search, an index."""
    now = datetime.now(UTC)
    first = await turn(metering, student, now)
    assert first.reservation is not None
    await spent(database, student, Decimal(2), at=now, action=Action.REASONING_MESSAGE)

    for action in (
        Action.REASONING_MESSAGE,
        Action.ATTACHMENT_PROCESSING,
        Action.WEB_SEARCH_CALL,
        Action.LIBRARY_INDEXING,
    ):
        refused = await metering.reserve(idle(student), action=action, now=now)
        assert refused.refusal is Refusal.FREE_ALLOWANCE_EXHAUSTED, action


async def test_a_turn_that_failed_leaves_idles_session_unused(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Released whole, and its cost Eulen's: the student has not had their session."""
    now = datetime.now(UTC)
    await spent(
        database,
        student,
        Decimal(2),
        at=now,
        action=Action.REASONING_MESSAGE,
        status=LedgerStatus.RELEASED,
        attribution=Attribution.PLATFORM,
    )

    admitted = await turn(metering, student, now)

    assert admitted.reservation is not None


async def test_a_second_turn_waits_for_the_first_but_its_files_and_searches_do_not(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """If the first fails, the session is still unused, so waiting is the remedy, not paying."""
    now = datetime.now(UTC)
    first = await turn(metering, student, now)
    assert first.reservation is not None

    second = await turn(metering, student, now)
    files = await start(metering, idle(student), now)
    search = await metering.reserve(idle(student), action=Action.WEB_SEARCH_CALL, now=now)

    assert second.refusal is Refusal.TOO_MANY_ACTIONS
    assert refusal_error(second).status_code == 429
    assert files.reservation is not None
    assert search.reservation is not None
    assert await message_refusal(metering, database, idle(student), now) is None


async def test_a_turn_a_dead_process_left_open_stops_blocking_at_its_lease(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    lease = timedelta(seconds=metering.settings.metering_concurrency_lease_seconds)
    await spent(
        database,
        student,
        Decimal(1),
        at=now - lease,
        action=Action.REASONING_MESSAGE,
        status=LedgerStatus.RESERVED,
        created_at=now - lease - timedelta(minutes=1),
    )

    admitted = await turn(metering, student, now)

    assert admitted.reservation is not None


async def test_idle_may_not_draft_or_embed_a_fact_it_wrote(
    metering: CreditService, student: uuid.UUID
) -> None:
    """Neither is part of a chat turn, so neither is in the free session: a tier gate, worded
    as one, and never paid for by purchased credits."""
    now = datetime.now(UTC)
    for action in (Action.WRITER_DRAFT, Action.MEMORY_EMBEDDING):
        refused = await metering.reserve(idle(student), action=action, now=now)
        assert refused.refusal is Refusal.NOT_ENTITLED, action


async def test_idles_session_is_one_time(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A year on, the account is still behind the paywall."""
    now = datetime.now(UTC)
    await spent(
        database,
        student,
        Decimal(2),
        at=now - timedelta(days=365),
        action=Action.REASONING_MESSAGE,
    )

    refused = await turn(metering, student, now)

    assert refused.refusal is Refusal.FREE_ALLOWANCE_EXHAUSTED
    assert refused.reset_at is None
    assert refusal_error(refused).status_code == 403


async def test_idles_dollar_cap_is_its_tokens_at_the_chat_price(
    metering: CreditService, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    settings = metering.settings
    price = metering.model_price(now).cost_usd(
        input_tokens=settings.idle_lifetime_input_tokens,
        output_tokens=settings.idle_lifetime_output_tokens,
    )

    assert metering._ceiling_credits(idle(student), now) == price / CREDIT_USD


async def test_every_cost_counts_against_idles_dollar_cap(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Searches and OCR before the turn, whatever they were: the cap is in dollars."""
    now = datetime.now(UTC)
    limit = metering._ceiling_credits(idle(student), now)
    await spent(database, student, limit, at=now, provider=None, kind=LineKind.VENDOR_CALL)

    outcome = await turn(metering, student, now)

    assert outcome.refusal is Refusal.FREE_ALLOWANCE_EXHAUSTED


async def test_idle_cannot_stack_running_work_past_its_allowance(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A call in flight counts at the most it can cost, so a second action cannot start on
    an allowance the first one's call may already have spent."""
    now = datetime.now(UTC)
    limit = metering._ceiling_credits(idle(student), now)
    first = await started(metering, idle(student), now)
    clearance = await metering.open_call(
        idle(student), reservation_id=first.id, bound=limit, absorbed=False, now=now
    )
    assert clearance.allowed

    second = await start(metering, idle(student), now)

    assert second.reservation is None
    assert second.refusal is Refusal.FREE_ALLOWANCE_EXHAUSTED


async def test_a_call_on_idle_clears_the_same_gate_against_its_allowance(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    subscription = idle(student)
    reservation = await started(metering, subscription, now)
    limit = metering._ceiling_credits(subscription, now)

    too_much = await metering.open_call(
        subscription,
        reservation_id=reservation.id,
        bound=limit + Decimal(1),
        absorbed=False,
        now=now,
    )
    fits = await metering.open_call(
        subscription,
        reservation_id=reservation.id,
        bound=limit - Decimal(1),
        absorbed=False,
        now=now,
    )

    assert not too_much.allowed
    assert fits.allowed
    assert fits.exposure is not None


async def test_idles_ceiling_does_not_reset_after_thirty_one_days(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    subscription = idle(student)
    limit = metering._ceiling_credits(subscription, now)
    await spent(database, student, limit, at=now - timedelta(days=400))

    outcome = await start(metering, subscription, now)

    assert outcome.refusal is Refusal.FREE_ALLOWANCE_EXHAUSTED


async def test_idle_is_told_whether_its_session_is_used(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    await spent(database, student, Decimal(1), at=now)  # a file, before the turn
    async with database.session() as session:
        before = await metering.free_allowance(session, idle(student), now)
    await spent(database, student, Decimal(1), at=now, action=Action.REASONING_MESSAGE)
    async with database.session() as session:
        after = await metering.free_allowance(session, idle(student), now)

    assert before is not None
    assert after is not None
    assert (before.session_used, after.session_used) == (False, True)


async def test_a_paid_plan_has_no_free_allowance(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    async with database.session() as session:
        assert await metering.free_allowance(session, plan(student), datetime.now(UTC)) is None


def test_the_settings_are_the_shipped_ones(metering_settings: AppSettings) -> None:
    assert (
        metering_settings.cost_ceiling_fraction_plus,
        metering_settings.cost_ceiling_fraction_pro,
        metering_settings.cost_ceiling_fraction_max,
    ) == (0.62, 0.62, 0.49)


# ---------------------------------------------- purchased credits past the gate ---


async def usage_of(
    metering: CreditService, database: Database, subscription: Subscription, now: datetime
) -> tuple[Decimal, Decimal, Decimal]:
    """Both general windows' remaining credits, and the purchased balance."""
    async with database.session() as session:
        usage = await metering.usage(session, subscription, now)
    budget = usage.budget(Pool.GENERAL)
    return budget.remaining_5h, budget.remaining_5d, usage.overage_credits


async def test_purchased_credits_pay_past_the_ceiling_and_leave_the_windows_alone(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§32.107: an action the ceiling refuses may still be paid from purchased credits — from
    them alone, though the windows have plenty. The windows are the allowance the ceiling
    withheld, so its charge is not taken from them, and a call those credits cover needs no
    room under a ceiling that has none."""
    now = datetime.now(UTC)
    subscription = plan(student)
    answer = call(10_000, 5_000, at=now)
    await grant(metering, database, student, "200")
    await spent(database, student, cap(metering, Tier.PLUS, now), at=now)
    before = await usage_of(metering, database, subscription, now)

    admitted = await start(metering, subscription, now)

    assert admitted.refusal is None
    assert admitted.reservation is not None
    assert admitted.reservation.from_overage
    assert await usage_of(metering, database, subscription, now) == before
    clearance = await metering.open_call(
        subscription,
        reservation_id=admitted.reservation.id,
        bound=Decimal(5),
        absorbed=False,
        now=now,
    )
    assert clearance.allowed
    assert clearance.exposure is not None
    async with database.session() as session:
        await metering.settle(
            session,
            subscription,
            reservation=admitted.reservation,
            calls=(Recorded(call=answer),),
            at=now,
            resolved=(clearance.exposure,),
        )
    after = await usage_of(metering, database, subscription, now)
    assert after[:2] == before[:2]
    assert after[2] == before[2] - credits_of(metering, answer)


@pytest.mark.parametrize("purchased", [None, "-3"], ids=["none", "below zero"])
async def test_with_no_purchased_credits_the_ceilings_refusal_stands_and_offers_them(
    metering: CreditService, database: Database, student: uuid.UUID, purchased: str | None
) -> None:
    """Nothing is written, and the refusal says more can be bought (§18.7): the remedy is
    offered at the block. A balance a charge took below zero pays for nothing."""
    now = datetime.now(UTC)
    subscription = plan(student)
    if purchased is not None:
        await grant(metering, database, student, purchased)
    await spent(database, student, cap(metering, Tier.PLUS, now), at=now)

    refused = await start(metering, subscription, now)

    assert refused.refusal is Refusal.COST_CEILING
    assert refused.reservation is None
    assert refused.overage_available
    assert refused.usage.overage_credits == Decimal(purchased or 0)
    error = refusal_error(refused)
    assert error.details is not None
    assert error.details["overage_available"] is True


def test_the_ceilings_refusal_offers_credits_only_where_they_can_be_bought() -> None:
    """Offering a remedy a deployment cannot sell is as dishonest as hiding one it can."""
    admission = Admission(
        reservation=None,
        refusal=Refusal.COST_CEILING,
        usage=None,  # type: ignore[arg-type]  # read by no part of this refusal's response
        overage_available=False,
    )

    error = refusal_error(admission)

    assert error.status_code == 429
    assert error.copy is COST_CEILING_REACHED
    assert error.details == {"reset_at": None, "overage_available": False}


async def test_a_turn_waiting_on_idles_running_one_is_not_paid_past(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Waiting is that refusal's remedy, not money: purchased credits must not let one free
    session start twice."""
    now = datetime.now(UTC)
    await grant(metering, database, student, "200")
    first = await turn(metering, student, now)
    assert first.reservation is not None

    second = await turn(metering, student, now)

    assert second.refusal is Refusal.TOO_MANY_ACTIONS
    assert second.reservation is None
    assert not second.overage_available


async def test_idles_paywall_offers_no_credits(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Idle's paywall is answered by a plan (§32.110), so it carries no offer of credits."""
    now = datetime.now(UTC)
    await spent(database, student, Decimal(2), at=now, action=Action.REASONING_MESSAGE)

    refused = await turn(metering, student, now)

    assert refused.refusal is Refusal.FREE_ALLOWANCE_EXHAUSTED
    assert not refused.overage_available


async def test_credits_an_idle_account_already_holds_pay_past_its_paywall(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§32.107: the gates hold what Eulen pays for. What a student bought while subscribed is
    theirs to spend after the plan ended, on what Idle may do at all."""
    now = datetime.now(UTC)
    await spent(database, student, Decimal(2), at=now, action=Action.REASONING_MESSAGE)
    await grant(metering, database, student, "50")

    paid = await turn(metering, student, now)
    gated = await metering.reserve(idle(student), action=Action.WRITER_DRAFT, now=now)

    assert paid.reservation is not None
    assert paid.reservation.from_overage
    assert gated.refusal is Refusal.NOT_ENTITLED


# ------------------------------------------------ when the ceiling lifts (§18.8) ---


async def unlined(
    database: Database,
    user: uuid.UUID,
    *,
    unaccounted: Decimal | None = None,
    uncovered: Decimal | None = None,
    from_overage: bool = False,
    settled_at: datetime | None,
    status: LedgerStatus = LedgerStatus.SETTLED,
) -> None:
    """An action whose cost the ceiling counts and no line carries."""
    async with database.session() as session:
        session.add(
            CreditLedgerEntry(
                user_id=user,
                reservation_id=uuid.uuid4(),
                action=Action.ATTACHMENT_PROCESSING,
                pool=ACTION_POOL[Action.ATTACHMENT_PROCESSING],
                status=status,
                from_overage=from_overage,
                unaccounted_credits=unaccounted,
                uncovered_credits=uncovered,
                settled_at=settled_at,
            )
        )


async def test_the_ceiling_lifts_when_enough_has_left_not_when_the_oldest_has(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """The oldest credit leaving frees one credit, and the action needs room for five: the
    instant reported is the one at which it fits, so a student who comes back then is
    admitted."""
    now = datetime.now(UTC)
    limit = cap(metering, Tier.PLUS, now)
    oldest, larger = now - timedelta(days=20), now - timedelta(days=10)
    await spent(database, student, Decimal(1), at=oldest)
    await spent(database, student, limit - Decimal(3), at=larger)

    refused = await start(metering, plan(student), now, room="5")

    assert refused.refusal is Refusal.COST_CEILING
    assert refused.reset_at == larger + CEILING_PERIOD + CEILING_RESOLUTION
    assert refused.reset_at is not None
    readmitted = await start(metering, plan(student), refused.reset_at, room="5")
    assert readmitted.refusal is None


async def test_the_reset_is_the_first_instant_that_fits_and_not_one_sooner(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A cost exactly 31 days old still counts; one microsecond later it has left."""
    now = datetime.now(UTC)
    at = now - timedelta(days=5)
    await spent(database, student, cap(metering, Tier.PLUS, now), at=at)

    refused = await start(metering, plan(student), now)
    still = await start(metering, plan(student), at + CEILING_PERIOD)
    lifted = await start(metering, plan(student), at + CEILING_PERIOD + CEILING_RESOLUTION)

    assert refused.reset_at == at + CEILING_PERIOD + CEILING_RESOLUTION
    assert still.refusal is Refusal.COST_CEILING
    assert lifted.refusal is None


async def test_a_line_purchased_credits_paid_for_never_dates_the_reset(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """It never counted toward the ceiling, so its age cannot be when the ceiling lifts."""
    now = datetime.now(UTC)
    counted = now - timedelta(days=3)
    await spent(database, student, Decimal(50), at=now - timedelta(days=25), from_overage=True)
    await spent(database, student, cap(metering, Tier.PLUS, now), at=counted)

    refused = await start(metering, plan(student), now)

    assert refused.reset_at == counted + CEILING_PERIOD + CEILING_RESOLUTION


@pytest.mark.parametrize("kind", ["unaccounted", "uncovered"])
async def test_a_cost_with_no_line_dates_from_its_actions_settlement(
    metering: CreditService, database: Database, student: uuid.UUID, kind: str
) -> None:
    """What an unanswered call could have cost, and what a charge took purchased credits
    below zero by, count against the ceiling from when their action settled, and leave 31
    days later. The reset used to ignore them, so a ceiling held only by them named no instant
    at all."""
    now = datetime.now(UTC)
    settled = now - timedelta(days=4)
    limit = cap(metering, Tier.PLUS, now)
    if kind == "unaccounted":
        await unlined(database, student, unaccounted=limit, settled_at=settled)
    else:
        await unlined(database, student, uncovered=limit, from_overage=True, settled_at=settled)

    refused = await start(metering, plan(student), now)

    assert refused.refusal is Refusal.COST_CEILING
    assert refused.reset_at == settled + CEILING_PERIOD + CEILING_RESOLUTION


async def test_room_taken_only_by_running_work_has_no_reset_instant(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Every dated cost leaving would not be enough: the student's own call in flight takes
    the room, and when it ends cannot be known — so no instant is promised."""
    now = datetime.now(UTC)
    subscription = plan(student)
    running = await started(metering, subscription, now)
    clearance = await metering.open_call(
        subscription,
        reservation_id=running.id,
        bound=cap(metering, Tier.PLUS, now),
        absorbed=False,
        now=now,
    )
    assert clearance.allowed

    refused = await start(metering, subscription, now)

    assert refused.refusal is Refusal.COST_CEILING
    assert refused.reset_at is None
    assert refusal_error(refused).details == {"reset_at": None, "overage_available": True}


async def test_the_reset_reads_exactly_the_costs_the_ceiling_counts(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """`ceiling_costs` and `cost_since` share their filters, so over any mix of costs the one
    totals to the other — lines in and out of the period, lines purchased credits paid for,
    Eulen's lines on such an action, and unlined costs settled, unsettled and aged out."""
    now = datetime.now(UTC)
    since = now - CEILING_PERIOD
    await spent(database, student, Decimal(7), at=now - timedelta(days=2))
    await spent(database, student, Decimal(11), at=now - timedelta(days=40))
    await spent(database, student, Decimal(13), at=now - timedelta(days=1), from_overage=True)
    await spent(
        database,
        student,
        Decimal(17),
        at=now - timedelta(days=1),
        from_overage=True,
        attribution=Attribution.PLATFORM,
    )
    await unlined(database, student, unaccounted=Decimal(19), settled_at=now - timedelta(days=3))
    await unlined(database, student, unaccounted=Decimal(23), settled_at=now - timedelta(days=45))
    await unlined(
        database, student, unaccounted=Decimal(29), settled_at=None, status=LedgerStatus.RESERVED
    )
    await unlined(
        database,
        student,
        uncovered=Decimal(31),
        from_overage=True,
        settled_at=now - timedelta(days=6),
    )
    # A figure an older release wrote on an action its windows paid for: how far its charge
    # had passed its hold. It was the student's own charge, and never counted.
    await unlined(database, student, uncovered=Decimal(37), settled_at=now - timedelta(days=6))

    async with database.session() as session:
        total = await ledger.cost_since(session, student, since=since)
        costs = await ledger.ceiling_costs(session, student, since=since)

    assert total == Decimal(7 + 17 + 19 + 29 + 31)
    assert costs.total == total
    assert costs.unsettled == Decimal(29)
    assert costs.dated == (
        (now - timedelta(days=6), Decimal(31)),
        (now - timedelta(days=3), Decimal(19)),
        (now - timedelta(days=2), Decimal(7)),
        (now - timedelta(days=1), Decimal(17)),
    )


# ------------------------------------- Idle's session and former subscribers (§32.110) ---


@pytest.mark.parametrize(
    ("tier", "status"),
    [
        (Tier.PLUS, SubscriptionStatus.PAUSED),
        (Tier.MAX, SubscriptionStatus.PAUSED),
        (Tier.IDLE, SubscriptionStatus.ACTIVE),
    ],
    ids=["paused-plus", "paused-max", "back-on-idle"],
)
async def test_a_former_subscriber_has_had_idles_session(
    metering: CreditService,
    database: Database,
    student: uuid.UUID,
    tier: Tier,
    status: SubscriptionStatus,
) -> None:
    """Founder, 2026-11-12: one session per account, and a turn answered while subscribed
    uses it. A downgrade and a failed payment both pause the plan (§19.5), and so does a seat
    that ended (§19.6): each leaves the account behind the paywall at once."""
    now = datetime.now(UTC)
    await spent(
        database, student, Decimal(2), at=now - timedelta(days=9), action=Action.REASONING_MESSAGE
    )
    former = Subscription(user_id=student, tier=tier, status=status)

    refused = await metering.reserve(former, action=Action.REASONING_MESSAGE, now=now)
    async with database.session() as session:
        allowance = await metering.free_allowance(session, former, now)

    assert refused.refusal is Refusal.FREE_ALLOWANCE_EXHAUSTED
    assert refusal_error(refused).status_code == 403
    assert allowance is not None
    assert allowance.session_used


async def test_what_a_subscriber_cost_counts_against_idles_cap(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A subscriber who never chatted still cost something: the cap is whole-life, so files
    read and searches made while paying leave none of it for a session after the plan ends."""
    now = datetime.now(UTC)
    former = Subscription(user_id=student, tier=Tier.PLUS, status=SubscriptionStatus.PAUSED)
    limit = metering._ceiling_credits(former, now)
    await spent(database, student, limit, at=now - timedelta(days=60))

    refused = await start(metering, former, now)

    assert refused.refusal is Refusal.FREE_ALLOWANCE_EXHAUSTED
