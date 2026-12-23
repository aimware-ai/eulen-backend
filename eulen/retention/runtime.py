"""The per-process retention collaborators, assembled once (§17).

Follows every other runtime's shape: one dataclass built in the application's lifespan and
read off `app.state`, so a Dashboard read never rebuilds a database pool or a credit
service per request.

**The credit service is the one the rest of the application uses**, not a second copy.
§17.1's usage widget reads **live** bucket state (§32.23), and a Dashboard that consulted
its own engine would be reading a different answer than the one a turn is admitted
against — which is precisely the divergence the live read exists to prevent.

**The count of cards due is `workspace`'s**, handed in as the `DueCards` port the Dashboard
declares (D3(a)), because `retention` may not import the block beside it — and so is the work filed
under each course, handed in as the `FiledWork` port course activity declares.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from fastapi import Request

from eulen.accounts.credits import CreditService
from eulen.data.engine import Database
from eulen.retention.activity import FiledWork
from eulen.retention.dashboard import DueCards
from eulen.services.notifications import Notifier

STATE_ATTRIBUTE: Final = "retention"
"""Where the runtime lives on `app.state`."""


@dataclass(frozen=True, slots=True)
class RetentionRuntime:
    """Everything §17's routes need, built once per process."""

    database: Database
    credits: CreditService
    notifier: Notifier
    cards: DueCards
    """`workspace`'s count of cards due (`workspace.cards.DueCards`), for the Dashboard."""

    filed_work: FiledWork
    """`workspace`'s work filed under each course (`workspace.filed_work.FiledWork`), for
    `GET /v1/course-activity`."""


def runtime_of(request: Request) -> RetentionRuntime:
    runtime = getattr(request.app.state, STATE_ATTRIBUTE, None)
    if not isinstance(runtime, RetentionRuntime):  # pragma: no cover — wiring defect
        raise RuntimeError(
            "The retention runtime is not registered on this application; "
            "`create_app` builds it in the lifespan."
        )
    return runtime


def build_retention_runtime(
    database: Database,
    metering: CreditService,
    notifier: Notifier,
    cards: DueCards,
    filed_work: FiledWork,
) -> RetentionRuntime:
    """Assemble §17's collaborators from runtimes the application already built."""
    return RetentionRuntime(
        database=database,
        credits=metering,
        notifier=notifier,
        cards=cards,
        filed_work=filed_work,
    )


__all__ = [
    "STATE_ATTRIBUTE",
    "RetentionRuntime",
    "build_retention_runtime",
    "runtime_of",
]
