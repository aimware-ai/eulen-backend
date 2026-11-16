"""Liveness, readiness, and the dependency states readiness reports (§25.5).

`/health` answers "is this process alive". `/health/ready` answers "can it serve", by
reporting one state per registered dependency.

**The state vocabulary is §10.11's, applied one layer down.** §32.44 governs §25.5
explicitly, and the rule that travels with it is the one that shapes this module:
*never claim availability on the strength of configuration alone.* A dependency that is
configured but has not been probed reports `not_checked`, never `ok` — exactly as a
retrieval source that was not consulted reports `not_checked` rather than pretending it
found nothing. Four truths, kept apart:

| State | Meaning | §10.11 analogue |
|---|---|---|
| `ok` | Probed this request, and it answered | `ok` |
| `not_configured` | No configuration exists for it | `absent` |
| `failing` | Configured, probed, and the probe failed or timed out | `error` |
| `not_checked` | Configured, but nothing probes it yet | `not_checked` |

§25.5 also states that a not-configured dependency is not a fault in development but is
a boot failure in production. That is not re-implemented here: `config/production.py`
narrows the six required variables, so a production process missing one exits during
settings construction and never reaches readiness at all. A second check here could only
disagree with the first.

**Registration belongs to the phase that owns the client.** This module ships the
registry, the states and the endpoints; the phases register into it. Phase 2 registered
Postgres, Redis and object storage alongside the clients that can genuinely probe them, and
Phase 5 registered provider reachability, so `/health/ready` now reports the live dependency
map rather than the empty one a service with no dependencies yet would honestly show.

**A dependency's state and its effect on readiness are two different questions.** Only a
**required** dependency failing means this process cannot serve: its own stores are what
every route needs. A dependency outside Eulen's control — the inference provider is the one
— is registered `required=False`: it is still probed, still reported, and its failure is
still logged, but another service's outage does not make a healthy replica unfit to answer
the requests that do not need that service. Taking the whole instance out of rotation on a
transient provider probe would turn a degraded feature into an outage, and §20's admission
layer already absorbs provider slowness by queueing.

**Nothing here discloses internals.** A failing probe reports `failing` and nothing
more; the exception is logged server-side, redacted (§25.1). The endpoint is
unauthenticated, and an error string naming a host, a driver or a vendor would be
exactly the internal disclosure §21.2 and §26.3 forbid.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_SECONDS: Final = 2.0
"""How long one probe may take before it is reported `failing`.

Readiness is polled by the platform on a short interval; a probe that hangs would turn
a slow dependency into an unresponsive health endpoint, which is a worse failure than
the one being reported.
"""


class DependencyState(StrEnum):
    """The four truths a dependency can be in (§25.5, §32.44)."""

    OK = "ok"
    NOT_CONFIGURED = "not_configured"
    FAILING = "failing"
    NOT_CHECKED = "not_checked"


class ReadinessStatus(StrEnum):
    """The aggregate answer.

    `degraded` is reserved for a **required** dependency that is configured and actively
    failing. `not_configured` and `not_checked` do not degrade readiness: nothing in the
    running code depends on a dependency that has no probe, and a dependency deliberately
    left unconfigured in development is not a fault (§25.5). Nor does an advisory
    dependency's failure — it is reported as `failing` and left to the feature that uses it.
    """

    READY = "ready"
    DEGRADED = "degraded"


Probe = Callable[[], Awaitable[None]]
"""A dependency probe: succeeds by returning, fails by raising."""


@dataclass(frozen=True, slots=True)
class Dependency:
    """One dependency readiness reports on.

    `is_configured` and `probe` are separate on purpose. Configuration presence is what
    distinguishes `not_configured` from the rest, and it is knowable without any I/O;
    the probe is what distinguishes `ok` from `failing`, and it costs a round trip. A
    dependency registered without a probe is reportable but not claimable — it reports
    `not_checked`.

    `required` is the third question: whether this process can serve without it. It defaults
    to `True`, which is right for the stores every route needs, and is set to `False` for a
    dependency outside Eulen's control whose failure is a degraded feature rather than an
    unserviceable instance. `required=False` changes nothing about what is probed or
    reported — a failing advisory dependency still reports `failing` — only what the
    aggregate does with that answer.
    """

    name: str
    is_configured: Callable[[], bool]
    probe: Probe | None = None
    required: bool = True


class DuplicateDependencyError(ValueError):
    """Two dependencies were registered under one name."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"A dependency named {name!r} is already registered.")


class DependencyRegistry:
    """The set of dependencies `/health/ready` reports on."""

    def __init__(self) -> None:
        self._dependencies: dict[str, Dependency] = {}

    def register(self, dependency: Dependency) -> None:
        """Add a dependency. Registering one name twice is a programming error."""
        if dependency.name in self._dependencies:
            raise DuplicateDependencyError(dependency.name)
        self._dependencies[dependency.name] = dependency

    def clear(self) -> None:
        """Drop every registration.

        The one isolation seam on the global `registry` below: `tests/conftest.py` and the
        router cases in `tests/eulen/observability/test_health.py` call it so one case's
        registrations cannot answer the next. Nothing in production calls it — a process
        registers once, for the life of the process.
        """
        self._dependencies.clear()

    @property
    def names(self) -> tuple[str, ...]:
        """The registered names, in registration order.

        The only reading of *what is registered* that runs no probe: `evaluate()` is the live
        reading and answers a different question. `tests/eulen/observability/test_health.py`
        pins the registration order with it, and `tests/eulen/data/test_registration.py` pins
        the set the data layer wires (§25.5's dependency map one layer down). Nothing in
        production reads it.
        """
        return tuple(self._dependencies)

    async def evaluate(self) -> dict[str, DependencyState]:
        """Resolve every dependency's state, probing configured ones concurrently."""
        dependencies = list(self._dependencies.values())
        states = await asyncio.gather(*(self._evaluate_one(dep) for dep in dependencies))
        return dict(zip((dep.name for dep in dependencies), states, strict=True))

    def aggregate(self, states: Mapping[str, DependencyState]) -> ReadinessStatus:
        """Reduce this registry's own states to the aggregate readiness answer."""
        return aggregate(self._dependencies.values(), states)

    def is_required(self, name: str) -> bool:
        """Whether the dependency registered as `name` is one this process cannot serve
        without — what tells a failing store (`down`) from a failing advisory service
        (`degraded`) where the states are reported outside readiness (§23.2's
        `system.health_snapshot`, `analytics.jobs.snapshot_health`)."""
        return self._dependencies[name].required

    async def _evaluate_one(self, dependency: Dependency) -> DependencyState:
        if not dependency.is_configured():
            return DependencyState.NOT_CONFIGURED
        if dependency.probe is None:
            return DependencyState.NOT_CHECKED
        try:
            async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
                await dependency.probe()
        except Exception:
            # `asyncio.CancelledError` derives from `BaseException` and is deliberately
            # not caught here: a cancelled readiness request has no state to report.
            logger.warning(
                "Readiness probe failed",
                extra={"dependency": dependency.name},
                exc_info=True,
            )
            return DependencyState.FAILING
        return DependencyState.OK


def aggregate(
    dependencies: Iterable[Dependency], states: Mapping[str, DependencyState]
) -> ReadinessStatus:
    """Reduce per-dependency states to the aggregate readiness answer.

    Only a **required** dependency that is failing degrades readiness. An advisory one that
    is failing is still `failing` in the body and still logged, but it does not make the
    instance unfit to serve — which is the difference between a dependency this process
    cannot work without and a service whose outage degrades one feature.
    """
    for dependency in dependencies:
        if dependency.required and states[dependency.name] is DependencyState.FAILING:
            return ReadinessStatus.DEGRADED
    return ReadinessStatus.READY


registry: Final = DependencyRegistry()
"""The process-wide registry. Phases 2 and 5 register into this at application startup."""
