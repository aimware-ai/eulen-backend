"""The identity provider's send-email hook: `POST /webhooks/account-email` (§32.115, founder
decision D20 of 2026-11-23).

The identity provider does not send account email itself. When a student signs up, asks to reset a
password, or does anything else that needs a message, GoTrue v2.197.0 hands the message to this
route instead of its own mailer (`internal/api/mail.go:816-880`, `config.Hook.SendEmail.Enabled`),
and this backend renders it in the student's language (`account_email.py`) and sends it through the
mail service every other email uses (§32.15).

**The contract, read from the pinned source rather than from documentation.**

- *The request.* A `POST` of `{"metadata", "user", "email_data"}` (`internal/hooks/v0hooks/
  v0hooks.go:244-260`), `email_data` carrying `token`, `token_hash`, `redirect_to`,
  `email_action_type`, `site_url`, `token_new`, `token_hash_new` and four notification fields
  (`internal/mailer/mailer.go:64-76`), signed under Standard Webhooks: headers `webhook-id`,
  `webhook-timestamp` and `webhook-signature`, the signature `v1,<base64 HMAC-SHA256>` over
  `{id}.{timestamp}.{body}` with the secret's base64 body as the key (`internal/hooks/hookshttp/
  hookshttp.go:136-155, 259-287`; `standard-webhooks/libraries/go/webhook.go:123-137` at the commit
  GoTrue pins). Several secrets produce several signatures, joined by `", "`.
- *The answer.* `204`, or `200`/`202` with a JSON body, is success; a JSON body carrying
  `{"error": {"http_code", "message"}}` fails the student's request with that status and message
  (`hookshttp.go:186-233`, `internal/hooks/hookserrors/hookserrors.go:56-90`). Any other status is
  a generic `500` to the student, and `429` or `503` with `retry-after` makes GoTrue ask again at
  once (`hookshttp.go:234-251`) — which is why this route never answers either of those as a
  status, and says what it means in the body instead.
- *The time.* Five seconds for the whole call, every retry included (`hookshttp.go:27, 115`), so
  the work after verification is bounded by `HANDLING_BUDGET_SECONDS`.
- *Failure is the student's request failing.* GoTrue invokes the hook inside the transaction that
  stores the new token, and an error rolls it back (`mail.go:335-347`), so a message that could
  not be sent leaves no half-issued link behind and the student simply asks again. **This route
  therefore fails closed**: anything it cannot do — verify, record, parse, resolve, render, send —
  is an error to the identity provider, never a quiet success.

**Order, and why it is that order.** Verify the signature over the raw bytes before anything
reads them; refuse a request id already seen; parse strictly; plan the messages; resolve the
language; send. Nothing is written except the request id, nothing is stored about the message,
and the token, the token hash, the link and the code reach no log line, no error report and no
row (`FRONTEND_TECH_STACK.md` §8.2): every log line here carries the outcome and the action type,
and nothing the request carried.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from hashlib import sha256
from typing import Any, Final, Literal

from fastapi import APIRouter, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from config.base import HOOK_SECRET_PREFIX
from eulen.accounts.account_email import (
    AccountMailer,
    Delivery,
    MessageKind,
    VerificationType,
    render,
    resolve_language,
    verification_link,
)
from eulen.accounts.email_layout import APP_ICON, DesignedMessage
from eulen.accounts.models import Language
from eulen.data.engine import Database, DatabaseNotConfiguredError
from eulen.data.redis import (
    BROKER_UNAVAILABLE,
    KeyRole,
    RedisConnection,
    RedisNotConfiguredError,
    namespaced_key,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["identity"])

HOOK_PATH: Final = "/webhooks/account-email"
STATE_ATTRIBUTE: Final = "account_email_hook"
ACCOUNT_EMAIL_EXTENSION: Final = "account_email"
"""The name the kernel's manifest declares this under (§3.3). D5 (a): a production `api` refuses to
start without it, because a deployment that cannot send these cannot confirm a single student."""

ID_HEADER: Final = "webhook-id"
TIMESTAMP_HEADER: Final = "webhook-timestamp"
SIGNATURE_HEADER: Final = "webhook-signature"

TOLERANCE_SECONDS: Final = 300
"""How far a request's timestamp may be from now, either way: Standard Webhooks' own five minutes
(`webhook.go:25`)."""

REPLAY_WINDOW: Final = timedelta(seconds=2 * TOLERANCE_SECONDS)
"""How long a request id is remembered. A copy of a request is refused for its id inside this
window and for its timestamp after it, and the window spans every timestamp the tolerance admits,
so no copy is accepted by either rule."""

_REPLAY_RECORD_UNAVAILABLE: Final[tuple[type[Exception], ...]] = (
    *BROKER_UNAVAILABLE,
    RedisNotConfiguredError,
)
"""What recording a request id raises when there is no Redis to record it in: an outage, or a
checkout with no `REDIS_URL`."""

HANDLING_BUDGET_SECONDS: Final = 4.0
SEND_TIMEOUT_SECONDS: Final = 3.0
"""The identity provider waits five seconds for the hook in all (`hookshttp.go:27`). Everything
after verification fits in four, the send itself in three, so the provider always receives this
route's answer — and a student always hears that a message failed — rather than its own timeout."""

_WEBHOOK_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,128}")
_TIMESTAMP: Final = re.compile(r"[0-9]{1,12}")
_TOKEN_HASH: Final = re.compile(r"(?:pkce_)?[0-9a-f]{56}")
"""GoTrue's token hash: SHA-224 of the address and the one-time code, in hex
(`internal/crypto/crypto.go:45-47`), prefixed `pkce_` when the request used PKCE
(`internal/api/pkce.go:33-40`). The prefix is part of the value `POST /verify` looks up."""

_CODE: Final = re.compile(r"[0-9]{6,10}")
"""GoTrue's one-time code: `GOTRUE_MAILER_OTP_LENGTH` digits, six to ten
(`internal/conf/configuration.go`, `crypto.GenerateOtp`)."""

_ADDRESS_PART: Final = r"[^\s\x00-\x1f\x7f@<>,;:\"()\[\]\\]+"
_ADDRESS: Final = re.compile(rf"{_ADDRESS_PART}@{_ADDRESS_PART}\.{_ADDRESS_PART}")
"""An address a message may be sent to. The identity provider has validated it already
(`internal/api/mail.go:710-722`); this is the second check, and the one that keeps a line break, a
control character or a list separator out of the recipient. Every character RFC 5322 allows unquoted
in a local part passes — the apostrophe of `o'neil@…` included — because an address the identity
provider accepted and this route refused would be a student who can never receive a message."""

_MAXIMUM_ADDRESS: Final = 254
"""RFC 5321's limit (§4.5.3.1.3: a 256-octet path, angle brackets included). The identity provider
accepts 255 (`mail.go:714`); an address of that length cannot be delivered, and is refused here
rather than handed to the mail provider."""

SEND_FAILED: Final = "The email could not be sent. Try again in a moment."
TOO_MANY: Final = "Too many emails were requested. Try again in a moment."
NOT_SENT: Final = "This email cannot be sent."
"""The three things the identity provider may tell the student, through its own error. They name
no system and no provider (`CLAUDE.md` §6); the client renders its own words from the status."""


# ---------------------------------------------------------------------------- the payload ---


class HookMetadata(BaseModel):
    """`metadata`: who is asking and which hook (`v0hooks.go:37-55`)."""

    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)

    uuid: uuid.UUID
    """One per message request, and the same on every retry of it: the payload is serialized
    once before the provider's attempts (`hookshttp.go:125-130`). The idempotency key."""

    name: Literal["send-email"]


class HookUser(BaseModel):
    """The four fields of GoTrue's `models.User` this route reads; the rest are ignored."""

    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)

    id: uuid.UUID
    email: str = Field(max_length=_MAXIMUM_ADDRESS, repr=False)
    new_email: str = Field(default="", max_length=_MAXIMUM_ADDRESS, repr=False)
    user_metadata: dict[str, Any] | None = Field(default=None, repr=False)


class HookEmailData(BaseModel):
    """`email_data`, every field of `mailer.EmailData` and nothing else: a field this version does
    not send is a different version, and a different version is not trusted until CI's end-to-end
    run has been through it (§32.115)."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    token: str = Field(max_length=16, repr=False)
    token_hash: str = Field(max_length=72, repr=False)
    redirect_to: str = Field(max_length=4096, repr=False)
    email_action_type: str = Field(max_length=64)
    site_url: str = Field(max_length=4096)
    token_new: str = Field(max_length=16, repr=False)
    token_hash_new: str = Field(max_length=72, repr=False)
    old_email: str = Field(max_length=_MAXIMUM_ADDRESS, repr=False)
    old_phone: str = Field(max_length=32, repr=False)
    provider: str = Field(max_length=64)
    factor_type: str = Field(max_length=32)


class HookPayload(BaseModel):
    """The whole request body (`v0hooks.SendEmailInput`)."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    metadata: HookMetadata
    user: HookUser
    email_data: HookEmailData


# ------------------------------------------------------------------- what is and is not sent ---

SENT_ACTIONS: Final = frozenset(
    {"signup", "recovery", "magiclink", "email_change", "reauthentication"}
)
"""Every `email_action_type` Eulen's configuration lets the identity provider emit, each from a
request a student or a caller can make (`mail.go:319-589`):

- `signup` — `POST /signup`, `POST /resend` (`type: signup`), a magic-link request for an address
  with no confirmed account, and an OAuth sign-in whose provider did not verify the address
  (`external.go:432`, `identity.go:207`);
- `recovery` — `POST /recover`;
- `magiclink` — `POST /otp` and `POST /magiclink` for a confirmed account, reachable because the
  email provider is on and `GOTRUE_EXTERNAL_EMAIL_MAGIC_LINK_ENABLED` defaults to true
  (`configuration.go:103-109`), though the client offers no such sign-in;
- `email_change` — `PUT /user` with a new address, and `POST /resend` (`type: email_change`): one
  message to the new address and, with secure email change on (the default,
  `configuration.go:662`), one to the current address;
- `reauthentication` — `GET /reauthenticate`, a code for a signed-in student."""

UNSENT_ACTIONS: Final[Mapping[str, str]] = {
    "invite": (
        "Eulen invites no one: sign-up is open, and the identity provider's invite endpoint takes "
        "only its admin credential (`api.go:228`, `requireAdminCredentials`), which nothing in "
        "the product holds"
    ),
    **dict.fromkeys(
        (
            "password_changed_notification",
            "email_changed_notification",
            "phone_changed_notification",
            "identity_linked_notification",
            "identity_unlinked_notification",
            "mfa_factor_enrolled_notification",
            "mfa_factor_unenrolled_notification",
        ),
        "sent only when GOTRUE_MAILER_NOTIFICATIONS_*_ENABLED is set, and Eulen's "
        "configuration sets none of them; each defaults to false (`configuration.go:543-551`)",
    ),
}
"""Every other type GoTrue v2.197.0 defines (`mailer.go:11-30`), and why Eulen's configuration
never emits it. Asked for one anyway — an operator's invite, a notification switched on — the
route refuses and the identity provider's request fails, rather than sending a message nobody
designed: refused explicitly, logged as an error, so the configuration change is visible."""


class UnsendableError(ValueError):
    """A verified request this route will not turn into a message. Its text is a reason code and
    nothing the request carried."""


@dataclass(frozen=True, slots=True)
class PlannedMessage:
    """One message a request turns into, before its language is known."""

    recipient: str
    """Which address it is for, by role — never the address itself, which stays out of logs."""

    to: str = field(repr=False)
    kind: MessageKind
    link: str | None = field(default=None, repr=False)
    code: str | None = field(default=None, repr=False)
    new_email: str | None = field(default=None, repr=False)


def _address(value: str, field: str) -> str:
    if len(value) > _MAXIMUM_ADDRESS or not _ADDRESS.fullmatch(value):
        raise UnsendableError(f"{field} is not an address")
    return value


def _link(client_origin: str, token_hash: str, field: str, kind: VerificationType) -> str:
    if not _TOKEN_HASH.fullmatch(token_hash):
        raise UnsendableError(f"{field} is not a token hash")
    return verification_link(client_origin, token_hash, kind)


def plan(payload: HookPayload, client_origin: str) -> tuple[PlannedMessage, ...]:
    """The messages one verified request asks for (`mail.go:816-880`).

    **The email-change hashes are crossed, and deliberately so here.** With secure email change on,
    GoTrue puts the *new* address's hash in `token_hash` and the *current* address's in
    `token_hash_new` (its own `BUG(cstockton)` notes, `mail.go:820-834`, and `templatemailer.go:
    264-279`, which sends the new address `EmailChangeTokenNew` and the current one
    `EmailChangeTokenCurrent`). So the new address gets `token_hash` and the current one
    `token_hash_new`, which is what each hash is the hash *of*. Without a current address there is
    one message, to the new one.
    """
    data = payload.email_data
    user = payload.user
    action = data.email_action_type
    if action == "signup":
        return (
            PlannedMessage(
                "account",
                _address(user.email, "email"),
                MessageKind.CONFIRM_SIGN_UP,
                link=_link(client_origin, data.token_hash, "token_hash", VerificationType.SIGN_UP),
            ),
        )
    if action == "recovery":
        return (
            PlannedMessage(
                "account",
                _address(user.email, "email"),
                MessageKind.RESET_PASSWORD,
                link=_link(client_origin, data.token_hash, "token_hash", VerificationType.RECOVERY),
            ),
        )
    if action == "magiclink":
        return (
            PlannedMessage(
                "account",
                _address(user.email, "email"),
                MessageKind.SIGN_IN_LINK,
                link=_link(
                    client_origin, data.token_hash, "token_hash", VerificationType.MAGIC_LINK
                ),
            ),
        )
    if action == "email_change":
        new_address = _address(user.new_email, "new_email")
        messages = [
            PlannedMessage(
                "new_address",
                new_address,
                MessageKind.CONFIRM_NEW_EMAIL,
                link=_link(
                    client_origin, data.token_hash, "token_hash", VerificationType.EMAIL_CHANGE
                ),
            )
        ]
        if data.token_hash_new:
            messages.append(
                PlannedMessage(
                    "current_address",
                    _address(user.email, "email"),
                    MessageKind.CONFIRM_EMAIL_CHANGE,
                    link=_link(
                        client_origin,
                        data.token_hash_new,
                        "token_hash_new",
                        VerificationType.EMAIL_CHANGE,
                    ),
                    new_email=new_address,
                )
            )
        return tuple(messages)
    if action == "reauthentication":
        if not _CODE.fullmatch(data.token):
            raise UnsendableError("token is not a code")
        return (
            PlannedMessage(
                "account",
                _address(user.email, "email"),
                MessageKind.VERIFICATION_CODE,
                code=data.token,
            ),
        )
    raise UnsendableError("email_action_type is not one Eulen sends")


# --------------------------------------------------------------------------- the signature ---


def decode_secrets(configured: str) -> tuple[bytes, ...]:
    """The HMAC keys a `|`-separated `v1,whsec_<base64>` setting names, as GoTrue derives them:
    the base64 body, decoded (`hookshttp.go:269-271`, `webhook.go:39-46`)."""
    return tuple(
        base64.b64decode(entry.removeprefix(HOOK_SECRET_PREFIX), validate=True)
        for entry in configured.split("|")
    )


def expected_signature(key: bytes, webhook_id: str, timestamp: str, body: bytes) -> bytes:
    """Standard Webhooks' `v1` signature: base64 of HMAC-SHA256 over `{id}.{timestamp}.{body}`."""
    signed = f"{webhook_id}.{timestamp}.".encode() + body
    return base64.b64encode(hmac.new(key, signed, sha256).digest())


@dataclass(frozen=True, slots=True)
class Verified:
    webhook_id: str


class Refusal(StrEnum):
    """Why a request was refused before its body was read: a reason code for the log line, never
    for the caller, who is told `401` and nothing more."""

    MISSING_HEADERS = "missing_headers"
    MALFORMED_HEADERS = "malformed_headers"
    STALE = "stale_timestamp"
    EARLY = "future_timestamp"
    NO_MATCH = "no_matching_signature"


def verify(
    keys: Sequence[bytes], headers: Mapping[str, str], body: bytes, *, now: int | None = None
) -> Verified | Refusal:
    """Whether `body` arrived exactly as the identity provider signed it, within the tolerance.

    Every `v1` signature in the header is tried against every key, compared with
    `hmac.compare_digest` and never `==`: an early-exit comparison leaks how much of a guess was
    right. GoTrue joins several signatures with `", "` where the standard says a space, so a
    trailing comma is stripped from each.
    """
    webhook_id = headers.get(ID_HEADER)
    timestamp = headers.get(TIMESTAMP_HEADER)
    signature = headers.get(SIGNATURE_HEADER)
    if not webhook_id or not timestamp or not signature:
        return Refusal.MISSING_HEADERS
    if not _WEBHOOK_ID.fullmatch(webhook_id) or not _TIMESTAMP.fullmatch(timestamp):
        return Refusal.MALFORMED_HEADERS
    instant = int(time.time()) if now is None else now
    if instant - int(timestamp) > TOLERANCE_SECONDS:
        return Refusal.STALE
    if int(timestamp) - instant > TOLERANCE_SECONDS:
        return Refusal.EARLY
    candidates = [
        candidate.rstrip(",").partition(",")
        for candidate in signature.split()
        if candidate.startswith("v1,")
    ]
    for key in keys:
        expected = expected_signature(key, webhook_id, timestamp, body)
        for _version, _separator, provided in candidates:
            # Bytes, because `compare_digest` raises on two strings that are not both ASCII and a
            # header is whatever the caller wrote.
            if hmac.compare_digest(expected, provided.encode("utf-8")):
                return Verified(webhook_id)
    return Refusal.NO_MATCH


# ----------------------------------------------------------------------------- the runtime ---


def refusal(http_code: int, message: str) -> JSONResponse:
    """The hook's error contract: a `200` whose body fails the student's request with `http_code`
    and `message` (`hookserrors.go:56-90`)."""
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"error": {"http_code": http_code, "message": message}},
    )


class AccountEmailHook:
    """Everything the route needs, built once per process in the lifespan."""

    def __init__(
        self,
        *,
        secrets: str | None,
        client_origin: str | None,
        mailer: AccountMailer,
        database: Database,
        redis: RedisConnection,
    ) -> None:
        self._keys = decode_secrets(secrets) if secrets is not None else ()
        self._client_origin = client_origin
        self._mailer = mailer
        self._database = database
        self._redis = redis

    @property
    def mailer(self) -> AccountMailer:
        """The platform's mailer, for the other emails the kernel sends (§5.8)."""
        return self._mailer

    @property
    def can_verify(self) -> bool:
        return bool(self._keys)

    @property
    def is_ready(self) -> bool:
        """Whether a verified request could become a sent message: a secret, a client origin and a
        configured mailer."""
        return self.can_verify and self._client_origin is not None and self._mailer.is_configured

    def extension_states(self) -> dict[str, bool]:
        """This extension's state, for the role's startup line (`assess_extensions`)."""
        return {ACCOUNT_EMAIL_EXTENSION: self.is_ready}

    def verify(self, headers: Mapping[str, str], body: bytes) -> Verified | Refusal:
        return verify(self._keys, headers, body)

    async def first_sighting(self, webhook_id: str) -> bool:
        """Record `webhook_id`, and say whether this is the first time it was seen.

        One `SET NX` with an expiry, under the application-cache role like every other short-lived,
        non-authoritative key (`security/ratelimit.py`'s keyspace note). The id is the provider's
        random message id, not anything about the student. A Redis flush forgets the ids, and the
        timestamp tolerance is then the only replay bound for at most `REPLAY_WINDOW`.
        """
        key = namespaced_key(KeyRole.CACHE, "account-email", "webhook", webhook_id)
        stored = await self._redis.client.set(
            key, "1", nx=True, px=int(REPLAY_WINDOW.total_seconds() * 1000)
        )
        return bool(stored)

    async def language_of(self, user: HookUser) -> Language:
        """The student's language (`account_email.resolve_language`), read in a short session of
        its own that is closed before anything is sent: no network call happens inside a
        transaction (`dependencies.py`)."""
        async with self._database.session() as session:
            return await resolve_language(session, user.id, user.user_metadata)

    async def handle(self, verified: Verified, body: bytes) -> Response:
        """Everything after verification, inside the time the identity provider waits for it.

        Any failure the steps below do not answer themselves is logged by its type alone — an
        exception's text can carry what it was handed, and here that could be a one-time value —
        and answered as unsendable, so it still reaches the student as a failed request.
        """
        try:
            async with asyncio.timeout(HANDLING_BUDGET_SECONDS):
                return await self._handle(verified, body)
        except TimeoutError:
            logger.warning("Account email was not sent", extra={"mail_outcome": "timed_out"})
            return refusal(status.HTTP_503_SERVICE_UNAVAILABLE, SEND_FAILED)
        except Exception as error:
            logger.error("Account email hook failed", extra={"hook_error": type(error).__name__})
            return refusal(status.HTTP_500_INTERNAL_SERVER_ERROR, NOT_SENT)

    async def _handle(self, verified: Verified, body: bytes) -> Response:
        try:
            first = await self.first_sighting(verified.webhook_id)
        except _REPLAY_RECORD_UNAVAILABLE as error:
            # Without the record a copy of this request could be sent again, so nothing is sent.
            logger.error(
                "Account email hook could not record the request",
                extra={"hook_error": type(error).__name__},
            )
            return refusal(status.HTTP_503_SERVICE_UNAVAILABLE, SEND_FAILED)
        if not first:
            logger.warning("Account email hook refused a replayed request")
            return Response(status_code=status.HTTP_401_UNAUTHORIZED)

        try:
            payload = HookPayload.model_validate_json(body)
        except ValidationError as error:
            # Where it failed, never what it held: a validation error's text quotes the input.
            logger.error(
                "Account email hook received a payload it does not recognise",
                extra={
                    "hook_fields": sorted(
                        {".".join(str(part) for part in issue["loc"]) for issue in error.errors()}
                    )
                },
            )
            return refusal(status.HTTP_500_INTERNAL_SERVER_ERROR, NOT_SENT)

        action = payload.email_data.email_action_type
        logged_action = action if action in SENT_ACTIONS or action in UNSENT_ACTIONS else "other"
        if action in UNSENT_ACTIONS:
            logger.error(
                "Account email refused: Eulen does not send this type",
                extra={"email_action_type": logged_action},
            )
            return refusal(status.HTTP_500_INTERNAL_SERVER_ERROR, NOT_SENT)
        if not self.is_ready or self._client_origin is None:
            logger.error(
                "Account email not sent: the mail provider or the client origin is not configured",
                extra={"email_action_type": logged_action},
            )
            return refusal(status.HTTP_503_SERVICE_UNAVAILABLE, SEND_FAILED)
        try:
            planned = plan(payload, self._client_origin)
        except UnsendableError as error:
            logger.error(
                "Account email refused: the request cannot be sent",
                extra={"email_action_type": logged_action, "hook_reason": str(error)},
            )
            return refusal(status.HTTP_500_INTERNAL_SERVER_ERROR, NOT_SENT)

        try:
            language = await self.language_of(payload.user)
        except (SQLAlchemyError, OSError, DatabaseNotConfiguredError) as error:
            # The type alone: a database error's text carries the statement's parameters.
            logger.error(
                "Account email not sent: the student's language could not be read",
                extra={"email_action_type": logged_action, "hook_error": type(error).__name__},
            )
            return refusal(status.HTTP_503_SERVICE_UNAVAILABLE, SEND_FAILED)

        messages = []
        for message in planned:
            rendered = render(
                message.kind,
                language,
                link=message.link,
                code=message.code,
                new_email=message.new_email,
            )
            messages.append(
                DesignedMessage(
                    to=message.to,
                    subject=rendered.subject,
                    html=rendered.html,
                    text=rendered.text,
                    inline_images=(APP_ICON,),
                    idempotency_key=(
                        f"eulen-account-email/{payload.metadata.uuid}/{message.recipient}"
                    ),
                )
            )
        # An email change is two messages, and one can be accepted while the other fails, or both
        # be accepted after the budget has run out. Either way the identity provider fails the
        # request and rolls its tokens back (`mail.go:335-347`), so a message already delivered
        # carries a link that no longer works; the student's retry issues both again. There is no
        # way to recall a message the provider has accepted, so this is the honest outcome.
        outcomes = await asyncio.gather(
            *(
                self._mailer.send_designed(message, timeout=SEND_TIMEOUT_SECONDS)
                for message in messages
            )
        )
        if all(outcome is Delivery.SENT for outcome in outcomes):
            logger.info(
                "Account email sent",
                extra={
                    "email_action_type": logged_action,
                    "email_language": language.value,
                    "email_messages": len(messages),
                },
            )
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        if all(outcome in {Delivery.SENT, Delivery.RATE_LIMITED} for outcome in outcomes):
            return refusal(status.HTTP_429_TOO_MANY_REQUESTS, TOO_MANY)
        return refusal(status.HTTP_503_SERVICE_UNAVAILABLE, SEND_FAILED)


def account_email_hook(request: Request) -> AccountEmailHook:
    """The hook this application was built with."""
    hook = getattr(request.app.state, STATE_ATTRIBUTE, None)
    if not isinstance(hook, AccountEmailHook):  # pragma: no cover — wiring defect
        raise RuntimeError(
            "The account-email hook is not registered on this application; "
            "`create_app` builds it in the lifespan."
        )
    return hook


@router.post(HOOK_PATH, summary="Identity provider send-email hook", include_in_schema=False)
async def receive_account_email(request: Request) -> Response:
    """Verify, then render and send (§32.115).

    `include_in_schema=False` because this is the identity provider's endpoint, not a client's: it
    takes no bearer token and its body is the provider's shape.

    **Refusals before the body is read are bare.** No secret configured is `503`, a request that is
    not signed is `401`, and neither says more: the caller of an unsigned request is not the
    identity provider, and what it got wrong is useful only to whoever sent it.
    """
    hook = account_email_hook(request)
    if not hook.can_verify:
        logger.error("Account email hook called with no signing secret configured")
        return Response(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    body = await request.body()
    verdict = hook.verify(request.headers, body)
    if isinstance(verdict, Refusal):
        logger.warning("Account email hook refused a request", extra={"hook_refusal": verdict})
        return Response(status_code=status.HTTP_401_UNAUTHORIZED)
    return await hook.handle(verdict, body)


__all__ = [
    "ACCOUNT_EMAIL_EXTENSION",
    "HOOK_PATH",
    "SENT_ACTIONS",
    "STATE_ATTRIBUTE",
    "UNSENT_ACTIONS",
    "AccountEmailHook",
    "HookPayload",
    "PlannedMessage",
    "UnsendableError",
    "Verified",
    "account_email_hook",
    "decode_secrets",
    "expected_signature",
    "plan",
    "refusal",
    "router",
    "verify",
]
