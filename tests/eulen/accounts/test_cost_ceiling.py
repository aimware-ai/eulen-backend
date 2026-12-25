"""The gate that makes each paid plan's ceiling and Idle's one free session true (§32.107, §32.110).

Against a real ledger, because the guarantee is a statement about what the ledger holds:
failures Eulen absorbed, actions still running, the 31-day horizon, what purchased credits paid.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from config.base import AppSettings
from eulen.accounts import ledger
from eulen.accounts.copy import COST_CEILING_REACHED, COST_CEILING_REACHED_WITH_OVERAGE
from eulen.accounts.cost_ceiling import CEILING_PERIOD, ceiling_breakdown
from eulen.accounts.credits import (
    CEILING_RESOLUTION,
    Admission,
    CreditService,
    Refusal,
    refusal_error,
)
from eulen.accounts.entitlements import capacities_for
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
)
from eulen.accounts.pricing.units import CREDIT_USD
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.data.engine import Database
from tests.eulen.accounts.test_credits import metering, metering_settings, plan, student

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
            held_credits=credits,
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


async def reserve(
    metering: CreditService, subscription: Subscription, now: datetime, hold: str
) -> Admission:
    return await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(hold)
    )


@pytest.mark.parametrize("tier", [Tier.PLUS, Tier.MAX])
async def test_an_action_that_would_cross_the_ceiling_is_refused(
    metering: CreditService, database: Database, student: uuid.UUID, tier: Tier
) -> None:
    now = datetime.now(UTC)
    await spent(database, student, cap(metering, tier, now) - Decimal(5), at=now)

    refused = await reserve(metering, plan(student, tier), now, "6")
    allowed = await reserve(metering, plan(student, tier), now, "4")

    assert refused.refusal is Refusal.COST_CEILING
    assert refused.reset_at == now + timedelta(days=31) + CEILING_RESOLUTION
    assert allowed.refusal is None
    error = refusal_error(refused)
    assert error.details == {
        "reset_at": refused.reset_at.isoformat(),
        "overage_available": True,
        "needed_credits": "6",
    }
    assert error.copy is COST_CEILING_REACHED_WITH_OVERAGE


async def message_refusal(
    metering: CreditService, database: Database, subscription: Subscription, now: datetime
) -> Admission | None:
    async with database.session() as session:
        return await metering.message_refusal(session, subscription, level="low", now=now)


async def test_a_message_is_said_to_be_refused_exactly_where_sending_it_would_be(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """What the composer says before the student writes is `reserve`'s own answer (§18.8), and
    asking it holds nothing."""
    now = datetime.now(UTC)
    subscription = plan(student, Tier.PLUS)
    assert await message_refusal(metering, database, subscription, now) is None
    await spent(database, student, cap(metering, Tier.PLUS, now), at=now)

    told = await message_refusal(metering, database, subscription, now)
    sent = await metering.reserve(
        subscription, action=Action.REASONING_MESSAGE, now=now, reasoning_level="low"
    )

    assert told is not None
    assert told.refusal is sent.refusal is Refusal.COST_CEILING
    assert told.reset_at == sent.reset_at
    assert told.waits_for_reset is False


async def test_an_empty_window_is_said_before_the_message_with_when_it_refills(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    subscription = plan(student, Tier.PLUS)
    window = capacities_for(metering.settings, Tier.PLUS, Pool.GENERAL).five_hour
    held = await reserve(metering, subscription, now, str(window))
    assert held.refusal is None

    told = await message_refusal(metering, database, subscription, now)

    assert told is not None
    assert told.refusal is Refusal.WINDOW_EXHAUSTED
    assert told.reset_at is not None
    assert told.reset_at > now
    assert told.waits_for_reset is True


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

    assert (await reserve(metering, plan(student), now, "1")).refusal is Refusal.COST_CEILING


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

    assert (await reserve(metering, plan(student), now, "1")).refusal is None


async def test_what_purchased_credits_paid_for_does_not_count(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    await spent(database, student, cap(metering, Tier.PLUS, now), at=now, from_overage=True)

    assert (await reserve(metering, plan(student), now, "1")).refusal is None


async def test_a_top_up_past_the_ceiling_is_refused(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    subscription = plan(student)
    admission = await reserve(metering, subscription, now, "10")
    assert admission.reservation is not None
    await spent(database, student, cap(metering, Tier.PLUS, now) - Decimal(15), at=now)

    refused = await metering.top_up(
        subscription, reservation=admission.reservation, amount=Decimal(6), step="s", now=now
    )
    allowed = await metering.top_up(
        subscription, reservation=admission.reservation, amount=Decimal(4), step="t", now=now
    )

    assert refused is None
    assert allowed is not None


async def test_an_action_worth_nothing_without_its_last_call_is_left_room_for_it(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Asked before it starts and again before each call on the way: a run whose report no longer
    fits has nothing to give for what it spends."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await spent(database, student, cap(metering, Tier.PLUS, now) - Decimal(20), at=now)

    async def start(room: str) -> Admission:
        return await metering.reserve(
            subscription,
            action=Action.DEEP_RESEARCH,
            now=now,
            hold=Decimal(5),
            room=Decimal(room),
        )

    refused = await start("21")
    started = await start("19")

    assert refused.refusal is Refusal.COST_CEILING
    assert refused.reset_at == now + timedelta(days=31) + CEILING_RESOLUTION
    assert started.reservation is not None
    assert started.reservation.credits == Decimal(5)  # the room is asked for, never held

    async def call(bound: str) -> bool:
        assert started.reservation is not None
        clearance = await metering.open_call(
            subscription,
            reservation_id=started.reservation.id,
            bound=Decimal(bound),
            absorbed=False,
            now=now,
            leaving=Decimal(14),
        )
        return clearance.allowed

    assert await call("7") is False
    assert await call("5") is True


def idle(user: uuid.UUID) -> Subscription:
    return Subscription(user_id=user, tier=Tier.IDLE, status=SubscriptionStatus.ACTIVE)


async def turn(metering: CreditService, user: uuid.UUID, now: datetime) -> Admission:
    return await metering.reserve(
        idle(user), action=Action.REASONING_MESSAGE, now=now, hold=Decimal(1)
    )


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
        refused = await metering.reserve(idle(student), action=action, now=now, hold=Decimal(1))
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
    files = await reserve(metering, idle(student), now, "1")
    search = await metering.reserve(
        idle(student), action=Action.WEB_SEARCH_CALL, now=now, hold=Decimal(1)
    )

    assert second.refusal is Refusal.TOO_MANY_ACTIONS
    assert refusal_error(second).status_code == 429
    assert files.reservation is not None
    assert search.reservation is not None


async def test_a_turn_a_dead_process_left_held_stops_blocking_at_its_lease(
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
        refused = await metering.reserve(idle(student), action=action, now=now, hold=Decimal(1))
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
    """What is running counts, so concurrent actions cannot spend the same allowance twice."""
    now = datetime.now(UTC)
    limit = metering._ceiling_credits(idle(student), now)
    first = await metering.reserve(
        idle(student), action=Action.ATTACHMENT_PROCESSING, now=now, hold=limit - Decimal(1)
    )
    assert first.reservation is not None

    second = await metering.reserve(
        idle(student), action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(2)
    )

    assert second.reservation is None
    assert second.refusal is Refusal.FREE_ALLOWANCE_EXHAUSTED


async def test_a_call_on_idle_clears_the_same_gate_against_its_allowance(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    subscription = idle(student)
    admission = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(1)
    )
    assert admission.reservation is not None
    limit = metering._ceiling_credits(subscription, now)

    too_much = await metering.open_call(
        subscription,
        reservation_id=admission.reservation.id,
        bound=limit + Decimal(1),
        absorbed=False,
        now=now,
    )
    fits = await metering.open_call(
        subscription,
        reservation_id=admission.reservation.id,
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

    outcome = await reserve(metering, subscription, now, "1")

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


async def grant(metering: CreditService, database: Database, user: uuid.UUID, amount: str) -> None:
    """Purchased credits, granted the way a checkout's are (`eulen.accounts.movements`)."""
    async with database.session() as session:
        assert await metering.movements.queue(
            session,
            op_id=f"grant:{uuid.uuid4().hex}",
            user_id=user,
            pool=None,
            amount=Decimal(amount),
            from_overage=True,
            at=datetime.now(UTC),
        )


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
    them alone. Drawing the windows first spent the very allowance the ceiling withheld, and
    the action's first call was then refused at the ceiling, so the credits bought nothing."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await grant(metering, database, student, "200")
    await spent(database, student, cap(metering, Tier.PLUS, now), at=now)
    before = await usage_of(metering, database, subscription, now)

    admitted = await reserve(metering, subscription, now, "10")

    assert admitted.refusal is None
    assert admitted.reservation is not None
    assert admitted.reservation.from_overage
    after = await usage_of(metering, database, subscription, now)
    assert after[:2] == before[:2]
    assert after[2] == before[2] - Decimal(10)
    clearance = await metering.open_call(
        subscription,
        reservation_id=admitted.reservation.id,
        bound=Decimal(5),
        absorbed=False,
        now=now,
    )
    assert clearance.allowed


async def test_a_step_of_an_action_purchased_credits_paid_for_draws_them_again(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A stepped action stays on the ledger its admission drew, past the ceiling too."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await grant(metering, database, student, "200")
    await spent(database, student, cap(metering, Tier.PLUS, now), at=now)
    admitted = await reserve(metering, subscription, now, "10")
    assert admitted.reservation is not None
    before = await usage_of(metering, database, subscription, now)

    extended = await metering.top_up(
        subscription, reservation=admitted.reservation, amount=Decimal(15), step="next", now=now
    )

    assert extended is not None
    after = await usage_of(metering, database, subscription, now)
    assert after[:2] == before[:2]
    assert after[2] == before[2] - Decimal(15)


async def test_too_few_purchased_credits_leave_the_ceilings_refusal_standing(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Nothing is taken from them, and the refusal says more can be bought and how much the
    action needed (§18.7): the remedy is offered at the block."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await grant(metering, database, student, "5")
    await spent(database, student, cap(metering, Tier.PLUS, now), at=now)

    refused = await reserve(metering, subscription, now, "10")

    assert refused.refusal is Refusal.COST_CEILING
    assert refused.overage_available
    assert refused.held_credits == Decimal(10)
    assert (await usage_of(metering, database, subscription, now))[2] == Decimal(5)
    error = refusal_error(refused)
    assert error.details is not None
    assert (error.details["overage_available"], error.details["needed_credits"]) == (True, "10")


async def test_credits_spent_before_the_landing_leave_the_ceilings_refusal(
    metering: CreditService,
    database: Database,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The credits covered the hold when the gate looked, and a refund took them back before
    the hold landed. The windows never come into it — not even to pay — so the answer is
    the ceiling's refusal, with its reset, and not a window's."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await grant(metering, database, student, "10")
    await spent(database, student, cap(metering, Tier.PLUS, now), at=now)
    before = await usage_of(metering, database, subscription, now)
    land = metering.movements.land

    async def refunded_first(op_id: str) -> Any:
        # Only the hold is preceded by the refund. The refund's own landing passes straight
        # through, as every other movement's does: it goes through this same method.
        if op_id.startswith("hold:"):
            await grant(metering, database, student, "-10")
        return await land(op_id)

    monkeypatch.setattr(metering.movements, "land", refunded_first)

    refused = await reserve(metering, subscription, now, "10")

    assert refused.refusal is Refusal.COST_CEILING
    assert refused.reservation is None
    assert refused.reset_at == now + CEILING_PERIOD + CEILING_RESOLUTION
    after = await usage_of(metering, database, subscription, now)
    assert after == (before[0], before[1], Decimal(0))


def test_the_ceilings_refusal_offers_credits_only_where_they_can_be_bought() -> None:
    """Offering a remedy a deployment cannot sell is as dishonest as hiding one it can."""
    admission = Admission(
        reservation=None,
        refusal=Refusal.COST_CEILING,
        usage=None,  # type: ignore[arg-type]  # read by no part of this refusal's response
        overage_available=False,
        held_credits=Decimal(3),
    )

    error = refusal_error(admission)

    assert error.status_code == 429
    assert error.copy is COST_CEILING_REACHED
    assert error.details == {"reset_at": None, "overage_available": False, "needed_credits": "3"}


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


# ------------------------------------------------ when the ceiling lifts (§18.8) ---


async def unlined(
    database: Database,
    user: uuid.UUID,
    *,
    unaccounted: Decimal | None = None,
    overrun: Decimal | None = None,
    from_overage: bool = False,
    settled_at: datetime | None,
    status: LedgerStatus = LedgerStatus.SETTLED,
    held: Decimal = Decimal(0),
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
                held_credits=held,
                from_overage=from_overage,
                unaccounted_credits=unaccounted,
                overrun_credits=overrun,
                settled_at=settled_at,
            )
        )


async def test_the_ceiling_lifts_when_enough_has_left_not_when_the_oldest_has(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """The oldest credit leaving frees one credit, and the action needs three: the instant
    reported is the one at which it fits, so a student who comes back then is admitted."""
    now = datetime.now(UTC)
    limit = cap(metering, Tier.PLUS, now)
    oldest, larger = now - timedelta(days=20), now - timedelta(days=10)
    await spent(database, student, Decimal(1), at=oldest)
    await spent(database, student, limit - Decimal(3), at=larger)

    refused = await reserve(metering, plan(student), now, "5")

    assert refused.refusal is Refusal.COST_CEILING
    assert refused.reset_at == larger + CEILING_PERIOD + CEILING_RESOLUTION
    assert refused.reset_at is not None
    readmitted = await reserve(metering, plan(student), refused.reset_at, "5")
    assert readmitted.refusal is None


async def test_the_reset_is_the_first_instant_that_fits_and_not_one_sooner(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A cost exactly 31 days old still counts; one microsecond later it has left."""
    now = datetime.now(UTC)
    at = now - timedelta(days=5)
    await spent(database, student, cap(metering, Tier.PLUS, now), at=at)

    refused = await reserve(metering, plan(student), now, "1")
    still = await reserve(metering, plan(student), at + CEILING_PERIOD, "1")

    assert refused.reset_at == at + CEILING_PERIOD + CEILING_RESOLUTION
    assert still.refusal is Refusal.COST_CEILING


async def test_a_line_purchased_credits_paid_for_never_dates_the_reset(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """It never counted toward the ceiling, so its age cannot be when the ceiling lifts."""
    now = datetime.now(UTC)
    counted = now - timedelta(days=3)
    await spent(database, student, Decimal(50), at=now - timedelta(days=25), from_overage=True)
    await spent(database, student, cap(metering, Tier.PLUS, now), at=counted)

    refused = await reserve(metering, plan(student), now, "1")

    assert refused.reset_at == counted + CEILING_PERIOD + CEILING_RESOLUTION


@pytest.mark.parametrize("kind", ["unaccounted", "overrun"])
async def test_a_cost_with_no_line_dates_from_its_actions_settlement(
    metering: CreditService, database: Database, student: uuid.UUID, kind: str
) -> None:
    """What an unanswered call could have cost, and an overrun purchased credits could not
    pay, count against the ceiling from when their action settled, and leave 31 days later.
    The reset used to ignore them, so a ceiling held only by them named no instant at all."""
    now = datetime.now(UTC)
    settled = now - timedelta(days=4)
    limit = cap(metering, Tier.PLUS, now)
    if kind == "unaccounted":
        await unlined(database, student, unaccounted=limit, settled_at=settled)
    else:
        await unlined(database, student, overrun=limit, from_overage=True, settled_at=settled)

    refused = await reserve(metering, plan(student), now, "1")

    assert refused.refusal is Refusal.COST_CEILING
    assert refused.reset_at == settled + CEILING_PERIOD + CEILING_RESOLUTION


async def test_room_held_only_by_running_work_has_no_reset_instant(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Every dated cost leaving would not be enough: the student's own running work holds the
    room, and when it ends cannot be known — so no instant is promised."""
    now = datetime.now(UTC)
    await unlined(
        database,
        student,
        status=LedgerStatus.RESERVED,
        settled_at=None,
        held=cap(metering, Tier.PLUS, now),
    )

    refused = await reserve(metering, plan(student), now, "1")

    assert refused.refusal is Refusal.COST_CEILING
    assert refused.reset_at is None
    assert refusal_error(refused).details == {
        "reset_at": None,
        "overage_available": True,
        "needed_credits": "1",
    }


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
        overrun=Decimal(31),
        from_overage=True,
        settled_at=now - timedelta(days=6),
    )
    await unlined(database, student, overrun=Decimal(37), settled_at=now - timedelta(days=6))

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

    refused = await metering.reserve(
        former, action=Action.REASONING_MESSAGE, now=now, hold=Decimal(1)
    )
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

    refused = await reserve(metering, former, now, "1")

    assert refused.refusal is Refusal.FREE_ALLOWANCE_EXHAUSTED
