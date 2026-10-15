"""The lease an executor holds while it works (F5 of the agentic-boundary audit), against
real Postgres: renewed while the executor lives, given up the moment another holds it, and
not lost to one failed renewal."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from config.base import AppSettings
from eulen.agent import runs
from eulen.agent.models import DeepResearchRun, DeepResearchStatus
from eulen.data.engine import Database
from tests.eulen.agent.harness import World, build_world
from tests.eulen.agent.test_run_lifecycle import _start as start_run

HEARTBEAT = 0.05


@pytest.fixture
async def world(database: Database, database_settings: AppSettings) -> World:
    return await build_world(database, database_settings)


async def _leased(world: World) -> tuple[uuid.UUID, uuid.UUID]:
    run_id = await start_run(world)
    async with world.database.session() as session:
        row = await session.get(DeepResearchRun, run_id)
        assert row is not None
        row.status = DeepResearchStatus.RUNNING
        token = runs.grant(row, datetime.now(UTC), 1)
    return run_id, token


def _guard(database: Any, run_id: uuid.UUID, token: uuid.UUID) -> runs.RunGuard:
    return runs.RunGuard(
        database,
        DeepResearchRun,
        run_id,
        token,
        running=DeepResearchStatus.RUNNING,
        lease_seconds=1,
        heartbeat_seconds=HEARTBEAT,
    )


async def _expiry(world: World, run_id: uuid.UUID) -> datetime | None:
    async with world.database.session() as session:
        row = await session.get(DeepResearchRun, run_id)
        assert row is not None
        return row.lease_expires_at


async def test_a_lease_taken_by_another_executor_is_given_up_at_the_next_heartbeat(
    world: World,
) -> None:
    run_id, token = await _leased(world)
    guard = _guard(world.database, run_id, token)
    async with guard:
        async with world.database.session() as session:
            row = await session.get(DeepResearchRun, run_id, with_for_update=True)
            assert row is not None
            runs.grant(row, datetime.now(UTC), 60)  # another executor takes it
        for _ in range(100):
            if guard.lost:
                break
            await asyncio.sleep(HEARTBEAT)

        assert guard.lost
        # Once lost, the executor is told so without another read of the row.
        with pytest.raises(runs.LeaseLostError):
            await guard.check()
        assert await guard.stopped() is True


class _Flaky:
    """The database, refusing the first `failures` sessions — a blip a renewal must survive."""

    def __init__(self, database: Database, failures: int) -> None:
        self.database = database
        self.failures = failures

    @contextlib.asynccontextmanager
    async def session(self) -> AsyncIterator[Any]:
        if self.failures:
            self.failures -= 1
            raise ConnectionError("the database is briefly unreachable")
        async with self.database.session() as session:
            yield session


async def test_a_renewal_that_fails_once_is_tried_again_and_keeps_the_lease(
    world: World,
) -> None:
    run_id, token = await _leased(world)
    granted = await _expiry(world, run_id)
    flaky = _Flaky(world.database, failures=2)
    guard = _guard(flaky, run_id, token)

    async with guard:
        for _ in range(100):
            if flaky.failures == 0 and (await _expiry(world, run_id) or granted) != granted:
                break
            await asyncio.sleep(HEARTBEAT)

    renewed = await _expiry(world, run_id)
    assert granted is not None and renewed is not None and renewed > granted
    assert not guard.lost
    await guard.check()  # still this executor's, and nobody asked it to stop


async def test_leaving_a_guard_that_never_started_is_harmless(world: World) -> None:
    run_id, token = await _leased(world)
    guard = _guard(world.database, run_id, token)

    await guard.__aexit__(None, None, None)

    assert not guard.lost
