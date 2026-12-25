"""Admission, exact settlement, release and the work that lands late (§18.5, §18.6,
§18.8, §18.9, §29.2).

**§29.2 lists the reservation-release test as one that is not optional.** Its property is
the one a student would notice going wrong: a failed or cancelled operation must never leave
them charged for work that did not happen.

Every figure below is priced from the catalog at the instant it is taken, so no test states
a price as a literal: a call's credits are computed from the catalogued model price, and a
hold from the shipped calibration. What the tests pin is the arithmetic between them — a
bucket moves by exactly what the action cost, whatever it held.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx2
import pytest
from sqlalchemy import select

from config.base import AppSettings
from eulen.accounts import credits as credits_module
from eulen.accounts import ledger
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.cost_ceiling import absorbed_budget_credits
from eulen.accounts.credits import (
    AudioUse,
    CreditService,
    Recorded,
    Refusal,
    VendorUse,
    refusal_error,
)
from eulen.accounts.errors import ErrorCode
from eulen.accounts.events.tinybird import CostLedgerStream
from eulen.accounts.ledger import CallPurpose, ComputePurpose, ModelCall, Purpose
from eulen.accounts.metering import (
    AbsorbedCause,
    Action,
    Attribution,
    BalanceMovement,
    CreditLedgerEntry,
    LedgerLine,
    LedgerStatus,
    OverageBalance,
    Pool,
    Window,
)
from eulen.accounts.models import User
from eulen.accounts.pricing.catalog import CATALOG_PATH, ModelKey, PriceCatalog
from eulen.accounts.pricing.catalog import parse as parse_catalog
from eulen.accounts.pricing.holds import calibration_for, serving_configuration
from eulen.accounts.pricing.readiness import UnpricedConfigurationError
from eulen.accounts.pricing.units import charge_credits
from eulen.accounts.pricing.vendors import Vendor
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from tests.conftest import until_waiting_on_a_lock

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
    """§18.5 holds such a model at its hard bounds rather than refusing it, so the process
    starts — and the one place anyone can learn that every student is now held tens of times
    a measured turn is this line: a hold at its hard bound never overruns."""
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
    tokens it sends has moved, so the holds predict a turn this process does not send. There
    is no inventory of a deployed environment's variables, so the deployment reports the
    difference itself — still serving, and named, rather than assumed correct."""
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


# ------------------------------------------------------------------- admission ---


async def test_a_message_holds_its_dials_calibrated_hold(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.5: a turn holds the 97th percentile of the measured turns at its level, at the
    catalogued price now, and the bucket is debited by that hold before the work starts."""
    subscription = plan(student)
    now = datetime.now(UTC)
    before = await _remaining_5h(metering, database, subscription, now)
    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    after = await _remaining_5h(metering, database, subscription, now)

    expected = metering.turn_hold(metering.settings.inference_default_reasoning_level, now)
    assert admission.reservation is not None
    assert admission.reservation.credits == expected
    assert expected == expected.to_integral_value() and expected > 0
    assert before - after == expected
    entry = await _entry(database, admission.reservation.id)
    assert entry.credit_usd == Decimal("0.001")


async def test_every_other_action_states_its_own_hold(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    with pytest.raises(ValueError, match="states its hold"):
        await metering.reserve(
            plan(student), action=Action.ATTACHMENT_PROCESSING, now=datetime.now(UTC)
        )
    with pytest.raises(ValueError, match="positive"):
        await metering.reserve(
            plan(student),
            action=Action.ATTACHMENT_PROCESSING,
            now=datetime.now(UTC),
            hold=Decimal(0),
        )


async def test_an_idle_account_is_not_entitled_to_deep_research_and_spends_nothing(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.8 and §26.3: a tier gate and a usage block are different facts, and the gate is
    checked first, so the refusal costs nothing."""
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    before = await _remaining_5h(metering, database, subscription, now)
    admission = await metering.reserve(
        subscription,
        action=Action.DEEP_RESEARCH,
        now=now,
        hold=Decimal(10),
    )

    assert admission.refusal is Refusal.NOT_ENTITLED
    assert admission.reset_at is None
    assert admission.binding_window is None
    assert await _remaining_5h(metering, database, subscription, now) == before


async def test_council_is_max_only(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    for tier in (Tier.IDLE, Tier.PLUS):
        refused = await metering.reserve(
            plan(student, tier),
            action=Action.COUNCIL_DELIBERATION,
            now=now,
            hold=Decimal(10),
        )
        assert refused.refusal is Refusal.NOT_ENTITLED
    allowed = await metering.reserve(
        plan(student, Tier.MAX),
        action=Action.COUNCIL_DELIBERATION,
        now=now,
        hold=Decimal(10),
    )
    assert allowed.reservation is not None


async def test_an_exhausted_window_says_which_one_when_and_what_was_needed(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.8's third obligation: a hard block carries the window that bound, the reset
    instant, what the action needed, and whether overage is on offer."""
    subscription = plan(student, Tier.PLUS)
    now = datetime.now(UTC)
    hold = Decimal(str(metering.settings.credits_plus_5h)) / 2
    for _ in range(2):
        admitted = await metering.reserve(
            subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=hold
        )
        assert admitted.reservation is not None
    blocked = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=hold
    )

    assert blocked.refusal is Refusal.WINDOW_EXHAUSTED
    assert blocked.binding_window is Window.FIVE_HOURS
    assert blocked.reset_at is not None and blocked.reset_at > now
    assert blocked.overage_available is True
    error = refusal_error(blocked)
    assert error.details is not None
    assert error.details["needed_credits"] == str(hold)


async def test_an_action_larger_than_the_window_is_not_reported_as_exhaustion(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """No refill ever makes a hold larger than the whole window affordable: its own refusal,
    with no reset instant, and nothing spent."""
    subscription = plan(student, Tier.PLUS)
    now = datetime.now(UTC)
    before = await _remaining_5h(metering, database, subscription, now)
    refused = await metering.reserve(
        subscription,
        action=Action.DEEP_RESEARCH,
        now=now,
        hold=Decimal(10_000),
    )

    assert refused.refusal is Refusal.EXCEEDS_WINDOW
    assert refused.reset_at is None
    assert await _remaining_5h(metering, database, subscription, now) == before
    error = refusal_error(refused)
    assert error.code is ErrorCode.EXCEEDS_WINDOW
    assert "reset_at" not in (error.details or {})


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
    """§18.5: only so many holds are open at once, uploads by a limit of their own, so an
    overrun can take a balance only so far below zero."""
    subscription = plan(student)
    now = datetime.now(UTC)
    held = []
    for _ in range(getattr(api_settings, setting)):
        admission = await metering.reserve(subscription, action=action, now=now, hold=Decimal(1))
        assert admission.reservation is not None
        held.append(admission.reservation)
    refused = await metering.reserve(subscription, action=action, now=now, hold=Decimal(1))
    # The closing of one action is its own committed transaction, as it is in production:
    # the admission counts what is in flight in the database, not in a caller's transaction.
    async with database.session() as session:
        await metering.release(session, subscription, reservation=held[0], at=now)
    allowed = await metering.reserve(subscription, action=action, now=now, hold=Decimal(1))

    assert refused.refusal is Refusal.TOO_MANY_ACTIONS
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
        await metering.reserve(
            subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(1)
        )
        for _ in range(api_settings.metering_max_concurrent_uploads - 1)
    ]
    others = [
        await metering.reserve(
            subscription, action=Action.LIBRARY_INDEXING, now=now, hold=Decimal(1)
        )
        for _ in range(api_settings.metering_max_concurrent_actions - 1)
    ]
    message = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    upload = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(1)
    )

    assert all(admission.reservation is not None for admission in (*uploads, *others))
    assert message.reservation is not None
    assert upload.reservation is not None


async def test_an_admission_reports_both_budgets(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """§18.8, §18.2: both pools on every response, never one combined figure."""
    admission = await metering.reserve(
        plan(student),
        action=Action.WEB_SEARCH_CALL,
        now=datetime.now(UTC),
        hold=Decimal(5),
    )

    assert admission.usage.general.remaining_5h == Decimal(str(api_settings.credits_plus_5h))
    assert admission.usage.web_search.remaining_5h == Decimal(
        str(api_settings.web_search_credits_plus_5h)
    ) - Decimal(5)


async def test_overage_is_not_offered_to_an_account_that_lost_a_dispute(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    async with database.session() as session:
        session.add(
            OverageBalance(
                user_id=student, balance=Decimal(0), purchases_blocked_at=datetime.now(UTC)
            )
        )
    refused = await metering.reserve(
        plan(student, Tier.IDLE),
        action=Action.ATTACHMENT_PROCESSING,
        now=datetime.now(UTC),
        hold=Decimal(metering.settings.credits_idle_5h + 1),
    )
    assert refused.refusal is Refusal.EXCEEDS_WINDOW
    assert refused.overage_available is False


# ------------------------------------------------------------------ settlement ---


async def test_a_turn_is_charged_exactly_what_its_calls_cost(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.6: the bucket moves by the charge, not the hold — the unused hold comes back."""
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


async def test_a_turn_that_cost_more_than_it_held_is_charged_the_difference(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.6: users bear the cost of their own actions — an overrun is debited, not
    absorbed, and recorded so the hold's sizing is monitored (§25.3)."""
    subscription = plan(student)
    now = datetime.now(UTC)
    answer = call(60_000, 30_000, at=now)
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
    assert expected > admission.reservation.credits
    assert settlement is not None
    assert settlement.overrun_credits == expected - admission.reservation.credits
    assert before - after == expected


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


async def test_a_turns_retention_pays_for_its_post_turn_work_and_the_rest_returns(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§11.3: the memory judge and title are charged to the turn exactly, against what it
    kept back; what they did not use is returned once the retention ages out.

    Idle, because the sweep that closes a retention resolves the student's plan from the
    database, where this student has none."""
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    answer = call(10_000, 5_000, at=now)
    judge = call(2_000, 500, at=now, purpose=Purpose.MEMORY_LIFECYCLE)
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
            retain_level="high",
        )
    assert settlement is not None and settlement.retained_credits > 0
    await metering.charge_post_turn(
        reservation_id=admission.reservation.id, calls=(Recorded(call=judge),), at=now
    )
    while_open = await _remaining_5h(metering, database, subscription, now)
    too_soon = await metering.close_retentions(now)
    closed = await metering.close_retentions(now + timedelta(hours=1))
    again = await metering.close_retentions(now + timedelta(hours=1))

    charge = credits_of(metering, answer)
    post_turn = credits_of(metering, judge)
    # The judge fitted inside the retention, so it moved nothing on its own.
    assert before - while_open == charge + settlement.retained_credits
    assert (too_soon, closed, again) == (0, 1, 0)
    entry = await _entry(database, admission.reservation.id)
    assert entry.retention_charged_credits == post_turn
    assert entry.charged_credits == charge + post_turn
    assert entry.retention_closed_at is not None


async def test_a_retention_is_closed_after_the_charge_it_met_on_the_way(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A memory judge that is being charged as the sweep reaches its turn is paid for: what the
    sweep returns is what the retention holds once that charge has committed."""
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert admission.reservation is not None
    turn = admission.reservation.id
    async with database.session() as session:
        settlement = await metering.settle(
            session, subscription, reservation=admission.reservation, at=now, retain_level="high"
        )
    assert settlement is not None

    async with database.session() as charging:
        await ledger.charge_retention(charging, reservation_id=turn, amount=Decimal(1))
        closing = asyncio.create_task(metering.close_retentions(now + timedelta(hours=1)))
        await until_waiting_on_a_lock(database)
    assert await closing == 1

    async with database.session() as session:
        returned = await session.scalar(
            select(BalanceMovement.amount).where(BalanceMovement.op_id == f"close:{turn}")
        )
    assert returned == settlement.retained_credits - 1


async def test_post_turn_work_is_marked_whatever_its_purpose_says(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§11.3: what a retention pays for is recorded on the line, not inferred from its purpose.

    The memory judge and the title could be recognised by purpose. The memory embedding
    cannot: it is embedded under `ComputePurpose.EMBEDDING`, the purpose an upload's chunks
    carry inside their own turn. A purpose-based reading counted the embedding into the turn
    and out of the retention, which measured both figures wrong in the same direction — and
    left the retention sized below the work it exists to cover.
    """
    subscription = plan(student)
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
            retain_level="high",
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
    """§29.2's non-optional test: a release returns the whole hold, and what the failed
    action had already cost is recorded as Eulen's — in the register, not lost from it."""
    subscription = plan(student)
    now = datetime.now(UTC)
    before = await _remaining_5h(metering, database, subscription, now)
    async with database.session() as session:
        admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
        assert admission.reservation is not None
        returned = await metering.release(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(Recorded(call=call(10_000, 5_000, at=now)),),
            at=now,
        )
        again = await metering.release(
            session, subscription, reservation=admission.reservation, at=now
        )
    after = await _remaining_5h(metering, database, subscription, now)

    assert returned == admission.reservation.credits
    assert again == 0
    assert after == before
    entry = await _entry(database, admission.reservation.id)
    assert entry.status is LedgerStatus.RELEASED
    [line] = await _lines(database, admission.reservation.id)
    assert line.attribution is Attribution.PLATFORM
    assert line.cause is AbsorbedCause.FAILED_ACTION


async def test_a_settled_action_cannot_then_be_released(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    subscription = plan(student)
    now = datetime.now(UTC)
    async with database.session() as session:
        admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
        assert admission.reservation is not None
        await metering.settle(
            session,
            subscription,
            reservation=admission.reservation,
            calls=(Recorded(call=call(1_000, 500, at=now)),),
            at=now,
        )
        returned = await metering.release(
            session, subscription, reservation=admission.reservation, at=now
        )

    assert returned == 0
    assert (await _entry(database, admission.reservation.id)).status is LedgerStatus.SETTLED


async def test_work_reported_after_a_release_is_eulens(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A settlement arriving after the stranded-hold sweep released its action does not
    charge a student for an action they were refunded."""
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
    [line] = await _lines(database, admission.reservation.id)
    assert line.attribution is Attribution.PLATFORM


async def test_a_stranded_hold_is_released_after_its_lease(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    admission = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(7)
    )
    assert admission.reservation is not None
    too_soon = await metering.release_stranded(datetime.now(UTC))
    lease = timedelta(seconds=api_settings.metering_concurrency_lease_seconds + 60)
    released = await metering.release_stranded(datetime.now(UTC) + lease)
    again = await metering.release_stranded(datetime.now(UTC) + lease)

    assert (too_soon, released, again) == (0, 1, 0)
    entry = await _entry(database, admission.reservation.id)
    assert entry.status is LedgerStatus.RELEASED
    assert entry.charged_credits == Decimal(0)
    # **The one thing a hard kill leaves behind, and it is durable.** The process that took this
    # hold died mid-action, so a call it made could never report — the provider may have billed
    # for one and no line can say so. The hold itself was written before any work started, which
    # is why the row can carry the bound now: what it may have spent, on the row, where the
    # ledger would otherwise have read `absorbed_usd = 0` and claimed a cost of nothing.
    assert entry.unaccounted_credits == admission.reservation.credits
    assert await _lines(database, admission.reservation.id) == []


async def test_what_reports_after_a_swept_hold_comes_out_of_its_unaccounted_bound(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """A swept hold carries what its action may have cost (§24.3.1). Where the work was not dead
    after all and reports in, what it cost is *measured* and leaves the bound, because the two
    together would count it twice. The rest stays: another of its calls may have been billed. The
    student's charge stays at zero, because their refund never depended on any of this.
    """
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert admission.reservation is not None
    lease = timedelta(seconds=api_settings.metering_concurrency_lease_seconds + 60)
    assert await metering.release_stranded(datetime.now(UTC) + lease) == 1
    swept = await _entry(database, admission.reservation.id)
    assert swept.unaccounted_credits == admission.reservation.credits

    late = call(1_000, 500, at=now)
    async with database.session() as session:
        assert (
            await metering.settle(
                session,
                subscription,
                reservation=admission.reservation,
                calls=(Recorded(call=late),),
                at=now,
            )
            is None
        )

    [line] = await _lines(database, admission.reservation.id)
    assert line.attribution is Attribution.PLATFORM
    assert line.cause is AbsorbedCause.FAILED_ACTION
    reported = await _entry(database, admission.reservation.id)
    assert reported.unaccounted_credits == admission.reservation.credits - line.credits
    assert reported.charged_credits == Decimal(0)


# ------------------------------------------------------------- late-landing uses ---


async def test_a_rung_call_on_an_open_action_is_charged_at_settlement(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    subscription = plan(student)
    now = datetime.now(UTC)
    rung = call(3_000, 0, at=now, purpose=ComputePurpose.EMBEDDING)
    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    assert admission.reservation is not None
    await metering.record_use(reservation_id=admission.reservation.id, call=rung)
    async with database.session() as session:
        settlement = await metering.settle(
            session, subscription, reservation=admission.reservation, at=now
        )

    assert settlement is not None
    assert settlement.charged_credits == credits_of(metering, rung)


async def test_a_rung_call_after_settlement_is_charged_at_once(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    subscription = plan(student, Tier.IDLE)  # the plan the late charge resolves
    now = datetime.now(UTC)
    rung = call(3_000, 0, at=now, purpose=ComputePurpose.EMBEDDING)
    async with database.session() as session:
        admission = await metering.reserve(
            subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(2)
        )
        assert admission.reservation is not None
        await metering.settle(session, subscription, reservation=admission.reservation, at=now)
    before = await _remaining_5h(metering, database, subscription, now)
    await metering.record_use(reservation_id=admission.reservation.id, call=rung)
    await metering.record_use(reservation_id=admission.reservation.id, call=rung)
    after = await _remaining_5h(metering, database, subscription, now)

    # Delivered twice, charged once.
    assert before - after == credits_of(metering, rung)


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
    admission = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(5)
    )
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
    admission = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(5)
    )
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
    admission = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(5)
    )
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


# --------------------------------------------------------------- stepped actions ---


async def test_a_top_up_draws_the_same_source_and_is_refused_when_it_cannot(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    admission = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(20)
    )
    assert admission.reservation is not None
    extended = await metering.top_up(
        subscription,
        reservation=admission.reservation,
        amount=Decimal(30),
        step="wider",
        now=now,
    )
    assert extended is not None
    refused = await metering.top_up(
        subscription,
        reservation=extended,
        amount=Decimal(100_000),
        step="impossible",
        now=now,
    )

    assert extended.credits == Decimal(50)
    assert refused is None
    assert (await _entry(database, admission.reservation.id)).held_credits == Decimal(50)


async def test_an_overage_funded_action_returns_its_refund_to_overage(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.7: purchased credits pay only once both windows are spent, and a refund returns
    to the ledger the hold came from — never converting a purchase into an allowance.

    On a paid plan, whose windows a student can empty: Idle's dollar cap is far below its
    windows (§32.110), so an Idle hold that empties one is refused before it is taken."""
    subscription = plan(student, Tier.PLUS)
    now = datetime.now(UTC)
    # A purchase's grant, recorded the way a checkout's is: the movement commits with its
    # cause and the credits reach the balance after that commit (`eulen.accounts.movements`).
    async with database.session() as session:
        assert await metering.movements.queue(
            session,
            op_id="grant:cs_overage_refund",
            user_id=student,
            pool=None,
            amount=Decimal(200),
            from_overage=True,
            at=now,
        )
    async with database.session() as session:
        windows = await metering.reserve(
            subscription,
            action=Action.ATTACHMENT_PROCESSING,
            now=now,
            hold=Decimal(str(metering.settings.credits_plus_5h)),
        )
        overage = await metering.reserve(
            subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(50)
        )
        assert overage.reservation is not None
        assert overage.reservation.from_overage
        await metering.release(session, subscription, reservation=overage.reservation, at=now)
    # The refund is the release's movement, and it lands when that transaction commits —
    # read after it, never inside it.
    async with database.session() as session:
        usage = await metering.usage(session, subscription, now)

    assert windows.reservation is not None
    assert usage.overage_credits == Decimal(200)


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
    assert Pool.GENERAL is admission.pool or admission.pool is None
