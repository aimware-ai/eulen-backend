"""Readiness: the four dependency states, and what each does to the aggregate (§25.5).

Phase 1's verification asks that readiness return the state distinction correctly
against a deliberately unconfigured dependency. The load-bearing case is the one §32.44
adds on top of that: **a configured dependency with nothing probing it reports
`not_checked`, never `ok`.** Claiming availability from configuration alone is the exact
failure §10.11 exists to prevent, and it is the failure a readiness endpoint is most
likely to commit.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from eulen.observability.health import (
    Dependency,
    DependencyRegistry,
    DependencyState,
    DuplicateDependencyError,
    ReadinessStatus,
    aggregate,
    registry,
)


def _configured() -> bool:
    return True


def _unconfigured() -> bool:
    return False


async def _succeeds() -> None:
    return None


async def _fails() -> None:
    raise ConnectionRefusedError("could not reach db.internal:5432 as user eulen")


async def _hangs() -> None:
    await asyncio.sleep(60)


# ------------------------------------------------------------------- the four states ---


async def test_an_unconfigured_dependency_reports_not_configured() -> None:
    """Phase 1 verification: a deliberately unconfigured dependency, stated as such."""
    subject = DependencyRegistry()
    subject.register(Dependency("postgres", is_configured=_unconfigured, probe=_succeeds))

    assert await subject.evaluate() == {"postgres": DependencyState.NOT_CONFIGURED}


async def test_an_unconfigured_dependency_is_never_probed() -> None:
    probed = False

    async def probe() -> None:
        nonlocal probed
        probed = True

    subject = DependencyRegistry()
    subject.register(Dependency("postgres", is_configured=_unconfigured, probe=probe))

    await subject.evaluate()

    assert not probed


async def test_a_configured_dependency_with_no_probe_reports_not_checked() -> None:
    """§32.44: never claim availability on the strength of configuration alone."""
    subject = DependencyRegistry()
    subject.register(Dependency("object_storage", is_configured=_configured))

    states = await subject.evaluate()

    assert states == {"object_storage": DependencyState.NOT_CHECKED}
    assert states["object_storage"] is not DependencyState.OK


async def test_a_successful_probe_reports_ok() -> None:
    subject = DependencyRegistry()
    subject.register(Dependency("redis", is_configured=_configured, probe=_succeeds))

    assert await subject.evaluate() == {"redis": DependencyState.OK}


async def test_a_raising_probe_reports_failing() -> None:
    subject = DependencyRegistry()
    subject.register(Dependency("postgres", is_configured=_configured, probe=_fails))

    assert await subject.evaluate() == {"postgres": DependencyState.FAILING}


async def test_a_hanging_probe_reports_failing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow dependency must not become an unresponsive health endpoint."""
    monkeypatch.setattr("eulen.observability.health.PROBE_TIMEOUT_SECONDS", 0.01)
    subject = DependencyRegistry()
    subject.register(Dependency("provider", is_configured=_configured, probe=_hangs))

    assert await subject.evaluate() == {"provider": DependencyState.FAILING}


async def test_the_four_states_are_kept_apart() -> None:
    """All four at once, because collapsing any two of them is the failure mode."""
    subject = DependencyRegistry()
    subject.register(Dependency("postgres", is_configured=_configured, probe=_succeeds))
    subject.register(Dependency("redis", is_configured=_configured, probe=_fails))
    subject.register(Dependency("object_storage", is_configured=_configured))
    subject.register(Dependency("provider", is_configured=_unconfigured, probe=_succeeds))

    assert await subject.evaluate() == {
        "postgres": DependencyState.OK,
        "redis": DependencyState.FAILING,
        "object_storage": DependencyState.NOT_CHECKED,
        "provider": DependencyState.NOT_CONFIGURED,
    }


async def test_one_failing_probe_does_not_stop_the_others_reporting() -> None:
    subject = DependencyRegistry()
    subject.register(Dependency("redis", is_configured=_configured, probe=_fails))
    subject.register(Dependency("postgres", is_configured=_configured, probe=_succeeds))

    states = await subject.evaluate()

    assert states["postgres"] is DependencyState.OK


# ------------------------------------------------------------------ the registry ---


def test_registering_one_name_twice_is_an_error() -> None:
    subject = DependencyRegistry()
    subject.register(Dependency("redis", is_configured=_configured))

    with pytest.raises(DuplicateDependencyError):
        subject.register(Dependency("redis", is_configured=_configured))


def test_registration_order_is_preserved() -> None:
    subject = DependencyRegistry()
    subject.register(Dependency("postgres", is_configured=_configured))
    subject.register(Dependency("redis", is_configured=_configured))

    assert subject.names == ("postgres", "redis")


async def test_an_empty_registry_reports_nothing() -> None:
    """Phase 1's honest answer: this service has no dependencies yet."""
    assert await DependencyRegistry().evaluate() == {}


# ------------------------------------------------------------------- aggregation ---


@pytest.mark.parametrize(
    "state",
    [DependencyState.OK, DependencyState.NOT_CONFIGURED, DependencyState.NOT_CHECKED],
)
def test_only_a_failing_dependency_degrades_readiness(state: DependencyState) -> None:
    assert aggregate({"redis": state}) is ReadinessStatus.READY


def test_a_failing_dependency_degrades_readiness() -> None:
    assert aggregate({"redis": DependencyState.FAILING}) is ReadinessStatus.DEGRADED


def test_an_empty_map_is_ready() -> None:
    assert aggregate({}) is ReadinessStatus.READY


# --------------------------------------------------------------------- endpoints ---


def test_liveness_reports_alive(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "alive"}


@pytest.fixture
def bare_client(client: TestClient) -> TestClient:
    """`client` with the application's own dependency registrations removed.

    From Phase 2 the lifespan registers Postgres, Redis and object storage (§4), which is
    the right behaviour and is asserted directly below. The tests that follow are about
    the endpoint's own mechanics — what each state renders as, what the status code says,
    what the body discloses — and they register dependencies of their own to produce a
    chosen state. Clearing first keeps them testing the router rather than colliding with
    the names the application already took.
    """
    registry.clear()
    return client


def test_readiness_reports_every_dependency_the_application_registers(
    client: TestClient,
) -> None:
    """Postgres, Redis and object storage from Phase 2, the provider from Phase 5.

    In the `test` profile none of the four is configured, and §25.5 is explicit that a
    not-configured dependency is not a fault outside production — so the honest report is
    four dependencies, all `not_configured`, and an aggregate of `ready`. Production
    cannot reach this state at all: `config/production.py` narrows the required variables,
    so a process missing one exits during settings construction.

    The provider is here because §25.5 lists "provider reachability" alongside the three
    stores, and a readiness endpoint that answered for everything except the thing that
    generates would be reporting on the easy half.
    """
    response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "dependencies": {
            "postgres": "not_configured",
            "redis": "not_configured",
            "object_storage": "not_configured",
            "inference": "not_configured",
        },
    }


def test_liveness_consults_no_dependency(bare_client: TestClient) -> None:
    """A liveness probe that failed on a slow dependency would restart a healthy process."""
    registry.register(Dependency("postgres", is_configured=_configured, probe=_fails))

    assert bare_client.get("/health").status_code == 200


def test_readiness_reports_each_state(bare_client: TestClient) -> None:
    registry.register(Dependency("postgres", is_configured=_unconfigured))
    registry.register(Dependency("redis", is_configured=_configured))

    response = bare_client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "dependencies": {"postgres": "not_configured", "redis": "not_checked"},
    }


def test_readiness_returns_503_when_degraded(bare_client: TestClient) -> None:
    """A degraded instance leaves rotation on the status code, without parsing JSON."""
    registry.register(Dependency("redis", is_configured=_configured, probe=_fails))

    response = bare_client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["status"] == "degraded"


def test_readiness_discloses_no_internals(bare_client: TestClient) -> None:
    """§21.2, §26.3: the endpoint is unauthenticated and names nothing about the stack."""
    registry.register(Dependency("postgres", is_configured=_configured, probe=_fails))

    payload = bare_client.get("/health/ready").json()

    assert payload["dependencies"] == {"postgres": "failing"}, (
        "the state, and nothing else -- no host, no driver, no error text"
    )
    assert "db.internal" not in bare_client.get("/health/ready").text
    assert "ConnectionRefusedError" not in bare_client.get("/health/ready").text
