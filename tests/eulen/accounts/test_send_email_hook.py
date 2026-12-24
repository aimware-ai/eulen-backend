"""The identity provider's send-email hook (§32.115, founder decision D20).

What is held here, in the order the route does it:

- **the signature** — Standard Webhooks as GoTrue v2.197.0 signs it, checked against the
  reference library's own test vector and a signer written in this file, never the module's own;
  wrong secret, rotation, stale and future timestamps, missing headers, tampered bodies;
- **the replay** — a request id seen once is refused the second time, against real Redis where it
  is available;
- **the payload** — strict, every field of the pinned version and no other;
- **the plan** — every reachable action type, and every unreachable one refused with its reason;
- **the language** — the saved preference, then the sign-up language, then the default, against
  real Postgres where it is available;
- **delivery** — the request the provider receives, and each of its failures mapped onto the
  hook's error contract;
- **confidentiality** — no token, token hash, link, code or address in a log line, a formatted log
  record, a Sentry event, a database row or a Redis key.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

import httpx2
import pytest
import sentry_sdk
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from config import Environment, LogLevel, load_settings
from config.base import AppSettings
from eulen.accounts import send_email_hook
from eulen.accounts.account_email import (
    MessageKind,
    choose_language,
    sign_up_language,
)
from eulen.accounts.email_layout import APP_ICON
from eulen.accounts.identity import LAUNCH_PROVIDER
from eulen.accounts.models import Language
from eulen.accounts.send_email_hook import (
    HOOK_PATH,
    SENT_ACTIONS,
    STATE_ATTRIBUTE,
    UNSENT_ACTIONS,
    AccountEmailHook,
    HookPayload,
    HookUser,
    Refusal,
    UnsendableError,
    Verified,
    decode_secrets,
    plan,
    verify,
)
from eulen.accounts.service import create_account
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.main import create_app
from eulen.security.abuse import RequestFingerprint
from eulen.services.mail import ResendMailer

SECRET_KEY = bytes(range(32))
SECRET = "v1,whsec_" + base64.b64encode(SECRET_KEY).decode()
NEXT_KEY = bytes(range(32, 64))
NEXT_SECRET = "v1,whsec_" + base64.b64encode(NEXT_KEY).decode()
ORIGIN = "https://eulen.test"
ENDPOINT = AppSettings.model_fields["email_api_url"].default
STUDENT = "student@example.edu.jo"
NEW_ADDRESS = "new.address@example.edu.jo"
TOKEN = "385021"
TOKEN_HASH = "pkce_" + hashlib.sha224(f"{STUDENT}{TOKEN}".encode()).hexdigest()
NEW_TOKEN = "110293"
NEW_HASH = hashlib.sha224(f"{NEW_ADDRESS}{NEW_TOKEN}".encode()).hexdigest()
CURRENT_HASH = hashlib.sha224(f"{STUDENT}{TOKEN}".encode()).hexdigest()

ALL_GOTRUE_TYPES = {
    "signup",
    "recovery",
    "invite",
    "magiclink",
    "email_change",
    "reauthentication",
    "password_changed_notification",
    "email_changed_notification",
    "phone_changed_notification",
    "identity_linked_notification",
    "identity_unlinked_notification",
    "mfa_factor_enrolled_notification",
    "mfa_factor_unenrolled_notification",
}
"""Every type GoTrue v2.197.0 passes to `sendEmail` (`internal/mailer/mailer.go:11-30`, less the
three verify-only types `email`, `email_change_current` and `email_change_new`, which no send
function uses: `internal/api/mail.go:319-707`)."""


def payload(
    action: str = "signup",
    *,
    subject: uuid.UUID | None = None,
    message: uuid.UUID | None = None,
    token: str = TOKEN,
    token_hash: str = TOKEN_HASH,
    token_new: str = "",
    token_hash_new: str = "",
    email: str = STUDENT,
    new_email: str = "",
    user_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A request body in GoTrue v2.197.0's shape (`v0hooks.SendEmailInput`), user and all."""
    user: dict[str, Any] = {
        "id": str(subject or uuid.uuid4()),
        "aud": "authenticated",
        "role": "authenticated",
        "email": email,
        "phone": "",
        "confirmation_sent_at": "2026-11-23T10:00:00Z",
        "app_metadata": {"provider": "email", "providers": ["email"]},
        "user_metadata": {"locale": "ar"} if user_metadata is None else user_metadata,
        "identities": [],
        "created_at": "2026-11-23T10:00:00Z",
        "updated_at": "2026-11-23T10:00:00Z",
        "is_anonymous": False,
    }
    if new_email:
        user["new_email"] = new_email
    return {
        "metadata": {
            "uuid": str(message or uuid.uuid4()),
            "time": "2026-11-23T10:00:00.123456Z",
            "name": "send-email",
            "ip_address": "203.0.113.7",
        },
        "user": user,
        "email_data": {
            "token": token,
            "token_hash": token_hash,
            "redirect_to": "https://eulen.test/",
            "email_action_type": action,
            "site_url": "https://auth.eulen.test",
            "token_new": token_new,
            "token_hash_new": token_hash_new,
            "old_email": "",
            "old_phone": "",
            "provider": "",
            "factor_type": "",
        },
    }


def sign(
    body: bytes,
    *,
    key: bytes = SECRET_KEY,
    webhook_id: str | None = None,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Standard Webhooks, written here from the specification rather than borrowed from the
    module under test: base64 HMAC-SHA256 over `{id}.{timestamp}.{body}`."""
    identifier = webhook_id or str(uuid.uuid4())
    instant = str(int(time.time()) if timestamp is None else timestamp)
    digest = hmac.new(key, f"{identifier}.{instant}.".encode() + body, sha256).digest()
    return {
        "webhook-id": identifier,
        "webhook-timestamp": instant,
        "webhook-signature": f"v1,{base64.b64encode(digest).decode()}",
        "content-type": "application/json",
    }


def encoded(document: dict[str, Any]) -> bytes:
    return json.dumps(document).encode()


# ---------------------------------------------------------------------------- the signature ---


def test_the_standard_webhooks_reference_vector_verifies() -> None:
    """`standard-webhooks/libraries/go/webhook_test.go:193-197` at e0e82adf, the commit GoTrue
    v2.197.0 pins: an independent statement of the scheme."""
    keys = decode_secrets("v1,whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw")
    headers = {
        "webhook-id": "msg_p5jXN8AQM9LWM0D4loKWxJek",
        "webhook-timestamp": "1614265330",
        "webhook-signature": "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE=",
    }

    verdict = verify(keys, headers, b'{"test": 2432232314}', now=1614265330)

    assert verdict == Verified("msg_p5jXN8AQM9LWM0D4loKWxJek")


def test_a_correctly_signed_request_verifies() -> None:
    body = encoded(payload())
    headers = sign(body)

    assert isinstance(verify((SECRET_KEY,), headers, body), Verified)


def test_a_request_signed_with_another_secret_does_not() -> None:
    body = encoded(payload())

    assert verify((SECRET_KEY,), sign(body, key=NEXT_KEY), body) is Refusal.NO_MATCH


def test_either_secret_verifies_while_one_replaces_the_other() -> None:
    """The rotation: the backend holds both, the provider signs with either or both, and GoTrue
    joins its signatures with `", "` (`hookshttp.go:155`)."""
    body = encoded(payload())
    keys = decode_secrets(f"{SECRET}|{NEXT_SECRET}")
    signed_by_next = sign(body, key=NEXT_KEY)
    both = sign(body, key=NEXT_KEY, webhook_id=signed_by_next["webhook-id"])
    old = sign(body, key=SECRET_KEY, webhook_id=signed_by_next["webhook-id"])
    both["webhook-signature"] = f"{old['webhook-signature']}, {both['webhook-signature']}"

    assert keys == (SECRET_KEY, NEXT_KEY)
    assert isinstance(verify(keys, signed_by_next, body), Verified)
    assert isinstance(verify(keys, both, body), Verified)
    assert isinstance(verify((NEXT_KEY,), both, body), Verified)


@pytest.mark.parametrize("missing", ["webhook-id", "webhook-timestamp", "webhook-signature"])
def test_a_request_missing_a_header_is_refused(missing: str) -> None:
    body = encoded(payload())
    headers = sign(body)
    del headers[missing]

    assert verify((SECRET_KEY,), headers, body) is Refusal.MISSING_HEADERS


@pytest.mark.parametrize(
    ("header", "value"),
    [
        ("webhook-id", "has a space"),
        ("webhook-id", "x" * 129),
        ("webhook-id", "id\nnext"),
        ("webhook-timestamp", "12a"),
        ("webhook-timestamp", "-5"),
        ("webhook-timestamp", "1" * 13),
    ],
)
def test_a_malformed_header_is_refused(header: str, value: str) -> None:
    body = encoded(payload())
    headers = sign(body)
    headers[header] = value

    assert verify((SECRET_KEY,), headers, body) is Refusal.MALFORMED_HEADERS


@pytest.mark.parametrize(
    ("offset", "expected"),
    [(-301, Refusal.STALE), (-300, None), (300, None), (301, Refusal.EARLY)],
)
def test_the_timestamp_must_be_within_five_minutes_either_way(
    offset: int, expected: Refusal | None
) -> None:
    now = 1_800_000_000
    body = encoded(payload())
    headers = sign(body, timestamp=now + offset)

    verdict = verify((SECRET_KEY,), headers, body, now=now)

    if expected is None:
        assert isinstance(verdict, Verified)
    else:
        assert verdict is expected


def test_a_body_changed_after_signing_is_refused() -> None:
    body = encoded(payload())
    headers = sign(body)
    tampered = body.replace(b"signup", b"recovery")

    assert verify((SECRET_KEY,), headers, tampered) is Refusal.NO_MATCH


@pytest.mark.parametrize(
    "signature",
    ["v2,{value}", "{value}", "v1,", "v1,ابجد", "v1,{value}x"],
)
def test_anything_but_a_matching_v1_signature_is_refused_without_raising(signature: str) -> None:
    body = encoded(payload())
    headers = sign(body)
    value = headers["webhook-signature"].removeprefix("v1,")
    headers["webhook-signature"] = signature.format(value=value)

    assert verify((SECRET_KEY,), headers, body) is Refusal.NO_MATCH


# ------------------------------------------------------------------------------ the payload ---


def test_the_pinned_payload_shape_parses() -> None:
    parsed = HookPayload.model_validate_json(encoded(payload(user_metadata={"locale": "en"})))

    assert parsed.email_data.email_action_type == "signup"
    assert parsed.user.user_metadata == {"locale": "en"}
    assert parsed.metadata.name == "send-email"


@pytest.mark.parametrize(
    "change",
    [
        lambda document: document["email_data"].update(token_new_new="x"),
        lambda document: document["email_data"].pop("site_url"),
        lambda document: document["email_data"].update(token=385021),
        lambda document: document["email_data"].update(token_hash="a" * 73),
        lambda document: document["metadata"].update(name="send-sms"),
        lambda document: document["user"].update(id="not-a-uuid"),
        lambda document: document["user"].update(email="x" * 255),
        lambda document: document.update(extra={}),
    ],
)
def test_anything_but_the_pinned_shape_is_refused(
    change: Callable[[dict[str, Any]], object],
) -> None:
    """A field this version does not send means a different version: not trusted until CI's
    end-to-end run has been through it."""
    document = payload()
    change(document)

    with pytest.raises(ValidationError):
        HookPayload.model_validate_json(encoded(document))


def test_a_user_with_no_metadata_parses() -> None:
    """GoTrue marshals a nil `JSONMap` as `null` (`internal/models/json_map.go`)."""
    document = payload()
    document["user"]["user_metadata"] = None

    assert HookPayload.model_validate_json(encoded(document)).user.user_metadata is None


# --------------------------------------------------------------------------------- the plan ---


def _plan(document: dict[str, Any]) -> tuple[send_email_hook.PlannedMessage, ...]:
    return plan(HookPayload.model_validate_json(encoded(document)), ORIGIN)


@pytest.mark.parametrize(
    ("action", "kind", "verification"),
    [
        ("signup", MessageKind.CONFIRM_SIGN_UP, "signup"),
        ("recovery", MessageKind.RESET_PASSWORD, "recovery"),
        ("magiclink", MessageKind.SIGN_IN_LINK, "magiclink"),
    ],
)
def test_a_link_message_goes_to_the_account_with_the_hash_verbatim(
    action: str, kind: MessageKind, verification: str
) -> None:
    [message] = _plan(payload(action))

    assert message.to == STUDENT
    assert message.kind is kind
    assert message.link == f"{ORIGIN}/verify?token_hash={TOKEN_HASH}&type={verification}"
    assert message.code is None


def test_a_secure_email_change_writes_to_both_addresses_with_each_ones_own_hash() -> None:
    """GoTrue's crossed fields (`mail.go:820-848`): the new address's hash in `token_hash`, the
    current address's in `token_hash_new`."""
    new, current = _plan(
        payload(
            "email_change",
            token=TOKEN,
            token_hash=NEW_HASH,
            token_new=NEW_TOKEN,
            token_hash_new=CURRENT_HASH,
            new_email=NEW_ADDRESS,
        )
    )

    assert (new.to, new.kind) == (NEW_ADDRESS, MessageKind.CONFIRM_NEW_EMAIL)
    assert new.link == f"{ORIGIN}/verify?token_hash={NEW_HASH}&type=email_change"
    assert (current.to, current.kind) == (STUDENT, MessageKind.CONFIRM_EMAIL_CHANGE)
    assert current.link == f"{ORIGIN}/verify?token_hash={CURRENT_HASH}&type=email_change"
    assert current.new_email == NEW_ADDRESS
    assert {new.recipient, current.recipient} == {"new_address", "current_address"}


def test_no_representation_of_a_request_or_its_messages_carries_a_value_from_it() -> None:
    """A `repr` reaches a log line through any `%r`, a traceback's locals or a debugger; none of
    these may carry a token, a hash, a link or an address."""
    document = payload(
        "email_change",
        token=TOKEN,
        token_hash=NEW_HASH,
        token_new=NEW_TOKEN,
        token_hash_new=CURRENT_HASH,
        new_email=NEW_ADDRESS,
    )
    parsed = HookPayload.model_validate_json(json.dumps(document))
    shown = repr(parsed) + "".join(repr(message) for message in _plan(document))

    for value in (TOKEN, NEW_TOKEN, NEW_HASH, CURRENT_HASH, STUDENT, NEW_ADDRESS, "verify?"):
        assert value not in shown


def test_an_email_change_with_no_current_address_writes_to_the_new_one_only() -> None:
    [only] = _plan(payload("email_change", email="", token_hash=NEW_HASH, new_email=NEW_ADDRESS))

    assert (only.to, only.kind) == (NEW_ADDRESS, MessageKind.CONFIRM_NEW_EMAIL)


def test_reauthentication_is_a_code_and_no_link() -> None:
    [message] = _plan(payload("reauthentication", token_hash=""))

    assert (message.kind, message.code, message.link) == (
        MessageKind.VERIFICATION_CODE,
        TOKEN,
        None,
    )


def test_every_type_the_pinned_server_defines_is_either_sent_or_refused_with_a_reason() -> None:
    assert SENT_ACTIONS | set(UNSENT_ACTIONS) == ALL_GOTRUE_TYPES
    assert not SENT_ACTIONS & set(UNSENT_ACTIONS)
    assert all(reason for reason in UNSENT_ACTIONS.values())


@pytest.mark.parametrize(
    "address", ["o'neil@example.edu.jo", "first+tag@example.edu.jo", "a.b-c_d@sub.example.edu.jo"]
)
def test_an_address_with_any_unquoted_character_the_rfc_allows_is_written_to(address: str) -> None:
    """RFC 5322 allows each of these unquoted in a local part, and the identity provider accepts
    them; refusing one would leave that student unable to receive any account email."""
    [message] = _plan(payload(email=address))

    assert message.to == address


@pytest.mark.parametrize(
    "document",
    [
        payload(token_hash="PKCE_" + "A" * 56),
        payload(token_hash="abc"),
        payload(token_hash="a" * 52 + "&t=x"),
        payload(token_hash=""),
        payload("reauthentication", token="12345"),
        payload("reauthentication", token="12345a"),
        payload(email="student@example.edu.jo\nBcc: someone@example.com"),
        payload(email="student\x00@example.edu.jo"),
        payload(email="<student@example.edu.jo>"),
        payload(email="a@b.c, d@e.f"),
        payload(email="no-at-sign"),
        payload("email_change", new_email="", token_hash=NEW_HASH),
        payload("email_change", new_email=NEW_ADDRESS, email="", token_hash_new=CURRENT_HASH),
        payload("bespoke_type"),
    ],
)
def test_a_request_that_cannot_become_a_message_is_refused(document: dict[str, Any]) -> None:
    with pytest.raises(UnsendableError) as refused:
        _plan(document)

    assert TOKEN_HASH not in str(refused.value) and STUDENT not in str(refused.value)


# -------------------------------------------------------------------------------- the route ---


@dataclass
class Provider:
    """The mail provider's side of the wire: every request the mailer made, and what it answered."""

    answer: Callable[[httpx2.Request], httpx2.Response] = field(
        default=lambda _request: httpx2.Response(200, json={"id": "re_1"})
    )
    requests: list[httpx2.Request] = field(default_factory=list)

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.answer(request)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]


def _hook(
    settings: AppSettings,
    provider: Provider,
    *,
    database: Database | None = None,
    redis: RedisConnection | None = None,
    configured: bool = True,
) -> AccountEmailHook:
    return AccountEmailHook(
        secrets=SECRET,
        client_origin=ORIGIN,
        mailer=ResendMailer(
            httpx2.AsyncClient(transport=httpx2.MockTransport(provider)),
            api_key="re_test_key" if configured else None,
            from_address="Eulen <no-reply@eulen.test>",
            endpoint=ENDPOINT,
        ),
        database=database or Database(settings),
        redis=redis or RedisConnection(settings),
    )


@dataclass
class Rig:
    client: TestClient
    app: FastAPI
    provider: Provider
    saved: dict[uuid.UUID, Language]
    settings: AppSettings

    def post(self, document: dict[str, Any], **signing: Any) -> httpx2.Response:
        body = encoded(document)
        return self.client.post(HOOK_PATH, content=body, headers=sign(body, **signing))

    def install(self, hook: AccountEmailHook, monkeypatch: pytest.MonkeyPatch) -> AccountEmailHook:
        seen: set[str] = set()

        async def first_sighting(webhook_id: str) -> bool:
            if webhook_id in seen:
                return False
            seen.add(webhook_id)
            return True

        async def language_of(user: HookUser) -> Language:
            return choose_language(self.saved.get(user.id), sign_up_language(user.user_metadata))

        monkeypatch.setattr(hook, "first_sighting", first_sighting)
        monkeypatch.setattr(hook, "language_of", language_of)
        setattr(self.app.state, STATE_ATTRIBUTE, hook)
        return hook


def _settings(**update: Any) -> AppSettings:
    return load_settings(Environment.TEST).model_copy(
        update={
            "account_email_hook_secrets": SECRET,
            "client_origin": ORIGIN,
            "email_api_key": "re_test_key",
            "email_from_address": "Eulen <no-reply@eulen.test>",
            **update,
        }
    )


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    """The real application, with the hook's two stores replaced: the request-id record by a set
    and the language lookup by the same rule over a dictionary. Both run for real against Postgres
    and Redis in `test_*_against_real_services` below."""
    settings = _settings()
    app = create_app(settings)
    provider = Provider()
    with TestClient(app) as client:
        rig = Rig(client, app, provider, {}, settings)
        rig.install(_hook(settings, provider), monkeypatch)
        yield rig


def test_with_no_secret_configured_the_hook_is_unavailable_not_open(client: TestClient) -> None:
    body = encoded(payload())

    response = client.post(HOOK_PATH, content=body, headers=sign(body))

    assert response.status_code == 503
    assert response.content == b""


def test_an_unsigned_request_is_refused_and_sends_nothing(rig: Rig) -> None:
    body = encoded(payload())
    headers = sign(body, key=NEXT_KEY)

    response = rig.client.post(HOOK_PATH, content=body, headers=headers)

    assert response.status_code == 401
    assert response.content == b""
    assert rig.provider.requests == []


def test_a_sign_up_is_confirmed_in_the_language_the_client_signed_up_in(rig: Rig) -> None:
    message = uuid.uuid4()

    response = rig.post(payload(message=message, user_metadata={"locale": "ar"}))

    assert response.status_code == 204
    [request] = rig.provider.requests
    sent = json.loads(request.content)
    assert request.headers["Authorization"] == "Bearer re_test_key"
    assert request.headers["Idempotency-Key"] == f"eulen-account-email/{message}/account"
    assert sent["to"] == [STUDENT]
    assert sent["from"] == "Eulen <no-reply@eulen.test>"
    assert sent["subject"] == "أكِّد بريدك الإلكتروني لحسابك في Eulen"
    assert sent["html"].startswith('<!DOCTYPE html><html lang="ar" dir="rtl">')
    assert f"{ORIGIN}/verify?token_hash={TOKEN_HASH}&type=signup" in sent["text"]
    assert sent["attachments"] == [
        {
            "content": base64.b64encode(APP_ICON.data).decode(),
            "filename": "eulen-app-icon.png",
            "content_type": "image/png",
            "content_id": "eulen-app-icon",
        }
    ]
    assert "tags" not in sent and "headers" not in sent


@pytest.mark.parametrize(
    ("saved", "metadata", "subject"),
    [
        (Language.EN, {"locale": "ar"}, "Reset your Eulen password"),
        (Language.AR, {"locale": "en"}, "إعادة تعيين كلمة المرور في Eulen"),
        (None, {"locale": "ar"}, "إعادة تعيين كلمة المرور في Eulen"),
        (None, {"locale": "en"}, "Reset your Eulen password"),
        (None, {"locale": "ar-JO"}, "Reset your Eulen password"),
        (None, {}, "Reset your Eulen password"),
    ],
)
def test_the_language_is_the_saved_one_then_the_sign_up_one_then_english(
    rig: Rig, saved: Language | None, metadata: dict[str, Any], subject: str
) -> None:
    student = uuid.uuid4()
    if saved is not None:
        rig.saved[student] = saved

    response = rig.post(payload("recovery", subject=student, user_metadata=metadata))

    assert response.status_code == 204
    assert rig.provider.bodies()[0]["subject"] == subject


def test_an_email_change_is_sent_to_both_addresses_at_once(rig: Rig) -> None:
    message = uuid.uuid4()
    response = rig.post(
        payload(
            "email_change",
            message=message,
            token_hash=NEW_HASH,
            token_new=NEW_TOKEN,
            token_hash_new=CURRENT_HASH,
            new_email=NEW_ADDRESS,
            user_metadata={"locale": "en"},
        )
    )

    assert response.status_code == 204
    by_address = {body["to"][0]: body for body in rig.provider.bodies()}
    assert set(by_address) == {NEW_ADDRESS, STUDENT}
    assert f"token_hash={NEW_HASH}&type=email_change" in by_address[NEW_ADDRESS]["text"]
    assert f"token_hash={CURRENT_HASH}&type=email_change" in by_address[STUDENT]["text"]
    assert NEW_ADDRESS in by_address[STUDENT]["text"]
    keys = {request.headers["Idempotency-Key"] for request in rig.provider.requests}
    assert keys == {
        f"eulen-account-email/{message}/new_address",
        f"eulen-account-email/{message}/current_address",
    }


def test_reauthentication_sends_the_code(rig: Rig) -> None:
    response = rig.post(payload("reauthentication", token_hash="", user_metadata={}))

    assert response.status_code == 204
    [sent] = rig.provider.bodies()
    assert sent["subject"] == "Your Eulen verification code"
    assert TOKEN in sent["text"].splitlines()


@pytest.mark.parametrize("action", sorted(UNSENT_ACTIONS))
def test_a_type_eulen_does_not_send_fails_the_request_and_sends_nothing(
    rig: Rig, action: str
) -> None:
    response = rig.post(payload(action))

    assert response.status_code == 200
    assert response.json() == {"error": {"http_code": 500, "message": "This email cannot be sent."}}
    assert rig.provider.requests == []


def test_an_unrecognised_payload_fails_the_request(rig: Rig) -> None:
    document = payload()
    document["email_data"]["a_field_v2_197_0_never_sent"] = "x"

    response = rig.post(document)

    assert response.json()["error"]["http_code"] == 500
    assert rig.provider.requests == []


def test_a_replayed_request_is_refused_and_sends_once(rig: Rig) -> None:
    body = encoded(payload())
    headers = sign(body)

    first = rig.client.post(HOOK_PATH, content=body, headers=headers)
    second = rig.client.post(HOOK_PATH, content=body, headers=headers)

    assert (first.status_code, second.status_code) == (204, 401)
    assert len(rig.provider.requests) == 1


@pytest.mark.parametrize(
    ("answer", "http_code", "message"),
    [
        (
            lambda _r: httpx2.Response(429, json={"name": "rate_limit_exceeded"}),
            429,
            "Too many emails were requested. Try again in a moment.",
        ),
        (
            lambda _r: httpx2.Response(429, json={"name": "daily_quota_exceeded"}),
            503,
            "The email could not be sent. Try again in a moment.",
        ),
        (
            lambda _r: httpx2.Response(500, json={"name": "application_error"}),
            503,
            "The email could not be sent. Try again in a moment.",
        ),
        (
            lambda _r: httpx2.Response(503, text="unavailable"),
            503,
            "The email could not be sent. Try again in a moment.",
        ),
        (
            lambda _r: httpx2.Response(409, json={"name": "concurrent_idempotent_requests"}),
            503,
            "The email could not be sent. Try again in a moment.",
        ),
        (
            lambda _r: httpx2.Response(403, json={"name": "validation_error"}),
            503,
            "The email could not be sent. Try again in a moment.",
        ),
        (
            lambda _r: httpx2.Response(422, json={"name": "invalid_attachment"}),
            503,
            "The email could not be sent. Try again in a moment.",
        ),
    ],
)
def test_every_provider_failure_fails_the_request_so_the_student_can_retry(
    rig: Rig,
    answer: Callable[[httpx2.Request], httpx2.Response],
    http_code: int,
    message: str,
) -> None:
    rig.provider.answer = answer

    response = rig.post(payload())

    assert response.status_code == 200
    assert response.json() == {"error": {"http_code": http_code, "message": message}}


@pytest.mark.parametrize("failure", [httpx2.ReadTimeout, httpx2.ConnectError])
def test_a_provider_that_times_out_or_cannot_be_reached_fails_the_request(
    rig: Rig, failure: type[httpx2.TransportError]
) -> None:
    def fail(request: httpx2.Request) -> httpx2.Response:
        raise failure("no answer", request=request)

    rig.provider.answer = fail

    response = rig.post(payload())

    assert response.json()["error"]["http_code"] == 503


def test_the_whole_hook_answers_inside_the_identity_providers_wait(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GoTrue waits five seconds in all (`hookshttp.go:27`): past the budget, the hook answers
    that it failed rather than letting the provider time out."""
    monkeypatch.setattr(send_email_hook, "HANDLING_BUDGET_SECONDS", 0.05)
    hook = rig.app.state.account_email_hook

    async def slow_language(_user: HookUser) -> Language:
        await asyncio.sleep(1)
        return Language.EN

    monkeypatch.setattr(hook, "language_of", slow_language)

    response = rig.post(payload())

    assert response.json()["error"]["http_code"] == 503
    assert rig.provider.requests == []


def test_without_a_mail_provider_the_hook_says_so_rather_than_pretending(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.install(_hook(rig.settings, rig.provider, configured=False), monkeypatch)

    response = rig.post(payload())

    assert response.json()["error"]["http_code"] == 503
    assert rig.provider.requests == []


def test_with_no_redis_to_record_the_request_in_nothing_is_sent(rig: Rig) -> None:
    """With no Redis to record the request id in, nothing is sent: a copy could be replayed."""
    hook = _hook(rig.settings, rig.provider)
    setattr(rig.app.state, STATE_ATTRIBUTE, hook)

    response = rig.post(payload())

    assert response.json()["error"]["http_code"] == 503
    assert rig.provider.requests == []


# ------------------------------------------------------------------------ confidentiality ---

SECRET_MARKERS = (TOKEN, TOKEN_HASH, CURRENT_HASH, NEW_HASH, STUDENT, NEW_ADDRESS, "verify?token")


def _assert_nothing_secret_in(text: str) -> None:
    for marker in SECRET_MARKERS:
        assert marker not in text, marker


def test_no_one_time_value_or_address_reaches_a_log_record_on_any_path(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every path through the route, logged at `DEBUG`: what the formatter writes to the platform's
    log, and every record's message and fields before formatting."""
    settings = _settings(log_level=LogLevel.DEBUG)
    app = create_app(settings)
    provider = Provider()
    caplog.set_level(logging.DEBUG)
    with TestClient(app) as client:
        rig = Rig(client, app, provider, {}, settings)
        hook = rig.install(_hook(settings, provider), monkeypatch)

        rig.post(payload())
        rig.post(
            payload(
                "email_change",
                token_hash=NEW_HASH,
                token_new=NEW_TOKEN,
                token_hash_new=CURRENT_HASH,
                new_email=NEW_ADDRESS,
            )
        )
        rig.post(payload("reauthentication", token_hash=""))
        rig.post(payload("invite"))
        rig.post(payload(email="not an address"))
        broken = payload()
        broken["email_data"]["token"] = 385021
        rig.post(broken)
        provider.answer = lambda _r: httpx2.Response(422, json={"name": "validation_error"})
        rig.post(payload())

        def fail(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ConnectError(f"refused while sending {TOKEN_HASH}", request=request)

        provider.answer = fail
        rig.post(payload())

        async def database_down(_user: HookUser) -> Language:
            raise OperationalError(
                f"select ... where provider_subject = {STUDENT}", {"subject": TOKEN_HASH}, OSError()
            )

        monkeypatch.setattr(hook, "language_of", database_down)
        rig.post(payload())

        def explode(*_arguments: object, **_keywords: object) -> object:
            raise RuntimeError(f"rendering failed for {TOKEN_HASH} and {STUDENT}")

        monkeypatch.setattr(send_email_hook, "render", explode)
        monkeypatch.setattr(hook, "language_of", lambda _user: _english())
        rig.post(payload())

        body = encoded(payload())
        client.post(HOOK_PATH, content=body, headers=sign(body, key=NEXT_KEY))

    assert caplog.records, "the paths above log"
    for record in caplog.records:
        _assert_nothing_secret_in(record.getMessage())
        _assert_nothing_secret_in(repr(vars(record)))
    _assert_nothing_secret_in(capsys.readouterr().out)


async def _english() -> Language:
    return Language.EN


class _Capture(Transport):
    """Sentry's transport, keeping every envelope instead of sending it."""

    def __init__(self, options: dict[str, Any]) -> None:
        super().__init__(options)
        self.envelopes: list[Envelope] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        self.envelopes.append(envelope)


@pytest.fixture
def sentry_down() -> Iterator[None]:
    """Leave no initialised Sentry client behind (`tests/eulen/observability/test_sentry.py`)."""
    yield
    sentry_sdk.get_client().close(timeout=0)
    sentry_sdk.get_global_scope().set_client(None)


@pytest.mark.usefixtures("sentry_down")
def test_an_error_report_carries_no_one_time_value_address_or_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The error-level lines this route writes reach Sentry (§32.17), with the request the hook
    was handling attached: the scrubbing configured before the first deploy has to remove its
    signature header, and nothing the route logs may carry the body's values in the first place."""
    settings = _settings(sentry_dsn="https://public-key@sentry.invalid/1")
    app = create_app(settings)
    client_ = sentry_sdk.get_client()
    transport = _Capture(dict(client_.options))
    client_.transport = transport
    provider = Provider(answer=lambda _r: httpx2.Response(403, json={"name": "validation_error"}))
    with TestClient(app) as client:
        rig = Rig(client, app, provider, {}, settings)
        rig.install(_hook(settings, provider), monkeypatch)
        rig.post(payload("invite"))
        rig.post(payload())
        document = payload()
        document["email_data"]["token"] = 385021
        rig.post(document)
        body = encoded(payload())
        signed = sign(body)
        client.post(HOOK_PATH, content=body, headers=signed)
    sentry_sdk.flush(timeout=2)

    serialized = [
        item.get_bytes().decode("utf-8", errors="replace")
        for envelope in transport.envelopes
        for item in envelope.items
    ]
    assert serialized, "the route's error lines reach Sentry"
    joined = "\n".join(serialized)
    _assert_nothing_secret_in(joined)
    assert signed["webhook-signature"].removeprefix("v1,") not in joined


# ------------------------------------------------------------- against real Postgres and Redis ---


async def test_the_language_and_the_replay_record_against_real_services(
    api_app: FastAPI, api: httpx2.AsyncClient
) -> None:
    """The two stores the rig replaces, for real: the saved preference read from `users` through
    `user_identities`, and the request id recorded in Redis — and afterwards no row and no key holds
    anything the request carried."""
    provider = Provider()
    database: Database = api_app.state.database
    redis: RedisConnection = api_app.state.redis
    hook = _hook(_settings(), provider, database=database, redis=redis)
    setattr(api_app.state, STATE_ATTRIBUTE, hook)

    saved_arabic, saved_english = uuid.uuid4(), uuid.uuid4()
    fingerprint = RequestFingerprint(signal_hash=None, ip_hash="ip", asn=None, header_hash="h")
    async with database.session() as session:
        for subject, language in ((saved_arabic, Language.AR), (saved_english, Language.EN)):
            account = await create_account(
                session,
                provider=LAUNCH_PROVIDER,
                subject=str(subject),
                email=f"{subject}@example.edu.jo",
                email_verified=True,
                fingerprint=fingerprint,
                now=datetime.now(UTC),
            )
            account.preferred_language = language

    async def post(document: dict[str, Any]) -> httpx2.Response:
        body = encoded(document)
        return await api.post(HOOK_PATH, content=body, headers=sign(body))

    for document in (
        payload("recovery", subject=saved_arabic, user_metadata={"locale": "en"}),
        payload("recovery", subject=saved_english, user_metadata={"locale": "ar"}),
        payload("signup", user_metadata={"locale": "ar"}),
        payload("signup", user_metadata={"locale": "xx"}),
    ):
        assert (await post(document)).status_code == 204
    subjects = [body["subject"] for body in provider.bodies()]
    assert subjects == [
        "إعادة تعيين كلمة المرور في Eulen",
        "Reset your Eulen password",
        "أكِّد بريدك الإلكتروني لحسابك في Eulen",
        "Confirm your email for Eulen",
    ]

    body = encoded(payload())
    headers = sign(body)
    first = await api.post(HOOK_PATH, content=body, headers=headers)
    second = await api.post(HOOK_PATH, content=body, headers=headers)
    assert (first.status_code, second.status_code) == (204, 401)
    assert len(provider.requests) == 5

    async with database.session() as session:
        tables = (
            (
                await session.execute(
                    text("select tablename from pg_tables where schemaname = 'public'")
                )
            )
            .scalars()
            .all()
        )
        for table in tables:
            rows = await session.execute(text(f'select row_to_json(t)::text from "{table}" t'))
            for (row,) in rows:
                for marker in (TOKEN_HASH, CURRENT_HASH, NEW_HASH, "verify?token"):
                    assert marker not in row, table
    keys = [key async for key in redis.client.scan_iter(match="eulen:cache:account-email:*")]
    assert keys, "the request ids are recorded"
    for key in keys:
        value = await redis.client.get(key)
        assert value in {b"1", "1"}
        for marker in (TOKEN_HASH, TOKEN, STUDENT):
            assert marker not in str(key)
