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

import logging
from typing import Final, Protocol

import httpx2

from config.base import AppSettings

logger = logging.getLogger(__name__)

RESEND_ENDPOINT: Final = "https://api.resend.com/emails"
SEND_TIMEOUT: Final = 10.0
"""Seconds one send may take.

Short, because sending happens on a worker behind a notification that is already durable:
a slow provider should cost this delivery, not the job's whole batch.
"""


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

    async def send(self, *, to: str, subject: str, body: str) -> bool:
        if not self.is_configured:
            return False
        try:
            response = await self._client.post(
                RESEND_ENDPOINT,
                json={"from": self._from_address, "to": [to], "subject": subject, "text": body},
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=SEND_TIMEOUT,
            )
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


class NullMailer:
    """A mailer for a deployment with no provider configured.

    Explicit rather than an `if mailer is not None` at every call site: "not configured"
    is a state the system has and should be able to name, and a `None` collaborator makes
    every caller responsible for remembering it (§32.44).
    """

    @property
    def is_configured(self) -> bool:
        return False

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


__all__ = ["RESEND_ENDPOINT", "Mailer", "NullMailer", "ResendMailer", "build_mailer"]
