"""The per-process billing collaborators, assembled once (§19.2, §30.1).

The same shape `AccountsRuntime` takes and for the same reason: a Stripe client rebuilt
per request would rebuild an HTTP connection pool per request, and a price cache that
lived on a request would never be a cache.

Built in the application's lifespan and read off `app.state`, so a test can replace the
gateway with one pointed at a recorded fixture without reaching into any handler.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from arq import ArqRedis
from fastapi import Request

from eulen.billing.service import EventProcessor
from eulen.billing.stripe_gateway import StripeGateway

STATE_ATTRIBUTE = "billing"
"""Where the runtime lives on `app.state`."""


@dataclass(frozen=True, slots=True)
class BillingRuntime:
    """What the billing routes need."""

    gateway: StripeGateway
    processor: EventProcessor
    queue: ArqRedis | None
    """The ARQ connection webhook processing is dispatched onto, or `None`.

    Optional deliberately. §19.2's ordering makes the durable row the queue and the
    dispatch an optimisation on top of it — a deployment with no Redis still receives,
    verifies, persists and acknowledges every webhook, and the scheduled sweeper collects
    what was never dispatched. Making this required would turn a Redis outage into lost
    entitlement changes, which is precisely what persisting first exists to prevent.
    """

    queue_of: Callable[[str], str] | None = None
    """Which queue a job is registered on — `eulen.worker.queue_of`, injected for the reason
    `ChatRuntime.queue_of` gives: the worker registers this package's jobs, so importing its
    registry here would be a cycle (`EULEN_MODULAR_MONOLITH.md` §4.3, B1). `None` in the worker,
    whose runtime dispatches nothing (`queue` is `None` there too)."""


def billing_runtime(request: Request) -> BillingRuntime:
    """The billing runtime this application was built with."""
    runtime = getattr(request.app.state, STATE_ATTRIBUTE, None)
    if not isinstance(runtime, BillingRuntime):  # pragma: no cover — wiring defect
        raise RuntimeError(
            "The billing runtime is not registered on this application; "
            "`create_app` builds it in the lifespan."
        )
    return runtime
