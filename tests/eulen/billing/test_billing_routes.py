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

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from config.base import AppSettings
from eulen.accounts.dependencies import STATE_ATTRIBUTE, AccountsRuntime
from eulen.accounts.errors import ErrorCode
from eulen.accounts.institutions import (
    Institution,
    InstitutionSeat,
    InstitutionStatus,
    SeatStatus,
    provision,
)
from eulen.accounts.subscriptions import (
    BillingInterval,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    resolve,
    transition,
)
from eulen.analytics.outbox import EventType, OutboundEvent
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
from eulen.billing.stripe_gateway import PriceRef, StripeGateway
from eulen.data.engine import Database
from eulen.data.redis import Cache, RedisConnection
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.accounts.institution_terms import contract

TOKEN = "student-token"
MACH_MONTH = "price_mach_month_test"
MACH_YEAR = "price_mach_year_test"
OVERAGE_PRICE = "price_overage_test"
CHECKOUT_URL = "https://checkout.stripe.com/c/pay/test"
PORTAL_URL = "https://billing.stripe.com/p/session/test"


class RecordingGateway(StripeGateway):
    """A configured gateway that records its two outbound calls rather than making them.

    Everything that decides *whether* a route may proceed — the key, the return URLs, the
    catalogue — is the real implementation's, so a route that would refuse in production
    still refuses here. Only the two methods that cross the network are replaced.
    """

    def __init__(self, **arguments: Any) -> None:
        super().__init__(**arguments)
        self.checkouts: list[dict[str, Any]] = []
        self.portals: list[str] = []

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

    async def portal_session(self, customer_id: str) -> str | None:
        self.portals.append(customer_id)
        return PORTAL_URL


def recording_gateway(settings: AppSettings, redis: RedisConnection) -> RecordingGateway:
    """A gateway configured the way a deployment that can sell things is.

    Escape has **no** configured price, deliberately: §19.3's catalogue is whatever price
    ids exist, so a tier that has none must be refused honestly rather than sent to a
    checkout with `None` in it.
    """
    return RecordingGateway(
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
def gateway(api_app: FastAPI) -> RecordingGateway:
    """Install the recording gateway on the running application."""
    accounts = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(accounts, AccountsRuntime)
    installed = recording_gateway(accounts.settings, api_app.state.redis)

    runtime = getattr(api_app.state, BILLING_STATE)
    assert isinstance(runtime, BillingRuntime)
    setattr(api_app.state, BILLING_STATE, replace(runtime, gateway=installed, queue=None))
    return installed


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


_RUN = uuid.uuid4().int
_RUN_PREFIX = f"10.{(_RUN >> 8) % 256}.{_RUN % 256}"
"""A private-range prefix unique to this run.

§19.6's limiter is keyed on the address over a **one-hour** window, and a developer's
Redis is shared with Track A's backend and is never flushed (`tests/conftest.py`). A
fixed address would therefore make a second run inside the hour fail on a window the
first run filled -- a suite that passes once and then reports a limiter defect that is
not there. Per test *and* per run, so neither siblings nor history collide.
"""


def _from(host: int) -> dict[str, str]:
    """Headers presenting a request as coming from this test's own address.

    `X-Forwarded-For`'s left-most entry is what `client_address` reads, which is exactly
    how the limiter sees a request behind Railway's proxy.
    """
    return {**bearer(TOKEN), "X-Forwarded-For": f"{_RUN_PREFIX}.{host}"}


# ------------------------------------------------------- POST /v1/billing/checkout ---


async def test_checkout_opens_a_session_for_the_requested_plan(
    api: httpx2.AsyncClient, gateway: RecordingGateway, student: uuid.UUID
) -> None:
    """The ordinary path: a student picks Mach monthly and is sent somewhere to pay."""
    response = await api.post(
        "/v1/billing/checkout",
        headers=bearer(TOKEN),
        json={"tier": Tier.MACH.value, "interval": BillingInterval.MONTH.value},
    )

    assert response.status_code == 200
    assert response.json()["checkout_url"] == CHECKOUT_URL
    assert gateway.checkouts[0]["price_id"] == MACH_MONTH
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
        json={"tier": Tier.MACH.value, "interval": BillingInterval.YEAR.value},
    )

    opened = gateway.checkouts[0]
    assert opened["client_reference_id"] == str(student)
    assert opened["metadata"] == {
        METADATA_USER_ID: str(student),
        METADATA_PURPOSE: PURPOSE_SUBSCRIPTION,
        METADATA_TIER: Tier.MACH.value,
        METADATA_INTERVAL: BillingInterval.YEAR.value,
    }


async def test_an_omitted_interval_is_the_annual_default(
    api: httpx2.AsyncClient, gateway: RecordingGateway, student: uuid.UUID
) -> None:
    """§19.3: annual is the toggle's default position, so a client that sends nothing
    gets the plan the pricing page had selected — not a monthly one it never showed."""
    response = await api.post(
        "/v1/billing/checkout", headers=bearer(TOKEN), json={"tier": Tier.MACH.value}
    )

    assert response.status_code == 200
    assert gateway.checkouts[0]["price_id"] == MACH_YEAR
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
        json={"tier": Tier.MACH.value},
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
            tier=Tier.MACH,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_existing",
        )

    await api.post("/v1/billing/checkout", headers=bearer(TOKEN), json={"tier": Tier.MACH.value})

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
            tier=Tier.MACH,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_live",
            stripe_subscription_id="sub_live",
        )

    response = await api.post(
        "/v1/billing/checkout", headers=bearer(TOKEN), json={"tier": Tier.MACH.value}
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
            tier=Tier.MACH,
            status=SubscriptionStatus.PAUSED,
            reason=TransitionReason.CANCELLED,
            at=datetime.now(UTC),
            stripe_customer_id="cus_lapsed",
            stripe_subscription_id="sub_ended",
        )

    response = await api.post(
        "/v1/billing/checkout", headers=bearer(TOKEN), json={"tier": Tier.MACH.value}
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
            tier=Tier.MACH,
            status=SubscriptionStatus.INSTITUTIONAL,
            reason=TransitionReason.SEAT_REDEEMED,
            at=datetime.now(UTC),
        )

    response = await api.post(
        "/v1/billing/checkout", headers=bearer(TOKEN), json={"tier": Tier.MACH.value}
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
    not created an Escape price cannot sell one, and says so rather than opening a
    session against a missing price."""
    response = await api.post(
        "/v1/billing/checkout", headers=bearer(TOKEN), json={"tier": Tier.ESCAPE.value}
    )

    assert response.status_code == 503
    assert _code(response) == ErrorCode.BILLING_UNAVAILABLE
    assert gateway.checkouts == []


async def test_an_unconfigured_processor_refuses_rather_than_raising(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """The state a fresh checkout and a CI run are actually in (§32.44). The route
    answers `503` — nothing is broken about the request — rather than letting an SDK
    error reach a student as a five-hundred."""
    response = await api.post(
        "/v1/billing/checkout", headers=bearer(TOKEN), json={"tier": Tier.MACH.value}
    )

    assert response.status_code == 503
    assert _code(response) == ErrorCode.BILLING_UNAVAILABLE


async def test_checkout_needs_authentication(
    api: httpx2.AsyncClient, gateway: RecordingGateway
) -> None:
    """§5.3: every `/v1` route but the webhook is inside the authorization boundary."""
    response = await api.post("/v1/billing/checkout", json={"tier": Tier.MACH.value})

    assert response.status_code == 401
    assert gateway.checkouts == []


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
            tier=Tier.MACH,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_portal",
        )

    response = await api.post("/v1/billing/portal", headers=bearer(TOKEN))

    assert response.status_code == 200
    assert response.json()["portal_url"] == PORTAL_URL
    assert gateway.portals == ["cus_portal"]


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
            tier=Tier.MACH,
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
            tier=Tier.MACH,
            seats=2,
        )
        return provisioned.institution.id, provisioned.keys


async def test_a_valid_key_becomes_a_full_subscription(
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    keys: tuple[uuid.UUID, tuple[str, ...]],
) -> None:
    """§19.6: the seat is "a full annual Mach or Escape subscription", with exactly the
    entitlements any other student on that tier has — and the status records who is
    paying without changing what the student may do."""
    _, minted = keys

    response = await api.post("/v1/billing/redeem-key", headers=_from(1), json={"key": minted[0]})

    assert response.status_code == 200
    assert response.json()["tier"] == Tier.MACH
    assert response.json()["institution_name"] == "Jordan University of Science and Technology"

    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.tier is Tier.MACH
    assert subscription.status is SubscriptionStatus.INSTITUTIONAL
    assert subscription.billing_interval is BillingInterval.YEAR
    assert subscription.institution_seat_id is not None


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
    assert events[0].payload["data"]["tier"] == Tier.MACH.value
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
        "/v1/billing/redeem-key",
        headers={
            "Authorization": "Bearer second-token",
            "X-Forwarded-For": _from(5)["X-Forwarded-For"],
        },
        json={"key": minted[0]},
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


async def test_redeeming_needs_authentication(api: httpx2.AsyncClient) -> None:
    """A seat is claimed *by* an account, so there is no anonymous redemption to make."""
    response = await api.post("/v1/billing/redeem-key", json={"key": "AAAA-BBBB-CCCC-DDDD"})

    assert response.status_code == 401
