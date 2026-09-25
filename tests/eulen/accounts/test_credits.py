"""Admission, settlement and release — the reserve-then-settle cycle (§18.5, §18.6,
§18.8, §29.2).

**§29.2 lists the reservation-release test as one that is not optional.** Its property is
the one a student would notice going wrong: a failed or cancelled operation must never
leave them charged for work that did not happen.

The settlement asymmetry is asserted in both directions, because they are deliberately
different: a settled cost below the reservation returns the difference, and a settled cost
above it is absorbed rather than charged back (§18.6). What a user turn's `w_aux` pays for
mostly runs after it settles, so that allowance is kept rather than returned (§18.3).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import httpx2
import pytest
from sqlalchemy import select

from config.base import AppSettings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService, Refusal, refusal_error
from eulen.accounts.errors import ErrorCode
from eulen.accounts.ledger import (
    BASELINE_CACHED_INPUT_TOKENS,
    BASELINE_INPUT_TOKENS,
    BASELINE_OUTPUT_TOKENS,
    ModelCall,
    Purpose,
)
from eulen.accounts.metering import Action, CreditLedgerEntry, LedgerStatus, Pool, Window
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.analytics.tinybird import CostLedgerStream
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection

pytestmark = pytest.mark.usefixtures("database", "redis")


@pytest.fixture
def metering(api_settings: AppSettings, redis: RedisConnection) -> CreditService:
    """The metering service with an unconfigured analytics sink.

    Unconfigured deliberately: §25.2's Tinybird append must never be able to fail a
    student's turn, so the settle path is exercised exactly as it behaves when the sink
    is absent — which is also how a fresh deployment runs.
    """
    stream = CostLedgerStream(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused")
    return CreditService(api_settings, BucketEngine(redis), stream, overage_purchasable=True)


@pytest.fixture
async def student(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


def plan(user_id: uuid.UUID, tier: Tier = Tier.MACH) -> Subscription:
    return Subscription(user_id=user_id, tier=tier, status=SubscriptionStatus.ACTIVE)


def auxiliary(settings: AppSettings) -> Decimal:
    """`w_aux` as configured, so no figure below restates the coefficient as a literal."""
    return Decimal(str(settings.credit_weight_auxiliary))


def turn(settings: AppSettings, weight: float) -> Decimal:
    """What a user turn of `weight` reserves: the weight plus `w_aux` (§18.5)."""
    return Decimal(str(weight)) + auxiliary(settings)


async def _entry(database: Database, reservation_id: uuid.UUID) -> CreditLedgerEntry:
    async with database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry).where(CreditLedgerEntry.reservation_id == reservation_id)
        )
        entry = found.scalars().one()
        session.expunge(entry)
        return entry


# ------------------------------------------------------------------- admission ---


def baseline_call(purpose: Purpose = Purpose.CHAT, *, scale: float = 1.0) -> ModelCall:
    """A model call costing exactly `scale` credits, from the ledger's own definition.

    Written against `BASELINE_*` rather than literal token counts, because what these tests
    meant by "800 input and 700 output" was always *one credit's worth* -- and that shape
    stopped being 800/700 when the peg was measured on 2026-09-22. A test that hardcodes the
    shape silently changes what it asserts the next time the unit is recalibrated.
    """
    return ModelCall(
        purpose=purpose,
        input_tokens=round(BASELINE_INPUT_TOKENS * scale),
        cached_input_tokens=round(BASELINE_CACHED_INPUT_TOKENS * scale),
        output_tokens=round(BASELINE_OUTPUT_TOKENS * scale),
    )


async def test_a_reservation_carries_the_action_weight_plus_w_aux(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """§18.5: the reservation carries the estimated weight **plus `w_aux`**, so the
    auxiliary calls a turn is about to cause are covered by the same admission check
    rather than discovered at settle time."""
    async with database.session() as session:
        admission = await metering.reserve(
            session, plan(student), action=Action.LOW_REASONING_MESSAGE, now=datetime.now(UTC)
        )

    assert admission.allowed
    assert admission.reservation is not None
    assert admission.reservation.credits == turn(api_settings, api_settings.credit_weight_low)


async def test_admission_debits_the_bucket_before_the_work_starts(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """§18.5: credits are reserved before any expensive work begins, not debited after.

    That is what makes the per-user worst case a closed-form number rather than a
    probabilistic estimate.
    """
    subscription = plan(student)
    now = datetime.now(UTC)
    async with database.session() as session:
        before = await metering.usage(session, subscription, now)
        await metering.reserve(session, subscription, action=Action.HIGH_REASONING_MESSAGE, now=now)
        after = await metering.usage(session, subscription, now)

    assert before.general.remaining_5h - after.general.remaining_5h == turn(
        api_settings, api_settings.credit_weight_high
    )


async def test_a_reservation_writes_a_ledger_row(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """A row written before the work starts is what makes a process that dies mid-turn
    recoverable: it names exactly what is owed back."""
    async with database.session() as session:
        admission = await metering.reserve(
            session, plan(student), action=Action.LOW_REASONING_MESSAGE, now=datetime.now(UTC)
        )
    assert admission.reservation is not None

    entry = await _entry(database, admission.reservation.id)
    assert entry.status is LedgerStatus.RESERVED
    assert entry.estimated_credits == turn(api_settings, api_settings.credit_weight_low)
    assert entry.settled_credits is None
    assert entry.pool is Pool.GENERAL


async def test_a_web_search_draws_the_separate_quota(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.2: the two pools are independent budgets."""
    subscription = plan(student)
    now = datetime.now(UTC)
    async with database.session() as session:
        before = await metering.usage(session, subscription, now)
        admission = await metering.reserve(
            session, subscription, action=Action.WEB_SEARCH_CALL, now=now
        )
        after = await metering.usage(session, subscription, now)

    assert admission.allowed
    assert after.general.remaining_5h == before.general.remaining_5h
    assert before.web_search.remaining_5h - after.web_search.remaining_5h == Decimal("8.12")


async def test_a_web_search_carries_no_auxiliary_weight(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A search is work a turn contains, not a turn. Charging `w_aux` again would bill a
    student for a router call that never happened."""
    async with database.session() as session:
        admission = await metering.reserve(
            session, plan(student), action=Action.WEB_SEARCH_CALL, now=datetime.now(UTC)
        )
    assert admission.reservation is not None
    assert admission.reservation.credits == Decimal("8.12")


# ------------------------------------------------------------------ tier gates ---


async def test_an_idle_account_is_not_entitled_to_deep_research(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.8 and §26.3: a tier gate and a usage block are different facts.

    Waiting never opens this one, so the refusal must not look like an exhausted window
    — and it must carry no reset instant, because there is nothing to wait for.
    """
    async with database.session() as session:
        admission = await metering.reserve(
            session,
            plan(student, Tier.IDLE),
            action=Action.DEEP_RESEARCH,
            now=datetime.now(UTC),
        )

    assert not admission.allowed
    assert admission.refusal is Refusal.NOT_ENTITLED
    assert admission.reset_at is None
    assert admission.binding_window is None


async def test_council_is_escape_only(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    async with database.session() as session:
        for tier in (Tier.IDLE, Tier.MACH):
            refused = await metering.reserve(
                session, plan(student, tier), action=Action.COUNCIL_DELIBERATION, now=now
            )
            assert refused.refusal is Refusal.NOT_ENTITLED

        allowed = await metering.reserve(
            session, plan(student, Tier.ESCAPE), action=Action.COUNCIL_DELIBERATION, now=now
        )
    assert allowed.allowed


async def test_a_tier_gate_does_not_touch_the_bucket(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A refusal on entitlement grounds costs nothing: the gate is checked first, so the
    cheapest correct answer is also the one that spends no budget."""
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    async with database.session() as session:
        before = await metering.usage(session, subscription, now)
        await metering.reserve(session, subscription, action=Action.DEEP_RESEARCH, now=now)
        after = await metering.usage(session, subscription, now)

    assert after.general.remaining_5h == before.general.remaining_5h


# ------------------------------------------------------------- §18.8's disclosure ---


async def test_an_exhausted_window_says_which_one_and_when_it_returns(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.8's third obligation: a hard block is a distinct, honest response carrying the
    window that bound, the reset instant, and whether overage is available — never a
    generic error."""
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)

    async with database.session() as session:
        # Idle's 5-hour window is 166 credits; a Low turn costs 1.8075.
        for _ in range(209):
            await metering.reserve(
                session, subscription, action=Action.LOW_REASONING_MESSAGE, now=now
            )
        blocked = await metering.reserve(
            session, subscription, action=Action.LOW_REASONING_MESSAGE, now=now
        )

    assert blocked.refusal is Refusal.WINDOW_EXHAUSTED
    assert blocked.binding_window is Window.FIVE_HOURS
    assert blocked.reset_at is not None
    assert blocked.reset_at > now
    assert blocked.overage_available is True


async def test_an_action_larger_than_the_window_is_not_reported_as_exhaustion(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """The regression: a Mach student with full windows asking for Deep Research.

    One run is larger than Mach's entire 5-hour window, so no refill ever makes it
    affordable. It used to come back as `WINDOW_EXHAUSTED` — "you're out of messages for
    now, back when your window refills" — to a student who had spent nothing, with no reset
    instant because none exists. It is its own refusal, and it spends nothing.
    """
    assert api_settings.credit_weight_deep_research > api_settings.credits_mach_5h
    subscription = plan(student, Tier.MACH)
    now = datetime.now(UTC)
    async with database.session() as session:
        before = await metering.usage(session, subscription, now)
        refused = await metering.reserve(
            session, subscription, action=Action.DEEP_RESEARCH, now=now
        )
        after = await metering.usage(session, subscription, now)

    assert refused.reservation is None
    assert refused.refusal is Refusal.EXCEEDS_WINDOW
    assert refused.reset_at is None
    assert refused.binding_window is Window.FIVE_HOURS
    assert after.general.remaining_5h == before.general.remaining_5h

    error = refusal_error(refused)
    assert error.status_code == 403
    assert error.code is ErrorCode.EXCEEDS_WINDOW
    assert error.details is not None
    assert error.details["overage_available"] is True
    assert "reset_at" not in error.details


async def test_a_refusal_still_discloses_both_budgets(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """§18.8's disclosure obligation does not pause when a request is refused — a client
    that has just been blocked is exactly the one that needs the remaining budget."""
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    async with database.session() as session:
        for _ in range(210):
            await metering.reserve(
                session, subscription, action=Action.LOW_REASONING_MESSAGE, now=now
            )
        blocked = await metering.reserve(
            session, subscription, action=Action.LOW_REASONING_MESSAGE, now=now
        )

    assert blocked.usage.general.remaining_5h < turn(api_settings, api_settings.credit_weight_low)
    # The other pool is untouched, and the response says so rather than reporting one
    # combined figure (§18.2).
    assert blocked.usage.web_search.remaining_5h == Decimal(
        str(api_settings.web_search_credits_idle_5h)
    )


async def test_an_admission_reports_both_budgets_too(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.8: remaining budget is returned on every generation response, so the composer
    can surface a lighter signal once a window is more than roughly three-quarters
    spent."""
    async with database.session() as session:
        admission = await metering.reserve(
            session, plan(student), action=Action.WEB_SEARCH_CALL, now=datetime.now(UTC)
        )

    assert admission.usage.general.pool is Pool.GENERAL
    assert admission.usage.web_search.pool is Pool.WEB_SEARCH
    assert admission.usage.general.remaining_5h == Decimal("416")
    assert admission.usage.web_search.remaining_5h == Decimal("47.1") - Decimal("8.12")


async def test_the_fraction_remaining_tracks_the_tighter_window(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """The signal a composer renders is driven by the window that will actually stop the
    next turn."""
    subscription = plan(student)
    now = datetime.now(UTC)
    async with database.session() as session:
        for _ in range(100):
            await metering.reserve(
                session, subscription, action=Action.LOW_REASONING_MESSAGE, now=now
            )
        usage = await metering.usage(session, subscription, now)

    budget = usage.general
    assert budget.fraction_remaining == min(
        budget.remaining_5h / budget.capacity_5h, budget.remaining_5d / budget.capacity_5d
    )


# ------------------------------------------------------------------ settlement ---


async def test_settling_below_the_reservation_returns_the_difference(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """§18.6: the difference between the weight and reality goes back to the bucket — and
    `w_aux` does not, because §18.3 has the turn *debit* it for the auxiliary work that runs
    after the answer."""
    subscription = plan(student)
    now = datetime.now(UTC)
    async with database.session() as session:
        admission = await metering.reserve(
            session, subscription, action=Action.HIGH_REASONING_MESSAGE, now=now
        )
        assert admission.reservation is not None
        after_reserve = await metering.usage(session, subscription, now)

        # A turn that cost one baseline message rather than the weight reserved for it.
        settlement = await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(baseline_call(),),
            at=now,
        )
        after_settle = await metering.usage(session, subscription, now)

    assert settlement is not None
    returned = Decimal(str(api_settings.credit_weight_high)) - Decimal(1)
    assert settlement.settled_credits == Decimal("1.000000")
    assert settlement.charged_credits == Decimal(1) + auxiliary(api_settings)
    assert settlement.returned_credits == returned
    assert settlement.absorbed_credits == Decimal("0")
    assert after_settle.general.remaining_5h - after_reserve.general.remaining_5h == returned


async def test_settling_above_the_reservation_is_absorbed_never_charged_back(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """§18.6's deliberate asymmetry: a student is admitted on the reservation, and
    discovering afterwards that a turn cost more corrects the coefficient for the next
    turn instead of reaching back into their balance."""
    subscription = plan(student)
    now = datetime.now(UTC)
    async with database.session() as session:
        admission = await metering.reserve(
            session, subscription, action=Action.LOW_REASONING_MESSAGE, now=now
        )
        assert admission.reservation is not None
        after_reserve = await metering.usage(session, subscription, now)

        settlement = await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            # Ten baseline messages' worth of tokens against a Low turn's reservation.
            calls=(baseline_call(scale=10),),
            at=now,
        )
        after_settle = await metering.usage(session, subscription, now)

    assert settlement is not None
    assert settlement.settled_credits == Decimal("10.000000")
    assert settlement.charged_credits == admission.reservation.credits
    assert settlement.returned_credits == Decimal("0")
    assert settlement.absorbed_credits == Decimal(10) - admission.reservation.credits
    # Nothing further was taken from the bucket.
    assert after_settle.general.remaining_5h == after_reserve.general.remaining_5h


async def test_the_measured_overrun_is_still_recorded(
    metering: CreditService,
    database: Database,
    student: uuid.UUID,
    api_settings: AppSettings,
) -> None:
    """Absorbing the cost does not mean discarding the measurement: the gap between
    estimated and settled is the monitored metric that says `w_aux` or a weight has
    stopped describing reality (§25.3).

    The expected dollar cost is derived from the configured rates rather than written as a
    literal. What this asserts is that the real cost of the calls is *recorded*; a literal
    tied it to one provider's price list, so correcting that price to what DeepInfra
    publishes (§33.1 item 4) broke a test about something else entirely.
    """
    subscription = plan(student)
    now = datetime.now(UTC)
    async with database.session() as session:
        admission = await metering.reserve(
            session, subscription, action=Action.LOW_REASONING_MESSAGE, now=now
        )
        assert admission.reservation is not None
        await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(baseline_call(scale=10),),
            at=now,
        )

    entry = await _entry(database, admission.reservation.id)
    assert entry.settled_credits == Decimal("10.000000")
    assert entry.estimated_credits == turn(api_settings, api_settings.credit_weight_low)
    over = baseline_call(scale=10)
    expected = (
        Decimal(over.input_tokens) * Decimal(str(api_settings.inference_input_price_per_million))
        + Decimal(over.cached_input_tokens)
        * Decimal(str(api_settings.inference_cached_input_price_per_million))
        + Decimal(over.output_tokens)
        * Decimal(str(api_settings.inference_output_price_per_million))
    ) / Decimal(1_000_000)
    assert entry.real_cost_usd == expected


async def test_auxiliary_calls_settle_against_the_triggering_turn(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.6: every auxiliary call carries the triggering turn's `reservation_id`, so its
    tokens settle against that turn rather than floating unattributed — which is what
    makes `w_aux` measurable rather than merely assumed."""
    subscription = plan(student)
    now = datetime.now(UTC)
    async with database.session() as session:
        admission = await metering.reserve(
            session, subscription, action=Action.LOW_REASONING_MESSAGE, now=now
        )
        assert admission.reservation is not None
        await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(
                baseline_call(),
                ModelCall(purpose=Purpose.ROUTER, input_tokens=200, output_tokens=20),
                ModelCall(purpose=Purpose.MEMORY_LIFECYCLE, input_tokens=400, output_tokens=60),
                ModelCall(purpose=Purpose.TITLE, input_tokens=150, output_tokens=15),
            ),
            at=now,
        )

    entry = await _entry(database, admission.reservation.id)
    generation = baseline_call()
    # Summed from the calls above rather than restated, so the assertion keeps meaning
    # "every call reached the one row" when the baseline shape is next recalibrated.
    assert entry.usage_input_tokens == generation.input_tokens + 200 + 400 + 150
    assert entry.usage_cached_input_tokens == generation.cached_input_tokens
    assert entry.usage_output_tokens == generation.output_tokens + 20 + 60 + 15
    # One row for the action, not one per call (§25.2's "per student" versus "per
    # purpose" split).
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(CreditLedgerEntry).where(CreditLedgerEntry.user_id == student)
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1


async def test_the_auxiliary_allowance_pays_for_the_work_after_the_answer(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """**The defect this pins was `w_aux` being refunded.** The memory judge and the title
    run after the turn settles and move no bucket, because `w_aux` is meant to have paid for
    them (founder, 2026-08-26). Settlement used to return the allowance with the rest of an
    unused estimate, so that work was paid for by nobody and the coefficient changed no
    charge at any value.

    The in-turn router call is inside the allowance too: settling with it charges exactly
    what settling without it does.
    """
    subscription = plan(student)
    now = datetime.now(UTC)
    generation = baseline_call()
    router = ModelCall(purpose=Purpose.ROUTER, input_tokens=544, output_tokens=458)
    settlements = []
    async with database.session() as session:
        for calls in ((generation,), (generation, router)):
            admission = await metering.reserve(
                session, subscription, action=Action.MEDIUM_REASONING_MESSAGE, now=now
            )
            assert admission.reservation is not None
            settlement = await metering.settle(
                session, subscription, reservation=admission.reservation, calls=calls, at=now
            )
            assert settlement is not None
            settlements.append(settlement)

    without_router, with_router = settlements
    assert without_router.charged_credits == Decimal(1) + auxiliary(api_settings)
    assert without_router.returned_credits == Decimal(str(api_settings.credit_weight_medium)) - 1
    assert with_router.charged_credits == without_router.charged_credits
    # The router is still measured — the recalibration reads it — just not charged twice.
    assert with_router.settled_credits > without_router.settled_credits


async def test_an_action_that_is_not_a_turn_carries_no_allowance(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Attachment processing is work a turn contains, so it reserves no `w_aux` and keeps
    none: it is charged what it measurably cost, and the rest goes back."""
    subscription = plan(student)
    now = datetime.now(UTC)
    async with database.session() as session:
        admission = await metering.reserve(
            session, subscription, action=Action.ATTACHMENT_PROCESSING, now=now
        )
        assert admission.reservation is not None
        settlement = await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(baseline_call(),),
            at=now,
        )

    assert settlement is not None
    assert settlement.charged_credits == Decimal("1.000000")
    assert settlement.returned_credits == admission.reservation.credits - 1


async def test_a_coefficient_raised_before_settlement_cannot_charge_beyond_admission(
    metering: CreditService,
    database: Database,
    student: uuid.UUID,
    api_settings: AppSettings,
    redis: RedisConnection,
) -> None:
    """A student is admitted on a reservation, and that is the most they can be charged
    (§18.5). A deployment that raises `w_aux` between a turn's reservation and its
    settlement must not reach past it."""
    subscription = plan(student)
    now = datetime.now(UTC)
    stream = CostLedgerStream(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused")
    raised = CreditService(
        api_settings.model_copy(update={"credit_weight_auxiliary": 50.0}),
        BucketEngine(redis),
        stream,
        overage_purchasable=True,
    )
    async with database.session() as session:
        admission = await metering.reserve(
            session, subscription, action=Action.LOW_REASONING_MESSAGE, now=now
        )
        assert admission.reservation is not None
        settlement = await raised.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(baseline_call(scale=0.1),),
            at=now,
        )

    assert settlement is not None
    assert settlement.charged_credits == admission.reservation.credits
    assert settlement.returned_credits == Decimal(0)


async def test_settling_twice_changes_nothing(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§24.3 assumes at-least-once execution for the jobs that call this."""
    subscription = plan(student)
    now = datetime.now(UTC)
    calls = (baseline_call(),)
    async with database.session() as session:
        admission = await metering.reserve(
            session, subscription, action=Action.HIGH_REASONING_MESSAGE, now=now
        )
        assert admission.reservation is not None
        first = await metering.settle(
            session, subscription, reservation=admission.reservation, calls=calls, at=now
        )
        balance = await metering.usage(session, subscription, now)
        second = await metering.settle(
            session, subscription, reservation=admission.reservation, calls=calls, at=now
        )
        unchanged = await metering.usage(session, subscription, now)

    assert first is not None
    assert second is None
    assert unchanged.general.remaining_5h == balance.general.remaining_5h


# ---------------------------------------------- §29.2's reservation-release test ---


async def test_a_failed_operation_never_leaves_a_student_charged(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """§29.2's non-optional test, and §18.5's promise.

    A provider failure before the first token returns everything: the balance after the
    release is exactly the balance before the reservation.
    """
    subscription = plan(student)
    now = datetime.now(UTC)
    async with database.session() as session:
        before = await metering.usage(session, subscription, now)
        admission = await metering.reserve(
            session, subscription, action=Action.HIGH_REASONING_MESSAGE, now=now
        )
        assert admission.reservation is not None

        returned = await metering.release(
            session,
            subscription,
            reservation=admission.reservation,
            performed_credits=Decimal(0),
            at=now,
        )
        after = await metering.usage(session, subscription, now)

    assert returned == turn(api_settings, api_settings.credit_weight_high)
    assert after.general.remaining_5h == before.general.remaining_5h
    assert after.general.remaining_5d == before.general.remaining_5d


async def test_a_cancelled_run_returns_the_reservation_minus_work_performed(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """§18.5: "a cancelled or failed generation releases its reservation minus work
    actually performed" — a cancelled Deep Research run that had already spent a third of
    its budget returns the other two thirds."""
    subscription = plan(student, Tier.ESCAPE)
    now = datetime.now(UTC)
    async with database.session() as session:
        before = await metering.usage(session, subscription, now)
        admission = await metering.reserve(
            session, subscription, action=Action.COUNCIL_DELIBERATION, now=now
        )
        assert admission.reservation is not None

        returned = await metering.release(
            session,
            subscription,
            reservation=admission.reservation,
            performed_credits=Decimal("10"),
            at=now,
        )
        after = await metering.usage(session, subscription, now)

    # The Council weight plus `w_aux` reserved, 10 performed.
    assert returned == turn(api_settings, api_settings.credit_weight_council) - Decimal(10)
    assert before.general.remaining_5h - after.general.remaining_5h == Decimal("10")


async def test_releasing_twice_does_not_refund_twice(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """The property that matters more here than anywhere else in the metering path: a
    retried failure handler must not credit a student for the same failure twice."""
    subscription = plan(student)
    now = datetime.now(UTC)
    async with database.session() as session:
        admission = await metering.reserve(
            session, subscription, action=Action.HIGH_REASONING_MESSAGE, now=now
        )
        assert admission.reservation is not None
        first = await metering.release(
            session,
            subscription,
            reservation=admission.reservation,
            performed_credits=Decimal(0),
            at=now,
        )
        after_first = await metering.usage(session, subscription, now)
        second = await metering.release(
            session,
            subscription,
            reservation=admission.reservation,
            performed_credits=Decimal(0),
            at=now,
        )
        after_second = await metering.usage(session, subscription, now)

    assert first == turn(api_settings, api_settings.credit_weight_high)
    assert second == Decimal("0")
    assert after_second.general.remaining_5h == after_first.general.remaining_5h


async def test_a_released_reservation_is_recorded_as_released(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """The ledger says what happened, so a released reservation is never mistaken for
    spend — which is what the institutional usage view reads."""
    subscription = plan(student)
    now = datetime.now(UTC)
    async with database.session() as session:
        admission = await metering.reserve(
            session, subscription, action=Action.LOW_REASONING_MESSAGE, now=now
        )
        assert admission.reservation is not None
        await metering.release(
            session,
            subscription,
            reservation=admission.reservation,
            performed_credits=Decimal(0),
            at=now,
        )

    entry = await _entry(database, admission.reservation.id)
    assert entry.status is LedgerStatus.RELEASED
    assert entry.settled_credits == Decimal("0")


async def test_a_settled_reservation_cannot_then_be_released(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Two terminal outcomes for one reservation would be two answers to what a turn
    cost."""
    subscription = plan(student)
    now = datetime.now(UTC)
    async with database.session() as session:
        admission = await metering.reserve(
            session, subscription, action=Action.LOW_REASONING_MESSAGE, now=now
        )
        assert admission.reservation is not None
        await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(baseline_call(),),
            at=now,
        )
        returned = await metering.release(
            session,
            subscription,
            reservation=admission.reservation,
            performed_credits=Decimal(0),
            at=now,
        )

    assert returned == Decimal("0")
    entry = await _entry(database, admission.reservation.id)
    assert entry.status is LedgerStatus.SETTLED


# ------------------------------------------------------------ platform-borne cost ---


async def test_a_platform_call_touches_no_bucket(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.9: a model call with no triggering turn is platform cost. It reaches the
    Tinybird stream with its `purpose` and no student, and never a bucket — inventing one
    to charge would be the opposite of the founder attribution rule."""
    subscription = plan(student)
    now = datetime.now(UTC)
    async with database.session() as session:
        before = await metering.usage(session, subscription, now)
        await metering.record_platform_call(
            purpose=Purpose.CHAT,
            call=ModelCall(purpose=Purpose.CHAT, input_tokens=5000, output_tokens=5000),
            at=now,
        )
        after = await metering.usage(session, subscription, now)

    assert after.general.remaining_5h == before.general.remaining_5h

    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(CreditLedgerEntry).where(CreditLedgerEntry.user_id == student)
                )
            )
            .scalars()
            .all()
        )
    assert rows == []
