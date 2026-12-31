"""The student's half of the seat lifecycle: redeeming a key under the 2026-10-22 rules, and
consenting to §19.6's personal-card fallback (§19.6, §32.101).

**Stripe is never reached.** The gateway is fully configured and its outbound calls are
recorded rather than made, as `test_billing_routes.py` does — what these tests need is what
the routes *send* and what they *store*, and a live sandbox is a test that can charge
someone (§29.3). The recording also prices Plus monthly at a fixed $10.00, because the
consent a student gives names a price and the stored row must hold that same figure.

**The fallback is off by default** (founder, 2026-10-22), so each test that needs it on
switches it on explicitly, through the same settings object the routes read.

The redeem tests present an `X-Forwarded-For` of their own, unique per test and per run, in
a range `test_billing_routes.py` never uses: §19.6's limiter is keyed on the address over an
hour, and the suite's Redis is shared and never flushed.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text, update

from config.base import AppSettings
from eulen.accounts.copy import SEAT_FALLBACK_CONSENT, SEAT_FALLBACK_CONSENT_VERSION
from eulen.accounts.dependencies import STATE_ATTRIBUTE, AccountsRuntime
from eulen.accounts.errors import ErrorCode
from eulen.accounts.institutions import (
    HeldSeat,
    InstitutionSeat,
    SeatStatus,
    cover,
    hash_key,
    institution_of,
    provision,
    redeem,
)
from eulen.accounts.models import Language, User
from eulen.accounts.subscriptions import (
    BillingInterval,
    Subscription,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    resolve,
    transition,
)
from eulen.billing.factories import build_dodo_gateway
from eulen.billing.gateway import Cadence, Price, PriceRef, ProcessorUnavailableError
from eulen.billing.models import SeatFallbackCharge, SeatFallbackConsent, SeatFallbackState
from eulen.billing.runtime import STATE_ATTRIBUTE as BILLING_STATE
from eulen.billing.runtime import BillingRuntime
from eulen.billing.service import METADATA_PURPOSE, METADATA_USER_ID, PURPOSE_SEAT_FALLBACK
from eulen.data.engine import Database
from eulen.data.redis import Cache, RedisConnection
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.accounts.institution_terms import contract
from tests.eulen.billing.test_billing_routes import (
    OVERAGE_PRICE,
    PLUS_MONTH,
    PLUS_YEAR,
    RecordingGateway,
)

TOKEN = "seat-fallback-token"
SETUP_URL = "https://checkout.stripe.com/c/setup/test"
CREATED_CUSTOMER = "cus_created_for_fallback"
MONTHLY = Decimal("10.00")
FALLBACK_SUBSCRIPTION = "sub_fallback_route"


class FallbackGateway(RecordingGateway):
    """The recording gateway, plus the fallback's three calls and a fixed monthly price.

    `card` is what Stripe would report as the customer's default payment method: `None`
    until a test puts a card on file.
    """

    def __init__(self, **arguments: Any) -> None:
        super().__init__(**arguments)
        self.customers: list[dict[str, Any]] = []
        self.setups: list[dict[str, Any]] = []
        self.ended: list[tuple[str, str]] = []
        self.card: str | None = None

    async def price(self, reference: PriceRef) -> Price | None:
        return Price(
            price_id=reference.price_id,
            tier=reference.tier,
            interval=reference.interval,
            amount_usd=MONTHLY,
            currency="USD",
            active=True,
            cadence=Cadence(reference.interval.value),
        )

    async def create_customer(
        self, *, email: str | None, metadata: dict[str, str], idempotency_key: str
    ) -> str | None:
        self.customers.append(
            {"email": email, "metadata": metadata, "idempotency_key": idempotency_key}
        )
        return CREATED_CUSTOMER

    async def setup_session(self, *, customer_id: str, metadata: dict[str, str]) -> str | None:
        self.setups.append({"customer_id": customer_id, "metadata": metadata})
        return SETUP_URL

    async def default_payment_method(self, customer_id: str) -> str | None:
        return self.card

    async def end_at_period_end(self, subscription_id: str, *, idempotency_key: str) -> bool:
        self.ended.append((subscription_id, idempotency_key))
        return True


def _gateway(
    settings: AppSettings, redis: RedisConnection, *, configured: Decimal = MONTHLY
) -> FallbackGateway:
    """Configured the way a deployment that sells Plus monthly and annually is, with Stripe
    charging `MONTHLY` for each; `configured` is the monthly plan price it must charge."""
    return FallbackGateway(
        secret_key="sk_test_unreachable",
        webhook_secret=settings.stripe_webhook_secret,
        cache=Cache(redis),
        cache_ttl=timedelta(minutes=5),
        prices=(
            PriceRef(
                tier=Tier.PLUS,
                interval=BillingInterval.MONTH,
                price_id=PLUS_MONTH,
                amount_usd=configured,
            ),
            PriceRef(
                tier=Tier.PLUS,
                interval=BillingInterval.YEAR,
                price_id=PLUS_YEAR,
                amount_usd=MONTHLY,
            ),
        ),
        overage_price_id=OVERAGE_PRICE,
        checkout_success_url="https://app.eulen.ai/billing/done",
        checkout_cancel_url="https://app.eulen.ai/billing/cancelled",
        portal_return_url="https://app.eulen.ai/settings/billing",
    )


def _install(api_app: FastAPI, *, configured: Decimal = MONTHLY) -> FallbackGateway:
    accounts = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(accounts, AccountsRuntime)
    installed = _gateway(accounts.settings, api_app.state.redis, configured=configured)
    runtime = getattr(api_app.state, BILLING_STATE)
    assert isinstance(runtime, BillingRuntime)
    setattr(api_app.state, BILLING_STATE, replace(runtime, gateway=installed, queue=None))
    return installed


@pytest.fixture
def gateway(api_app: FastAPI) -> FallbackGateway:
    """Install the recording gateway on the running application."""
    return _install(api_app)


@pytest.fixture
def switch(api_app: FastAPI) -> Callable[[bool], None]:
    """Turn `institutional_card_fallback_enabled` on or off for the running application."""

    def set_to(enabled: bool) -> None:
        accounts = getattr(api_app.state, STATE_ATTRIBUTE)
        assert isinstance(accounts, AccountsRuntime)
        settings = accounts.settings.model_copy(
            update={"institutional_card_fallback_enabled": enabled}
        )
        setattr(api_app.state, STATE_ATTRIBUTE, replace(accounts, settings=settings))

    return set_to


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    """An account created by its first authenticated request, under a subject of its own —
    §6.4's per-principal limiter outlives the test database (`chat/test_routes.py`)."""
    identity.issue(TOKEN, subject=f"{TOKEN}-{uuid.uuid4().hex}", email="seat@example.edu.jo")
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == 200
    return uuid.UUID(response.json()["id"])


_RUN = uuid.uuid4().int
_RUN_PREFIX = f"172.{16 + (_RUN >> 8) % 16}.{_RUN % 256}"
"""A private-range prefix unique to this run and outside `test_billing_routes.py`'s `10.`
range, so neither module's limiter windows reach the other's."""


def _from(host: int) -> dict[str, str]:
    return {**bearer(TOKEN), "X-Forwarded-For": f"{_RUN_PREFIX}.{host}"}


def _code(response: httpx2.Response) -> str:
    code: str = response.json()["error"]["code"]
    return code


Keys = Callable[..., Awaitable[tuple[str, ...]]]


@pytest.fixture
def keys(database: Database) -> Keys:
    """Provision an institution and return its plaintext keys; `days` is its term."""

    async def provisioned(
        *, seats: int = 2, days: float = 365, at: datetime | None = None
    ) -> tuple[str, ...]:
        async with database.session() as session:
            provisioned_seats = await provision(
                session,
                **contract(days=days, at=at),
                name="Jordan University of Science and Technology",
                tier=Tier.PLUS,
                seats=seats,
            )
            return provisioned_seats.keys

    return provisioned


async def _seat(database: Database, key: str) -> InstitutionSeat:
    async with database.session() as session:
        found = await session.execute(
            select(InstitutionSeat).where(InstitutionSeat.activation_key_hash == hash_key(key))
        )
        return found.scalars().one()


async def _hold(database: Database, key: str, user_id: uuid.UUID) -> None:
    """Put the student on the seat `key` redeems, as the redeem route does."""
    now = datetime.now(UTC)
    async with database.session() as session:
        seat = await redeem(session, key=key, user_id=user_id, now=now)
        assert seat is not None
        held = HeldSeat(seat=seat, institution=await institution_of(session, seat))
        await cover(session, user_id, held, reason=TransitionReason.SEAT_REDEEMED, at=now)


async def _on_fallback(database: Database, key: str, user_id: uuid.UUID) -> uuid.UUID:
    """Put the student on a fallback Eulen started when the seat `key` redeems ended: a
    charged `seat_fallback_charges` row, and their plan on its monthly subscription."""
    await _hold(database, key, user_id)
    async with database.session() as session:
        # The fallback exists only once the seat has ended.
        await session.execute(
            update(InstitutionSeat)
            .where(InstitutionSeat.activation_key_hash == hash_key(key))
            .values(paid_through=datetime.now(UTC) - timedelta(days=1))
        )
    seat = await _seat(database, key)
    charge_id = uuid.uuid4()
    async with database.session() as session:
        session.add(
            SeatFallbackCharge(
                id=charge_id,
                seat_id=seat.id,
                paid_through=seat.paid_through,
                state=SeatFallbackState.CHARGED,
                idempotency_key=f"eulen-seat-fallback:{charge_id}",
                key_generation=0,
                price_id=PLUS_MONTH,
                stripe_subscription_id=FALLBACK_SUBSCRIPTION,
                started_at=datetime.now(UTC),
                settled_at=datetime.now(UTC),
            )
        )
        await transition(
            session,
            user_id,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.SEAT_FALLBACK,
            at=datetime.now(UTC),
            billing_interval=BillingInterval.MONTH,
            stripe_customer_id="cus_fallback",
            stripe_subscription_id=FALLBACK_SUBSCRIPTION,
        )
    return charge_id


async def _charge(database: Database, charge_id: uuid.UUID) -> SeatFallbackCharge:
    async with database.session() as session:
        charge = await session.get(SeatFallbackCharge, charge_id)
        assert charge is not None
        session.expunge(charge)
        return charge


async def _consents(database: Database, user_id: uuid.UUID) -> list[SeatFallbackConsent]:
    async with database.session() as session:
        rows = await session.execute(
            select(SeatFallbackConsent)
            .where(SeatFallbackConsent.user_id == user_id)
            .order_by(SeatFallbackConsent.given_at)
        )
        return list(rows.scalars().all())


# ----------------------------------------------------- POST /v1/billing/redeem-key ---


async def test_a_second_key_is_refused_while_a_seat_is_still_paid_for(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID, keys: Keys
) -> None:
    """Founder, 2026-10-22: a student already covered by an in-force seat is subscribed, and
    the key they hold is left unredeemed for someone it would cover."""
    minted = await keys()
    first = await api.post("/v1/billing/redeem-key", headers=_from(1), json={"key": minted[0]})
    assert first.status_code == 200

    second = await api.post("/v1/billing/redeem-key", headers=_from(1), json={"key": minted[1]})

    assert second.status_code == 409
    assert _code(second) == ErrorCode.SEAT_ALREADY_HELD
    assert (await _seat(database, minted[1])).status is SeatStatus.AVAILABLE


async def test_a_seat_past_its_term_cannot_be_redeemed(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID, keys: Keys
) -> None:
    """A student who claimed it would be on a plan nobody is paying for, ended by the next
    sweep — so it is refused, with the one outcome every invalid key gets (§21.2)."""
    minted = await keys(days=1, at=datetime.now(UTC) - timedelta(days=2))

    response = await api.post("/v1/billing/redeem-key", headers=_from(2), json={"key": minted[0]})

    assert response.status_code == 400
    assert _code(response) == ErrorCode.ACTIVATION_KEY_INVALID
    assert (await _seat(database, minted[0])).status is SeatStatus.AVAILABLE


async def test_a_student_paying_for_a_plan_of_their_own_is_refused(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID, keys: Keys
) -> None:
    """Founder, 2026-10-23, superseding 2026-10-22's held seat: §4.2 has one plan per account,
    and a seat taken over a live card plan would be a second plan with the card still
    charged. The key stays unredeemed, usable once the student cancels."""
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.MAX,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_own",
            stripe_subscription_id="sub_own",
        )
    minted = await keys()

    response = await api.post("/v1/billing/redeem-key", headers=_from(3), json={"key": minted[0]})

    assert response.status_code == 409
    assert _code(response) == ErrorCode.ALREADY_SUBSCRIBED
    assert (await _seat(database, minted[0])).status is SeatStatus.AVAILABLE
    async with database.session() as session:
        subscription = await resolve(session, student)
    assert (subscription.status, subscription.tier) == (SubscriptionStatus.ACTIVE, Tier.MAX)
    assert subscription.stripe_subscription_id == "sub_own"
    assert subscription.institution_seat_id is None


async def test_a_student_on_a_fallback_goes_onto_the_new_seat(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID, keys: Keys
) -> None:
    """Founder, 2026-10-23: a fallback Eulen started when an earlier seat ended is a bridge,
    not a plan the student bought — a new seat replaces it, and the seat sweep ends the
    fallback at its period end."""
    earlier = await keys()
    await _on_fallback(database, earlier[0], student)
    minted = await keys()

    response = await api.post("/v1/billing/redeem-key", headers=_from(9), json={"key": minted[0]})

    assert response.status_code == 200
    seat = await _seat(database, minted[0])
    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.status is SubscriptionStatus.INSTITUTIONAL
    assert subscription.institution_seat_id == seat.id


async def test_a_seat_that_has_run_out_can_be_replaced_by_a_new_key(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID, keys: Keys
) -> None:
    """Founder, 2026-10-23: a held seat refuses a second key only while it is still paid
    for. One whose term has passed — a transfer, an institution that did not renew — is
    replaced, not a reason to turn the student away."""
    old = await keys()
    await _hold(database, old[0], student)
    async with database.session() as session:
        await session.execute(
            update(InstitutionSeat)
            .where(InstitutionSeat.activation_key_hash == hash_key(old[0]))
            .values(paid_through=datetime.now(UTC) - timedelta(minutes=1))
        )
    minted = await keys()

    response = await api.post("/v1/billing/redeem-key", headers=_from(10), json={"key": minted[0]})

    assert response.status_code == 200
    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.institution_seat_id == (await _seat(database, minted[0])).id


async def _until_a_query_waits_on_a_lock(database: Database) -> None:
    """Return once some other transaction on this database is blocked on a lock."""
    for _ in range(200):
        async with database.session() as session:
            waiting = await session.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
                )
            )
        if waiting:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the redemption never reached a lock")


async def test_a_renewal_and_a_redemption_of_its_seats_never_wait_on_each_other(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID, keys: Keys
) -> None:
    """A renewal locks its institution's seats and then each holder's plan; a redemption
    claims its seat and only then locks the plan (§32.101). Taken the other way round — the
    plan before the seat — a student whose first seat ended, redeeming a second key of the
    institution being renewed at that moment, waits on the renewal's seat lock while the
    renewal waits on their plan, and Postgres ends one of the two as a deadlock.

    The renewal is played by hand so the interleaving is the bad one every time: its seat
    locks are taken, the redemption runs until it is waiting, and only then does the renewal
    write the holder's plan, as `institutions.renew` does when it resumes a paused holder.
    """
    minted = await keys()
    await _hold(database, minted[0], student)
    async with database.session() as session:
        # The first seat ended and its holder was paused (§19.5), as the sweep leaves them.
        await session.execute(
            update(InstitutionSeat)
            .where(InstitutionSeat.activation_key_hash == hash_key(minted[0]))
            .values(paid_through=datetime.now(UTC) - timedelta(days=1))
        )
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.PAUSED,
            reason=TransitionReason.SEAT_LAPSED,
            at=datetime.now(UTC),
        )
    institution_id = (await _seat(database, minted[0])).institution_id

    async with database.session() as renewal:
        await renewal.execute(
            select(InstitutionSeat.id)
            .where(InstitutionSeat.institution_id == institution_id)
            .with_for_update()
        )
        redemption = asyncio.create_task(
            api.post("/v1/billing/redeem-key", headers=_from(13), json={"key": minted[1]})
        )
        await _until_a_query_waits_on_a_lock(database)
        await renewal.execute(
            update(Subscription)
            .where(Subscription.user_id == student)
            .values(current_period_end=Subscription.current_period_end)
        )
    response = await asyncio.wait_for(redemption, timeout=30)

    assert response.status_code == 200
    assert (await _seat(database, minted[1])).status is SeatStatus.REDEEMED
    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.status is SubscriptionStatus.INSTITUTIONAL
    assert subscription.institution_seat_id == (await _seat(database, minted[1])).id


async def test_an_ordinary_redeem_puts_the_student_on_the_seat_dated_to_its_term(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID, keys: Keys
) -> None:
    """§32.101: a seat stops at its own paid-through date, so the plan the student sees ends
    there too — not at a period some earlier plan carried."""
    minted = await keys()

    response = await api.post("/v1/billing/redeem-key", headers=_from(4), json={"key": minted[0]})

    assert response.status_code == 200
    seat = await _seat(database, minted[0])
    assert datetime.fromisoformat(response.json()["paid_through"]) == seat.paid_through
    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.status is SubscriptionStatus.INSTITUTIONAL
    assert subscription.current_period_end == seat.paid_through


# ----------------------------------------------------- GET /v1/billing/seat-fallback ---


async def test_nothing_is_offered_while_the_fallback_is_switched_off(
    api: httpx2.AsyncClient,
    database: Database,
    gateway: FallbackGateway,
    student: uuid.UUID,
    keys: Keys,
) -> None:
    """Off by default until a Stripe test-mode run proves it (founder, 2026-10-22): the
    client is told there is no switch to show, rather than shown one that would refuse."""
    await _hold(database, (await keys())[0], student)

    response = await api.get("/v1/billing/seat-fallback", headers=bearer(TOKEN))

    assert response.status_code == 200
    assert response.json() == {
        "available": False,
        "consented": False,
        "wording": None,
        "wording_version": None,
        "price": None,
        "card_on_file": None,
    }
    # No wording, no price: nothing in the body is in a language.
    assert "content-language" not in response.headers


async def test_nothing_is_offered_and_no_consent_is_taken_where_no_card_can_be_saved(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    switch: Callable[[bool], None],
    student: uuid.UUID,
    keys: Keys,
) -> None:
    """The fallback charges a card saved without a purchase, which Dodo Payments does not have
    (`PaymentGateway.saved_cards`, §19.1). While it is the processor in use the switch being on
    changes nothing: no offer is shown, and a consent that could never be honoured is not
    recorded."""
    accounts = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(accounts, AccountsRuntime)
    cardless = build_dodo_gateway(
        accounts.settings.model_copy(
            update={
                "dodo_payments_api_key": "dodo_test_unreachable",
                "dodo_payments_metadata_secrets": "a-signing-secret",
                "dodo_product_plus_month": PLUS_MONTH,
                "billing_checkout_success_url": "https://app.eulen.ai/billing/done",
                "billing_checkout_cancel_url": "https://app.eulen.ai/billing/cancelled",
            }
        ),
        api_app.state.redis,
    )
    assert cardless.can_checkout is True
    runtime = getattr(api_app.state, BILLING_STATE)
    assert isinstance(runtime, BillingRuntime)
    setattr(api_app.state, BILLING_STATE, replace(runtime, gateway=cardless, queue=None))
    switch(True)
    await _hold(database, (await keys())[0], student)

    offer = await api.get("/v1/billing/seat-fallback", headers=bearer(TOKEN))
    consent = await api.post(
        "/v1/billing/seat-fallback",
        headers=bearer(TOKEN),
        json={"wording_version": SEAT_FALLBACK_CONSENT_VERSION},
    )

    assert offer.json()["available"] is False
    assert consent.status_code == 503
    assert _code(consent) == ErrorCode.BILLING_UNAVAILABLE
    assert await _consents(database, student) == []


async def test_nothing_is_offered_to_a_student_who_is_not_on_a_seat(
    api: httpx2.AsyncClient,
    gateway: FallbackGateway,
    switch: Callable[[bool], None],
    student: uuid.UUID,
) -> None:
    """There is no seat for a card to fall back from."""
    switch(True)

    response = await api.get("/v1/billing/seat-fallback", headers=bearer(TOKEN))

    assert response.json()["available"] is False


async def test_the_offer_carries_the_exact_wording_and_price(
    api: httpx2.AsyncClient,
    database: Database,
    gateway: FallbackGateway,
    switch: Callable[[bool], None],
    student: uuid.UUID,
    keys: Keys,
) -> None:
    """The words a student agrees to are served, with the price Stripe reports in them, so
    what was agreed is what the server stores a version of — and the consent shows as given
    only once it has been."""
    switch(True)
    await _hold(database, (await keys())[0], student)

    before = await api.get("/v1/billing/seat-fallback", headers=bearer(TOKEN))
    await api.post(
        "/v1/billing/seat-fallback",
        headers=bearer(TOKEN),
        json={"wording_version": SEAT_FALLBACK_CONSENT_VERSION},
    )
    after = await api.get("/v1/billing/seat-fallback", headers=bearer(TOKEN))

    assert before.json() == {
        "available": True,
        "consented": False,
        "wording": SEAT_FALLBACK_CONSENT.en.format(price="$10.00"),
        "wording_version": SEAT_FALLBACK_CONSENT_VERSION,
        "price": "$10.00",
        "card_on_file": False,
    }
    assert before.headers["content-language"] == "en"
    assert after.json()["consented"] is True


async def test_the_offer_says_whether_a_card_is_saved(
    api: httpx2.AsyncClient,
    database: Database,
    gateway: FallbackGateway,
    switch: Callable[[bool], None],
    student: uuid.UUID,
    keys: Keys,
) -> None:
    """Agreeing creates the student's billing account; until a card is saved on it there is no
    card on file, and once Stripe reports a default payment method there is — the confirmation
    a client waits for after the card-saving page."""
    switch(True)
    await _hold(database, (await keys())[0], student)
    await api.post(
        "/v1/billing/seat-fallback",
        headers=bearer(TOKEN),
        json={"wording_version": SEAT_FALLBACK_CONSENT_VERSION},
    )

    unsaved = await api.get("/v1/billing/seat-fallback", headers=bearer(TOKEN))
    gateway.card = "pm_saved"
    saved = await api.get("/v1/billing/seat-fallback", headers=bearer(TOKEN))

    assert unsaved.json()["card_on_file"] is False
    assert saved.json()["card_on_file"] is True


async def test_a_card_that_cannot_be_checked_is_reported_as_unknown(
    api: httpx2.AsyncClient,
    database: Database,
    gateway: FallbackGateway,
    switch: Callable[[bool], None],
    student: uuid.UUID,
    keys: Keys,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stripe is unreachable: whether a card is saved cannot be said, so it is null — never
    "no card", which would ask a student who saved one to save it again. The rest of the offer
    is unchanged."""
    switch(True)
    await _hold(database, (await keys())[0], student)
    await api.post(
        "/v1/billing/seat-fallback",
        headers=bearer(TOKEN),
        json={"wording_version": SEAT_FALLBACK_CONSENT_VERSION},
    )

    async def unreachable(customer_id: str) -> str | None:
        raise ProcessorUnavailableError("APIConnectionError")

    monkeypatch.setattr(gateway, "default_payment_method", unreachable)
    response = await api.get("/v1/billing/seat-fallback", headers=bearer(TOKEN))

    assert response.status_code == 200
    assert response.json()["available"] is True
    assert response.json()["consented"] is True
    assert response.json()["card_on_file"] is None


@pytest.mark.parametrize("earlier", ["2026-10-22", "2026-11-21"])
async def test_a_consent_under_an_earlier_wording_version_still_covers_the_charge(
    api: httpx2.AsyncClient,
    database: Database,
    gateway: FallbackGateway,
    switch: Callable[[bool], None],
    student: uuid.UUID,
    keys: Keys,
    earlier: str,
) -> None:
    """A new consent version changes how the wording is written, never what a student agreed
    to: a consent given under an earlier version, to the same tier and price, still shows as
    given — nobody is asked to agree again — while the current version is the one served."""
    switch(True)
    await _hold(database, (await keys())[0], student)
    await api.post(
        "/v1/billing/seat-fallback",
        headers=bearer(TOKEN),
        json={"wording_version": SEAT_FALLBACK_CONSENT_VERSION},
    )
    async with database.session() as session:
        await session.execute(
            update(SeatFallbackConsent)
            .where(SeatFallbackConsent.user_id == student)
            .values(wording_version=earlier)
        )

    response = await api.get("/v1/billing/seat-fallback", headers=bearer(TOKEN))

    assert [consent.wording_version for consent in await _consents(database, student)] == [earlier]
    assert response.json()["consented"] is True
    assert response.json()["wording_version"] == SEAT_FALLBACK_CONSENT_VERSION


async def test_nothing_is_offered_at_a_price_stripe_does_not_bill_as_configured(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    switch: Callable[[bool], None],
    student: uuid.UUID,
    keys: Keys,
) -> None:
    """§32.107: a student is never asked to agree to a charge the fallback would refuse to
    make — Stripe charges $10.00 where the plan is configured at $12.00 — and no consent can
    be recorded against it."""
    _install(api_app, configured=Decimal("12.00"))
    switch(True)
    await _hold(database, (await keys())[0], student)

    offered = await api.get("/v1/billing/seat-fallback", headers=bearer(TOKEN))
    agreed = await api.post(
        "/v1/billing/seat-fallback",
        headers=bearer(TOKEN),
        json={"wording_version": SEAT_FALLBACK_CONSENT_VERSION},
    )

    assert offered.json()["available"] is False
    assert offered.json()["price"] is None
    assert agreed.status_code == 403
    assert _code(agreed) == ErrorCode.NOT_ENTITLED
    async with database.session() as session:
        consents = (
            (
                await session.execute(
                    select(SeatFallbackConsent).where(SeatFallbackConsent.user_id == student)
                )
            )
            .scalars()
            .all()
        )
    assert consents == []


async def test_the_wording_is_in_the_students_own_language(
    api: httpx2.AsyncClient,
    database: Database,
    gateway: FallbackGateway,
    switch: Callable[[bool], None],
    student: uuid.UUID,
    keys: Keys,
) -> None:
    """§22.1: English and MSA are equal, and the account's own language decides which."""
    switch(True)
    await _hold(database, (await keys())[0], student)
    async with database.session() as session:
        user = await session.get(User, student)
        assert user is not None
        user.preferred_language = Language.AR

    response = await api.get("/v1/billing/seat-fallback", headers=bearer(TOKEN))

    arabic_price = "\u200f١٠٫٠٠\xa0US$\u200e"
    assert response.json()["wording"] == SEAT_FALLBACK_CONSENT.ar.format(price=arabic_price)
    assert response.json()["price"] == arabic_price


# ---------------------------------------------------- POST /v1/billing/seat-fallback ---


async def test_consent_is_refused_while_the_fallback_is_switched_off(
    api: httpx2.AsyncClient,
    database: Database,
    gateway: FallbackGateway,
    student: uuid.UUID,
    keys: Keys,
) -> None:
    """§32.101: while off, no student can be put in a position to be charged."""
    await _hold(database, (await keys())[0], student)

    response = await api.post(
        "/v1/billing/seat-fallback",
        headers=bearer(TOKEN),
        json={"wording_version": SEAT_FALLBACK_CONSENT_VERSION},
    )

    assert response.status_code == 503
    assert _code(response) == ErrorCode.BILLING_UNAVAILABLE
    assert await _consents(database, student) == []
    assert gateway.customers == []


async def test_consent_is_refused_to_a_student_who_is_not_on_a_seat(
    api: httpx2.AsyncClient,
    database: Database,
    gateway: FallbackGateway,
    switch: Callable[[bool], None],
    student: uuid.UUID,
) -> None:
    switch(True)

    response = await api.post(
        "/v1/billing/seat-fallback",
        headers=bearer(TOKEN),
        json={"wording_version": SEAT_FALLBACK_CONSENT_VERSION},
    )

    assert response.status_code == 403
    assert _code(response) == ErrorCode.NOT_ENTITLED
    assert await _consents(database, student) == []


async def test_a_stale_wording_cannot_be_agreed_to(
    api: httpx2.AsyncClient,
    database: Database,
    gateway: FallbackGateway,
    switch: Callable[[bool], None],
    student: uuid.UUID,
    keys: Keys,
) -> None:
    """Agreement is to the words in force; a client still showing older ones is refused
    rather than recorded as agreeing to words the server no longer serves."""
    switch(True)
    await _hold(database, (await keys())[0], student)

    response = await api.post(
        "/v1/billing/seat-fallback", headers=bearer(TOKEN), json={"wording_version": "2020-01-01"}
    )

    assert response.status_code == 422
    assert await _consents(database, student) == []


async def test_consent_records_the_terms_and_sends_a_student_with_no_card_to_save_one(
    api: httpx2.AsyncClient,
    database: Database,
    gateway: FallbackGateway,
    switch: Callable[[bool], None],
    student: uuid.UUID,
    keys: Keys,
) -> None:
    """A seat holder has never paid, so the card is saved against a customer created for
    them — once, under a key of the account's own — and the consent row holds exactly what
    the wording named: the version, the language, the tier, $10.00 in cents, dollars."""
    switch(True)
    await _hold(database, (await keys())[0], student)

    response = await api.post(
        "/v1/billing/seat-fallback",
        headers=bearer(TOKEN),
        json={"wording_version": SEAT_FALLBACK_CONSENT_VERSION},
    )

    assert response.status_code == 200
    assert response.json() == {"consented": True, "setup_url": SETUP_URL}
    assert [customer["idempotency_key"] for customer in gateway.customers] == [
        f"eulen-customer:{student}"
    ]
    assert gateway.setups == [
        {
            "customer_id": CREATED_CUSTOMER,
            "metadata": {
                METADATA_USER_ID: str(student),
                METADATA_PURPOSE: PURPOSE_SEAT_FALLBACK,
            },
        }
    ]
    async with database.session() as session:
        assert (await resolve(session, student)).stripe_customer_id == CREATED_CUSTOMER
    (consent,) = await _consents(database, student)
    assert consent.wording_version == SEAT_FALLBACK_CONSENT_VERSION
    assert consent.language is Language.EN
    assert consent.tier is Tier.PLUS
    assert consent.amount_minor == 1000
    assert consent.currency == "usd"
    assert consent.withdrawn_at is None


async def test_a_student_with_a_card_on_file_is_not_sent_to_save_another(
    api: httpx2.AsyncClient,
    database: Database,
    gateway: FallbackGateway,
    switch: Callable[[bool], None],
    student: uuid.UUID,
    keys: Keys,
) -> None:
    """An existing customer is reused and a card already on file is enough."""
    switch(True)
    await _hold(database, (await keys())[0], student)
    async with database.session() as session:
        subscription = await resolve(session, student, for_update=True)
        subscription.stripe_customer_id = "cus_existing"
    gateway.card = "pm_on_file"

    response = await api.post(
        "/v1/billing/seat-fallback",
        headers=bearer(TOKEN),
        json={"wording_version": SEAT_FALLBACK_CONSENT_VERSION},
    )

    assert response.json() == {"consented": True, "setup_url": None}
    assert gateway.customers == []
    assert gateway.setups == []


async def test_agreeing_again_replaces_the_live_consent_and_keeps_the_history(
    api: httpx2.AsyncClient,
    database: Database,
    gateway: FallbackGateway,
    switch: Callable[[bool], None],
    student: uuid.UUID,
    keys: Keys,
) -> None:
    """Withdrawn, never deleted: two agreements are two rows, and only the newer is live."""
    switch(True)
    await _hold(database, (await keys())[0], student)
    gateway.card = "pm_on_file"
    body = {"wording_version": SEAT_FALLBACK_CONSENT_VERSION}

    await api.post("/v1/billing/seat-fallback", headers=bearer(TOKEN), json=body)
    await api.post("/v1/billing/seat-fallback", headers=bearer(TOKEN), json=body)

    rows = await _consents(database, student)
    assert len(rows) == 2
    assert [row.withdrawn_at is None for row in rows] == [False, True]


# -------------------------------------------------- DELETE /v1/billing/seat-fallback ---


async def test_withdrawing_stops_the_consent(
    api: httpx2.AsyncClient,
    database: Database,
    gateway: FallbackGateway,
    switch: Callable[[bool], None],
    student: uuid.UUID,
    keys: Keys,
) -> None:
    switch(True)
    await _hold(database, (await keys())[0], student)
    gateway.card = "pm_on_file"
    await api.post(
        "/v1/billing/seat-fallback",
        headers=bearer(TOKEN),
        json={"wording_version": SEAT_FALLBACK_CONSENT_VERSION},
    )

    response = await api.delete("/v1/billing/seat-fallback", headers=bearer(TOKEN))

    assert response.status_code == 204
    (consent,) = await _consents(database, student)
    assert consent.withdrawn_at is not None


async def test_withdrawing_ends_a_fallback_that_is_already_charging(
    api: httpx2.AsyncClient,
    database: Database,
    gateway: FallbackGateway,
    student: uuid.UUID,
    keys: Keys,
) -> None:
    """Founder, 2026-10-22: the wording promises the student can turn it off, so a consent
    withdrawn while the fallback charges ends that fallback too — at its period end, the
    month they paid for kept, nothing refunded."""
    charge_id = await _on_fallback(database, (await keys())[0], student)

    response = await api.delete("/v1/billing/seat-fallback", headers=bearer(TOKEN))

    assert response.status_code == 204
    charge = await _charge(database, charge_id)
    assert gateway.ended == [(FALLBACK_SUBSCRIPTION, f"{charge.idempotency_key}:end")]
    assert charge.cancel_requested_at is not None


async def test_withdrawing_is_always_allowed(
    api: httpx2.AsyncClient, gateway: FallbackGateway, student: uuid.UUID
) -> None:
    """Switched off, on no seat, with nothing to withdraw: a student can always say no."""
    response = await api.delete("/v1/billing/seat-fallback", headers=bearer(TOKEN))

    assert response.status_code == 204
