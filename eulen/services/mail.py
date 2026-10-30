"""Transactional email, behind an internal interface (§32.15, §17.4).

**Resend, called through a `Mailer` protocol.** The provider is a key, a sender address
and one HTTP shape; nothing above this module names it, so a provider swap is an
implementation of the protocol and a settings change (§32.15's reversibility clause).

**An unconfigured mailer sends nothing and fails nothing** (§32.44). No key or no sender
address is the ordinary state of a development deployment, and §17.4's other channel —
the durable row plus the SSE stream — is what a student actually reads. An email that
could not be sent costs a nudge; a notification that failed to be *recorded* would cost
the fact, which is why the row is written first and the send is attempted after.

**Plain text in both languages, and that is a §22.1 decision rather than a shortcut.**
The alternative is HTML, where an Arabic message needs `dir="rtl"` and an English one does
not — two templates, of which one gets tested. Plain text is rendered by the mail client's
own bidi algorithm, identically well in both directions, so the two languages get the same
treatment by construction rather than by remembering to (§22.1: no surface is "good
enough" in Arabic if it would not be acceptable in English).

**Nothing here decides whether to send.** Category preferences, the student's language and
the durable row all belong to `notifications.py`; this takes an address, a subject and a
body, and reports whether the provider accepted them.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Final, Protocol

import httpx2

from config.base import AppSettings
from eulen.services.backoff import retry_after_delay

logger = logging.getLogger(__name__)

RESEND_ENDPOINT: Final = "https://api.resend.com/emails"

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
    """§32.15's interface. One method, because one method is all §17.4 needs."""

    @property
    def is_configured(self) -> bool:
        """Whether this deployment can send at all — no I/O (§32.44)."""
        ...

    async def send(self, *, to: str, subject: str, body: str) -> bool:
        """Send one message. Returns whether the provider accepted it.

        **Never raises.** A transactional email is the second of two channels for the same
        fact (§17.4), and an exception here would fail a job whose durable half already
        succeeded.
        """
        ...


class ResendMailer:
    """The launch implementation (§32.15).

    Holds the process's shared HTTP client rather than opening one, for the reason every
    other outbound client in this backend does: a client per send is a TLS handshake per
    send.
    """

    def __init__(
        self, client: httpx2.AsyncClient, *, api_key: str | None, from_address: str | None
    ) -> None:
        self._client = client
        self._api_key = api_key
        self._from_address = from_address

    @property
    def is_configured(self) -> bool:
        return self._api_key is not None and self._from_address is not None

    def extension_states(self) -> dict[str, bool]:
        """The mail extension's state, for a role's startup line (`assess_extensions`)."""
        return {MAIL_EXTENSION: self.is_configured}

    async def send(self, *, to: str, subject: str, body: str) -> bool:
        if not self.is_configured:
            return False
        try:
            retries = 0
            while True:
                response = await self._client.post(
                    RESEND_ENDPOINT,
                    json={"from": self._from_address, "to": [to], "subject": subject, "text": body},
                    headers={"Authorization": f"Bearer {self._api_key}"},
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


def _is_rate_limited(response: httpx2.Response) -> bool:
    """Whether Resend refused for the rate, as opposed to a spent quota or anything else.

    A `429` carries a JSON body whose `name` says which of its three it is; one that cannot be
    read is not treated as the retryable kind, because a quota is the likelier cause of a `429`
    nobody can explain and re-asking it only spends the allowance's remainder on attempts.
    """
    if response.status_code != httpx2.codes.TOO_MANY_REQUESTS:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("name") == RATE_LIMITED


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

    async def send(self, *, to: str, subject: str, body: str) -> bool:
        logger.debug("Notification email skipped; no mail provider is configured")
        return False


def build_mailer(settings: AppSettings, http: httpx2.AsyncClient) -> Mailer:
    """The process's mailer, or a null one where nothing is configured."""
    if settings.email_api_key is None or settings.email_from_address is None:
        return NullMailer()
    return ResendMailer(
        http, api_key=settings.email_api_key, from_address=settings.email_from_address
    )


__all__ = [
    "MAIL_EXTENSION",
    "RESEND_ENDPOINT",
    "Mailer",
    "NullMailer",
    "ResendMailer",
    "build_mailer",
]
