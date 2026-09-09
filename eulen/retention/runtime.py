"""The per-process retention collaborators, assembled once (§17).

Follows every other runtime's shape: one dataclass built in the application's lifespan and
read off `app.state`, so a Dashboard read never rebuilds a database pool or a credit
service per request.

**The credit service is the one the rest of the application uses**, not a second copy.
§17.1's usage widget reads **live** bucket state (§32.23), and a Dashboard that consulted
its own engine would be reading a different answer than the one a turn is admitted
against — which is precisely the divergence the live read exists to prevent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from fastapi import Request

from eulen.accounts.credits import CreditService
from eulen.chat.streaming import NotificationStream
from eulen.data.engine import Database
from eulen.retention.mail import Mailer
from eulen.retention.notifications import Notifier

STATE_ATTRIBUTE: Final = "retention"
"""Where the runtime lives on `app.state`."""


@dataclass(frozen=True, slots=True)
class RetentionRuntime:
    """Everything §17's routes need, built once per process."""

    database: Database
    credits: CreditService
    notifier: Notifier


def runtime_of(request: Request) -> RetentionRuntime:
    runtime = getattr(request.app.state, STATE_ATTRIBUTE, None)
    if not isinstance(runtime, RetentionRuntime):  # pragma: no cover — wiring defect
        raise RuntimeError(
            "The retention runtime is not registered on this application; "
            "`create_app` builds it in the lifespan."
        )
    return runtime


def build_notifier(database: Database, stream: NotificationStream, mailer: Mailer) -> Notifier:
    """§17.4's two-channel deliverer.

    A function rather than a direct construction at each call site, because the `api`
    process, the worker and the scheduler all need one and all three must hand it the same
    three collaborators — a notification that reached the stream from one process and the
    mailer from another would be two half-deliveries.
    """
    return Notifier(database, stream, mailer)


def build_retention_runtime(
    database: Database, metering: CreditService, notifier: Notifier
) -> RetentionRuntime:
    """Assemble §17's collaborators from runtimes the application already built."""
    return RetentionRuntime(database=database, credits=metering, notifier=notifier)


__all__ = [
    "STATE_ATTRIBUTE",
    "RetentionRuntime",
    "build_notifier",
    "build_retention_runtime",
    "runtime_of",
]
