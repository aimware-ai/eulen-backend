"""The student's half of the seat lifecycle: redeeming a key under the 2026-10-22 rules, and
consenting to §19.6's personal-card fallback (§19.6, §32.101).

**Stripe is never reached.** The gateway is fully configured and its outbound calls are
recorded rather than made, as `test_billing_routes.py` does — what these tests need is what
the routes *send* and what they *store*, and a live sandbox is a test that can charge
someone (§29.3). The recording also prices Mach monthly at a fixed $10.00, because the
consent a student gives names a price and the stored row must hold that same figure.

**The fallback is off by default** (founder, 2026-10-22), so each test that needs it on
switches it on explicitly, through the same settings object the routes read.

The redeem tests present an `X-Forwarded-For` of their own, unique per test and per run, in
a range `test_billing_routes.py` never uses: §19.6's limiter is keyed on the address over an
hour, and the suite's Redis is shared and never flushed.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select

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
    SubscriptionStatus,
    Tier,
    TransitionReason,
    resolve,
    transition,
)
from eulen.billing.models import SeatFallbackConsent
from eulen.billing.runtime import STATE_ATTRIBUTE as BILLING_STATE
from eulen.billing.runtime import BillingRuntime
from eulen.billing.service import METADATA_PURPOSE, METADATA_USER_ID, PURPOSE_SEAT_FALLBACK
from eulen.billing.stripe_gateway import Price, PriceRef
from eulen.data.engine import Database
from eulen.data.redis import Cache, RedisConnection
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.accounts.institution_terms import contract
from tests.eulen.billing.test_billing_routes import (
    MACH_MONTH,
    MACH_YEAR,
    OVERAGE_PRICE,
    RecordingGateway,
)

TOKEN = "seat-fallback-token"
SETUP_URL = "https://checkout.stripe.com/c/setup/test"
CREATED_CUSTOMER = "cus_created_for_fallback"
MONTHLY = Decimal("10.00")


class FallbackGateway(RecordingGateway):
    """The recording gateway, plus the fallback's three calls and a fixed monthly price.

    `card` is what Stripe would report as the customer's default payment method: `None`
    until a test puts a card on file.
    """

    def __init__(self, **arguments: Any) -> None:
        super().__init__(**arguments)
        self.customers: list[dict[str, Any]] = []
        self.setups: list[dict[str, Any]] = []
        self.card: str | None = None

    async def price(self, reference: PriceRef) -> Price | None:
        return Price(
            price_id=reference.price_id,
            tier=reference.tier,
            interval=reference.interval,
            amount_usd=MONTHLY,
            currency="USD",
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


def _gateway(settings: AppSettings, redis: RedisConnection) -> FallbackGateway:
    """Configured the way a deployment that sells Mach monthly and annually is."""
    return FallbackGateway(
        secret_key="sk_test_unreachable",
        webhook_secret=settings.stripe_webhook_secret,
        cache=Cache(redis),
        cache_ttl=timedelta(minutes=5),
        prices=(
            PriceRef(tier=Tier.MACH, interval=BillingInterval.MONTH, price_id=MACH_MONTH),
            PriceRef(tier=Tier.MACH, interval=BillingInterval.YEAR, price_id=MACH_YEAR),
        ),
        overage_price_id=OVERAGE_PRICE,
        checkout_success_url="https://eulen.ai/billing/done",
        checkout_cancel_url="https://eulen.ai/billing/cancelled",
        portal_return_url="https://eulen.ai/settings/billing",
    )


@pytest.fixture
def gateway(api_app: FastAPI) -> FallbackGateway:
    """Install the recording gateway on the running application."""
    accounts = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(accounts, AccountsRuntime)
    installed = _gateway(accounts.settings, api_app.state.redis)
    runtime = getattr(api_app.state, BILLING_STATE)
    assert isinstance(runtime, BillingRuntime)
    setattr(api_app.state, BILLING_STATE, replace(runtime, gateway=installed, queue=None))
    return installed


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
                tier=Tier.MACH,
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
    assert _code(second) == ErrorCode.ALREADY_SUBSCRIBED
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


async def test_a_personal_plan_stays_in_force_and_the_seat_waits_behind_it(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID, keys: Keys
) -> None:
    """Founder, 2026-10-22: redeeming while paying claims the seat and changes nothing about
    the student's billing — the seat takes over when their own plan ends."""
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.ESCAPE,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_own",
            stripe_subscription_id="sub_own",
        )
    minted = await keys()

    response = await api.post("/v1/billing/redeem-key", headers=_from(3), json={"key": minted[0]})

    assert response.status_code == 200
    assert response.json()["covered_by"] == "personal_plan"
    seat = await _seat(database, minted[0])
    assert seat.status is SeatStatus.REDEEMED
    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.status is SubscriptionStatus.ACTIVE
    assert subscription.tier is Tier.ESCAPE
    assert subscription.stripe_subscription_id == "sub_own"
    assert subscription.institution_seat_id == seat.id


async def test_an_ordinary_redeem_puts_the_student_on_the_seat_dated_to_its_term(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID, keys: Keys
) -> None:
    """§32.101: a seat stops at its own paid-through date, so the plan the student sees ends
    there too — not at a period some earlier plan carried."""
    minted = await keys()

    response = await api.post("/v1/billing/redeem-key", headers=_from(4), json={"key": minted[0]})

    assert response.status_code == 200
    seat = await _seat(database, minted[0])
    assert response.json()["covered_by"] == "institution"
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
    }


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
    }
    assert after.json()["consented"] is True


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

    assert response.json()["wording"] == SEAT_FALLBACK_CONSENT.ar.format(price="$10.00")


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
    assert consent.tier is Tier.MACH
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


async def test_withdrawing_is_always_allowed(
    api: httpx2.AsyncClient, gateway: FallbackGateway, student: uuid.UUID
) -> None:
    """Switched off, on no seat, with nothing to withdraw: a student can always say no."""
    response = await api.delete("/v1/billing/seat-fallback", headers=bearer(TOKEN))

    assert response.status_code == 204
