"""Admission, exact settlement, release and the work that lands late (§18.5, §18.6,
§18.8, §18.9, §29.2, §32.155).

**§29.2 lists the reservation-release test as one that is not optional.** Its property is
the one a student would notice going wrong: a failed or cancelled operation must never leave
them charged for work that did not happen.

**The four rules of §32.155 are tested end to end** (`test_the_four_rules_end_to_end`): an
action starts while anything is left, runs to its end, is charged what it cost, and a balance
it took below zero admits nothing until the refill has covered the deficit.

A call's credits are computed from the catalogued model price at the instant it is taken.
Where a test has to name an exact instant, it first asserts the charge it is built on.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx2
import pytest
from sqlalchemy import select, update

from config.base import AppSettings
from eulen.accounts import credits as credits_module
from eulen.accounts import ledger
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.cost_ceiling import CEILING_PERIOD, absorbed_budget_credits
from eulen.accounts.credits import (
    AudioUse,
    CreditService,
    Recorded,
    Refusal,
    VendorUse,
    refusal_error,
    steps_digest,
)
from eulen.accounts.entitlements import capacities_for
from eulen.accounts.errors import ErrorCode
from eulen.accounts.events.tinybird import CostLedgerStream
from eulen.accounts.ledger import CallPurpose, ComputePurpose, ModelCall, Purpose
from eulen.accounts.metering import (
    ACTION_POOL,
    AbsorbedCause,
    Action,
    Attribution,
    BalanceMovement,
    CreditLedgerEntry,
    LedgerLine,
    LedgerStatus,
    MovementState,
    OverageBalance,
    Pool,
    Window,
)
from eulen.accounts.models import User
from eulen.accounts.pricing.catalog import CATALOG_PATH, ModelKey, PriceCatalog
from eulen.accounts.pricing.catalog import parse as parse_catalog
from eulen.accounts.pricing.holds import calibration_for, serving_configuration
from eulen.accounts.pricing.readiness import UnpricedConfigurationError
from eulen.accounts.pricing.units import MICRO_CREDIT, charge_credits
from eulen.accounts.pricing.vendors import Vendor
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.data.engine import AFTER_COMMIT, Database
from eulen.data.redis import RedisConnection

pytestmark = pytest.mark.usefixtures("database", "redis")

CHAT_MODEL = "deepseek-flash"
"""The catalogued chat model — what a deployment's `INFERENCE_MODEL` names."""


def _the_calibrated_deployment(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> AppSettings:
    """A deployment whose served model's calibration was measured under exactly its own
    configuration.

    No committed record is one: the served model is held through a proxy of the previous
    provider's record (§32.106), whose configuration names that provider, so a real deployment
    always reports a divergence. The property under test is the comparison, so the served
    model's calibration is given this deployment's own `serving_configuration`, with the
    proxy's measured turns.
    """
    configured = settings.model_copy(update={"inference_model": CHAT_MODEL})
    served = ModelKey(
        provider=configured.inference_provider,
        model=CHAT_MODEL,
        service_tier=configured.inference_service_tier,
    )
    proxied = calibration_for(served)
    assert proxied is not None
    measured_here = replace(
        proxied, inputs={"configuration": serving_configuration(configured), "modules": []}
    )
    monkeypatch.setattr(
        credits_module,
        "calibration_for",
        lambda key: measured_here if key == served else calibration_for(key),
    )
    return configured


@pytest.fixture
def metering_settings(api_settings: AppSettings) -> AppSettings:
    return api_settings.model_copy(update={"inference_model": CHAT_MODEL})


@pytest.fixture
def metering(
    metering_settings: AppSettings, redis: RedisConnection, database: Database
) -> CreditService:
    """The metering service with an unconfigured analytics sink.

    Unconfigured deliberately: §25.2's Tinybird append must never be able to fail a
    student's turn, so the settle path is exercised exactly as it behaves when the sink
    is absent — which is also how a fresh deployment runs.
    """
    stream = CostLedgerStream(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused")
    return CreditService(
        metering_settings,
        BucketEngine(redis),
        stream,
        database=database,
        overage_purchasable=True,
    )


@pytest.fixture
async def student(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


def plan(user_id: uuid.UUID, tier: Tier = Tier.PLUS) -> Subscription:
    return Subscription(user_id=user_id, tier=tier, status=SubscriptionStatus.ACTIVE)


async def stored_plan(
    database: Database, user_id: uuid.UUID, tier: Tier = Tier.PLUS
) -> Subscription:
    """The student's plan as code that holds only their id finds it: stored. A charge that
    lands after its action closed, and the sweep, both look the plan up."""
    async with database.session() as session:
        session.add(plan(user_id, tier))
    return plan(user_id, tier)


def call(
    input_tokens: int,
    output_tokens: int,
    *,
    at: datetime,
    purpose: CallPurpose = Purpose.CHAT,
) -> ModelCall:
    return ModelCall(
        purpose=purpose,
        model_requested=CHAT_MODEL,
        occurred_at=at,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )


def credits_of(metering: CreditService, model_call: ModelCall) -> Decimal:
    """What `model_call` charges at the catalogued price — the one arithmetic the ledger uses."""
    price = metering.model_price(model_call.occurred_at)
    return charge_credits(
        price.cost_usd(
            input_tokens=model_call.input_tokens,
            cached_input_tokens=model_call.cached_input_tokens,
            output_tokens=model_call.output_tokens,
        )
    )


async def grant(metering: CreditService, database: Database, user: uuid.UUID, amount: str) -> None:
    """Purchased credits, granted the way a checkout's are (`eulen.accounts.movements`): the
    movement commits with its cause and reaches the balance after that commit. A negative
    amount is a refund's clawback."""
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


async def drain(
    metering: CreditService,
    database: Database,
    subscription: Subscription,
    amount: str,
    *,
    at: datetime,
    pool: Pool = Pool.GENERAL,
) -> None:
    """Take `amount` from both of `pool`'s windows as of `at`, the way a landed charge does.

    For a test about what a balance admits, which is no test of the work that spent it. No
    ledger line is written, so the 31-day ceiling counts none of it.
    """
    async with database.session() as session:
        assert await metering.movements.queue(
            session,
            op_id=f"spent:{uuid.uuid4().hex}",
            user_id=subscription.user_id,
            pool=pool,
            amount=-Decimal(amount),
            from_overage=False,
            at=at,
            capacities=capacities_for(metering.settings, subscription.tier, pool),
        )


async def movements_of(database: Database, user: uuid.UUID) -> dict[str, BalanceMovement]:
    """Every balance movement recorded for `user`, by its operation name."""
    async with database.session() as session:
        found = await session.execute(
            select(BalanceMovement).where(BalanceMovement.user_id == user)
        )
        rows = list(found.scalars().all())
        session.expunge_all()
        return {row.op_id: row for row in rows}


async def _entry(database: Database, reservation_id: uuid.UUID) -> CreditLedgerEntry:
    async with database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry).where(CreditLedgerEntry.reservation_id == reservation_id)
        )
        entry = found.scalars().one()
        session.expunge(entry)
        return entry


async def _lines(database: Database, reservation_id: uuid.UUID) -> list[LedgerLine]:
    async with database.session() as session:
        found = await session.execute(
            select(LedgerLine).where(LedgerLine.reservation_id == reservation_id)
        )
        rows = list(found.scalars().all())
        session.expunge_all()
        return rows


async def _remaining_5h(
    metering: CreditService, database: Database, subscription: Subscription, now: datetime
) -> Decimal:
    """The 5-hour window at `now` — one instant per test, so no refill moves a figure."""
    async with database.session() as session:
        usage = await metering.usage(session, subscription, now)
    return usage.general.remaining_5h


async def _purchased(
    metering: CreditService, database: Database, subscription: Subscription, now: datetime
) -> Decimal:
    async with database.session() as session:
        return (await metering.usage(session, subscription, now)).overage_credits


async def held_before(
    database: Database, reservation_id: uuid.UUID, **held: Decimal | bool
) -> None:
    """Make an action one that a release before §32.155 left holding credits: the columns
    that release wrote, set as it set them."""
    async with database.session() as session:
        await session.execute(
            update(CreditLedgerEntry)
            .where(CreditLedgerEntry.reservation_id == reservation_id)
            .values(**held)
        )


# ------------------------------------------------------------------- readiness ---


def test_a_process_refuses_to_meter_beside_an_unpriced_model(
    api_settings: AppSettings, redis: RedisConnection, database: Database
) -> None:
    stream = CostLedgerStream(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused")
    with pytest.raises(UnpricedConfigurationError, match="not-in-the-catalog"):
        CreditService(
            api_settings.model_copy(update={"inference_model": "not-in-the-catalog"}),
            BucketEngine(redis),
            stream,
            database=database,
            overage_purchasable=False,
        )


UNCALIBRATED_MODEL = "a-catalogued-model-nobody-has-measured"


def _catalog_with_an_unmeasured_chat_model() -> PriceCatalog:
    """The shipped catalog plus one more chat model — priced, and with no calibration record."""
    return parse_catalog(
        CATALOG_PATH.read_text(encoding="utf-8")
        + f"""
[[model]]
provider = "deepseek"
model = "{UNCALIBRATED_MODEL}"
service_tier = "standard"
kind = "chat"
effective_from = "2026-09-10T00:00:00Z"
input_per_million = "0.06"
cached_input_per_million = "0.015"
output_per_million = "0.18"
source = "a test entry"
evidence = "a test entry"
"""
    )


def _service(
    settings: AppSettings,
    redis: RedisConnection,
    database: Database,
    catalog: PriceCatalog | None = None,
) -> CreditService:
    stream = CostLedgerStream(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused")
    return CreditService(
        settings,
        BucketEngine(redis),
        stream,
        database=database,
        overage_purchasable=False,
        catalog=catalog,
    )


def test_a_process_beside_a_model_with_no_calibration_says_so(
    api_settings: AppSettings,
    redis: RedisConnection,
    database: Database,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Such a model is served all the same, so the process starts — and this line is the one
    place anyone can learn that nobody is then told what a turn usually costs (§18.8)."""
    settings = api_settings.model_copy(update={"inference_model": UNCALIBRATED_MODEL})

    with caplog.at_level(logging.WARNING, logger="eulen.accounts.credits"):
        _service(settings, redis, database, _catalog_with_an_unmeasured_chat_model())

    [record] = [entry for entry in caplog.records if entry.name == "eulen.accounts.credits"]
    assert record.levelno == logging.WARNING
    fields = vars(record)
    assert (fields["provider"], fields["model"], fields["service_tier"]) == (
        settings.inference_provider,
        UNCALIBRATED_MODEL,
        settings.inference_service_tier,
    )


def test_a_process_beside_a_calibrated_model_is_silent(
    api_settings: AppSettings,
    redis: RedisConnection,
    database: Database,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _the_calibrated_deployment(api_settings, monkeypatch)

    with caplog.at_level(logging.DEBUG, logger="eulen.accounts.credits"):
        _service(settings, redis, database)

    assert [entry for entry in caplog.records if entry.name == "eulen.accounts.credits"] == []


def test_a_deployment_configured_away_from_its_calibration_says_so(
    api_settings: AppSettings,
    redis: RedisConnection,
    database: Database,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The model is the calibrated one but the turn is not: a setting that decides how many
    tokens it sends has moved, so the record describes a turn this process does not send.
    There is no inventory of a deployed environment's variables, so the deployment reports
    the difference itself — still serving, and named, rather than assumed correct."""
    calibrated = _the_calibrated_deployment(api_settings, monkeypatch)
    settings = calibrated.model_copy(
        update={"context_budget_tokens": calibrated.context_budget_tokens - 1}
    )

    with caplog.at_level(logging.ERROR, logger="eulen.accounts.credits"):
        _service(settings, redis, database)

    [record] = [entry for entry in caplog.records if entry.name == "eulen.accounts.credits"]
    assert record.levelno == logging.ERROR
    [difference] = vars(record)["differences"]
    assert difference.startswith("context_budget_tokens: measured ")
    assert f"this deployment {calibrated.context_budget_tokens - 1}" in difference


# -------------------------------------------------------- the four rules (§32.155) ---


async def test_the_four_rules_end_to_end(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Founder, 2026-12-29 (§32.155). A message starts while anything is left in its windows;
    it runs to its end, whatever that takes the window to; it is charged what it cost once it
    has finished; and a window it took below zero admits nothing until the refill has covered
    the deficit — at an instant the refusal names exactly.

    Plus's 5-hour window holds 124 credits and refills 124 in 18,000 seconds. A turn that
    costs 123 leaves 1; the next one costs 63 and leaves 62 below zero, which the refill covers in
    62 / 124 × 18,000 s = 2 h 30 min. The instant named is one bucket tick past that, and one
    more (`PoolState.resets`).
    """
    subscription = plan(student)
    now = datetime.now(UTC).replace(microsecond=0)
    long_answer, next_answer = call(0, 102_500, at=now), call(0, 52_500, at=now)
    most, more = credits_of(metering, long_answer), credits_of(metering, next_answer)
    assert (most, more) == (Decimal(123), Decimal(63))

    first = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert first.reservation is not None
    async with database.session() as session:
        await metering.settle(
            session,
            subscription,
            reservation=first.reservation,
            calls=(Recorded(call=long_answer),),
            at=now,
        )
    assert await _remaining_5h(metering, database, subscription, now) == Decimal(1)

    # 1. Anything left in both windows starts a message: one credit, for a turn that will
    #    cost sixty-three. Nothing is taken for it.
    second = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert second.refusal is None
    assert second.reservation is not None
    assert not second.reservation.from_overage
    assert await _remaining_5h(metering, database, subscription, now) == Decimal(1)

    # 2. It runs to its end. A call is cleared against the 31-day ceiling alone, so one far
    #    larger than what the window has left still leaves.
    clearance = await metering.open_call(
        subscription,
        reservation_id=second.reservation.id,
        bound=Decimal(500),
        absorbed=False,
        now=now,
    )
    assert clearance.allowed
    assert clearance.exposure is not None

    # 3. What it cost is taken once it has finished, exactly, whatever that leaves.
    async with database.session() as session:
        settlement = await metering.settle(
            session,
            subscription,
            reservation=second.reservation,
            calls=(Recorded(call=next_answer),),
            at=now,
            resolved=(clearance.exposure,),
        )
    assert settlement is not None
    assert settlement.charged_credits == more
    assert await _remaining_5h(metering, database, subscription, now) == Decimal(-62)

    # 4. Below zero, nothing starts until the refill has covered the deficit.
    covered = now + timedelta(hours=2, minutes=30, milliseconds=2)
    blocked = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert blocked.refusal is Refusal.WINDOW_EXHAUSTED
    assert blocked.reservation is None
    assert blocked.pool is Pool.GENERAL
    assert blocked.binding_window is Window.FIVE_HOURS
    assert blocked.reset_at == covered
    assert blocked.waits_for_reset
    error = refusal_error(blocked)
    assert error.code is ErrorCode.WINDOW_EXHAUSTED
    assert error.status_code == 429
    assert error.details == {
        "pool": "general",
        "binding_window": "5h",
        "reset_at": covered.isoformat(),
        "overage_available": True,
        "remaining_5h": str(blocked.usage.general.remaining_5h),
        "remaining_5d": str(blocked.usage.general.remaining_5d),
    }
    assert blocked.usage.general.remaining_5h == Decimal(-62)
    async with database.session() as session:
        told = await metering.message_refusal(session, subscription, now=now)
    assert told is not None
    assert (told.refusal, told.binding_window, told.reset_at) == (
        Refusal.WINDOW_EXHAUSTED,
        Window.FIVE_HOURS,
        covered,
    )

    too_soon = await metering.reserve(
        subscription, action=Action.REASONING_MESSAGE, now=covered - timedelta(seconds=1)
    )
    again = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=covered)
    assert too_soon.refusal is Refusal.WINDOW_EXHAUSTED
    assert again.refusal is None
    assert again.reservation is not None


# ------------------------------------------------------------------- admission ---


@pytest.mark.parametrize("action", list(Action))
async def test_every_action_starts_by_the_one_rule_and_nothing_is_taken_for_it(
    metering: CreditService, database: Database, student: uuid.UUID, action: Action
) -> None:
    """§18.5, §32.155: a message, a Council session, a Deep Research run, a draft, an upload
    and a search alike start while their pool has something left, and admission moves no
    balance: the row is what the action's costs are written against."""
    subscription = plan(student, Tier.MAX)
    now = datetime.now(UTC)
    pool = ACTION_POOL[action]
    capacities = capacities_for(metering.settings, Tier.MAX, pool)

    admission = await metering.reserve(subscription, action=action, now=now)

    assert admission.refusal is None
    assert admission.reservation is not None
    assert (admission.reservation.action, admission.reservation.pool) == (action, pool)
    assert not admission.reservation.from_overage
    budget = admission.usage.budget(pool)
    assert (budget.remaining_5h, budget.remaining_5d) == (
        capacities.five_hour,
        capacities.five_day,
    )
    assert await movements_of(database, student) == {}
    entry = await _entry(database, admission.reservation.id)
    assert entry.status is LedgerStatus.RESERVED
    assert entry.held_credits == Decimal(0)
    assert entry.charged_credits is None
    assert entry.credit_usd == Decimal("0.001")


async def test_an_idle_account_is_not_entitled_to_deep_research_and_spends_nothing(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.8 and §26.3: a tier gate and a usage block are different facts, and the gate is
    checked first, so the refusal writes nothing."""
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    admission = await metering.reserve(subscription, action=Action.DEEP_RESEARCH, now=now)

    assert admission.refusal is Refusal.NOT_ENTITLED
    assert admission.reservation is None
    assert admission.reset_at is None
    assert admission.binding_window is None
    assert refusal_error(admission).status_code == 403
    async with database.session() as session:
        assert (await session.execute(select(CreditLedgerEntry))).scalars().all() == []


async def test_council_is_max_only(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    for tier in (Tier.IDLE, Tier.PLUS):
        refused = await metering.reserve(
            plan(student, tier), action=Action.COUNCIL_DELIBERATION, now=now
        )
        assert refused.refusal is Refusal.NOT_ENTITLED
    allowed = await metering.reserve(
        plan(student, Tier.MAX), action=Action.COUNCIL_DELIBERATION, now=now
    )
    assert allowed.reservation is not None


async def test_the_least_a_balance_carries_still_starts_an_action_and_nothing_does_not(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.5: "something left" is the smallest amount a balance carries. A window at exactly
    zero has nothing, and says the instant it next has that least amount."""
    subscription = plan(student)
    now = datetime.now(UTC).replace(microsecond=0)
    window = capacities_for(metering.settings, Tier.PLUS, Pool.GENERAL).five_hour
    await drain(metering, database, subscription, str(window - MICRO_CREDIT), at=now)

    started = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    await drain(metering, database, subscription, str(MICRO_CREDIT), at=now)
    refused = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)

    assert started.reservation is not None
    assert started.usage.general.remaining_5h == MICRO_CREDIT
    assert refused.refusal is Refusal.WINDOW_EXHAUSTED
    assert refused.usage.general.remaining_5h == Decimal(0)
    assert refused.binding_window is Window.FIVE_HOURS
    assert refused.reset_at == now + timedelta(milliseconds=2)
    assert refused.reset_at is not None
    refilled = await metering.reserve(
        subscription, action=Action.REASONING_MESSAGE, now=refused.reset_at
    )
    assert refilled.reservation is not None


async def test_the_window_named_is_the_one_the_student_waits_longest_for(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.8: where both windows are spent, nothing starts before the later of the two has
    something again, so that one is named with its instant. Twelve hours after a charge that
    emptied the 5-day window it holds 40.5 credits again; a charge of 81 then leaves it 40.5
    below zero, another twelve hours from covered, and the 5-hour window under three."""
    subscription = plan(student)
    now = datetime.now(UTC).replace(microsecond=0)
    later = now + timedelta(hours=12)
    capacities = capacities_for(metering.settings, Tier.PLUS, Pool.GENERAL)
    assert (capacities.five_hour, capacities.five_day) == (Decimal(124), Decimal(405))
    await drain(metering, database, subscription, "405", at=now)

    first = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    await drain(metering, database, subscription, "81", at=later)
    second = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=later)

    assert first.refusal is Refusal.WINDOW_EXHAUSTED
    assert first.binding_window is Window.FIVE_HOURS
    assert first.reset_at == now + timedelta(seconds=40_790, milliseconds=324)
    assert second.refusal is Refusal.WINDOW_EXHAUSTED
    assert second.binding_window is Window.FIVE_DAYS
    assert second.usage.general.remaining_5d == Decimal("-40.5")
    assert second.reset_at == later + timedelta(hours=12, milliseconds=3)


async def test_a_spent_search_budget_stops_searches_and_nothing_else(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.2: two independent budgets. The refusal names the pool that bound."""
    subscription = plan(student)
    now = datetime.now(UTC).replace(microsecond=0)
    searches = capacities_for(metering.settings, Tier.PLUS, Pool.WEB_SEARCH)
    assert searches.five_hour == Decimal(14)
    await drain(metering, database, subscription, "14", at=now, pool=Pool.WEB_SEARCH)

    search = await metering.reserve(subscription, action=Action.WEB_SEARCH_CALL, now=now)
    message = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)

    assert search.refusal is Refusal.WINDOW_EXHAUSTED
    assert search.pool is Pool.WEB_SEARCH
    assert search.reset_at == now + timedelta(milliseconds=3)
    assert search.usage.web_search.remaining_5h == Decimal(0)
    details = refusal_error(search).details
    assert details is not None
    assert details["pool"] == "web_search"
    assert message.reservation is not None


async def test_a_window_with_no_capacity_names_no_instant(
    metering_settings: AppSettings,
    redis: RedisConnection,
    database: Database,
    student: uuid.UUID,
) -> None:
    """§18.8: a plan that gives a window nothing never refills it, so waiting does not help
    and no instant is promised."""
    settings = metering_settings.model_copy(update={"web_search_credits_plus_5h": 0.0})
    without_searches = _service(settings, redis, database)

    refused = await without_searches.reserve(
        plan(student), action=Action.WEB_SEARCH_CALL, now=datetime.now(UTC)
    )

    assert refused.refusal is Refusal.WINDOW_EXHAUSTED
    assert refused.binding_window is Window.FIVE_HOURS
    assert refused.reset_at is None
    assert not refused.waits_for_reset
    details = refusal_error(refused).details
    assert details is not None
    assert details["reset_at"] is None


@pytest.mark.parametrize(
    ("action", "setting"),
    [
        (Action.LIBRARY_INDEXING, "metering_max_concurrent_actions"),
        (Action.ATTACHMENT_PROCESSING, "metering_max_concurrent_uploads"),
    ],
)
async def test_the_concurrency_limit_refuses_the_next_action_until_one_closes(
    metering: CreditService,
    database: Database,
    student: uuid.UUID,
    api_settings: AppSettings,
    action: Action,
    setting: str,
) -> None:
    """§18.5: only so many actions run at once, uploads by a limit of their own. Each is
    charged only once it has finished, so this is what bounds how far below zero the charges
    of actions that all started on the same balance can take it."""
    subscription = plan(student)
    now = datetime.now(UTC)
    running = []
    for _ in range(getattr(api_settings, setting)):
        admission = await metering.reserve(subscription, action=action, now=now)
        assert admission.reservation is not None
        running.append(admission.reservation)
    refused = await metering.reserve(subscription, action=action, now=now)
    # The closing of one action is its own committed transaction, as it is in production:
    # the admission counts what is in flight in the database, not in a caller's transaction.
    async with database.session() as session:
        await metering.release(session, subscription, reservation=running[0], at=now)
    allowed = await metering.reserve(subscription, action=action, now=now)

    assert refused.refusal is Refusal.TOO_MANY_ACTIONS
    assert refused.reservation is None
    assert refusal_error(refused).status_code == 429
    assert allowed.reservation is not None


async def test_files_being_read_and_other_actions_never_keep_each_other_waiting(
    metering: CreditService, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """A message is sent while the files it carries are read, and a file is added while an answer
    is written (founder, 2026-12-25): neither limit counts what the other is for."""
    subscription = plan(student)
    now = datetime.now(UTC)
    uploads = [
        await metering.reserve(subscription, action=Action.ATTACHMENT_PROCESSING, now=now)
        for _ in range(api_settings.metering_max_concurrent_uploads - 1)
    ]
    others = [
        await metering.reserve(subscription, action=Action.LIBRARY_INDEXING, now=now)
        for _ in range(api_settings.metering_max_concurrent_actions - 1)
    ]
    message = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    upload = await metering.reserve(subscription, action=Action.ATTACHMENT_PROCESSING, now=now)

    assert all(admission.reservation is not None for admission in (*uploads, *others))
    assert message.reservation is not None
    assert upload.reservation is not None


async def test_an_admission_reports_both_budgets(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """§18.8, §18.2: both pools on every response, never one combined figure."""
    subscription = plan(student)
    now = datetime.now(UTC)
    await drain(metering, database, subscription, "5", at=now, pool=Pool.WEB_SEARCH)

    admission = await metering.reserve(subscription, action=Action.WEB_SEARCH_CALL, now=now)

    assert admission.usage.general.remaining_5h == Decimal(str(api_settings.credits_plus_5h))
    assert admission.usage.web_search.remaining_5h == Decimal(
        str(api_settings.web_search_credits_plus_5h)
    ) - Decimal(5)


async def test_overage_is_not_offered_to_an_account_that_lost_a_dispute(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    subscription = plan(student)
    now = datetime.now(UTC)
    async with database.session() as session:
        session.add(OverageBalance(user_id=student, balance=Decimal(0), purchases_blocked_at=now))
    await drain(metering, database, subscription, "124", at=now)

    refused = await metering.reserve(subscription, action=Action.ATTACHMENT_PROCESSING, now=now)

    assert refused.refusal is Refusal.WINDOW_EXHAUSTED
    assert refused.overage_available is False


# ----------------------------------------------------------- purchased credits ---


async def test_purchased_credits_are_left_alone_while_the_windows_have_something_left(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.7's order: the windows first. What a student bought is not spent on work their
    plan still covers."""
    subscription = plan(student)
    now = datetime.now(UTC)
    answer = call(10_000, 5_000, at=now)
    await grant(metering, database, student, "200")

    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert admission.reservation is not None
    async with database.session() as session:
        await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(Recorded(call=answer),),
            at=now,
        )

    assert not admission.reservation.from_overage
    assert admission.usage.overage_credits == Decimal(200)
    assert await _purchased(metering, database, subscription, now) == Decimal(200)
    window = Decimal(str(metering.settings.credits_plus_5h))
    assert await _remaining_5h(metering, database, subscription, now) == window - credits_of(
        metering, answer
    )


async def test_purchased_credits_start_an_action_a_spent_window_would_refuse_and_pay_for_it(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.7: with a window spent, purchased credits let the action start while there are
    any, and its whole charge is then theirs. The windows are not touched."""
    subscription = plan(student)
    now = datetime.now(UTC)
    answer = call(10_000, 5_000, at=now)
    await grant(metering, database, student, "200")
    await drain(metering, database, subscription, "124", at=now)

    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert admission.reservation is not None
    async with database.session() as session:
        settlement = await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(Recorded(call=answer),),
            at=now,
        )

    assert admission.reservation.from_overage
    assert settlement is not None
    charge = credits_of(metering, answer)
    assert await _purchased(metering, database, subscription, now) == Decimal(200) - charge
    assert await _remaining_5h(metering, database, subscription, now) == Decimal(0)
    entry = await _entry(database, admission.reservation.id)
    assert entry.from_overage
    assert entry.uncovered_credits is None
    moved = (await movements_of(database, student))[f"settle:{admission.reservation.id}"]
    assert (moved.amount, moved.from_overage, moved.state) == (
        -charge,
        True,
        MovementState.APPLIED,
    )


async def test_a_charge_past_the_purchased_credits_is_recorded_and_counted_by_the_ceiling(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.7, §32.155: an action that started on what was left of the purchased credits is
    charged in full, below zero if need be. What they did not cover was Eulen's money, so the
    action's row says how much and the 31-day ceiling counts it (§32.107); nothing starts on
    them again until a purchase has covered it."""
    subscription = plan(student)
    now = datetime.now(UTC)
    answer = call(10_000, 5_000, at=now)
    rung = call(3_000, 0, at=now, purpose=ComputePurpose.EMBEDDING)
    charge, late = credits_of(metering, answer), credits_of(metering, rung)
    assert charge > Decimal(5)
    await grant(metering, database, student, "5")
    await drain(metering, database, subscription, "124", at=now)

    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert admission.reservation is not None
    assert admission.reservation.from_overage
    async with database.session() as session:
        await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(Recorded(call=answer),),
            at=now,
        )
    assert await _purchased(metering, database, subscription, now) == Decimal(5) - charge
    assert (await _entry(database, admission.reservation.id)).uncovered_credits == charge - 5

    # Work that lands after the turn is charged the same way, and adds to what is uncovered.
    await metering.record_use(reservation_id=admission.reservation.id, call=rung)
    uncovered = charge + late - 5
    assert await _purchased(metering, database, subscription, now) == -uncovered
    entry = await _entry(database, admission.reservation.id)
    assert entry.uncovered_credits == uncovered
    assert entry.charged_credits == charge + late
    async with database.session() as session:
        counted = await ledger.cost_since(session, student, since=now - CEILING_PERIOD)
    assert counted == uncovered

    refused = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    await grant(metering, database, student, "20")
    bought = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)

    assert refused.refusal is Refusal.WINDOW_EXHAUSTED
    assert refused.overage_available is True
    assert bought.reservation is not None
    assert bought.reservation.from_overage
    assert bought.usage.overage_credits == Decimal(20) - uncovered


# ------------------------------------------------------------------ settlement ---


async def test_a_turn_is_charged_exactly_what_its_calls_cost(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.6: the windows move once, by the charge, when the turn settles — one movement
    named for the action, recorded under the plan it was charged on."""
    subscription = plan(student)
    now = datetime.now(UTC)
    answer = call(10_000, 5_000, at=now)
    before = await _remaining_5h(metering, database, subscription, now)
    async with database.session() as session:
        admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
        assert admission.reservation is not None
        settlement = await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(Recorded(call=answer),),
            at=now,
        )
    after = await _remaining_5h(metering, database, subscription, now)

    expected = credits_of(metering, answer)
    assert settlement is not None
    assert settlement.charged_credits == expected
    assert before - after == expected
    lines = await _lines(database, admission.reservation.id)
    assert [line.credits for line in lines] == [expected]
    assert lines[0].attribution is Attribution.STUDENT
    assert lines[0].model_served == CHAT_MODEL
    movements = await movements_of(database, student)
    assert list(movements) == [f"settle:{admission.reservation.id}"]
    [moved] = movements.values()
    assert (moved.amount, moved.pool, moved.from_overage, moved.reservation_id, moved.state) == (
        -expected,
        Pool.GENERAL,
        False,
        admission.reservation.id,
        MovementState.APPLIED,
    )
    assert (moved.capacity_5h, moved.capacity_5d) == (
        Decimal(str(metering.settings.credits_plus_5h)),
        Decimal(str(metering.settings.credits_plus_5d)),
    )
    entry = await _entry(database, admission.reservation.id)
    assert (entry.status, entry.charged_credits) == (LedgerStatus.SETTLED, expected)


async def test_a_charge_that_has_not_landed_yet_already_stops_the_next_message(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§32.155: a charge is recorded when its action settles and reaches the live balance
    after the commit, or at the next sweep where the process died in between. Admission, and
    the balance a student is shown, count it from the moment it is recorded, so the gap is
    not one a student starts another message in."""
    subscription = plan(student)
    now = datetime.now(UTC).replace(microsecond=0)
    answer = call(10_000, 5_000, at=now)
    charge = credits_of(metering, answer)
    assert charge > Decimal(1)
    window = capacities_for(metering.settings, Tier.PLUS, Pool.GENERAL).five_hour
    await drain(metering, database, subscription, str(window - 1), at=now)
    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert admission.reservation is not None
    async with database.session() as session:
        await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(Recorded(call=answer),),
            at=now,
        )
        session.info.pop(AFTER_COMMIT, None)  # the process died before the charge landed

    refused = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert refused.refusal is Refusal.WINDOW_EXHAUSTED
    assert refused.usage.general.remaining_5h == Decimal(1) - charge

    # Landed by the sweep, it is counted once: the balance reads as it did.
    assert await metering.movements.sweep(now) == 1
    again = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert again.refusal is Refusal.WINDOW_EXHAUSTED
    assert again.usage.general.remaining_5h == Decimal(1) - charge


async def test_credits_on_their_way_to_a_balance_are_not_spent_before_they_land(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Only a charge counts from the moment it is recorded. An amount on its way to a balance
    is not there to spend until it has landed: counted early, a replay after a crash between
    the two writes would show it twice."""
    subscription = plan(student)
    now = datetime.now(UTC).replace(microsecond=0)
    window = capacities_for(metering.settings, Tier.PLUS, Pool.GENERAL).five_hour
    await drain(metering, database, subscription, str(window), at=now)
    async with database.session() as session:
        assert await metering.movements.queue(
            session,
            op_id=f"grant:{uuid.uuid4().hex}",
            user_id=student,
            pool=None,
            amount=Decimal(50),
            from_overage=True,
            at=now,
        )
        session.info.pop(AFTER_COMMIT, None)  # the process died before the credits landed

    refused = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert refused.refusal is Refusal.WINDOW_EXHAUSTED
    assert refused.usage.overage_credits == Decimal(0)

    assert await metering.movements.sweep(now) == 1
    admitted = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert admitted.reservation is not None
    assert admitted.reservation.from_overage


async def test_a_settlement_delivered_twice_charges_once(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§24.3 assumes at-least-once execution: the second delivery finds the action closed."""
    subscription = plan(student)
    now = datetime.now(UTC)
    answer = Recorded(call=call(10_000, 5_000, at=now))
    before = await _remaining_5h(metering, database, subscription, now)
    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert admission.reservation is not None
    delivered = []
    for _ in range(2):
        async with database.session() as session:
            delivered.append(
                await metering.settle(
                    session,
                    subscription,
                    reservation=admission.reservation,
                    calls=(answer,),
                    at=now,
                )
            )
    after = await _remaining_5h(metering, database, subscription, now)

    assert delivered[0] is not None
    assert delivered[1] is None
    assert before - after == credits_of(metering, answer.call)
    assert list(await movements_of(database, student)) == [f"settle:{admission.reservation.id}"]


async def test_an_action_that_cost_its_student_nothing_still_settles_with_a_movement(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Zero is a real amount: the movement is what brings the mirror level (§4.4)."""
    subscription = plan(student)
    now = datetime.now(UTC)
    before = await _remaining_5h(metering, database, subscription, now)
    admission = await metering.reserve(subscription, action=Action.ATTACHMENT_PROCESSING, now=now)
    assert admission.reservation is not None
    async with database.session() as session:
        settlement = await metering.settle(
            session, subscription, reservation=admission.reservation, at=now
        )

    assert settlement is not None
    assert settlement.charged_credits == Decimal(0)
    assert await _remaining_5h(metering, database, subscription, now) == before
    [moved] = (await movements_of(database, student)).values()
    assert (moved.op_id, moved.amount, moved.state) == (
        f"settle:{admission.reservation.id}",
        Decimal(0),
        MovementState.APPLIED,
    )


async def test_eulens_own_regeneration_is_absorbed_not_charged(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    subscription = plan(student)
    now = datetime.now(UTC)
    answer, regeneration = call(10_000, 5_000, at=now), call(10_000, 5_000, at=now)
    before = await _remaining_5h(metering, database, subscription, now)
    async with database.session() as session:
        admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
        assert admission.reservation is not None
        settlement = await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(
                Recorded(call=answer),
                Recorded(
                    call=regeneration,
                    attribution=Attribution.PLATFORM,
                    cause=AbsorbedCause.CITATION_REGENERATION,
                ),
            ),
            at=now,
        )
    after = await _remaining_5h(metering, database, subscription, now)

    assert settlement is not None
    assert before - after == credits_of(metering, answer)
    assert settlement.absorbed_usd > 0


async def test_an_embedding_nobody_answered_is_eulens_and_a_stopped_stream_the_students(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§32.110: an attempt that may have been billed is on the ledger at its bound, and the
    student is never charged for it. A stream they stopped is estimated too, and is theirs."""
    subscription = plan(student)
    now = datetime.now(UTC)
    answered = call(3_000, 0, at=now, purpose=ComputePurpose.EMBEDDING)
    lost = replace(call(4_000, 0, at=now, purpose=ComputePurpose.EMBEDDING), estimated=True)
    stopped = replace(call(5_000, 700, at=now), estimated=True)
    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert admission.reservation is not None
    async with database.session() as session:
        settlement = await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=[Recorded(call=made) for made in (answered, lost, stopped)],
            at=now,
        )

    theirs = {made.step_key: credits_of(metering, made) for made in (answered, stopped)}
    assert settlement is not None
    assert settlement.charged_credits == sum(theirs.values())
    lines = {line.step_key: line for line in await _lines(database, admission.reservation.id)}
    assert {
        key: line.credits for key, line in lines.items() if line.attribution is Attribution.STUDENT
    } == theirs
    absorbed = lines[lost.step_key]
    assert absorbed.cause is AbsorbedCause.FAILED_ACTION
    assert absorbed.credits == credits_of(metering, lost)


# ------------------------------------------------------------- post-turn work ---


async def test_a_turns_post_turn_work_is_charged_to_it_as_it_lands(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§11.3: the memory judge and the title are the student's work whenever they land, so
    each delivery is charged exactly and at once, under a name made of its own calls, and
    added to what the turn was charged. A delivery that arrives twice is charged once."""
    subscription = await stored_plan(database, student)
    now = datetime.now(UTC)
    answer = call(10_000, 5_000, at=now)
    judge = call(2_000, 500, at=now, purpose=Purpose.MEMORY_LIFECYCLE)
    before = await _remaining_5h(metering, database, subscription, now)
    async with database.session() as session:
        admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
        assert admission.reservation is not None
        await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(Recorded(call=answer),),
            at=now,
        )
    turn = admission.reservation.id
    for _ in range(2):
        await metering.charge_post_turn(reservation_id=turn, calls=(Recorded(call=judge),), at=now)
    after = await _remaining_5h(metering, database, subscription, now)

    charge, post_turn = credits_of(metering, answer), credits_of(metering, judge)
    assert before - after == charge + post_turn
    assert (await _entry(database, turn)).charged_credits == charge + post_turn
    [line] = [line for line in await _lines(database, turn) if line.post_turn]
    assert line.purpose == Purpose.MEMORY_LIFECYCLE.value
    delivery = metering.price_calls(admission.reservation, [Recorded(call=judge)], post_turn=True)
    late = f"late:{turn}:{steps_digest(delivery)}"
    movements = await movements_of(database, student)
    assert {name: moved.amount for name, moved in movements.items()} == {
        f"settle:{turn}": -charge,
        late: -post_turn,
    }
    assert movements[late].reservation_id == turn
    assert movements[late].state is MovementState.APPLIED


async def test_post_turn_work_eulen_discarded_is_recorded_and_not_charged(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    subscription = await stored_plan(database, student)
    now = datetime.now(UTC)
    discarded = call(2_000, 500, at=now, purpose=Purpose.MEMORY_LIFECYCLE)
    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert admission.reservation is not None
    async with database.session() as session:
        await metering.settle(session, subscription, reservation=admission.reservation, at=now)
    await metering.charge_post_turn(
        reservation_id=admission.reservation.id,
        calls=(
            Recorded(
                call=discarded,
                attribution=Attribution.PLATFORM,
                cause=AbsorbedCause.STRUCTURED_RETRY,
            ),
        ),
        at=now,
    )

    [line] = await _lines(database, admission.reservation.id)
    assert (line.attribution, line.post_turn) == (Attribution.PLATFORM, True)
    assert (await _entry(database, admission.reservation.id)).charged_credits == Decimal(0)
    assert list(await movements_of(database, student)) == [f"settle:{admission.reservation.id}"]


async def test_post_turn_work_is_marked_whatever_its_purpose_says(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§11.3: that a call was made after its turn answered is recorded on the line, not
    inferred from its purpose.

    The memory judge and the title could be recognised by purpose. The memory embedding
    cannot: it is embedded under `ComputePurpose.EMBEDDING`, the purpose an upload's chunks
    carry inside their own turn. A purpose-based reading counted the embedding into the turn
    and out of its post-turn work, which measured both figures wrong in the same direction.
    """
    subscription = await stored_plan(database, student)
    now = datetime.now(UTC)
    answer = call(10_000, 5_000, at=now)
    embedding = call(120, 0, at=now, purpose=ComputePurpose.EMBEDDING)
    async with database.session() as session:
        admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
        assert admission.reservation is not None
        await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(Recorded(call=answer),),
            at=now,
        )
    await metering.charge_post_turn(
        reservation_id=admission.reservation.id, calls=(Recorded(call=embedding),), at=now
    )

    lines = await _lines(database, admission.reservation.id)
    assert {line.purpose: line.post_turn for line in lines} == {
        Purpose.CHAT.value: False,
        ComputePurpose.EMBEDDING.value: True,
    }


# --------------------------------------------------------------------- release ---


async def test_a_failed_operation_never_leaves_a_student_charged(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§29.2's non-optional test: nothing was taken for the action, a release takes nothing
    either, and what the failed action had already cost is recorded as Eulen's — in the
    register, not lost from it."""
    subscription = plan(student)
    now = datetime.now(UTC)
    before = await _remaining_5h(metering, database, subscription, now)
    async with database.session() as session:
        admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
        assert admission.reservation is not None
        await metering.release(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(Recorded(call=call(10_000, 5_000, at=now)),),
            at=now,
        )
        await metering.release(session, subscription, reservation=admission.reservation, at=now)
    after = await _remaining_5h(metering, database, subscription, now)

    assert after == before
    assert await movements_of(database, student) == {}
    entry = await _entry(database, admission.reservation.id)
    assert entry.status is LedgerStatus.RELEASED
    assert entry.charged_credits == Decimal(0)
    assert entry.absorbed_usd is not None
    assert entry.absorbed_usd > 0
    [line] = await _lines(database, admission.reservation.id)
    assert line.attribution is Attribution.PLATFORM
    assert line.cause is AbsorbedCause.FAILED_ACTION


async def test_a_settled_action_cannot_then_be_released(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    subscription = plan(student)
    now = datetime.now(UTC)
    answer = call(1_000, 500, at=now)
    before = await _remaining_5h(metering, database, subscription, now)
    async with database.session() as session:
        admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
        assert admission.reservation is not None
        await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(Recorded(call=answer),),
            at=now,
        )
        await metering.release(session, subscription, reservation=admission.reservation, at=now)
    after = await _remaining_5h(metering, database, subscription, now)

    entry = await _entry(database, admission.reservation.id)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == credits_of(metering, answer)
    assert before - after == credits_of(metering, answer)


async def test_work_reported_after_a_release_is_eulens(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A settlement arriving after the stranded sweep released its action does not charge a
    student for an action that came to nothing."""
    subscription = plan(student)
    now = datetime.now(UTC)
    before = await _remaining_5h(metering, database, subscription, now)
    async with database.session() as session:
        admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
        assert admission.reservation is not None
        await metering.release(session, subscription, reservation=admission.reservation, at=now)
        late = await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(Recorded(call=call(1_000, 500, at=now)),),
            at=now,
        )
    after = await _remaining_5h(metering, database, subscription, now)

    assert late is None
    assert after == before
    assert await movements_of(database, student) == {}
    [line] = await _lines(database, admission.reservation.id)
    assert line.attribution is Attribution.PLATFORM


async def test_a_stranded_action_is_released_after_its_lease(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """§18.5: an action a dead process left open stops counting as running, and is closed
    with nothing charged. It had cleared no call, so there is nothing it can have cost."""
    subscription = plan(student)
    now = datetime.now(UTC)
    admission = await metering.reserve(subscription, action=Action.ATTACHMENT_PROCESSING, now=now)
    assert admission.reservation is not None
    too_soon = await metering.release_stranded(datetime.now(UTC))
    lease = timedelta(seconds=api_settings.metering_concurrency_lease_seconds + 60)
    released = await metering.release_stranded(datetime.now(UTC) + lease)
    again = await metering.release_stranded(datetime.now(UTC) + lease)

    assert (too_soon, released, again) == (0, 1, 0)
    entry = await _entry(database, admission.reservation.id)
    assert entry.status is LedgerStatus.RELEASED
    assert entry.charged_credits == Decimal(0)
    assert entry.unaccounted_credits is None
    assert await _lines(database, admission.reservation.id) == []
    assert await movements_of(database, student) == {}


async def test_what_reports_after_a_sweep_comes_out_of_the_bound_the_sweep_recorded(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """A swept action carries what its call in flight may have cost (§24.3.1). Where the work
    was not dead after all and reports in, what it cost is *measured* and leaves the bound,
    because the two together would count it twice. The rest stays: the call may have been
    billed for more than was reported. The student is charged nothing either way.
    """
    subscription = plan(student)
    now = datetime.now(UTC)
    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert admission.reservation is not None
    clearance = await metering.open_call(
        subscription,
        reservation_id=admission.reservation.id,
        bound=Decimal(40),
        absorbed=False,
        now=now,
    )
    assert clearance.exposure is not None
    lease = timedelta(seconds=api_settings.metering_concurrency_lease_seconds + 60)
    assert await metering.release_stranded(datetime.now(UTC) + lease) == 1
    swept = await _entry(database, admission.reservation.id)
    assert swept.unaccounted_credits == Decimal(40)

    late = call(1_000, 500, at=now)
    async with database.session() as session:
        assert (
            await metering.settle(
                session,
                subscription,
                reservation=admission.reservation,
                calls=(Recorded(call=late),),
                at=now,
                resolved=(clearance.exposure,),
            )
            is None
        )

    [line] = await _lines(database, admission.reservation.id)
    assert line.attribution is Attribution.PLATFORM
    assert line.cause is AbsorbedCause.FAILED_ACTION
    reported = await _entry(database, admission.reservation.id)
    assert reported.unaccounted_credits == Decimal(40) - line.credits
    assert reported.charged_credits == Decimal(0)
    assert await movements_of(database, student) == {}


# ------------------------------------------------------------- late-landing uses ---


async def test_a_rung_call_on_an_open_action_is_charged_at_settlement(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    subscription = plan(student)
    now = datetime.now(UTC)
    rung = call(3_000, 0, at=now, purpose=ComputePurpose.EMBEDDING)
    before = await _remaining_5h(metering, database, subscription, now)
    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert admission.reservation is not None
    await metering.record_use(reservation_id=admission.reservation.id, call=rung)
    while_open = await _remaining_5h(metering, database, subscription, now)
    async with database.session() as session:
        settlement = await metering.settle(
            session, subscription, reservation=admission.reservation, at=now
        )

    assert while_open == before
    assert settlement is not None
    assert settlement.charged_credits == credits_of(metering, rung)
    assert before - await _remaining_5h(metering, database, subscription, now) == credits_of(
        metering, rung
    )


async def test_a_rung_call_after_settlement_is_charged_at_once(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    subscription = await stored_plan(database, student)
    now = datetime.now(UTC)
    rung = call(3_000, 0, at=now, purpose=ComputePurpose.EMBEDDING)
    async with database.session() as session:
        admission = await metering.reserve(
            subscription, action=Action.ATTACHMENT_PROCESSING, now=now
        )
        assert admission.reservation is not None
        await metering.settle(session, subscription, reservation=admission.reservation, at=now)
    before = await _remaining_5h(metering, database, subscription, now)
    await metering.record_use(reservation_id=admission.reservation.id, call=rung)
    await metering.record_use(reservation_id=admission.reservation.id, call=rung)
    after = await _remaining_5h(metering, database, subscription, now)

    # Delivered twice, charged once.
    assert before - after == credits_of(metering, rung)
    assert (await _entry(database, admission.reservation.id)).charged_credits == credits_of(
        metering, rung
    )


@pytest.mark.parametrize("closing", ["settle", "release"])
async def test_work_written_as_it_is_bought_is_closed_with_its_action(
    metering: CreditService, database: Database, student: uuid.UUID, closing: str
) -> None:
    """§18.6, §18.9: a file's pages, its audio and its embedding are on the ledger before the
    job that bought them ends, so whoever ends it charges for them, or absorbs them, without
    having to know of them."""
    subscription = plan(student)
    now = datetime.now(UTC)
    embedding = call(3_000, 0, at=now, purpose=ComputePurpose.EMBEDDING)
    pages = VendorUse(
        vendor=Vendor.AZURE_DOCUMENT_INTELLIGENCE,
        units=3,
        purpose=Purpose.CHAT,
        occurred_at=now,
        step_key="pages",
    )
    audio = AudioUse(
        model="openai/whisper-large-v3-turbo", seconds=600, occurred_at=now, step_key="audio"
    )
    cost = (
        credits_of(metering, embedding)
        + metering.vendor_credits(pages.vendor, pages.units, now)
        + charge_credits(
            metering.meter.model_price(audio.model, now).cost_usd_for_audio(audio.seconds)
        )
    )
    before = await _remaining_5h(metering, database, subscription, now)
    admission = await metering.reserve(subscription, action=Action.ATTACHMENT_PROCESSING, now=now)
    assert admission.reservation is not None
    await metering.record_work(
        admission.reservation.id,
        calls=[Recorded(call=embedding)],
        vendor=[pages],
        audio=[audio],
        at=now,
    )
    async with database.session() as session:
        close = metering.settle if closing == "settle" else metering.release
        await close(session, subscription, reservation=admission.reservation, at=now)
    after = await _remaining_5h(metering, database, subscription, now)

    lines = await _lines(database, admission.reservation.id)
    assert sum(line.credits for line in lines) == cost
    assert before - after == (cost if closing == "settle" else 0)
    assert {(line.attribution, line.cause) for line in lines} == {
        (Attribution.STUDENT, None)
        if closing == "settle"
        else (Attribution.PLATFORM, AbsorbedCause.FAILED_ACTION)
    }


async def test_work_bought_again_by_a_later_attempt_is_the_students_once(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.9: they needed it once. What buying it a second time cost is Eulen's."""
    subscription = plan(student)
    now = datetime.now(UTC)
    first = call(3_000, 0, at=now, purpose=ComputePurpose.EMBEDDING)
    second = replace(first, input_tokens=5_000)
    admission = await metering.reserve(subscription, action=Action.ATTACHMENT_PROCESSING, now=now)
    assert admission.reservation is not None
    for bought in (first, second):
        await metering.record_work(admission.reservation.id, calls=[Recorded(call=bought)], at=now)
    async with database.session() as session:
        settlement = await metering.settle(
            session, subscription, reservation=admission.reservation, at=now
        )

    assert settlement is not None
    assert settlement.charged_credits == credits_of(metering, first)
    lines = await _lines(database, admission.reservation.id)
    assert {(line.attribution, line.cause, line.credits) for line in lines} == {
        (Attribution.STUDENT, None, credits_of(metering, first)),
        (Attribution.PLATFORM, AbsorbedCause.FAILED_ACTION, credits_of(metering, second)),
    }


async def test_a_page_whose_reading_was_lost_is_never_the_students(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.9: it was billed, and it has to be bought again."""
    subscription = plan(student)
    now = datetime.now(UTC)
    read = VendorUse(
        vendor=Vendor.AZURE_DOCUMENT_INTELLIGENCE,
        units=5,
        purpose=Purpose.CHAT,
        occurred_at=now,
        step_key="reading",
    )
    lost = replace(read, units=3, step_key="stopped", lost=True)
    admission = await metering.reserve(subscription, action=Action.ATTACHMENT_PROCESSING, now=now)
    assert admission.reservation is not None
    for bought in (lost, read):
        await metering.record_work(admission.reservation.id, vendor=[bought], at=now)
    async with database.session() as session:
        settlement = await metering.settle(
            session, subscription, reservation=admission.reservation, at=now
        )

    assert settlement is not None
    assert settlement.charged_credits == metering.vendor_credits(read.vendor, 5, now)
    lines = await _lines(database, admission.reservation.id)
    assert {(line.attribution, line.cause, line.units) for line in lines} == {
        (Attribution.STUDENT, None, 5),
        (Attribution.PLATFORM, AbsorbedCause.FAILED_ACTION, 3),
    }


# ------------------------------------- what a release before §32.155 still holds ---


@pytest.mark.parametrize("closing", ["settle", "release"])
async def test_an_action_admitted_before_the_change_gets_its_hold_back_as_it_closes(
    metering: CreditService, database: Database, student: uuid.UUID, closing: str
) -> None:
    """An action the release before admitted took its hold before its work. Closed by this
    one before the sweep reaches it, it hands that hold back itself, once: its settlement
    takes the whole charge as every settlement now does, and a closed row would read like
    one the older release had already refunded."""
    subscription = await stored_plan(database, student)
    now = datetime.now(UTC)
    answer = call(10_000, 5_000, at=now)
    window = Decimal(str(metering.settings.credits_plus_5h))
    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert admission.reservation is not None
    action = admission.reservation.id
    await held_before(database, action, held_credits=Decimal(20))
    await drain(metering, database, subscription, "20", at=now)
    assert await _remaining_5h(metering, database, subscription, now) == window - 20

    for _ in range(2):  # the closing delivered twice
        async with database.session() as session:
            close = metering.settle if closing == "settle" else metering.release
            await close(
                session,
                subscription,
                reservation=admission.reservation,
                calls=(Recorded(call=answer),),
                at=now,
            )
    swept = await metering.return_legacy_holds(now)

    charged = credits_of(metering, answer) if closing == "settle" else Decimal(0)
    assert await _remaining_5h(metering, database, subscription, now) == window - charged
    assert swept == 0
    assert (await _entry(database, action)).held_credits == Decimal(0)
    # A returned hold is named for its action and for the one time it was returned.
    [returned] = [
        moved
        for name, moved in (await movements_of(database, student)).items()
        if name.startswith(f"legacy:hold:{action}:")
    ]
    assert (returned.amount, returned.pool, returned.from_overage, returned.state) == (
        Decimal(20),
        Pool.GENERAL,
        False,
        MovementState.APPLIED,
    )


async def test_the_sweep_returns_an_older_hold_and_an_older_retention_once_each(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """What was under way as §32.155 deployed: an open action with its hold, and a settled
    turn with the post-turn retention it had not used. Each goes back to the ledger it was
    taken from, once; a hold taken from purchased credits goes back to them."""
    subscription = await stored_plan(database, student)
    now = datetime.now(UTC)
    window = Decimal(str(metering.settings.credits_plus_5h))
    await grant(metering, database, student, "100")
    open_action = await metering.reserve(subscription, action=Action.ATTACHMENT_PROCESSING, now=now)
    bought = await metering.reserve(subscription, action=Action.ATTACHMENT_PROCESSING, now=now)
    turn = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert open_action.reservation is not None
    assert bought.reservation is not None
    assert turn.reservation is not None
    async with database.session() as session:
        await metering.settle(session, subscription, reservation=turn.reservation, at=now)
    await held_before(database, open_action.reservation.id, held_credits=Decimal(20))
    await held_before(database, bought.reservation.id, held_credits=Decimal(30), from_overage=True)
    await held_before(
        database,
        turn.reservation.id,
        retained_credits=Decimal(5),
        retention_charged_credits=Decimal("1.5"),
    )
    # What the older release had taken for them: 20 and 3.5 from the windows, 30 purchased.
    await drain(metering, database, subscription, "23.5", at=now)
    await grant(metering, database, student, "-30")

    first = await metering.return_legacy_holds(now)
    second = await metering.return_legacy_holds(now)

    assert (first, second) == (3, 0)
    assert await _remaining_5h(metering, database, subscription, now) == window
    assert await _purchased(metering, database, subscription, now) == Decimal(100)
    movements = await movements_of(database, student)
    assert {
        # A hold's return carries a name of its own after its action's; a retention's does not.
        name.rpartition(":")[0] if name.startswith("legacy:hold:") else name: (
            moved.amount,
            moved.from_overage,
        )
        for name, moved in movements.items()
        if name.startswith("legacy:")
    } == {
        f"legacy:hold:{open_action.reservation.id}": (Decimal(20), False),
        f"legacy:hold:{bought.reservation.id}": (Decimal(30), True),
        f"legacy:retention:{turn.reservation.id}": (Decimal("3.5"), False),
    }
    # The actions themselves stay open, and close as any other does.
    assert (await _entry(database, open_action.reservation.id)).status is LedgerStatus.RESERVED
    assert (await _entry(database, turn.reservation.id)).retention_closed_at == now


# ------------------------------------------------------------ platform-borne cost ---


@pytest.mark.parametrize("reranking", [False, True])
async def test_a_platform_call_touches_no_bucket_and_no_ledger_row(
    metering: CreditService, database: Database, student: uuid.UUID, reranking: bool
) -> None:
    subscription = plan(student)
    now = datetime.now(UTC)
    before = await _remaining_5h(metering, database, subscription, now)
    measured = (
        ModelCall(
            purpose=ComputePurpose.RERANKING,
            model_requested="cohere/rerank-5-fast",
            occurred_at=now,
            input_tokens=217,
        )
        if reranking
        else call(5_000, 5_000, at=now)
    )
    await metering.record_platform_call(purpose=measured.purpose, call=measured, at=now)

    assert await _remaining_5h(metering, database, subscription, now) == before
    async with database.session() as session:
        rows = (await session.execute(select(CreditLedgerEntry))).scalars().all()
    assert rows == []


async def test_eulen_absorbs_failures_only_up_to_its_budget(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """§18.9: the absorbed budget is a fixed share of the 5-day window, less what Eulen has
    already absorbed for this student in the trailing five days."""
    subscription = plan(student)
    now = datetime.now(UTC)
    budget = absorbed_budget_credits(api_settings, Tier.PLUS)
    failed = call(10_000, 5_000, at=now)
    async with database.session() as session:
        assert await metering.absorbed_remaining(session, subscription, now) == budget
        admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
        assert admission.reservation is not None
        await metering.release(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(Recorded(call=failed),),
            at=now,
        )
    async with database.session() as session:
        remaining = await metering.absorbed_remaining(session, subscription, now)

    assert remaining == budget - credits_of(metering, failed)
