"""Transactional email, behind an internal interface (§32.15, §17.4, §32.115).

**Resend, called through a `Mailer` protocol.** The provider is a key, a sender address
and one HTTP shape; nothing above this module names it, so a provider swap is an
implementation of the protocol and a settings change (§32.15's reversibility clause).

**Two kinds of message, one integration, one design.** Notification email (§17.4) and the
account emails the identity provider hands to this backend (§32.115, founder decision D20) go
through the same key, the same sender and the same endpoint, which keeps one sending reputation
rather than two. Both are rendered in Eulen's one email design (`eulen/accounts/email_layout.py`,
founder decisions D20 and D22) — a designed HTML part beside a plain-text part with the same words
and the app icon as an inline attachment — and both arrive here as a `DesignedMessage`. They differ
in what a failure means, so they differ in how they are sent:

- **A notification** (`send`) is the second of two channels for a fact the durable row already
  holds. It is re-asked through a rate limit, and it reports a bare yes or no.
- **An account email** (`send_designed`) is the only channel for a one-time link, and a student
  is waiting on the request that asked for it. It is tried once within the time the identity
  provider waits for its hook, and it reports *why* it failed (`Delivery`), because that decides
  what the student is told and whether an operator is alerted.

**An unconfigured mailer sends nothing and fails nothing** (§32.44). No key or no sender
address is the ordinary state of a development deployment. For a notification, §17.4's other
channel is what a student reads; for an account email there is no other channel, so the hook
answers that it could not send (`Delivery.NOT_CONFIGURED`) rather than pretending it did, and a
production `api` refuses to start without one (`account_email`, D5 (a)).

**Nothing here decides whether to send, or what.** Category preferences and the durable row
belong to `notifications.py`; the account emails' words, language and links to
`eulen.accounts.account_email`. This takes a message and reports what the provider did with it.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from typing import Final, Protocol

import httpx2

from config.base import AppSettings
from eulen.accounts.account_email import Delivery
from eulen.accounts.email_layout import DesignedMessage
from eulen.services.backoff import retry_after_delay

logger = logging.getLogger(__name__)

MAIL_EXTENSION: Final = "mail"
"""The name the tier's manifest declares this extension under (§3.3)."""
SEND_TIMEOUT: Final = 10.0
"""Seconds one send may take.

Short, because sending happens on a worker behind a notification that is already durable:
a slow provider should cost this delivery, not the job's whole batch.
"""

RATE_LIMITED: Final = "rate_limit_exceeded"
"""The `name` Resend puts on a `429` that means "too many requests a second" (10 a second per
team by default, `resend.com/docs/api-reference/rate-limit`). Its other two `429`s,
`daily_quota_exceeded` and `monthly_quota_exceeded`, mean the plan's allowance is spent, which no
wait within a job's lifetime changes."""

CONCURRENT_IDEMPOTENT_REQUEST: Final = "concurrent_idempotent_requests"
"""The `409` Resend answers while another request with the same `Idempotency-Key` is still in
flight (`resend.com/docs/api-reference/errors`): the first attempt may yet succeed, so it is a
failure worth retrying, not a refusal."""

IDEMPOTENCY_HEADER: Final = "Idempotency-Key"
"""Resend's own header: the same key within 24 hours returns the first response rather than
sending again (`resend.com/docs/api-reference/emails/send-email`)."""

_ERROR_NAME: Final = re.compile(r"[a-z_]{1,64}")
"""What a Resend error `name` looks like. Only a value of this shape is logged: the field is the
provider's code for the failure, and nothing the provider echoes back is logged as free text."""

sleep = asyncio.sleep
"""The wait, as a module attribute so a test spends none of it."""

RATE_LIMIT_RETRIES: Final = 2
MAXIMUM_RATE_LIMIT_WAIT_SECONDS: Final = 5.0
"""How a rate-limited send is re-asked: at most twice, after the `retry-after` Resend states
(one second where it states none), never for longer than this. The weekly recap sweep sends a
student at a time from one worker, so the limit is reached only when several workers send at
once; a short wait clears it, and a longer one would hold a job whose delivery is the second of
two channels for a fact the student can already read in the app."""


class Mailer(Protocol):
    """§32.15's interface: a notification, and an account email, each as its designed parts."""

    @property
    def is_configured(self) -> bool:
        """Whether this deployment can send at all — no I/O (§32.44)."""
        ...

    async def send(self, message: DesignedMessage) -> bool:
        """Send one notification email. Returns whether the provider accepted it.

        **Never raises.** A transactional email is the second of two channels for the same
        fact (§17.4), and an exception here would fail a job whose durable half already
        succeeded.
        """
        ...

    async def send_designed(self, message: DesignedMessage, *, timeout: float) -> Delivery:
        """Send one account email once, within `timeout` seconds, and say what happened.

        **Never raises**, for the hook's sake: whatever the provider does, the identity provider
        is owed an answer in its own contract before it gives up waiting (§32.115).
        """
        ...


class ResendMailer:
    """The launch implementation (§32.15).

    Holds the process's shared HTTP client rather than opening one, for the reason every
    other outbound client in this backend does: a client per send is a TLS handshake per
    send.
    """

    def __init__(
        self,
        client: httpx2.AsyncClient,
        *,
        api_key: str | None,
        from_address: str | None,
        endpoint: str,
    ) -> None:
        self._client = client
        self._api_key = api_key
        self._from_address = from_address
        self._endpoint = endpoint

    @property
    def is_configured(self) -> bool:
        return self._api_key is not None and self._from_address is not None

    def extension_states(self) -> dict[str, bool]:
        """The mail extension's state, for a role's startup line (`assess_extensions`)."""
        return {MAIL_EXTENSION: self.is_configured}

    async def send(self, message: DesignedMessage) -> bool:
        """Re-asked through a rate limit with the message's own idempotency key, so a send the
        provider accepted but whose answer was lost is never delivered twice."""
        if not self.is_configured:
            return False
        try:
            retries = 0
            while True:
                response = await self._client.post(
                    self._endpoint,
                    json=self._payload(message),
                    headers=self._headers(message),
                    timeout=SEND_TIMEOUT,
                )
                if retries < RATE_LIMIT_RETRIES and _is_rate_limited(response):
                    stated = retry_after_delay(response.headers.get("retry-after"))
                    wait = stated.total_seconds() if stated is not None else 1.0
                    await sleep(min(wait, MAXIMUM_RATE_LIMIT_WAIT_SECONDS))
                    retries += 1
                    continue
                break
            response.raise_for_status()
        except (httpx2.HTTPError, httpx2.InvalidURL) as error:
            # No address and no subject in the log line: §25.1 redacts at the logging
            # boundary, and an email address is content this backend has no reason to
            # write into an operational record.
            logger.warning(
                "Notification email was not sent",
                extra={"mail_error": type(error).__name__},
            )
            return False
        return True

    async def send_designed(self, message: DesignedMessage, *, timeout: float) -> Delivery:
        """One attempt, as `multipart/alternative` with the icon as an inline attachment.

        **One attempt, and no wait for a rate limit.** The identity provider gives its hook five
        seconds in all (`hookshttp.go:27`), and a `retry-after` wait inside that budget would
        spend the time the student is waiting on; a rate-limited send is reported as such and the
        student asks again.

        **The idempotency key is the message's own**, the same on every attempt the identity
        provider makes at one request: if it retries a request whose answer it lost after this
        send was accepted, the provider returns the first response instead of a second email.

        **Nothing about the message is logged** — no address, no subject, no part, no key — only
        the outcome, the provider's status and its error code.
        """
        if not self.is_configured:
            return Delivery.NOT_CONFIGURED
        try:
            response = await self._client.post(
                self._endpoint,
                json=self._payload(message),
                headers=self._headers(message),
                timeout=timeout,
            )
        except (httpx2.HTTPError, httpx2.InvalidURL) as error:
            logger.warning(
                "Account email was not sent",
                extra={"mail_outcome": Delivery.UNAVAILABLE, "mail_error": type(error).__name__},
            )
            return Delivery.UNAVAILABLE
        outcome = _designed_outcome(response)
        if outcome is not Delivery.SENT:
            # A refusal is a configuration fault an operator has to fix — a key, a sender domain —
            # so it is an error, which is what reaches Sentry; anything that may clear by itself
            # is a warning.
            level = logging.ERROR if outcome is Delivery.REFUSED else logging.WARNING
            logger.log(
                level,
                "Account email was not sent",
                extra={
                    "mail_outcome": outcome,
                    "mail_status": response.status_code,
                    "mail_error_name": _error_name(response),
                },
            )
        return outcome

    def _payload(self, message: DesignedMessage) -> dict[str, object]:
        """One message as Resend's send request: `multipart/alternative`, with every inline image
        as an attachment its HTML references by `content_id`, and the message's own headers —
        a notification's `List-Unsubscribe` pair — where it has any (Resend's `headers`)."""
        payload: dict[str, object] = {
            "from": self._from_address,
            "to": [message.to],
            "subject": message.subject,
            "html": message.html,
            "text": message.text,
            "attachments": [
                {
                    "content": base64.b64encode(image.data).decode("ascii"),
                    "filename": image.filename,
                    "content_type": image.content_type,
                    "content_id": image.content_id,
                }
                for image in message.inline_images
            ],
        }
        if message.headers:
            payload["headers"] = dict(message.headers)
        return payload

    def _headers(self, message: DesignedMessage) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            IDEMPOTENCY_HEADER: message.idempotency_key,
        }


def _designed_outcome(response: httpx2.Response) -> Delivery:
    """What Resend's answer means for an account email (`resend.com/docs/api-reference/errors`)."""
    if response.is_success:
        return Delivery.SENT
    if _is_rate_limited(response):
        return Delivery.RATE_LIMITED
    if (
        response.status_code == httpx2.codes.TOO_MANY_REQUESTS
        or response.status_code >= httpx2.codes.INTERNAL_SERVER_ERROR
        or _error_name(response) == CONCURRENT_IDEMPOTENT_REQUEST
    ):
        # A spent daily or monthly quota, the provider's own failure, or an earlier attempt at the
        # same message still in flight: nothing the request can fix, and nothing permanent.
        return Delivery.UNAVAILABLE
    return Delivery.REFUSED


def _error_name(response: httpx2.Response) -> str | None:
    """The `name` of a Resend error body, if it has one of the documented shape."""
    try:
        payload = response.json()
    except ValueError:
        return None
    name = payload.get("name") if isinstance(payload, dict) else None
    return name if isinstance(name, str) and _ERROR_NAME.fullmatch(name) else None


def _is_rate_limited(response: httpx2.Response) -> bool:
    """Whether Resend refused for the rate, as opposed to a spent quota or anything else.

    A `429` carries a JSON body whose `name` says which of its three it is; one that cannot be
    read is not treated as the retryable kind, because a quota is the likelier cause of a `429`
    nobody can explain and re-asking it only spends the allowance's remainder on attempts.
    """
    if response.status_code != httpx2.codes.TOO_MANY_REQUESTS:
        return False
    return _error_name(response) == RATE_LIMITED


class NullMailer:
    """A mailer for a deployment with no provider configured.

    Explicit rather than an `if mailer is not None` at every call site: "not configured"
    is a state the system has and should be able to name, and a `None` collaborator makes
    every caller responsible for remembering it (§32.44).
    """

    @property
    def is_configured(self) -> bool:
        return False

    def extension_states(self) -> dict[str, bool]:
        """Not configured, reported as such: a role's startup line names the absent mailer."""
        return {MAIL_EXTENSION: False}

    async def send(self, message: DesignedMessage) -> bool:
        logger.debug("Notification email skipped; no mail provider is configured")
        return False

    async def send_designed(self, message: DesignedMessage, *, timeout: float) -> Delivery:
        return Delivery.NOT_CONFIGURED


def build_mailer(settings: AppSettings, http: httpx2.AsyncClient) -> Mailer:
    """The process's mailer, or a null one where nothing is configured."""
    if settings.email_api_key is None or settings.email_from_address is None:
        return NullMailer()
    return ResendMailer(
        http,
        api_key=settings.email_api_key,
        from_address=settings.email_from_address,
        endpoint=settings.email_api_url,
    )


__all__ = [
    "MAIL_EXTENSION",
    "Mailer",
    "NullMailer",
    "ResendMailer",
    "build_mailer",
]
