"""The processor boundary's half of §19.6's personal-card fallback (§32.101).

**Stripe is never called**, for `test_stripe_gateway.py`'s reason: the SDK client is replaced
by stubs that record what was sent, so what is asserted is the part only this backend decides
— the parameters it composes for an off-session charge, and how it reads Stripe's answer.

The classification is the point. An off-session charge is the one money movement this backend
starts on its own initiative, and the sweep that starts it acts on three outcomes: `CHARGED`
moves the student to the plan they consented to, `REFUSED` pauses the seat at once (founder,
2026-10-22), and `UNAVAILABLE` retries under the same idempotency key. An error filed under
the wrong one of those either pauses a consenting student because Stripe was down, or retries
a decline the bank has already given its answer to.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
import stripe

from eulen.billing.gateway import (
    FallbackOutcome,
    ProcessorNotConfiguredError,
    ProcessorUnavailableError,
)
from eulen.billing.stripe_gateway import SETUP_CURRENCY, StripeGateway
from tests.eulen.billing.test_stripe_gateway import gateway, unreachable

PERIOD_END = 1_900_000_000
"""The first period's end a recorded subscription reports, on its item (the pinned API)."""


class Recorder:
    """One SDK service, answering every method from what the test gave it and recording the
    arguments each call carried."""

    def __init__(self, answer: object = None, error: Exception | None = None) -> None:
        self.answer = answer
        self.error = error
        self.calls: list[tuple[Any, ...]] = []

    async def _answer(self, *arguments: Any) -> Any:
        self.calls.append(arguments)
        if self.error is not None:
            raise self.error
        return self.answer

    async def create_async(self, *arguments: Any) -> Any:
        return await self._answer(*arguments)

    async def retrieve_async(self, *arguments: Any) -> Any:
        return await self._answer(*arguments)

    async def update_async(self, *arguments: Any) -> Any:
        return await self._answer(*arguments)

    async def list_async(self, *arguments: Any) -> Any:
        return await self._answer(*arguments)


def fallback_gateway(
    *,
    subscriptions: Recorder | None = None,
    customers: Recorder | None = None,
    setup_intents: Recorder | None = None,
    sessions: Recorder | None = None,
    checkout: bool = True,
) -> StripeGateway:
    """A keyed gateway whose client is the recorders, with Checkout's return URLs set or not."""
    urls: dict[str, object] = (
        {
            "checkout_success_url": "https://app.eulen.ai/billing/done",
            "checkout_cancel_url": "https://app.eulen.ai/billing/cancelled",
        }
        if checkout
        else {}
    )
    built = gateway(secret_key="sk_test_unreachable", **urls)
    built._client = cast(
        stripe.StripeClient,
        SimpleNamespace(
            v1=SimpleNamespace(
                subscriptions=subscriptions or Recorder(),
                customers=customers or Recorder(),
                setup_intents=setup_intents or Recorder(),
                checkout=SimpleNamespace(sessions=sessions or Recorder()),
            )
        ),
    )
    return built


def subscription(status: str = "active", *, items: bool = True) -> SimpleNamespace:
    """A created subscription as the SDK returns it: its period on its first item."""
    data = [SimpleNamespace(current_period_end=PERIOD_END)] if items else []
    return SimpleNamespace(id="sub_fallback_1", status=status, items=SimpleNamespace(data=data))


async def start(built: StripeGateway) -> Any:
    return await built.start_fallback_subscription(
        customer_id="cus_student",
        price_id="price_plus_month",
        payment_method_id="pm_saved",
        metadata={"eulen_user_id": "user-1", "eulen_purpose": "seat_fallback"},
        idempotency_key="eulen-seat-fallback:row-1",
    )


# ------------------------------------------------------------- the off-session charge ---


async def test_the_fallback_is_an_off_session_charge_that_fails_rather_than_lingers() -> None:
    """`off_session` tells the card network the student is not present; `error_if_incomplete`
    makes a declined or authentication-needing payment fail the request instead of leaving an
    unpaid subscription behind. The key goes with it, so a retry returns the first answer."""
    subscriptions = Recorder(answer=subscription())

    attempt = await start(fallback_gateway(subscriptions=subscriptions))

    parameters, options = subscriptions.calls[0]
    assert parameters == {
        "customer": "cus_student",
        "items": [{"price": "price_plus_month"}],
        "default_payment_method": "pm_saved",
        "off_session": True,
        "payment_behavior": "error_if_incomplete",
        "metadata": {"eulen_user_id": "user-1", "eulen_purpose": "seat_fallback"},
    }
    assert options == {"idempotency_key": "eulen-seat-fallback:row-1"}
    assert attempt.outcome is FallbackOutcome.CHARGED
    assert attempt.subscription_id == "sub_fallback_1"
    assert attempt.status == "active"
    assert attempt.period_end == datetime.fromtimestamp(PERIOD_END, tz=UTC)
    assert attempt.failure is None


async def test_a_subscription_with_no_item_reports_no_period() -> None:
    """The period is read from the item, and an item-less answer is not one to invent a
    date for."""
    attempt = await start(
        fallback_gateway(subscriptions=Recorder(answer=subscription(items=False)))
    )

    assert attempt.outcome is FallbackOutcome.CHARGED
    assert attempt.period_end is None


async def test_a_declined_card_is_refused_with_its_code_and_nothing_more() -> None:
    """A decline is final (founder, 2026-10-22), and the record keeps the error's class and
    code — never its message, which can carry card details."""
    declined = stripe.CardError("Your card was declined.", None, "card_declined")  # type: ignore[no-untyped-call]

    attempt = await start(fallback_gateway(subscriptions=Recorder(error=declined)))

    assert attempt.outcome is FallbackOutcome.REFUSED
    assert attempt.failure == "CardError:card_declined"
    assert attempt.subscription_id is None
    assert "declined." not in (attempt.failure or "")


async def test_a_bank_asking_for_authentication_is_refused_too() -> None:
    """The student is not there to authenticate, so the seat pauses rather than waiting on a
    challenge nobody will answer; they resubscribe on-session, where Checkout handles it."""
    challenged = stripe.CardError("Authentication required.", None, "authentication_required")  # type: ignore[no-untyped-call]

    attempt = await start(fallback_gateway(subscriptions=Recorder(error=challenged)))

    assert attempt.outcome is FallbackOutcome.REFUSED
    assert attempt.failure == "CardError:authentication_required"


@pytest.mark.parametrize(
    ("error", "failure"),
    [
        (
            stripe.InvalidRequestError("No such payment method.", None, code="resource_missing"),  # type: ignore[no-untyped-call]
            "InvalidRequestError:resource_missing",
        ),
    ],
)
async def test_a_request_stripe_will_not_accept_is_refused(
    error: stripe.StripeError, failure: str
) -> None:
    """A detached card, a removed price, a key reused with different parameters — none of
    them is accepted on a retry either, so retrying would only delay the pause."""
    attempt = await start(fallback_gateway(subscriptions=Recorder(error=error)))

    assert attempt.outcome is FallbackOutcome.REFUSED
    assert attempt.failure == failure


@pytest.mark.parametrize(
    "error",
    [
        unreachable(),
        stripe.RateLimitError("Too many requests."),
        stripe.APIError("Stripe had a problem."),
    ],
    ids=["connection", "rate_limit", "api"],
)
async def test_no_answer_from_stripe_is_unavailable_not_refused(error: stripe.StripeError) -> None:
    """Stripe being down is not the student's card being refused. These are retried under
    the same key — nothing was saved against it — until the window closes, rather than
    pausing a student who consented."""
    attempt = await start(fallback_gateway(subscriptions=Recorder(error=error)))

    assert attempt.outcome is FallbackOutcome.UNAVAILABLE
    assert attempt.failure == type(error).__name__
    assert attempt.key_spent is False


@pytest.mark.parametrize(
    "error",
    [
        stripe.APIError("Stripe had a problem.", http_status=500),
        stripe.IdempotencyError("Keys for idempotent requests can only be used once."),
    ],
    ids=["server_error", "idempotency"],
)
async def test_an_answer_saved_against_the_key_retires_it(error: stripe.StripeError) -> None:
    """Stripe saves its own 5xx against the key and replays it to every retry, and a key it
    will not accept again never succeeds: unavailable, with the key marked spent, so the next
    attempt searches and then uses a new one."""
    attempt = await start(fallback_gateway(subscriptions=Recorder(error=error)))

    assert attempt.outcome is FallbackOutcome.UNAVAILABLE
    assert attempt.key_spent is True


async def test_a_search_finds_the_subscription_an_attempt_made_by_its_row() -> None:
    """Matched on the metadata the attempt was sent with, among the customer's own
    subscriptions — the one way a success hidden behind a 5xx is found before a second."""
    made = subscription()
    made.metadata = stripe.StripeObject.construct_from({"eulen_seat_fallback": "row-1"}, "sk_test")
    other = subscription()
    other.id = "sub_other"
    other.metadata = stripe.StripeObject.construct_from({}, "sk_test")
    subscriptions = Recorder(answer=SimpleNamespace(data=[other, made]))

    found = await fallback_gateway(subscriptions=subscriptions).find_fallback_subscription(
        customer_id="cus_student", metadata_key="eulen_seat_fallback", metadata_value="row-1"
    )

    assert found is not None
    assert (found.outcome, found.subscription_id) == (FallbackOutcome.CHARGED, "sub_fallback_1")
    (parameters,) = subscriptions.calls[0]
    assert parameters == {"customer": "cus_student", "status": "all", "limit": 100}


async def test_a_search_that_finds_nothing_says_so_and_one_that_fails_raises() -> None:
    """ "Not found" is said only by Stripe: a search that could not ask raises, so the sweep
    retries rather than charging under a new key while a success may exist."""
    empty = fallback_gateway(subscriptions=Recorder(answer=SimpleNamespace(data=[])))
    failing = fallback_gateway(subscriptions=Recorder(error=unreachable()))
    arguments = {
        "customer_id": "cus_student",
        "metadata_key": "eulen_seat_fallback",
        "metadata_value": "row-1",
    }

    assert await empty.find_fallback_subscription(**arguments) is None
    with pytest.raises(ProcessorUnavailableError):
        await failing.find_fallback_subscription(**arguments)


@pytest.mark.parametrize("status", ["incomplete", "past_due", "unpaid"])
async def test_a_subscription_stripe_was_not_paid_for_is_not_a_plan_carrying_on(
    status: str,
) -> None:
    """Unreachable under `error_if_incomplete`, and refused if it is ever reached — with the
    subscription named, so the record says what Stripe holds."""
    attempt = await start(fallback_gateway(subscriptions=Recorder(answer=subscription(status))))

    assert attempt.outcome is FallbackOutcome.REFUSED
    assert attempt.subscription_id == "sub_fallback_1"
    assert attempt.status == status
    assert attempt.failure == f"status:{status}"


# ------------------------------------------------ what still charges a customer ---


def listed(*statuses: str, has_more: bool = False) -> SimpleNamespace:
    """A page of a customer's subscriptions, one per status, as the SDK returns it."""
    return SimpleNamespace(
        data=[
            SimpleNamespace(id=f"sub_{number}_{status}", status=status)
            for number, status in enumerate(statuses)
        ],
        has_more=has_more,
    )


async def test_the_subscriptions_still_charging_a_customer_are_the_ones_named() -> None:
    """Asked before a free plan is granted (§19.7). Every subscription not cancelled is listed;
    one that is over, or was never paid for, is not live, and every other status is — a
    retry, an unpaid invoice or a pause each still stands at Stripe."""
    subscriptions = Recorder(
        answer=listed(
            "active",
            "trialing",
            "past_due",
            "unpaid",
            "paused",
            "incomplete",
            "incomplete_expired",
            "canceled",
            "a_status_added_later",
        )
    )

    live = await fallback_gateway(subscriptions=subscriptions).live_subscriptions("cus_student")

    assert live == (
        "sub_0_active",
        "sub_1_trialing",
        "sub_2_past_due",
        "sub_3_unpaid",
        "sub_4_paused",
        "sub_8_a_status_added_later",
    )
    assert subscriptions.calls == [({"customer": "cus_student", "limit": 100},)]


async def test_a_customer_with_nothing_running_or_unknown_to_stripe_has_no_live_subscription() -> (
    None
):
    none = fallback_gateway(subscriptions=Recorder(answer=listed("canceled")))
    missing = stripe.InvalidRequestError("No such customer.", "customer", code="resource_missing")  # type: ignore[no-untyped-call]
    gone = fallback_gateway(subscriptions=Recorder(error=missing))

    assert await none.live_subscriptions("cus_student") == ()
    assert await gone.live_subscriptions("cus_student") == ()


@pytest.mark.parametrize(
    "answer",
    [
        Recorder(error=unreachable()),
        Recorder(error=stripe.InvalidRequestError("Invalid.", "customer")),  # type: ignore[no-untyped-call]
        Recorder(error=stripe.AuthenticationError("Invalid API key.")),
        Recorder(answer=listed("canceled", has_more=True)),
    ],
    ids=["unreachable", "refused", "bad_key", "more_than_a_page"],
)
async def test_live_subscriptions_are_never_guessed_where_stripe_could_not_say(
    answer: Recorder,
) -> None:
    """ "None" is said only by Stripe: a grant decided on a guess could leave a card charged
    beside a free plan."""
    with pytest.raises(ProcessorUnavailableError):
        await fallback_gateway(subscriptions=answer).live_subscriptions("cus_student")


async def test_live_subscriptions_cannot_be_asked_without_a_key() -> None:
    with pytest.raises(ProcessorNotConfiguredError):
        await gateway(secret_key=None).live_subscriptions("cus_student")


# ------------------------------------------------------------------ the saved card ---


async def test_the_default_card_is_read_as_an_id() -> None:
    customers = Recorder(
        answer=SimpleNamespace(invoice_settings=SimpleNamespace(default_payment_method="pm_1"))
    )

    assert await fallback_gateway(customers=customers).default_payment_method("cus_1") == "pm_1"
    assert customers.calls == [("cus_1",)]


async def test_an_expanded_default_card_is_read_as_its_id() -> None:
    """Stripe sends an object where an id belongs whenever expansion was asked for."""
    customers = Recorder(
        answer=SimpleNamespace(
            invoice_settings=SimpleNamespace(default_payment_method=SimpleNamespace(id="pm_2"))
        )
    )

    assert await fallback_gateway(customers=customers).default_payment_method("cus_1") == "pm_2"


@pytest.mark.parametrize(
    "customer",
    [
        SimpleNamespace(invoice_settings=SimpleNamespace(default_payment_method=None)),
        SimpleNamespace(invoice_settings=None),
        SimpleNamespace(deleted=True, invoice_settings=None),
    ],
    ids=["no_default", "no_settings", "deleted"],
)
async def test_no_card_on_file_is_none(customer: SimpleNamespace) -> None:
    """The honest "no card" the sweep pauses on — including a customer that no longer exists."""
    built = fallback_gateway(customers=Recorder(answer=customer))

    assert await built.default_payment_method("cus_1") is None


async def test_a_card_stripe_cannot_read_is_unavailable_not_absent() -> None:
    """A student who consented must not be paused because Stripe was down, so the failure is
    raised for the caller to retry rather than reported as no card."""
    built = fallback_gateway(customers=Recorder(error=unreachable()))

    with pytest.raises(ProcessorUnavailableError):
        await built.default_payment_method("cus_1")


def setup_intent(
    *, status: str = "succeeded", method: object = "pm_new", customer: object = "cus_1"
) -> SimpleNamespace:
    return SimpleNamespace(status=status, payment_method=method, customer=customer)


async def test_a_completed_setup_makes_its_card_the_customers_default() -> None:
    """What the off-session charge reads (`default_payment_method`) is what the setup the
    student completed saved — set on the customer, for invoices."""
    intents = Recorder(answer=setup_intent())
    customers = Recorder(answer=SimpleNamespace(id="cus_1"))

    adopted = await fallback_gateway(customers=customers, setup_intents=intents).adopt_setup(
        "seti_1"
    )

    assert adopted is True
    assert intents.calls == [("seti_1",)]
    assert customers.calls == [
        ("cus_1", {"invoice_settings": {"default_payment_method": "pm_new"}})
    ]


async def test_an_expanded_setup_is_adopted_by_its_ids() -> None:
    intents = Recorder(
        answer=setup_intent(method=SimpleNamespace(id="pm_x"), customer=SimpleNamespace(id="cus_x"))
    )
    customers = Recorder(answer=SimpleNamespace(id="cus_x"))

    assert await fallback_gateway(customers=customers, setup_intents=intents).adopt_setup("seti_1")
    assert customers.calls[0][0] == "cus_x"
    assert customers.calls[0][1]["invoice_settings"]["default_payment_method"] == "pm_x"


@pytest.mark.parametrize(
    "intent",
    [
        setup_intent(status="requires_payment_method"),
        setup_intent(method=None),
        setup_intent(customer=None),
    ],
    ids=["not_succeeded", "no_card", "no_customer"],
)
async def test_a_setup_with_nothing_to_adopt_changes_nothing(intent: SimpleNamespace) -> None:
    """A setup that did not save a card to a customer leaves the customer's default as it
    was — and is not an error worth retrying the webhook for."""
    customers = Recorder()

    built = fallback_gateway(customers=customers, setup_intents=Recorder(answer=intent))

    assert await built.adopt_setup("seti_1") is False
    assert customers.calls == []


async def test_a_setup_stripe_cannot_read_is_retried() -> None:
    built = fallback_gateway(setup_intents=Recorder(error=unreachable()))

    with pytest.raises(ProcessorUnavailableError):
        await built.adopt_setup("seti_1")


async def test_a_default_stripe_cannot_write_is_retried() -> None:
    """Retried rather than dropped: a consent left with no card behind it would pause the
    seat the student asked to keep."""
    built = fallback_gateway(
        setup_intents=Recorder(answer=setup_intent()), customers=Recorder(error=unreachable())
    )

    with pytest.raises(ProcessorUnavailableError):
        await built.adopt_setup("seti_1")


# ------------------------------------------------------- the setup session and customer ---


async def test_a_setup_session_saves_a_card_against_the_students_own_customer() -> None:
    """Setup mode, in the currency the plans are priced in, with the metadata on the session
    and on its setup intent — so the completion webhook can tell the fallback's setup from
    anything else and adopt it."""
    sessions = Recorder(answer=SimpleNamespace(url="https://checkout.stripe.test/setup"))
    metadata = {"eulen_user_id": "user-1", "eulen_purpose": "seat_fallback"}

    url = await fallback_gateway(sessions=sessions).setup_session(
        customer_id="cus_1", metadata=metadata
    )

    assert url == "https://checkout.stripe.test/setup"
    (parameters,) = sessions.calls[0]
    assert parameters == {
        "mode": "setup",
        "currency": SETUP_CURRENCY,
        "customer": "cus_1",
        "success_url": "https://app.eulen.ai/billing/done",
        "cancel_url": "https://app.eulen.ai/billing/cancelled",
        "metadata": metadata,
        "setup_intent_data": {"metadata": metadata},
    }
    assert SETUP_CURRENCY == "usd"


async def test_no_setup_session_opens_without_checkout_configured() -> None:
    sessions = Recorder(answer=SimpleNamespace(url="https://checkout.stripe.test/setup"))

    built = fallback_gateway(sessions=sessions, checkout=False)

    assert await built.setup_session(customer_id="cus_1", metadata={}) is None
    assert sessions.calls == []


async def test_a_failed_setup_session_is_an_honest_none() -> None:
    built = fallback_gateway(sessions=Recorder(error=unreachable()))

    assert await built.setup_session(customer_id="cus_1", metadata={}) is None


async def test_a_customer_is_created_once_per_account() -> None:
    """The key is the account's own, so two consents racing create one customer."""
    customers = Recorder(answer=SimpleNamespace(id="cus_new"))

    created = await fallback_gateway(customers=customers).create_customer(
        email="student@example.edu.jo",
        metadata={"eulen_user_id": "user-1"},
        idempotency_key="eulen-customer:user-1",
    )

    assert created == "cus_new"
    assert customers.calls == [
        (
            {"metadata": {"eulen_user_id": "user-1"}, "email": "student@example.edu.jo"},
            {"idempotency_key": "eulen-customer:user-1"},
        )
    ]


async def test_a_customer_with_no_address_is_created_without_one() -> None:
    """An absent email is omitted, never sent as a null Stripe would reject."""
    customers = Recorder(answer=SimpleNamespace(id="cus_new"))

    await fallback_gateway(customers=customers).create_customer(
        email=None, metadata={"eulen_user_id": "user-1"}, idempotency_key="eulen-customer:user-1"
    )

    parameters, _ = customers.calls[0]
    assert "email" not in parameters


async def test_a_customer_stripe_cannot_create_is_none() -> None:
    built = fallback_gateway(customers=Recorder(error=unreachable()))

    assert (
        await built.create_customer(email=None, metadata={}, idempotency_key="eulen-customer:u")
        is None
    )


# ------------------------------------------------------------- the late renewal's end ---


async def test_a_redundant_fallback_ends_at_its_period_end() -> None:
    """The student keeps the month they paid for; nothing is refunded or prorated (founder,
    2026-10-22). Keyed, so a repeated sweep sends the same request."""
    subscriptions = Recorder(answer=subscription())

    ended = await fallback_gateway(subscriptions=subscriptions).end_at_period_end(
        "sub_fallback_1", idempotency_key="eulen-seat-fallback:row-1:end"
    )

    assert ended is True
    assert subscriptions.calls == [
        (
            "sub_fallback_1",
            {"cancel_at_period_end": True},
            {"idempotency_key": "eulen-seat-fallback:row-1:end"},
        )
    ]


async def test_a_subscription_stripe_no_longer_has_counts_as_ended() -> None:
    """Asking again forever would not change that."""
    gone = stripe.InvalidRequestError("No such subscription.", None, code="resource_missing")  # type: ignore[no-untyped-call]

    built = fallback_gateway(subscriptions=Recorder(error=gone))

    assert await built.end_at_period_end("sub_gone", idempotency_key="k") is True


@pytest.mark.parametrize(
    ("read", "ended"),
    [
        (Recorder(answer=subscription("canceled")), True),
        (Recorder(answer=subscription("incomplete_expired")), True),
        (Recorder(answer=subscription("active")), False),
        (Recorder(error=unreachable()), False),
    ],
    ids=["cancelled", "never-paid", "still-running", "unreadable"],
)
async def test_a_refused_end_counts_only_when_the_subscription_is_over(
    read: Recorder, ended: bool
) -> None:
    """Stripe refuses for reasons that have nothing to do with being over, a schedule managing
    the subscription among them. Read as ended, a deleted account's card would go on being
    charged with nobody told."""
    refused = stripe.InvalidRequestError("Managed by a schedule.", None)  # type: ignore[no-untyped-call]
    subscriptions = SimpleNamespace(
        update_async=Recorder(error=refused).update_async, retrieve_async=read.retrieve_async
    )
    built = fallback_gateway(subscriptions=cast(Recorder, subscriptions))

    assert await built.end_at_period_end("sub_fallback_1", idempotency_key="k") is ended


async def test_an_end_stripe_did_not_answer_is_asked_again() -> None:
    built = fallback_gateway(subscriptions=Recorder(error=unreachable()))

    assert await built.end_at_period_end("sub_fallback_1", idempotency_key="k") is False
