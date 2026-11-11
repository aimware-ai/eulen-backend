"""The gate that makes the 49% ceiling and Idle's one free session true (§32.107, §32.110).

Against a real ledger, because the guarantee is a statement about what the ledger holds:
failures Eulen absorbed, actions still running, the 31-day horizon, what purchased credits paid.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from config.base import AppSettings
from eulen.accounts.cost_ceiling import ceiling_breakdown
from eulen.accounts.credits import Admission, CreditService, Refusal, refusal_error
from eulen.accounts.metering import (
    ACTION_POOL,
    AbsorbedCause,
    Action,
    Attribution,
    CreditLedgerEntry,
    LedgerLine,
    LedgerStatus,
    LineKind,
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
    assert refused.reset_at == now + timedelta(days=31)
    assert allowed.refusal is None
    error = refusal_error(refused)
    assert error.details == {"reset_at": refused.reset_at.isoformat()}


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
    assert metering_settings.cost_ceiling_fraction == 0.49
