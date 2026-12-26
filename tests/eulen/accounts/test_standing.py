"""Suspending, closing and reopening an account, by an operator (§5.8)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from eulen.accounts.account_email import Delivery
from eulen.accounts.copy import ACCOUNT_CLOSED, ACCOUNT_SUSPENDED
from eulen.accounts.email_layout import DesignedMessage
from eulen.accounts.models import AccountAction
from eulen.accounts.send_email_hook import STATE_ATTRIBUTE
from eulen.accounts.standing import MEANING, Act
from eulen.accounts.subscriptions import (
    SubscriptionStatus,
    Tier,
    TransitionReason,
    resolve,
    transition,
)
from eulen.data.engine import Database
from tests.conftest import StubIdentityProvider, admin_signature, bearer

REASON = {
    "en": "You sold access to your account. Stop, and tell us you have.",
    "ar": "بعت حق الدخول إلى حسابك. توقّف عن ذلك وأخبرنا.",
}
BY: dict[str, Any] = {"operator": "ops@eulen", "evidence": "report R-9"}
SHUT_OUT = BY | {"reason": REASON}


class Outbox:
    """A mailer that keeps what it was asked to send, and can be down."""

    is_configured = True

    def __init__(self) -> None:
        self.answer = Delivery.SENT
        self.sent: list[DesignedMessage] = []

    async def send_designed(self, message: DesignedMessage, *, timeout: float) -> Delivery:
        del timeout
        self.sent.append(message)
        return self.answer


@pytest.fixture
def outbox(api_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> Iterator[Outbox]:
    mailer = Outbox()
    monkeypatch.setattr(getattr(api_app.state, STATE_ATTRIBUTE), "_mailer", mailer)
    yield mailer


async def _account(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, token: str = "person"
) -> uuid.UUID:
    identity.issue(token)
    return uuid.UUID((await api.get("/v1/me", headers=bearer(token))).json()["id"])


async def _act(
    api: httpx2.AsyncClient, account: uuid.UUID, action: str, body: dict[str, Any]
) -> httpx2.Response:
    path = f"/internal/v1/admin/accounts/{account}/standing/{action}"
    payload = json.dumps(body).encode()
    return await api.post(
        path,
        content=payload,
        headers={
            "X-Eulen-Admin-Signature": admin_signature(payload, method="POST", target=path),
            "Content-Type": "application/json",
        },
    )


async def _me(api: httpx2.AsyncClient, token: str = "person") -> httpx2.Response:
    return await api.get("/v1/me", headers=bearer(token))


@pytest.mark.parametrize(
    ("action", "code", "copy"),
    [
        ("suspend", "account_suspended", ACCOUNT_SUSPENDED),
        ("close", "account_closed", ACCOUNT_CLOSED),
    ],
)
async def test_an_account_shut_out_is_refused_everywhere_and_told_why(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    outbox: Outbox,
    action: str,
    code: str,
    copy: Any,
) -> None:
    account = await _account(api, identity)

    done = await _act(api, account, action, SHUT_OUT)

    assert done.status_code == 200
    assert (done.json()["changed"], done.json()["emailed"]) == (True, True)
    refused = await _me(api)
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == code
    assert refused.json()["error"]["message"] == copy.en
    (sent,) = outbox.sent
    assert REASON["en"] in sent.text
    assert "support@eulen.ai" in sent.text
    assert BY["evidence"] not in sent.text


async def test_a_review_opens_the_account_again(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, outbox: Outbox
) -> None:
    account = await _account(api, identity)
    history: list[dict[str, Any]] = []
    for action in ("suspend", "close"):
        await _act(api, account, action, SHUT_OUT)
        reopened = await _act(api, account, "reopen", BY)

        assert reopened.json()["changed"] is True
        assert (await _me(api)).status_code == 200
        history = reopened.json()["account"]["history"]

    assert [row["action"] for row in history] == ["reopened", "closed", "reopened", "suspended"]
    assert all(row["emailed_at"] for row in history)
    assert len(outbox.sent) == 4


async def test_the_email_is_in_the_persons_language(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, outbox: Outbox
) -> None:
    account = await _account(api, identity)
    await api.patch(
        "/v1/me/preferences", headers=bearer("person"), json={"preferred_language": "ar"}
    )

    await _act(api, account, "suspend", SHUT_OUT)

    (sent,) = outbox.sent
    assert REASON["ar"] in sent.text
    assert REASON["en"] not in sent.text


async def test_an_email_that_did_not_go_is_sent_by_repeating_the_act(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    outbox: Outbox,
    database: Database,
) -> None:
    account = await _account(api, identity)
    outbox.answer = Delivery.UNAVAILABLE
    first = await _act(api, account, "close", SHUT_OUT)
    assert (first.json()["changed"], first.json()["emailed"]) == (True, False)

    outbox.answer = Delivery.SENT
    second = await _act(api, account, "close", SHUT_OUT)
    third = await _act(api, account, "close", SHUT_OUT)

    assert (second.json()["changed"], second.json()["emailed"]) == (False, True)
    assert (third.json()["changed"], third.json()["emailed"]) == (False, True)
    assert len(outbox.sent) == 2
    assert outbox.sent[0].idempotency_key == outbox.sent[1].idempotency_key
    async with database.session() as session:
        rows = await session.scalars(select(AccountAction).where(AccountAction.user_id == account))
        assert len(rows.all()) == 1


async def test_repeating_an_act_with_another_reason_is_refused(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, outbox: Outbox
) -> None:
    """The person was given the first one. A second, kept nowhere, would look accepted."""
    account = await _account(api, identity)
    await _act(api, account, "suspend", SHUT_OUT)
    another = {**SHUT_OUT, "reason": {**REASON, "en": "A different reason."}}

    refused = await _act(api, account, "suspend", another)

    assert refused.status_code == 409
    assert len(outbox.sent) == 1
    again = await _act(api, account, "suspend", SHUT_OUT)
    assert again.status_code == 200
    assert [row["reason_en"] for row in again.json()["account"]["history"]] == [REASON["en"]]


@pytest.mark.parametrize(
    ("answers", "accepted"),
    [
        ([Delivery.REFUSED], True),
        ([Delivery.RATE_LIMITED], True),
        ([Delivery.UNAVAILABLE], False),
        # The second is refused because the first, whose answer was lost, went.
        ([Delivery.UNAVAILABLE, Delivery.REFUSED], False),
    ],
)
async def test_a_reason_the_person_cannot_have_been_given_can_be_corrected(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    outbox: Outbox,
    answers: list[Delivery],
    accepted: bool,
) -> None:
    account = await _account(api, identity)
    for answer in answers:
        outbox.answer = answer
        await _act(api, account, "suspend", SHUT_OUT)
    outbox.answer = Delivery.SENT
    corrected = {**SHUT_OUT, "reason": {**REASON, "en": "The corrected reason."}}

    answered = await _act(api, account, "suspend", corrected)

    if not accepted:
        assert answered.status_code == 409
        assert "nobody knows" in answered.json()["detail"]
        assert len(outbox.sent) == len(answers)
        return
    assert (answered.json()["changed"], answered.json()["emailed"]) == (True, True)
    assert "The corrected reason." in outbox.sent[-1].text
    assert outbox.sent[-1].idempotency_key != outbox.sent[0].idempotency_key
    history = answered.json()["account"]["history"]
    assert [row["reason_en"] for row in history] == ["The corrected reason.", REASON["en"]]
    assert [row["emailed_at"] is not None for row in history] == [True, False]


@pytest.mark.parametrize("other", [Delivery.SENT, Delivery.UNAVAILABLE])
async def test_a_refused_attempt_forgets_nothing_of_another_made_meanwhile(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    outbox: Outbox,
    monkeypatch: pytest.MonkeyPatch,
    other: Delivery,
) -> None:
    account = await _account(api, identity)
    outbox.answer = Delivery.REFUSED
    await _act(api, account, "suspend", SHUT_OUT)
    attempts = 0

    async def send(message: DesignedMessage, *, timeout: float) -> Delivery:
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            return other
        await _act(api, account, "suspend", SHUT_OUT)
        return Delivery.REFUSED

    monkeypatch.setattr(outbox, "send_designed", send)
    await _act(api, account, "suspend", SHUT_OUT)
    assert attempts == 2

    corrected = {**SHUT_OUT, "reason": {**REASON, "en": "The corrected reason."}}
    assert (await _act(api, account, "suspend", corrected)).status_code == 409
    assert attempts == 2


async def test_opening_an_account_forgets_that_its_plan_was_asked_to_end(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, outbox: Outbox, database: Database
) -> None:
    """The plan can be set to renew while it is open, whether or not Stripe's word of it arrives,
    and a second closure must ask Stripe again (`billing.departures`)."""
    account = await _account(api, identity)
    await _act(api, account, "close", SHUT_OUT)
    async with database.session() as session:
        plan = await transition(
            session,
            account,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_subscription_id="sub_theirs",
        )
        plan.departure_end_requested_for = "sub_theirs"

    await _act(api, account, "reopen", BY)

    async with database.session() as session:
        assert (await resolve(session, account)).departure_end_requested_for is None


async def test_a_suspended_account_can_be_closed_but_not_the_reverse(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, outbox: Outbox
) -> None:
    account = await _account(api, identity)
    await _act(api, account, "suspend", SHUT_OUT)
    closed = await _act(api, account, "close", SHUT_OUT)
    assert closed.json()["account"]["suspended_at"] is None
    assert closed.json()["account"]["closed_at"] is not None

    refused = await _act(api, account, "suspend", SHUT_OUT)

    assert refused.status_code == 409
    assert (await _me(api)).json()["error"]["code"] == "account_closed"


@pytest.mark.parametrize("action", [Act.SUSPENDED, Act.CLOSED])
def test_whoever_is_shut_out_is_told_they_can_still_delete_the_account(action: Act) -> None:
    assert "delete the account" in MEANING[action].en
    assert "حذف الحساب" in MEANING[action].ar


async def test_reopening_an_account_nobody_shut_out_does_nothing(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, outbox: Outbox
) -> None:
    account = await _account(api, identity)

    answer = await _act(api, account, "reopen", BY)

    assert answer.json()["changed"] is False
    assert answer.json()["account"]["history"] == []
    assert outbox.sent == []


async def test_a_person_shut_out_can_still_delete_the_account(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, outbox: Outbox
) -> None:
    account = await _account(api, identity)
    await _act(api, account, "suspend", SHUT_OUT)

    assert (await api.delete("/v1/me", headers=bearer("person"))).status_code == 204

    assert (await _me(api)).json()["error"]["code"] == "account_deleted"
    assert (await _act(api, account, "reopen", BY)).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        BY,
        BY | {"reason": {"en": "Only English"}},
        BY | {"reason": {"en": " ", "ar": "سبب"}},
        {"operator": "ops@eulen", "reason": REASON},
    ],
)
async def test_an_account_is_not_shut_out_without_a_reason_in_both_languages_and_evidence(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    outbox: Outbox,
    body: dict[str, Any],
) -> None:
    account = await _account(api, identity)

    assert (await _act(api, account, "suspend", body)).status_code == 422

    assert (await _me(api)).status_code == 200
    assert outbox.sent == []


async def test_an_unknown_account_is_not_found(api: httpx2.AsyncClient, outbox: Outbox) -> None:
    assert (await _act(api, uuid.uuid4(), "suspend", SHUT_OUT)).status_code == 404
