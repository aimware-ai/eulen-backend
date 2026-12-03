"""Every sender's real payload, written into its email (founder decision D22).

The notification emails are written from the facts a sender records, so a sender whose payload
drifts from what `eulen.services.copy` reads would lose its email — the deliverer logs that and
keeps the row, because the email is the second channel. These two helpers are what make such a
drift fail the sender's own tests instead: the recording notifiers write every payload they are
handed (`written`), and the senders' tests that run the real `Notifier` hand it a configured
mailer (`WritingMailer`) under `tests/conftest.py`'s `emails_are_written`, which fails a test in
which an email could not be written.
"""

from __future__ import annotations

from collections.abc import Mapping

from eulen.accounts.account_email import Delivery
from eulen.accounts.email_layout import DesignedMessage, render
from eulen.accounts.models import Language
from eulen.services import copy
from eulen.services.models import NotificationCategory
from eulen.services.notifications import UnsubscribeLinks, UnsubscribeTokens

CLIENT_ORIGIN = "https://eulen.test"
UNSUBSCRIBE = UnsubscribeLinks(
    api_origin="https://api.eulen.test", tokens=UnsubscribeTokens([bytes(range(32))])
)
"""A deployment's unsubscribe links, so every email the senders' tests write carries one."""


def written(category: NotificationCategory, payload: Mapping[str, object]) -> None:
    """Write `payload`'s email in both languages, as the deliverer would, or raise."""
    for language in Language:
        render(
            copy.email(
                category,
                language,
                payload,
                client_origin=CLIENT_ORIGIN,
                unsubscribe_link=f"{UNSUBSCRIBE.api_origin}/v1/notifications/unsubscribe?token=t",
            ),
            language,
        )


class WritingMailer:
    """A configured mailer that accepts every message and keeps it, so the real `Notifier`
    writes every email it delivers."""

    def __init__(self) -> None:
        self.sent: list[DesignedMessage] = []

    @property
    def is_configured(self) -> bool:
        return True

    async def send(self, message: DesignedMessage) -> bool:
        self.sent.append(message)
        return True

    async def send_designed(self, message: DesignedMessage, *, timeout: float) -> Delivery:
        """Account emails are the hook's, never the notifier's: reaching this is a defect."""
        raise AssertionError("the notifier sent an account email")
