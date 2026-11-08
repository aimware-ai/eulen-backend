"""The gate that makes the 49% ceiling and Idle's one-time allowance true (§32.107).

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
) -> None:
    """One finished action and its one cost line."""
    reservation = uuid.uuid4()
    async with database.session() as session:
        session.add(
            CreditLedgerEntry(
                user_id=user,
                reservation_id=reservation,
                action=Action.ATTACHMENT_PROCESSING,
                pool=Pool.GENERAL,
                status=status,
                held_credits=credits,
                from_overage=from_overage,
            )
        )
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


@pytest.mark.parametrize("tier", [Tier.PLUS, Tier.PRO])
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


async def test_what_is_still_running_counts_at_its_worst_case(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    message_at_worst = metering._unfinished_bounds(metering.model_price(now))[0]
    await spent(database, student, cap(metering, Tier.PLUS, now) - message_at_worst, at=now)
    async with database.session() as session:
        session.add(
            CreditLedgerEntry(
                user_id=student,
                reservation_id=uuid.uuid4(),
                action=Action.REASONING_MESSAGE,
                pool=Pool.GENERAL,
                status=LedgerStatus.RESERVED,
                held_credits=Decimal(10),
                from_overage=False,
            )
        )

    assert (await reserve(metering, plan(student), now, "1")).refusal is Refusal.COST_CEILING


async def test_a_message_is_checked_at_its_worst_case_not_its_hold(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    worst = metering._unfinished_bounds(metering.model_price(now))[0]
    await spent(database, student, cap(metering, Tier.PLUS, now) - worst + Decimal(1), at=now)

    refused = await metering.reserve(
        plan(student), action=Action.REASONING_MESSAGE, now=now, reasoning_level="high"
    )

    assert refused.refusal is Refusal.COST_CEILING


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


@pytest.mark.parametrize(
    ("input_tokens", "output_tokens"), [(1_000_000, 0), (0, 1_000_000), (999_999, 999_999)]
)
async def test_idle_stops_at_whichever_threshold_comes_first(
    metering: CreditService,
    database: Database,
    student: uuid.UUID,
    input_tokens: int,
    output_tokens: int,
) -> None:
    now = datetime.now(UTC)
    await spent(
        database,
        student,
        Decimal(1),
        at=now,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )

    outcome = await reserve(metering, idle(student), now, "1")

    assert (outcome.refusal is Refusal.FREE_ALLOWANCE_EXHAUSTED) is (
        input_tokens == 1_000_000 or output_tokens == 1_000_000
    )


async def test_idles_allowance_is_one_time(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A year on, the account is still behind the paywall."""
    now = datetime.now(UTC)
    await spent(
        database, student, Decimal(300), at=now - timedelta(days=365), input_tokens=1_000_000
    )

    refused = await reserve(metering, idle(student), now, "1")

    assert refused.refusal is Refusal.FREE_ALLOWANCE_EXHAUSTED
    assert refused.reset_at is None
    assert refusal_error(refused).status_code == 403


async def test_a_non_token_cost_counts_as_the_input_it_would_have_bought(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """300 credits of searches and OCR is $0.30: exactly 1M input tokens at the peak rate."""
    now = datetime.now(UTC)
    await spent(database, student, Decimal(300), at=now, provider=None, kind=LineKind.VENDOR_CALL)

    outcome = await reserve(metering, idle(student), now, "1")

    assert outcome.refusal is Refusal.FREE_ALLOWANCE_EXHAUSTED


async def test_idle_cannot_stack_running_work_past_its_bound(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Just under the thresholds, one action may start; a second cannot be added to it."""
    now = datetime.now(UTC)
    await spent(
        database, student, Decimal(1400), at=now, input_tokens=900_000, output_tokens=900_000
    )
    first = await metering.reserve(
        idle(student), action=Action.REASONING_MESSAGE, now=now, reasoning_level="high"
    )
    second = await metering.reserve(
        idle(student), action=Action.REASONING_MESSAGE, now=now, reasoning_level="high"
    )

    assert first.refusal is None
    assert second.refusal is Refusal.FREE_ALLOWANCE_EXHAUSTED


async def test_idle_is_told_what_remains(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    await spent(database, student, Decimal(1), at=now, input_tokens=1000, output_tokens=500)

    async with database.session() as session:
        allowance = await metering.free_allowance(session, idle(student), now)

    assert allowance is not None
    assert (allowance.input_tokens_used, allowance.output_tokens_used) == (1000, 500)
    assert allowance.input_tokens_limit == allowance.output_tokens_limit == 1_000_000


async def test_a_paid_plan_has_no_free_allowance(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    async with database.session() as session:
        assert await metering.free_allowance(session, plan(student), datetime.now(UTC)) is None


def test_the_settings_are_the_shipped_ones(metering_settings: AppSettings) -> None:
    assert metering_settings.cost_ceiling_fraction == 0.49
