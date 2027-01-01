"""The student-facing billing routes: checkout, portal, overage and seat redemption
(§18.7, §19.2, §19.6, §26.2).

**Stripe is never reached.** The gateway under test is fully *configured* — a key, both
return URLs, a price catalogue — and its two outbound calls are recorded instead of made.
That split is deliberate: a gateway with no key would make every one of these routes
answer `503` and would assert nothing about what they actually send, while a live sandbox
in CI is a test that can charge someone (§29.3).

What the recording buys is the part the processor cannot tell us: **what the webhook will
later have to work from**. `client_reference_id` and the metadata are the only link
between a payment and a student — `users.email` is deliberately not unique (§4.2) — so
they are asserted here, at the moment they are composed, rather than left to a webhook
test that supplies them itself.

The redeem tests each present a distinct `X-Forwarded-For`, unique per run as well as per
test, because §19.6's limiter is keyed on the address over an hour and the suite shares
one Redis with no flush. A test that inherited another's window -- or its own from an
earlier run -- would fail on history rather than on behaviour.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import pytest
import stripe
from fastapi import FastAPI
from sqlalchemy import select

from config.base import AppSettings
from eulen.accounts import grants
from eulen.accounts.dependencies import STATE_ATTRIBUTE, AccountsRuntime
from eulen.accounts.errors import ErrorCode
from eulen.accounts.events.outbox import EventType, OutboundEvent
from eulen.accounts.institutions import (
    Institution,
    InstitutionSeat,
    InstitutionStatus,
    SeatStatus,
    provision,
)
from eulen.accounts.models import User
from eulen.accounts.subscriptions import (
    BillingInterval,
    GrantEndCause,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    plan_price_usd,
    resolve,
    transition,
)
from eulen.billing.gateway import PriceRef
from eulen.billing.router import REDEEM_LIMIT_PER_HOUR
from eulen.billing.runtime import STATE_ATTRIBUTE as BILLING_STATE
from eulen.billing.runtime import BillingRuntime
from eulen.billing.service import (
    METADATA_INTERVAL,
    METADATA_PURPOSE,
    METADATA_TIER,
    METADATA_USER_ID,
    PURPOSE_OVERAGE,
    PURPOSE_SUBSCRIPTION,
)
from eulen.billing.stripe_gateway import StripeGateway
from eulen.data.engine import Database
from eulen.data.redis import Cache, KeyRole, RedisConnection, namespaced_key
from eulen.security.ratelimit import SEGMENT as RATE_LIMIT_SEGMENT
from tests.conftest import (
    StubIdentityProvider,
    bearer,
    owes_consent,
    unreachable_limiter,
    until_waiting_on_a_lock,
)
from tests.eulen.accounts.institution_terms import contract
from tests.eulen.billing.test_stripe_gateway import stripe_price

TOKEN = "student-token"
PLUS_MONTH = "price_plus_month_test"
PLUS_YEAR = "price_plus_year_test"
OVERAGE_PRICE = "price_overage_test"
CHECKOUT_URL = "https://checkout.stripe.com/c/pay/test"
PORTAL_URL = "https://billing.stripe.com/p/session/test"


class StripePrices:
    """`client.v1.prices`, answering each price id from what the test says Stripe holds."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers

    async def retrieve_async(self, price_id: str) -> Any:
        answer = self.answers[price_id]
        if isinstance(answer, Exception):
            raise answer
        return answer


class RecordingGateway(StripeGateway):
    """A configured gateway that records its two outbound calls rather than making them.

    Everything that decides *whether* a route may proceed — the key, the return URLs, the
    catalogue, and whether Stripe bills a price as its plan — is the real implementation's,
    so a route that would refuse in production still refuses here. Only the two methods that
    cross the network are replaced, and the SDK's price read answers from `stripe_prices`.
    """

    def __init__(self, *, stripe_prices: dict[str, Any] | None = None, **arguments: Any) -> None:
        super().__init__(**arguments)
        self.checkouts: list[dict[str, Any]] = []
        self.portals: list[str] = []
        self.cancelling: list[str | None] = []
        self.stripe_prices: dict[str, Any] = dict(stripe_prices or {})
        self._client = cast(
            stripe.StripeClient,
            SimpleNamespace(v1=SimpleNamespace(prices=StripePrices(self.stripe_prices))),
        )

    async def checkout_session(
        self,
        *,
        price_id: str,
        mode: str,
        client_reference_id: str,
        customer_id: str | None,
        customer_email: str | None,
        metadata: dict[str, str],
        allow_quantity: bool = False,
        idempotency_key: str | None = None,
    ) -> str | None:
        self.checkouts.append(
            {
                "price_id": price_id,
                "mode": mode,
                "client_reference_id": client_reference_id,
                "customer_id": customer_id,
                "customer_email": customer_email,
                "metadata": metadata,
                "allow_quantity": allow_quantity,
                "idempotency_key": idempotency_key,
            }
        )
        return CHECKOUT_URL

    async def portal_session(
        self, customer_id: str, *, cancelling: str | None = None
    ) -> str | None:
        self.portals.append(customer_id)
        self.cancelling.append(cancelling)
        return PORTAL_URL


def plan_ref(
    settings: AppSettings, tier: Tier, interval: BillingInterval, price_id: str
) -> PriceRef:
    """A configured price id, at the configured plan price, as the factory builds one."""
    return PriceRef(
        tier=tier,
        interval=interval,
        price_id=price_id,
        amount_usd=plan_price_usd(settings, tier, interval),
    )


def billed(amount: Any, interval: BillingInterval | None) -> SimpleNamespace:
    """A Stripe price at `amount` dollars: recurring once per `interval`, or one-off."""
    return stripe_price(
        amount_minor=int(amount * 100),
        recurring=interval is not None,
        interval=interval.value if interval is not None else "month",
    )


def recording_gateway(
    settings: AppSettings,
    redis: RedisConnection,
    *,
    plus_month: str = PLUS_MONTH,
    overage: str = OVERAGE_PRICE,
) -> RecordingGateway:
    """A gateway configured the way a deployment that can sell things is.

    Pro and Max have **no** configured price, deliberately: §19.3's catalogue is whatever price
    ids exist, so a tier that has none must be refused honestly rather than sent to a
    checkout with `None` in it. Stripe holds each configured price as its plan; a test that
    needs Stripe to say otherwise names its own ids, because §19.3's cache is keyed on the
    id and outlives the test.
    """
    month = plan_ref(settings, Tier.PLUS, BillingInterval.MONTH, plus_month)
    year = plan_ref(settings, Tier.PLUS, BillingInterval.YEAR, PLUS_YEAR)
    return RecordingGateway(
        stripe_prices={
            month.price_id: billed(month.amount_usd, BillingInterval.MONTH),
            year.price_id: billed(year.amount_usd, BillingInterval.YEAR),
            overage: billed(5, None),
        },
        secret_key="sk_test_unreachable",
        webhook_secret=settings.stripe_webhook_secret,
        cache=Cache(redis),
        cache_ttl=timedelta(minutes=5),
        prices=(month, year),
        overage_price_id=overage,
        checkout_success_url="https://app.eulen.ai/billing/done",
        checkout_cancel_url="https://app.eulen.ai/billing/cancelled",
        portal_return_url="https://app.eulen.ai/settings/billing",
    )


def install(api_app: FastAPI, **arguments: str) -> RecordingGateway:
    """Install a recording gateway on the running application."""
    accounts = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(accounts, AccountsRuntime)
    installed = recording_gateway(accounts.settings, api_app.state.redis, **arguments)

    runtime = getattr(api_app.state, BILLING_STATE)
    assert isinstance(runtime, BillingRuntime)
    setattr(api_app.state, BILLING_STATE, replace(runtime, gateway=installed, queue=None))
    return installed


@pytest.fixture
def gateway(api_app: FastAPI) -> RecordingGateway:
    """Install the recording gateway on the running application."""
    return install(api_app)


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    """An account created the way every account is: by its first authenticated request.

    A subject of the test's own: §6.4's per-principal limiter counts in a one-minute Redis
    window that outlives the test's database, so a module whose twenty-seven tests all
    authenticate as one persona pours them into a single window. A targeted selection runs
    them back to back and reaches the ceiling; the full gate spread them out and did not,
    which is why this only surfaced when the run was scoped. The rule is
    `chat/test_routes.py`'s, stated there for the same reason.
    """
    identity.issue(TOKEN, subject=f"{TOKEN}-{uuid.uuid4().hex}", email="student@example.edu.jo")
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == 200
    return uuid.UUID(response.json()["id"])


def _code(response: httpx2.Response) -> str:
    code: str = response.json()["error"]["code"]
    return code


def _run_octet() -> int:
    run = os.environ.get("PYTEST_XDIST_TESTRUNUID")
    if run is None:
        return uuid.uuid4().int % 256
    worker = int(os.environ["PYTEST_XDIST_WORKER"].removeprefix("gw"))
    return (int(hashlib.sha256(run.encode()).hexdigest(), 16) + worker) % 256


_RUN_OCTET = _run_octet()
"""A /24 inside the benchmarking range, this run's and this worker's own.

§19.6's limiter is keyed on the address over a **one-hour** window, and a developer's
Redis is shared with Track A's backend and is never flushed (`tests/conftest.py`). A
fixed address would therefore make a second run inside the hour fail on a window the
first run filled -- a suite that passes once and then reports a limiter defect that is
not there. Per test *and* per worker, so siblings do not collide: under `pytest-xdist` every
worker imports this module itself, so the octet is derived from the run's shared id plus the
worker's index rather than drawn per import, where two workers could draw the same one.
History is cleared rather than dodged (`_no_inherited_address_windows`): 256 octets drawn
afresh on every run collide within the hour after a few runs, which is how this was found.

**`198.18.0.0/15` specifically**, which RFC 2544 reserves for benchmarking: it is
unroutable, so a synthetic address here cannot be mistaken for a real one, and it is
outside `trusted_proxy_networks`' defaults, which is what makes it a *client*. A private
address would be read as one of the proxies in the chain and skipped, and the limiter
would then be keyed on the proxy the test client presents.
"""


@pytest.fixture(autouse=True)
async def _no_inherited_address_windows(api_settings: AppSettings) -> None:
    """Drop every redeem-address window under this worker's octet before each test, so no test
    starts on a window an earlier run filled. Only this worker presents these addresses in this
    run, and its tests run one at a time, so nothing in flight is cleared."""
    connection = RedisConnection(api_settings)
    try:
        pattern = namespaced_key(
            KeyRole.CACHE, RATE_LIMIT_SEGMENT, "redeem", "address", f"198.18.{_RUN_OCTET}.*"
        )
        async for key in connection.client.scan_iter(match=pattern):
            await connection.client.delete(key)
    finally:
        await connection.close()


async def _granted(database: Database, user_id: uuid.UUID) -> None:
    """Put the account on Max, given free by staff with no end date (§19.7)."""
    async with database.session() as session:
        await grants.grant(
            session,
            user_id,
            tier=Tier.MAX,
            expires_at=None,
            operator="staff@eulen.example",
            reason="Ticket T-88",
            stripe_customer_asked=None,
            now=datetime.now(UTC),
        )


def _from(host: int, token: str = TOKEN) -> dict[str, str]:
    """Headers presenting a request as coming from this test's own address.

    The ASGI test transport presents its peer as `127.0.0.1`, which the default
    `trusted_proxy_networks` reads as a proxy -- exactly the situation the forwarding
    header exists for. The right-most entry is therefore the client the limiter keys on,
    and it is the address presented here.
    """
    return {**bearer(token), "X-Forwarded-For": f"198.18.{_RUN_OCTET}.{host}"}


# ------------------------------------------------------- POST /v1/billing/checkout ---


async def test_checkout_opens_a_session_for_the_requested_plan(
    api: httpx2.AsyncClient, gateway: RecordingGateway, student: uuid.UUID
) -> None:
    """The ordinary path: a student picks Plus monthly and is sent somewhere to pay."""
    response = await api.post(
        "/v1/billing/checkout",
        headers=bearer(TOKEN),
        json={"tier": Tier.PLUS.value, "interval": BillingInterval.MONTH.value},
    )

    assert response.status_code == 200
    assert response.json()["checkout_url"] == CHECKOUT_URL
    assert gateway.checkouts[0]["price_id"] == PLUS_MONTH
    assert gateway.checkouts[0]["mode"] == "subscription"


async def test_the_session_carries_what_the_webhook_will_need(
    api: httpx2.AsyncClient, gateway: RecordingGateway, student: uuid.UUID
) -> None:
    """§19.2: the webhook must never infer which student a payment belongs to.

    `users.email` is deliberately not unique (§4.2), so matching on an address is not
    available even as a fallback — the identifiers have to be in the session.
    """
    await api.post(
        "/v1/billing/checkout",
        headers=bearer(TOKEN),
        json={"tier": Tier.PLUS.value, "interval": BillingInterval.YEAR.value},
    )

    opened = gateway.checkouts[0]
    assert opened["client_reference_id"] == str(student)
    assert opened["metadata"] == {
        METADATA_USER_ID: str(student),
        METADATA_PURPOSE: PURPOSE_SUBSCRIPTION,
        METADATA_TIER: Tier.PLUS.value,
        METADATA_INTERVAL: BillingInterval.YEAR.value,
    }


async def test_an_omitted_interval_is_the_annual_default(
    api: httpx2.AsyncClient, gateway: RecordingGateway, student: uuid.UUID
) -> None:
    """§19.3: annual is the toggle's default position, so a client that sends nothing
    gets the plan the pricing page had selected — not a monthly one it never showed."""
    response = await api.post(
        "/v1/billing/checkout", headers=bearer(TOKEN), json={"tier": Tier.PLUS.value}
    )

    assert response.status_code == 200
    assert gateway.checkouts[0]["price_id"] == PLUS_YEAR
    assert gateway.checkouts[0]["metadata"][METADATA_INTERVAL] == BillingInterval.YEAR.value


async def test_an_idempotency_key_is_passed_to_the_processor(
    api: httpx2.AsyncClient, gateway: RecordingGateway, student: uuid.UUID
) -> None:
    """§26.3's key on a cost-incurring route, handed to Stripe rather than tracked here.

    A second copy of that bookkeeping in this backend would be a second answer to "has
    this already happened" that can disagree with the processor's own.
    """
    await api.post(
        "/v1/billing/checkout",
        headers={**bearer(TOKEN), "Idempotency-Key": "idem-123"},
        json={"tier": Tier.PLUS.value},
    )

    assert gateway.checkouts[0]["idempotency_key"] == "idem-123"


async def test_a_returning_customer_is_not_a_second_customer(
    api: httpx2.AsyncClient,
    gateway: RecordingGateway,
    database: Database,
    student: uuid.UUID,
) -> None:
    """A student who already has a Stripe customer keeps it, so an upgrade lands on the
    same billing history rather than opening a second customer beside it."""
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_existing",
        )

    await api.post("/v1/billing/checkout", headers=bearer(TOKEN), json={"tier": Tier.PLUS.value})

    assert gateway.checkouts[0]["customer_id"] == "cus_existing"


async def test_a_live_subscription_refuses_a_second_checkout(
    api: httpx2.AsyncClient,
    gateway: RecordingGateway,
    database: Database,
    student: uuid.UUID,
) -> None:
    """Checkout opens a *new* subscription, so a student already paying for one would be
    billed twice — and §4.2 has one row per account to describe them with.

    The change they want belongs in the billing settings, where Stripe prorates it, so the
    refusal says where to go rather than leaving them to try the same button again. Nothing
    was charged: no session was opened.
    """
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_live",
            stripe_subscription_id="sub_live",
        )

    response = await api.post(
        "/v1/billing/checkout", headers=bearer(TOKEN), json={"tier": Tier.PLUS.value}
    )

    assert response.status_code == 409
    assert _code(response) == ErrorCode.ALREADY_SUBSCRIBED
    assert gateway.checkouts == []


async def test_a_paused_student_can_subscribe_again(
    api: httpx2.AsyncClient,
    gateway: RecordingGateway,
    database: Database,
    student: uuid.UUID,
) -> None:
    """Resubscribing is exactly what a lapsed student does. Their row still names the
    subscription that ended — `pause` keeps it so a resume is exact (§32.58) — so a guard
    that only looked for an identifier would refuse the one thing they came to do."""
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.PAUSED,
            reason=TransitionReason.CANCELLED,
            at=datetime.now(UTC),
            stripe_customer_id="cus_lapsed",
            stripe_subscription_id="sub_ended",
        )

    response = await api.post(
        "/v1/billing/checkout", headers=bearer(TOKEN), json={"tier": Tier.PLUS.value}
    )

    assert response.status_code == 200
    assert gateway.checkouts[0]["customer_id"] == "cus_lapsed"


async def test_a_seat_holder_may_buy_a_personal_plan(
    api: httpx2.AsyncClient,
    gateway: RecordingGateway,
    database: Database,
    student: uuid.UUID,
) -> None:
    """§19.6: an institutional seat is billed to the institution, so it holds no Stripe
    subscription of the student's — there is nothing for a second checkout to duplicate."""
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.INSTITUTIONAL,
            reason=TransitionReason.SEAT_REDEEMED,
            at=datetime.now(UTC),
        )

    response = await api.post(
        "/v1/billing/checkout", headers=bearer(TOKEN), json={"tier": Tier.PLUS.value}
    )

    assert response.status_code == 200
    assert gateway.checkouts[0]["customer_id"] is None


async def test_buying_idle_is_refused_rather_than_charged(
    api: httpx2.AsyncClient, gateway: RecordingGateway, student: uuid.UUID
) -> None:
    """There is nothing to buy, and a checkout that charged nothing would be a confusing
    way to say so. Moving *down* a tier is the portal's job (§19.5), because that is
    where Stripe puts it and because a downgrade must produce the webhook that records
    it."""
    response = await api.post(
        "/v1/billing/checkout", headers=bearer(TOKEN), json={"tier": Tier.IDLE.value}
    )

    assert response.status_code == 403
    assert _code(response) == ErrorCode.NOT_ENTITLED
    assert gateway.checkouts == []


async def test_a_plan_with_no_configured_price_refuses_honestly(
    api: httpx2.AsyncClient, gateway: RecordingGateway, student: uuid.UUID
) -> None:
    """§19.3 and §32.44: the catalogue is whatever price ids exist. A deployment that has
    not created a Max price cannot sell one, and says so rather than opening a
    session against a missing price."""
    response = await api.post(
        "/v1/billing/checkout", headers=bearer(TOKEN), json={"tier": Tier.MAX.value}
    )

    assert response.status_code == 503
    assert _code(response) == ErrorCode.BILLING_UNAVAILABLE
    assert gateway.checkouts == []


@pytest.mark.parametrize(
    "answer",
    [
        billed(Decimal("10.00"), BillingInterval.MONTH),
        billed(Decimal("9.00"), BillingInterval.YEAR),
        stripe.APIConnectionError("unreachable"),  # type: ignore[no-untyped-call]
    ],
    ids=["another-amount", "another-interval", "unreadable"],
)
async def test_a_plan_stripe_does_not_bill_as_configured_is_not_sold(
    api_app: FastAPI, api: httpx2.AsyncClient, student: uuid.UUID, answer: object
) -> None:
    """§32.107: the windows and the ceiling are sized from the configured price, so a
    checkout is never opened at another one — not only hidden from the pricing view. A
    Stripe that cannot be asked cannot vouch for the price either, and nothing is opened."""
    price_id = f"price_{uuid.uuid4().hex}"
    installed = install(api_app, plus_month=price_id)
    installed.stripe_prices[price_id] = answer

    response = await api.post(
        "/v1/billing/checkout",
        headers=bearer(TOKEN),
        json={"tier": Tier.PLUS.value, "interval": BillingInterval.MONTH.value},
    )

    assert response.status_code == 503
    assert _code(response) == ErrorCode.BILLING_UNAVAILABLE
    assert installed.checkouts == []


async def test_an_unconfigured_processor_refuses_rather_than_raising(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """The state a fresh checkout and a CI run are actually in (§32.44). The route
    answers `503` — nothing is broken about the request — rather than letting an SDK
    error reach a student as a five-hundred."""
    response = await api.post(
        "/v1/billing/checkout", headers=bearer(TOKEN), json={"tier": Tier.PLUS.value}
    )

    assert response.status_code == 503
    assert _code(response) == ErrorCode.BILLING_UNAVAILABLE


async def test_checkout_needs_authentication(
    api: httpx2.AsyncClient, gateway: RecordingGateway
) -> None:
    """§5.3: every `/v1` route but the webhook is inside the authorization boundary."""
    response = await api.post("/v1/billing/checkout", json={"tier": Tier.PLUS.value})

    assert response.status_code == 401
    assert gateway.checkouts == []


async def test_an_account_on_a_granted_plan_may_buy_one_of_its_own(
    api: httpx2.AsyncClient, database: Database, gateway: RecordingGateway, student: uuid.UUID
) -> None:
    """§19.7: a plan staff gave free is nobody's purchase, so checkout is open to the account
    as it is to one on Idle. The grant stands until the plan it buys starts."""
    await _granted(database, student)

    response = await api.post(
        "/v1/billing/checkout",
        headers=bearer(TOKEN),
        json={"tier": Tier.PLUS.value, "interval": BillingInterval.MONTH.value},
    )

    assert response.status_code == 200, response.text
    assert response.json()["checkout_url"] == CHECKOUT_URL
    assert gateway.checkouts[0]["price_id"] == PLUS_MONTH
    async with database.session() as session:
        subscription = await resolve(session, student)
        assert await grants.open_grant(session, student) is not None
    assert (subscription.tier, subscription.status) == (Tier.MAX, SubscriptionStatus.GRANTED)


# --------------------------------------------------------- POST /v1/billing/portal ---


async def test_the_portal_opens_for_a_student_who_has_a_customer(
    api: httpx2.AsyncClient,
    gateway: RecordingGateway,
    database: Database,
    student: uuid.UUID,
) -> None:
    """Where a student changes or cancels a plan and manages their card (§19.2). Every
    change made there arrives back as a webhook, which is what keeps Stripe the single
    source of truth rather than one of two."""
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_portal",
        )

    response = await api.post("/v1/billing/portal", headers=bearer(TOKEN))

    assert response.status_code == 200
    assert response.json()["portal_url"] == PORTAL_URL
    assert gateway.portals == ["cus_portal"]


async def test_before_consent_the_portal_is_a_plans_cancellation_while_there_is_one(
    api: httpx2.AsyncClient,
    gateway: RecordingGateway,
    database: Database,
    student: uuid.UUID,
) -> None:
    """§5.7: the whole portal raises plans too. It stays the way to invoices once the plan is
    already ending."""

    async def plan(*, ends: bool) -> None:
        async with database.session() as session:
            await transition(
                session,
                student,
                tier=Tier.PLUS,
                status=SubscriptionStatus.ACTIVE,
                reason=TransitionReason.CHECKOUT,
                at=datetime.now(UTC),
                stripe_customer_id="cus_portal",
                stripe_subscription_id="sub_theirs",
                ends_at_period_end=ends,
            )

    await plan(ends=False)
    await api.post("/v1/billing/portal", headers=bearer(TOKEN))
    await owes_consent(database, student)
    await api.post("/v1/billing/portal", headers=bearer(TOKEN))
    await plan(ends=True)
    await api.post("/v1/billing/portal", headers=bearer(TOKEN))

    assert gateway.cancelling == [None, "sub_theirs", None]


async def test_a_plan_owed_for_can_be_paid_or_cancelled_before_consent(
    api: httpx2.AsyncClient,
    gateway: RecordingGateway,
    database: Database,
    student: uuid.UUID,
) -> None:
    """Stripe takes the payment in the whole portal, and cancels such a plan unpaid only on its
    cancellation page. So the portal opens whole, and `action=cancel` opens that page."""
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.PAST_DUE,
            reason=TransitionReason.PAYMENT_FAILED,
            at=datetime.now(UTC),
            stripe_customer_id="cus_portal",
            stripe_subscription_id="sub_theirs",
            ends_at_period_end=False,
        )
    await owes_consent(database, student)

    await api.post("/v1/billing/portal", headers=bearer(TOKEN))
    await api.post("/v1/billing/portal?action=cancel", headers=bearer(TOKEN))

    assert gateway.cancelling == [None, "sub_theirs"]


@pytest.mark.parametrize("field", ["suspended_at", "closed_at"])
async def test_to_an_account_shut_out_the_portal_is_its_plans_cancellation(
    api: httpx2.AsyncClient,
    gateway: RecordingGateway,
    database: Database,
    student: uuid.UUID,
    field: str,
) -> None:
    """§5.8: it can stop paying, and cannot move to a dearer plan."""
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_portal",
            stripe_subscription_id="sub_theirs",
            ends_at_period_end=False,
        )
        user = await session.get(User, student)
        assert user is not None
        setattr(user, field, datetime.now(UTC))

    await api.post("/v1/billing/portal", headers=bearer(TOKEN))

    assert gateway.cancelling == ["sub_theirs"]


async def test_an_account_shut_out_for_money_owed_can_pay_it_or_cancel(
    api: httpx2.AsyncClient,
    gateway: RecordingGateway,
    database: Database,
    student: uuid.UUID,
) -> None:
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.PAST_DUE,
            reason=TransitionReason.PAYMENT_FAILED,
            at=datetime.now(UTC),
            stripe_customer_id="cus_portal",
            stripe_subscription_id="sub_theirs",
            ends_at_period_end=False,
        )
        user = await session.get(User, student)
        assert user is not None
        user.suspended_at = datetime.now(UTC)

    await api.post("/v1/billing/portal", headers=bearer(TOKEN))
    await api.post("/v1/billing/portal?action=cancel", headers=bearer(TOKEN))

    assert gateway.cancelling == [None, "sub_theirs"]


async def test_an_institutional_seat_reaches_the_same_portal(
    api: httpx2.AsyncClient,
    gateway: RecordingGateway,
    database: Database,
    student: uuid.UUID,
) -> None:
    """§19.6: a student on a seat can still add a personal payment method, "even while
    fully covered by the institution. The billing settings surface is therefore identical
    for institutional and individual students."

    There is no institutional branch in the handler, and this asserts that absence.
    """
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.INSTITUTIONAL,
            reason=TransitionReason.SEAT_REDEEMED,
            at=datetime.now(UTC),
            stripe_customer_id="cus_seat_holder",
        )

    response = await api.post("/v1/billing/portal", headers=bearer(TOKEN))

    assert response.status_code == 200
    assert gateway.portals == ["cus_seat_holder"]


async def test_a_student_with_no_billing_account_is_told_so(
    api: httpx2.AsyncClient, gateway: RecordingGateway, student: uuid.UUID
) -> None:
    """A distinct code rather than a generic failure: there is nothing to manage yet, and
    a client can send them to the pricing surface instead of retrying."""
    response = await api.post("/v1/billing/portal", headers=bearer(TOKEN))

    assert response.status_code == 409
    assert _code(response) == ErrorCode.NO_BILLING_ACCOUNT
    assert gateway.portals == []


# -------------------------------------------------------- POST /v1/billing/overage ---


async def test_overage_opens_a_one_off_payment(
    api: httpx2.AsyncClient, gateway: RecordingGateway, student: uuid.UUID
) -> None:
    """§18.7: overage is a purchase, not a plan — `payment` mode, and the metadata says
    which so the webhook grants credits rather than moving a tier."""
    response = await api.post("/v1/billing/overage", headers=bearer(TOKEN))

    assert response.status_code == 200
    assert response.json()["checkout_url"] == CHECKOUT_URL
    opened = gateway.checkouts[0]
    assert opened["mode"] == "payment"
    assert opened["price_id"] == OVERAGE_PRICE
    assert opened["metadata"] == {
        METADATA_USER_ID: str(student),
        METADATA_PURPOSE: PURPOSE_OVERAGE,
    }


async def test_two_packs_are_one_session(
    api: httpx2.AsyncClient, gateway: RecordingGateway, student: uuid.UUID
) -> None:
    """A student who needs two packs buys two in one session rather than repeating the
    flow — and the grant is computed from what Stripe actually charged, so there is no
    second number anywhere to keep in step."""
    await api.post("/v1/billing/overage", headers=bearer(TOKEN))

    assert gateway.checkouts[0]["allow_quantity"] is True


@pytest.mark.parametrize(
    "answer",
    [
        billed(Decimal(5), BillingInterval.MONTH),
        stripe_price(amount_minor=500, recurring=False, currency="eur"),
    ],
    ids=["recurring", "not-dollars"],
)
async def test_overage_is_not_sold_at_a_price_that_would_never_be_granted(
    api_app: FastAPI, api: httpx2.AsyncClient, student: uuid.UUID, answer: object
) -> None:
    """A grant is computed in dollars from a one-off payment (§18.7): a purchase made any
    other way would be paid and never turned into credits, so no checkout is opened."""
    overage = f"price_{uuid.uuid4().hex}"
    installed = install(api_app, overage=overage)
    installed.stripe_prices[overage] = answer

    response = await api.post("/v1/billing/overage", headers=bearer(TOKEN))

    assert response.status_code == 503
    assert _code(response) == ErrorCode.BILLING_UNAVAILABLE
    assert installed.checkouts == []


async def test_a_deployment_that_sells_no_overage_says_so(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """The unconfigured application has no overage price. Offering a remedy a deployment
    cannot sell would be as dishonest as hiding one it can (§18.7)."""
    response = await api.post("/v1/billing/overage", headers=bearer(TOKEN))

    assert response.status_code == 503
    assert _code(response) == ErrorCode.BILLING_UNAVAILABLE


# ----------------------------------------------------- POST /v1/billing/redeem-key ---


@pytest.fixture
async def keys(database: Database) -> tuple[uuid.UUID, tuple[str, ...]]:
    """A provisioned institution and its plaintext activation keys (§19.6)."""
    async with database.session() as session:
        provisioned = await provision(
            session,
            **contract(),
            name="Jordan University of Science and Technology",
            tier=Tier.PLUS,
            seats=2,
        )
        return provisioned.institution.id, provisioned.keys


async def test_a_valid_key_becomes_a_full_subscription(
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    keys: tuple[uuid.UUID, tuple[str, ...]],
) -> None:
    """§19.6: the seat is "a full annual Plus, Pro or Max subscription", with exactly the
    entitlements any other student on that tier has — and the status records who is
    paying without changing what the student may do."""
    _, minted = keys

    response = await api.post("/v1/billing/redeem-key", headers=_from(1), json={"key": minted[0]})

    assert response.status_code == 200
    assert response.json()["tier"] == Tier.PLUS
    assert response.json()["institution_name"] == "Jordan University of Science and Technology"

    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.tier is Tier.PLUS
    assert subscription.status is SubscriptionStatus.INSTITUTIONAL
    assert subscription.billing_interval is BillingInterval.YEAR
    assert subscription.institution_seat_id is not None


async def test_a_key_redeemed_on_a_granted_plan_takes_its_place(
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    keys: tuple[uuid.UUID, tuple[str, ...]],
) -> None:
    """§19.7: a granted plan does not block an institution's key. The seat becomes the plan,
    at the seat's tier, and the grant is closed as replaced by it."""
    _, minted = keys
    await _granted(database, student)

    response = await api.post("/v1/billing/redeem-key", headers=_from(48), json={"key": minted[0]})

    assert response.status_code == 200, response.text
    async with database.session() as session:
        subscription = await resolve(session, student)
        assert await grants.open_grant(session, student) is None
        [closed] = await grants.history(session, student)
    assert (subscription.tier, subscription.status) == (
        Tier.PLUS,
        SubscriptionStatus.INSTITUTIONAL,
    )
    assert (closed.end_cause, closed.ended_by) == (GrantEndCause.REPLACED.value, None)


async def test_redeeming_claims_the_seat_for_the_student(
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    keys: tuple[uuid.UUID, tuple[str, ...]],
) -> None:
    """The institution's own view has to show who holds the seat (§19.6's dashboard), so
    the claim is recorded on the seat rather than only on the subscription."""
    _, minted = keys

    await api.post("/v1/billing/redeem-key", headers=_from(2), json={"key": minted[0]})

    async with database.session() as session:
        seats = (
            (
                await session.execute(
                    select(InstitutionSeat).where(InstitutionSeat.redeemed_by_user_id == student)
                )
            )
            .scalars()
            .all()
        )
    assert len(seats) == 1
    assert seats[0].status is SeatStatus.REDEEMED
    assert seats[0].redeemed_at is not None


async def test_an_activation_is_reported_to_track_a(
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    keys: tuple[uuid.UUID, tuple[str, ...]],
) -> None:
    """§23.3: the event is written in the transaction that caused it, so an activation
    Track A hears about is one that actually happened."""
    institution_id, minted = keys

    await api.post("/v1/billing/redeem-key", headers=_from(3), json={"key": minted[0]})

    async with database.session() as session:
        events = (
            (
                await session.execute(
                    select(OutboundEvent).where(
                        OutboundEvent.event_type == EventType.INSTITUTION_LICENSE_ACTIVATED.value
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(events) == 1
    # The caller's own fields sit under `data`, inside Track A's envelope (§23.3), and
    # `seats` is the published shape's contract term (§4 of `docs/integration-eulen.md`):
    # the two seats provisioned, not the one this redemption claimed.
    assert events[0].payload["data"]["institution_id"] == str(institution_id)
    assert events[0].payload["data"]["user_id"] == str(student)
    assert events[0].payload["data"]["tier"] == Tier.PLUS.value
    assert events[0].payload["data"]["seats"] == 2


async def test_a_key_survives_how_a_student_types_it(
    api: httpx2.AsyncClient, student: uuid.UUID, keys: tuple[uuid.UUID, tuple[str, ...]]
) -> None:
    """Case and grouping are presentation. A student who typed their key in lower case,
    or without the dashes, has typed the same key — and a redeem that failed on either
    would send them to support with a valid credential in their hand."""
    _, minted = keys
    typed = minted[0].lower().replace("-", "") + " "

    response = await api.post("/v1/billing/redeem-key", headers=_from(4), json={"key": typed})

    assert response.status_code == 200


async def test_a_key_is_single_use_through_the_route(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    student: uuid.UUID,
    keys: tuple[uuid.UUID, tuple[str, ...]],
) -> None:
    """A shared key is a leaked key, and the second student to arrive with one gets the
    same refusal as someone who guessed."""
    _, minted = keys
    first = await api.post("/v1/billing/redeem-key", headers=_from(5), json={"key": minted[0]})
    assert first.status_code == 200

    identity.issue("second-token", email="other@example.edu.jo")
    second = await api.post(
        "/v1/billing/redeem-key", headers=_from(5, "second-token"), json={"key": minted[0]}
    )

    assert second.status_code == 400
    assert _code(second) == ErrorCode.ACTIVATION_KEY_INVALID


async def test_an_unknown_key_is_refused(
    api: httpx2.AsyncClient, student: uuid.UUID, keys: tuple[uuid.UUID, tuple[str, ...]]
) -> None:
    """One outcome for every cause (§21.2). Telling a prober that a key exists but is
    taken is telling them their guess was right."""
    response = await api.post(
        "/v1/billing/redeem-key", headers=_from(6), json={"key": "AAAA-BBBB-CCCC-DDDD"}
    )

    assert response.status_code == 400
    assert _code(response) == ErrorCode.ACTIVATION_KEY_INVALID


async def test_a_lapsed_institutions_key_stops_working(
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    keys: tuple[uuid.UUID, tuple[str, ...]],
) -> None:
    """An unpaid renewal must not still be minting subscriptions, and the refusal is the
    same one an unknown key gets."""
    institution_id, minted = keys
    async with database.session() as session:
        institution = await session.get(Institution, institution_id)
        assert institution is not None
        institution.status = InstitutionStatus.LAPSED

    response = await api.post("/v1/billing/redeem-key", headers=_from(7), json={"key": minted[1]})

    assert response.status_code == 400
    assert _code(response) == ErrorCode.ACTIVATION_KEY_INVALID


async def test_guessing_is_rate_limited_per_address(
    api: httpx2.AsyncClient, student: uuid.UUID, keys: tuple[uuid.UUID, tuple[str, ...]]
) -> None:
    """§19.6's per-IP limit: an unlimited redeem endpoint is an offline guessing attack
    given an online oracle.

    The refused attempts are counted too — counting only the successful ones would let a
    prober run forever — and the limit binds well before a valid key is reached.
    """
    headers = _from(8)
    for attempt in range(REDEEM_LIMIT_PER_HOUR):
        refused = await api.post(
            "/v1/billing/redeem-key", headers=headers, json={"key": f"ZZZZ-ZZZZ-ZZZZ-{attempt:04d}"}
        )
        assert refused.status_code == 400, attempt

    _, minted = keys
    blocked = await api.post("/v1/billing/redeem-key", headers=headers, json={"key": minted[0]})

    assert blocked.status_code == 429
    assert _code(blocked) == ErrorCode.RATE_LIMITED


async def test_the_address_limit_is_not_an_allowance_per_account(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    student: uuid.UUID,
    keys: tuple[uuid.UUID, tuple[str, ...]],
) -> None:
    """One address, many accounts, one allowance — §19.6's limit is per IP, not per user.

    The account in this test spends the address's window, and a *fresh* account from the
    same address is then refused with a window of its own that is untouched. That is what
    makes the bucket a limit on the caller rather than on the account, which is the
    property a prober with a stack of free accounts would otherwise try to use.
    """
    headers = _from(9)
    for attempt in range(REDEEM_LIMIT_PER_HOUR):
        refused = await api.post(
            "/v1/billing/redeem-key", headers=headers, json={"key": f"ZZZZ-ZZZZ-ZZZZ-{attempt:04d}"}
        )
        assert refused.status_code == 400, attempt

    identity.issue("other-student-token", subject=f"other-{uuid.uuid4().hex}")
    blocked = await api.post(
        "/v1/billing/redeem-key",
        headers=_from(9, "other-student-token"),
        json={"key": "ZZZZ-ZZZZ-ZZZZ-9999"},
    )

    assert blocked.status_code == 429
    assert _code(blocked) == ErrorCode.RATE_LIMITED


async def test_the_account_limit_survives_a_spoofed_address(
    api: httpx2.AsyncClient, student: uuid.UUID, keys: tuple[uuid.UUID, tuple[str, ...]]
) -> None:
    """A new address every attempt is not a new allowance.

    `X-Forwarded-For` is a header the client writes, so before the bucket was keyed on a
    principal this endpoint was effectively unlimited to anyone willing to rotate it: ten
    guesses per invented address, forever. The account bucket is read from the verified
    token instead, which no header can forge, so the eleventh attempt is refused however
    many addresses it presents — and the valid key behind those guesses is never reached.
    """
    for attempt in range(REDEEM_LIMIT_PER_HOUR):
        refused = await api.post(
            "/v1/billing/redeem-key",
            headers=_from(20 + attempt),
            json={"key": f"ZZZZ-ZZZZ-ZZZZ-{attempt:04d}"},
        )
        assert refused.status_code == 400, attempt

    _, minted = keys
    blocked = await api.post("/v1/billing/redeem-key", headers=_from(99), json={"key": minted[0]})

    assert blocked.status_code == 429
    assert _code(blocked) == ErrorCode.RATE_LIMITED


async def test_no_key_is_redeemed_while_guesses_cannot_be_counted(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    database: Database,
    student: uuid.UUID,
    keys: tuple[uuid.UUID, tuple[str, ...]],
) -> None:
    """The limit is what stops a key being guessed (§19.6), so without it nothing is tried: a
    `503` the student can act on, never a `500`, and never an unlimited oracle."""
    institution_id, minted = keys
    accounts = getattr(api_app.state, STATE_ATTRIBUTE)
    setattr(api_app.state, STATE_ATTRIBUTE, replace(accounts, limiter=unreachable_limiter()))

    refused = await api.post("/v1/billing/redeem-key", headers=_from(47), json={"key": minted[0]})

    assert refused.status_code == 503
    assert _code(refused) == ErrorCode.BILLING_UNAVAILABLE
    seats = await _seats(database, institution_id)
    assert {seat.status for seat in seats} == {SeatStatus.AVAILABLE}


async def _seats(database: Database, institution_id: uuid.UUID) -> list[InstitutionSeat]:
    """Every seat the institution was sold, read in a session of its own."""
    async with database.session() as session:
        return list(
            (
                await session.execute(
                    select(InstitutionSeat).where(InstitutionSeat.institution_id == institution_id)
                )
            )
            .scalars()
            .all()
        )


async def test_a_paying_student_cannot_take_a_seat(
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    keys: tuple[uuid.UUID, tuple[str, ...]],
) -> None:
    """A seat is a second plan, and §4.2 has one row per account to describe it with.

    The failure this prevents is not a refusal a student reads: it is a card still being
    charged for a plan the row now says the institution pays for, which nobody would
    notice until the institution stopped paying and the student discovered they had been
    billed twice the whole time.
    """
    institution_id, minted = keys
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_paying",
            stripe_subscription_id="sub_paying",
        )

    response = await api.post("/v1/billing/redeem-key", headers=_from(40), json={"key": minted[0]})

    assert response.status_code == 409
    assert _code(response) == ErrorCode.ALREADY_SUBSCRIBED
    # The refusal happens before the claim. `available` *is* "unspent": the claim is a
    # conditional update on that status, so a seat still available is a key a student
    # holding it can still redeem once the card situation is sorted out.
    seats = await _seats(database, institution_id)
    assert [seat.status for seat in seats] == [SeatStatus.AVAILABLE, SeatStatus.AVAILABLE]
    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.status is SubscriptionStatus.ACTIVE
    assert subscription.stripe_subscription_id == "sub_paying"
    assert subscription.institution_seat_id is None


async def test_a_seat_holder_cannot_take_a_second_seat(
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    keys: tuple[uuid.UUID, tuple[str, ...]],
) -> None:
    """The case that strands a student: a second key repointing the seat.

    With a second redemption allowed, `institution_seat_id` would move to the newer seat
    while the first stayed marked redeemed at its institution — usable by nobody, and
    invisible to a student who never got a second plan out of it either.
    """
    institution_id, minted = keys
    first = await api.post("/v1/billing/redeem-key", headers=_from(41), json={"key": minted[0]})
    assert first.status_code == 200

    second = await api.post("/v1/billing/redeem-key", headers=_from(42), json={"key": minted[1]})

    assert second.status_code == 409
    assert _code(second) == ErrorCode.SEAT_ALREADY_HELD
    seats = await _seats(database, institution_id)
    assert sorted(seat.status for seat in seats) == [SeatStatus.AVAILABLE, SeatStatus.REDEEMED]
    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.status is SubscriptionStatus.INSTITUTIONAL
    assert subscription.institution_seat_id == next(
        seat.id for seat in seats if seat.status is SeatStatus.REDEEMED
    )


async def test_a_lapsed_card_subscription_does_not_block_a_seat(
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    keys: tuple[uuid.UUID, tuple[str, ...]],
) -> None:
    """A lapsed student is exactly who a seat helps, and §19.5's pause keeps the dead
    subscription's id on the row on purpose — so the guard must look at the *status* and
    not merely at whether an identifier is present.

    That leftover id is also why redemption clears it: left in place it would keep
    matching events about a subscription nobody is paying for.
    """
    _, minted = keys
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.PAUSED,
            reason=TransitionReason.CANCELLED,
            at=datetime.now(UTC),
            stripe_customer_id="cus_lapsed",
            stripe_subscription_id="sub_ended",
        )

    response = await api.post("/v1/billing/redeem-key", headers=_from(43), json={"key": minted[0]})

    assert response.status_code == 200
    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.status is SubscriptionStatus.INSTITUTIONAL
    assert subscription.stripe_subscription_id is None
    # The period it names is the seat's own term (§32.101), never the ended plan's.
    assert subscription.current_period_end == datetime.fromisoformat(
        response.json()["paid_through"]
    )
    # The customer is kept: §19.6 wants the billing surface reachable for a seat holder,
    # and the invoice history under that customer is the student's own.
    assert subscription.stripe_customer_id == "cus_lapsed"


async def test_two_keys_submitted_at_once_claim_one_seat(
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    keys: tuple[uuid.UUID, tuple[str, ...]],
) -> None:
    """The check and the claim have to be one serialised transaction.

    Two different valid keys from one account is not a hypothetical: a student holding a
    key from their department and one from a study group submits both, or double-taps a
    form. Read-then-write would let both requests see "no seat held" and both claim, which
    is two seats spent on one plan. `lock_account` is what makes the second see the first.
    """
    institution_id, minted = keys

    first, second = await asyncio.gather(
        api.post("/v1/billing/redeem-key", headers=_from(44), json={"key": minted[0]}),
        api.post("/v1/billing/redeem-key", headers=_from(45), json={"key": minted[1]}),
    )

    assert sorted((first.status_code, second.status_code)) == [200, 409]
    assert _code(first if first.status_code == 409 else second) == ErrorCode.SEAT_ALREADY_HELD
    seats = await _seats(database, institution_id)
    assert sorted(seat.status for seat in seats) == [SeatStatus.AVAILABLE, SeatStatus.REDEEMED]
    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.institution_seat_id == next(
        seat.id for seat in seats if seat.status is SeatStatus.REDEEMED
    )


async def test_a_redemption_that_waited_for_its_account_to_be_deleted_claims_no_seat(
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    keys: tuple[uuid.UUID, tuple[str, ...]],
) -> None:
    """A redeemed seat is never handed back, so one a deleted account claimed would be lost."""
    institution_id, minted = keys

    async with database.session() as deletion:
        departing = await deletion.get(User, student, with_for_update={"key_share": True})
        assert departing is not None
        departing.deleted_at = datetime.now(UTC)
        redeeming = asyncio.create_task(
            api.post("/v1/billing/redeem-key", headers=_from(46), json={"key": minted[0]})
        )
        await until_waiting_on_a_lock(database)

    refused = await redeeming
    assert refused.status_code == 403
    assert _code(refused) == ErrorCode.ACCOUNT_DELETED
    seats = await _seats(database, institution_id)
    assert {seat.status for seat in seats} == {SeatStatus.AVAILABLE}


async def test_a_request_with_no_attributable_address_leans_on_the_account_bucket(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    keys: tuple[uuid.UUID, tuple[str, ...]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """§19.6's limit is per IP; a request with no client IP still has an account.

    The transport's peer is `127.0.0.1`, which the default `trusted_proxy_networks` reads as
    a proxy, and this request carries no forwarding header — so there is no address the
    request can be attributed to. Keying the bucket on the proxy would let one caller spend
    every student's allowance, so the bucket is skipped and the account bucket, derived from
    the verified principal, carries the limit alone. The missing header is itself a
    deployment defect with a security consequence, which is why it is an error and not a
    quiet fallback.

    This is also the state that made the limiter raise rather than refuse: an absent
    address decision was read as a decision, so a proxy-fronted deployment missing the
    header answered every redemption with a 500 before reaching the eligibility check.
    """
    _, minted = keys

    with caplog.at_level(logging.ERROR):
        response = await api.post(
            "/v1/billing/redeem-key", headers=bearer(TOKEN), json={"key": minted[0]}
        )

    assert response.status_code == 200
    assert any(
        "No client address could be attributed" in record.message for record in caplog.records
    ), "the deployment defect is silent, so nobody will ever fix the proxy"


async def test_redeeming_needs_authentication(api: httpx2.AsyncClient) -> None:
    """A seat is claimed *by* an account, so there is no anonymous redemption to make."""
    response = await api.post("/v1/billing/redeem-key", json={"key": "AAAA-BBBB-CCCC-DDDD"})

    assert response.status_code == 401
