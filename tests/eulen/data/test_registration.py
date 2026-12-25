"""Readiness registration for the three persistence dependencies (§25.5).

Phase 1 shipped the registry, the four states and the endpoints, and registered nothing —
which was the honest report for a service with no dependencies. This is the phase that
gives it something to report, and the property worth holding is the one §32.44 attaches
to §25.5: **never claim availability on the strength of configuration alone.**

That is why each dependency is registered with two separate things. `is_configured`
costs no I/O and is what separates `not_configured` from everything else. The probe costs
a round trip and is what separates `ok` from `failing`. Registering a dependency with only
the first would produce an endpoint that reports `ok` for a database that is configured
and unreachable — the exact failure a readiness endpoint is most likely to commit, and
the one that makes it useless.
"""

from __future__ import annotations

import pytest

from config import Environment, load_settings
from config.base import AppSettings
from eulen.data import OBJECT_STORAGE, POSTGRES, REDIS, register_dependencies
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.data.redis import RedisConnection
from eulen.observability.health import DependencyRegistry, DependencyState

EXPECTED = (POSTGRES, REDIS, OBJECT_STORAGE)


def _register(settings: AppSettings) -> DependencyRegistry:
    registry = DependencyRegistry()
    register_dependencies(
        settings,
        Database(settings),
        RedisConnection(settings),
        ObjectStorage(settings),
        registry,
    )
    return registry


def test_all_three_persistence_dependencies_are_registered() -> None:
    """§4's three stores. A missing one is a dependency an instance can be broken on
    while reporting itself ready."""
    assert set(_register(load_settings(Environment.TEST)).names) == set(EXPECTED)


@pytest.mark.parametrize("name", EXPECTED)
def test_a_dependency_name_says_nothing_about_the_vendor(name: str) -> None:
    """The same rule the configuration surface follows (§30.3).

    "Is the database reachable" must not change wording when the database moves from
    Supabase to Railway — and this endpoint is unauthenticated, so a vendor name here
    would also be an internal disclosure (§21.2, §26.3).
    """
    assert not any(vendor in name for vendor in ("supabase", "upstash", "cloudflare", "r2"))


async def test_nothing_configured_reports_not_configured_rather_than_failing() -> None:
    """§25.5: a not-configured dependency is not a fault outside production.

    The `test` profile configures nothing, and the honest answer is three
    `not_configured` states — not three `failing` ones, which would mean an instance
    with no database looked identical to one whose database is down.
    """
    states = await _register(load_settings(Environment.TEST)).evaluate()

    assert states == dict.fromkeys(EXPECTED, DependencyState.NOT_CONFIGURED)


async def test_an_unreachable_dependency_reports_failing_not_ok() -> None:
    """Configured and unreachable is the state that has to be distinguishable.

    Pointed at a port nothing serves, so the probe fails for the reason a probe fails in
    production rather than because something was arranged to raise.
    """
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "database_url": "postgresql://eulen:secret@127.0.0.1:1/eulen",
            "redis_url": "redis://127.0.0.1:1",
        }
    )

    states = await _register(settings).evaluate()

    assert states[POSTGRES] is DependencyState.FAILING
    assert states[REDIS] is DependencyState.FAILING


async def test_a_reachable_dependency_reports_ok(
    database_settings: AppSettings, redis_url: str
) -> None:
    """The other end of the same scale, against the real services."""
    settings = database_settings.model_copy(update={"redis_url": redis_url})

    states = await _register(settings).evaluate()

    assert states[POSTGRES] is DependencyState.OK
    assert states[REDIS] is DependencyState.OK


async def test_object_storage_reports_ok_against_the_real_bucket(
    storage_settings: AppSettings,
) -> None:
    """The first request on a new client also pays for opening its connection, which on a
    loaded runner can outlast the probe's `PROBE_TIMEOUT_SECONDS` (CI run 39800783908) — and
    readiness is polled, so one cold first poll is not what this asserts. Warmed once first,
    the probe measured is the one every later poll makes."""
    storage = ObjectStorage(storage_settings)
    await storage.probe()
    registry = DependencyRegistry()
    register_dependencies(
        storage_settings,
        Database(storage_settings),
        RedisConnection(storage_settings),
        storage,
        registry,
    )

    states = await registry.evaluate()

    assert states[OBJECT_STORAGE] is DependencyState.OK
