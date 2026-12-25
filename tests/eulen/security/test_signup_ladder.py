"""§6.3's ladder end to end, through the real authorization dependency.

This is where the Phase 3 verification item **"Turnstile verification failure emits the
correct abuse signal"** is asserted, and it is asserted through the whole path — a real
request, the real correlation query, the real Turnstile verifier against a stub endpoint,
the real refusal, and the real outbox row — because every one of those links is a place
the signal could be lost.

The correlation is driven over its threshold by creating accounts through the ordinary
signup path rather than by inserting rows, so what is exercised is the behaviour a fleet
of scripted signups would actually produce.

**A disposable-address hit never blocks anything** (§5.1), and that too is asserted here
rather than only at the classification layer: the account is created, and the signal is
emitted beside it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx2
from fastapi import FastAPI, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import Environment, load_settings
from eulen.accounts.dependencies import STATE_ATTRIBUTE, _provision
from eulen.accounts.errors import ErrorCode
from eulen.accounts.events.outbox import EventType, OutboundEvent
from eulen.accounts.models import User
from eulen.security.abuse import DEVICE_SIGNAL_HEADER, AbuseSignal, DeviceSignal
from eulen.security.email_domains import DisposableDomainRepository
from eulen.security.turnstile import TOKEN_HEADER
from tests.conftest import StubIdentityProvider, bearer, set_turnstile

SETTINGS = load_settings(Environment.TEST)
"""The documented defaults the application is actually wired with.

Read from the settings surface rather than restated, so these tests drive the ladder to
whatever threshold the deployment is configured for instead of to a number copied into a
test file (§6.3 numbers neither `N` nor `M`).
"""

DEVICE = "shared-device"


def _headers(token: str, *, turnstile: str | None = None) -> dict[str, str]:
    headers = {**bearer(token), DEVICE_SIGNAL_HEADER: DEVICE}
    if turnstile is not None:
        headers[TOKEN_HEADER] = turnstile
    return headers


async def _signups(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, count: int, *, start: int = 0
) -> None:
    """Create `count` accounts from one device, through the ordinary first-request path.

    Every one carries a Turnstile token, because past the challenge threshold the ladder
    demands one — and the `api` fixture's Turnstile endpoint accepts by default, which is
    what a student answering a challenge looks like. Driving the correlation up through
    real signups rather than inserted rows is the point: what is exercised is the
    behaviour a fleet of scripted signups would actually produce.
    """
    for index in range(start, start + count):
        token = f"token-{index}"
        identity.issue(token, subject=f"subject-{index}", email=f"student{index}@example.com")
        response = await api.get("/v1/me", headers=_headers(token, turnstile="answered"))
        assert response.status_code == 200, response.text


async def _events(session: AsyncSession, event_type: EventType) -> list[dict[str, Any]]:
    rows = (
        (
            await session.execute(
                select(OutboundEvent).where(OutboundEvent.event_type == event_type.value)
            )
        )
        .scalars()
        .all()
    )
    return [dict(row.payload) for row in rows]


# ------------------------------------------------------------- the ordinary path ---


async def test_an_uncorrelated_signup_is_never_challenged(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """Abuse prevention that makes signup feel adversarial undercuts the whole product's
    posture (§12.5), so the first rung must not fire on a first account."""
    identity.issue("first", email="student@example.com")

    response = await api.get("/v1/me", headers=_headers("first"))

    assert response.status_code == 200


async def test_a_registration_tells_track_a_about_it(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """§23.3: the outbox row is written in the same transaction as the state change that
    caused it, so an account cannot exist without the event that announces it."""
    identity.issue("first", email="student@just.edu.jo")
    response = await api.get("/v1/me", headers=_headers("first"))

    payloads = await _events(session, EventType.USER_REGISTERED)
    assert len(payloads) == 1
    # The published shape in full (§4 of `docs/integration-eulen.md`): the three profile
    # fields are present and null, because registration sets none of them.
    assert payloads[0]["data"] == {
        "user_id": response.json()["id"],
        # §5.1: the field exists for this event and for nothing else.
        "institutional_email_detected": True,
        "role": None,
        "university": None,
        "major": None,
    }


# ---------------------------------------------------------------- the first rung ---


async def test_crossing_the_device_threshold_demands_a_challenge(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """§6.3's first rung, reached by real signups rather than by inserted rows.

    The request below carries no Turnstile token, so the challenge is unanswered and the
    signup is refused — which is what "escalate through a Turnstile challenge" means on
    the wire.
    """
    await _signups(api, identity, SETTINGS.abuse_device_account_threshold)

    identity.issue("over", subject="subject-over", email="over@example.com")
    response = await api.get("/v1/me", headers=_headers("over"))

    assert response.status_code == 403
    assert response.json()["error"]["code"] == ErrorCode.CAPTCHA_REQUIRED.value


async def test_a_failed_challenge_emits_the_captcha_signal(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    session: AsyncSession,
) -> None:
    """The Phase 3 verification item, end to end.

    §6.1: "Verification is server-side; a failure emits an `abuse.flag_raised` event with
    `signal: "captcha_failed"`." Every link in that sentence is exercised — a real
    request, the real correlation query, the real verifier against a refusing endpoint,
    the real refusal, and the real outbox row.
    """
    await _signups(api, identity, SETTINGS.abuse_device_account_threshold)
    set_turnstile(api_app, succeeds=False)

    identity.issue("over", subject="subject-over", email="over@example.com")
    response = await api.get(
        "/v1/me", headers=_headers("over", turnstile="a-token-cloudflare-rejects")
    )

    assert response.json()["error"]["code"] == ErrorCode.CAPTCHA_REQUIRED.value
    payloads = await _events(session, EventType.ABUSE_FLAG_RAISED)
    assert [payload["data"]["signal"] for payload in payloads] == [AbuseSignal.CAPTCHA_FAILED.value]


async def test_asking_for_the_challenge_records_the_attempt_and_flags_nobody(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """A client learns that it must show the challenge from this refusal, so every student on a
    shared machine is refused once before they can answer. That is not a failed challenge."""
    await _signups(api, identity, SETTINGS.abuse_device_account_threshold)

    identity.issue("over", subject="subject-over", email="over@example.com")
    response = await api.get("/v1/me", headers=_headers("over"))

    assert response.json()["error"]["code"] == ErrorCode.CAPTCHA_REQUIRED.value
    assert await _events(session, EventType.ABUSE_FLAG_RAISED) == []
    unattributed = select(DeviceSignal).where(DeviceSignal.observed_user_id.is_(None))
    assert len((await session.scalars(unattributed)).all()) == 1


async def test_a_passing_challenge_lets_the_account_through(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """The rung is a challenge, not a block. A student on a shared campus machine who
    answers it gets their account."""
    await _signups(api, identity, SETTINGS.abuse_device_account_threshold)
    identity.issue("over", subject="subject-over", email="over@example.com")

    response = await api.get("/v1/me", headers=_headers("over", turnstile="a-real-token"))

    assert response.status_code == 200


async def test_a_request_beaten_to_its_own_account_is_served_not_refused(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """Two first requests of one sign-up arrive together. The one that made the account took the
    device to a limit, and the other had already looked for the account and not found it."""
    await _signups(api, identity, SETTINGS.abuse_device_account_threshold)
    request = Request(
        {
            "type": "http",
            "headers": [(DEVICE_SIGNAL_HEADER.lower().encode(), DEVICE.encode())],
            "client": ("127.0.0.1", 1),
        }
    )
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)

    served = await _provision(request, runtime, identity.identities["token-0"], datetime.now(UTC))

    assert served.email == "student0@example.com"
    assert await _events(session, EventType.ABUSE_FLAG_RAISED) == []


async def test_a_refused_signup_is_still_correlated(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """A refusal that left no trace would make the next attempt look like a first one,
    and the ladder would never escalate past its first rung."""
    await _signups(api, identity, SETTINGS.abuse_device_account_threshold)
    identity.issue("over", subject="subject-over", email="over@example.com")
    await api.get("/v1/me", headers=_headers("over"))

    accounts = (await session.execute(select(User))).scalars().all()
    assert len(accounts) == SETTINGS.abuse_device_account_threshold


# --------------------------------------------------------------- the second rung ---


async def test_crossing_the_block_threshold_refuses_to_provision(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """§6.3's soft block. The account exists at the identity provider either way — this
    backend does not host signup (§5.2) — so the block is Eulen declining to create
    product state, which is reversible rather than destructive."""
    await _signups(api, identity, SETTINGS.abuse_device_account_block_threshold)

    identity.issue("over", subject="subject-over", email="over@example.com")
    response = await api.get("/v1/me", headers=_headers("over"))

    assert response.status_code == 403
    assert response.json()["error"]["code"] == ErrorCode.ACCOUNT_RESTRICTED.value


async def test_the_soft_block_emits_the_device_reuse_signal(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """§6.3 names this value verbatim, and Track A's contract is Eulen's to implement as
    published rather than to negotiate (§23.2)."""
    await _signups(api, identity, SETTINGS.abuse_device_account_block_threshold)
    identity.issue("over", subject="subject-over", email="over@example.com")

    await api.get("/v1/me", headers=_headers("over"))

    payloads = await _events(session, EventType.ABUSE_FLAG_RAISED)
    assert [payload["data"]["signal"] for payload in payloads] == [
        AbuseSignal.DEVICE_FINGERPRINT_REUSE.value
    ]


async def test_a_soft_block_is_not_lifted_by_answering_a_challenge(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """The rungs are ordered. Answering a challenge must not lift a block that was
    reached past it."""
    await _signups(api, identity, SETTINGS.abuse_device_account_block_threshold)
    identity.issue("over", subject="subject-over", email="over@example.com")

    response = await api.get("/v1/me", headers=_headers("over", turnstile="anything"))

    assert response.json()["error"]["code"] == ErrorCode.ACCOUNT_RESTRICTED.value


async def test_an_existing_account_is_unaffected_by_the_ladder(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """The ladder is a *signup* control (§6). A student who already has an account and
    happens to share a machine with a fleet must not be locked out of their own work by
    someone else's behaviour."""
    identity.issue("early", subject="subject-early", email="early@example.com")
    assert (await api.get("/v1/me", headers=_headers("early"))).status_code == 200

    # One short of the threshold, because the early account above is already the first
    # of the correlated set — the fleet arrives around a student who was there first.
    await _signups(api, identity, SETTINGS.abuse_device_account_block_threshold - 1, start=100)

    assert (await api.get("/v1/me", headers=_headers("early"))).status_code == 200


async def test_a_disposable_hit_and_a_correlated_device_are_separate_signals(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """Two different §5.1/§6.3 controls, and neither is the other.

    A throwaway address does not block; a correlated device does. Asserting them
    together is what stops a future edit from collapsing "raises a signal" into "refuses
    a signup".
    """
    await DisposableDomainRepository(session).replace(["mailinator.com"])
    await session.commit()
    identity.issue("throwaway", email="one@mailinator.com")
    assert (await api.get("/v1/me", headers=_headers("throwaway"))).status_code == 200

    await _signups(api, identity, SETTINGS.abuse_device_account_block_threshold - 1, start=200)
    identity.issue("over", subject="subject-over", email="over@mailinator.com")
    refused = await api.get("/v1/me", headers=_headers("over"))

    assert refused.json()["error"]["code"] == ErrorCode.ACCOUNT_RESTRICTED.value
    signals = [
        payload["data"]["signal"] for payload in await _events(session, EventType.ABUSE_FLAG_RAISED)
    ]
    assert sorted(signals) == sorted(
        [AbuseSignal.EMAIL_VERIFICATION_FAILED.value, AbuseSignal.DEVICE_FINGERPRINT_REUSE.value]
    )


# ----------------------------------------------------- the disposable-domain signal ---


async def test_a_disposable_address_is_a_signal_and_never_a_rejection(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    session: AsyncSession,
) -> None:
    """§5.1, stated as plainly as the architecture states it: *neither result blocks
    registration* — a disposable-domain hit is an abuse signal, not a hard rejection,
    because the pattern list is imperfect and a false positive would lock out a real
    student.
    """
    await DisposableDomainRepository(session).replace(["mailinator.com"])
    await session.commit()

    identity.issue("throwaway", email="someone@mailinator.com")
    response = await api.get("/v1/me", headers=_headers("throwaway"))

    assert response.status_code == 200
    payloads = await _events(session, EventType.ABUSE_FLAG_RAISED)
    # Track A's contract names four signals and no disposable one, so the hit is reported as
    # the email check it is, with its cause as the detail (§23.2).
    assert [(payload["data"]["signal"], payload["data"]["detail"]) for payload in payloads] == [
        ("email_verification_failed", "disposable_domain")
    ]


async def test_an_ordinary_address_raises_no_signal(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    identity.issue("ordinary", email="student@example.com")
    await api.get("/v1/me", headers=_headers("ordinary"))

    assert await _events(session, EventType.ABUSE_FLAG_RAISED) == []


async def test_an_empty_blocklist_is_no_signal_rather_than_a_broken_signup(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """The state a fresh deployment is in until the first scheduled refresh runs.
    Detection is informational, so an empty list degrades to "no disposable signal"."""
    identity.issue("first", email="someone@mailinator.com")

    response = await api.get("/v1/me", headers=_headers("first"))

    assert response.status_code == 200
    assert await _events(session, EventType.ABUSE_FLAG_RAISED) == []
