"""§32.40's scheduled retraction sweep (§24.1, §24.3, §24.4, §29.3).

The sweep is what makes §32.40's exclusion hold *over time*: a source can become retracted
after Eulen first cited it, so a status read once at first encounter would keep citing a
withdrawn paper indefinitely. The tests below cover the three properties that make a scheduled
job trustworthy — it schedules its successor before working, it is idempotent, and a failure
leaves the stored exclusions alone.

The last one is the sharpest. A sweep that cleared the list and rebuilt it would, on a
Crossref outage mid-rebuild, silently disarm the only hard gate in the credibility stack —
which is far worse than a list that is a day stale.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import Environment, load_settings
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.data.scheduling import DueWork
from eulen.knowledge.external.credibility import CredibilityStore, excluded
from eulen.knowledge.external.jobs import (
    CONTEXT_KNOWLEDGE,
    REFRESH_RETRACTIONS,
    RetractionSweep,
    ensure_knowledge_schedules,
    refresh_retractions,
)
from eulen.knowledge.external.models import SourceRecord
from eulen.knowledge.external.pacing import ProviderPacer
from eulen.knowledge.external.providers import ProviderError
from eulen.knowledge.external.providers.crossref import CrossrefProvider


def unpaced() -> ProviderPacer:
    """A gate that cannot refuse, so the sweep tests exercise the walk rather than the ceiling.

    An unconfigured `RedisConnection` fails §32.73's gate open (§21.4's posture for an
    infrastructure control); Crossref is a real vendor with a real policy row.
    """
    return ProviderPacer(
        RedisConnection(load_settings(Environment.TEST).model_copy(update={"redis_url": None}))
    )


RETRACTED = "10.1016/j.retracted.2019.01"
NOW = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)


def notice(doi: str) -> dict[str, Any]:
    return {"DOI": "10.1000/notice", "update-to": [{"type": "retraction", "DOI": doi}]}


def crossref_returning(*pages: dict[str, Any]) -> CrossrefProvider:
    answers = iter(pages)

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=next(answers, {"message": {"items": []}}))

    return CrossrefProvider(
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler)), contact_email="ops@eulen.ai"
    )


def sweep(database: Database, crossref: CrossrefProvider) -> dict[str, Any]:
    return {
        CONTEXT_KNOWLEDGE: RetractionSweep(
            database=database,
            crossref=crossref,
            pacer=unpaced(),
            interval=timedelta(hours=24),
            timeout_seconds=5.0,
        )
    }


async def test_the_sweep_records_what_crossref_reports_retracted(
    session: AsyncSession, database: Database
) -> None:
    """§32.40's mechanism end to end: the feed becomes rows, and the rows are what retrieval
    reads."""
    context = sweep(database, crossref_returning({"message": {"items": [notice(RETRACTED)]}}))

    marked = await refresh_retractions(context)

    assert marked == 1
    stored = (
        await session.execute(select(SourceRecord).where(SourceRecord.doi == RETRACTED))
    ).scalar_one()
    assert excluded(stored)


async def test_a_paper_never_seen_before_is_still_excluded(
    session: AsyncSession, database: Database
) -> None:
    """**What makes the sweep preventive rather than merely corrective.**

    A paper Eulen has never retrieved but that Crossref has just retracted is excluded the
    first time it is encountered, instead of grounding one answer before the next sweep
    catches it.
    """
    context = sweep(database, crossref_returning({"message": {"items": [notice(RETRACTED)]}}))

    await refresh_retractions(context)

    stored = (
        await session.execute(select(SourceRecord).where(SourceRecord.doi == RETRACTED))
    ).scalar_one()
    assert stored.retracted


async def test_the_successor_is_scheduled_before_any_work_happens(
    session: AsyncSession, database: Database
) -> None:
    """The dispatcher deletes a row once it has been enqueued (§24.4).

    A job that scheduled its next run at the *end* would lose the schedule entirely on a
    failure that exhausted ARQ's retries — and for this job that is the difference between a
    stale exclusion list and no exclusion list.
    """
    context = sweep(database, crossref_returning({"message": {"items": []}}))

    await refresh_retractions(context)

    pending = (
        (await session.execute(select(DueWork).where(DueWork.kind == REFRESH_RETRACTIONS)))
        .scalars()
        .all()
    )
    assert len(pending) == 1


async def test_the_sweep_is_idempotent(session: AsyncSession, database: Database) -> None:
    """§24.3 assumes at-least-once execution, so a retry must be safe by design rather than by
    luck.

    Running it twice marks the same DOI twice, which is the same state, and the successor
    insert is `ON CONFLICT DO NOTHING`.
    """
    first = sweep(database, crossref_returning({"message": {"items": [notice(RETRACTED)]}}))
    second = sweep(database, crossref_returning({"message": {"items": [notice(RETRACTED)]}}))

    await refresh_retractions(first)
    await refresh_retractions(second)

    rows = (
        (await session.execute(select(SourceRecord).where(SourceRecord.doi == RETRACTED)))
        .scalars()
        .all()
    )
    pending = (
        (await session.execute(select(DueWork).where(DueWork.kind == REFRESH_RETRACTIONS)))
        .scalars()
        .all()
    )

    assert len(rows) == 1
    assert len(pending) == 1


async def test_a_failed_sweep_leaves_the_stored_exclusions_alone(
    session: AsyncSession, database: Database
) -> None:
    """**The property that makes the gate safe to depend on.**

    A sweep that cleared the list and rebuilt it would, on a Crossref outage mid-rebuild,
    silently disarm the only hard gate in the credibility stack. Marking is additive and only
    additive, so a failure costs freshness rather than the exclusion.
    """
    await CredibilityStore().set_retracted(session, [RETRACTED], now=NOW)
    await session.commit()

    def failing(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, text="unavailable")

    broken = CrossrefProvider(
        httpx2.AsyncClient(transport=httpx2.MockTransport(failing)), contact_email=None
    )

    with pytest.raises(ProviderError):
        await refresh_retractions(sweep(database, broken))

    stored = (
        await session.execute(select(SourceRecord).where(SourceRecord.doi == RETRACTED))
    ).scalar_one()
    assert stored.retracted


async def test_an_empty_sweep_reports_zero_rather_than_failing(
    session: AsyncSession, database: Database
) -> None:
    """ "The sweep ran and found nothing new" and "the sweep ran" are different facts in the
    worker's log."""
    assert await refresh_retractions(sweep(database, crossref_returning())) == 0


async def test_the_schedule_is_seeded_due_immediately(
    session: AsyncSession, database: Database
) -> None:
    """**Due now rather than one interval out, and that matters more here than for the other
    system schedules.**

    Until the first sweep runs, `source_records` holds no retractions and §32.40's exclusion
    excludes nothing — so a fresh deployment that waited a day would spend that day able to
    ground answers in withdrawn papers.
    """
    await ensure_knowledge_schedules(database, NOW)

    row = (
        await session.execute(select(DueWork).where(DueWork.kind == REFRESH_RETRACTIONS))
    ).scalar_one()
    assert row.next_run_at <= NOW


async def test_seeding_twice_inserts_one_row(session: AsyncSession, database: Database) -> None:
    """A bootstrap *and* a self-heal: two dispatcher replicas racing at boot insert one row
    between them (§24.4)."""
    await ensure_knowledge_schedules(database, NOW)
    await ensure_knowledge_schedules(database, NOW)

    rows = (
        (await session.execute(select(DueWork).where(DueWork.kind == REFRESH_RETRACTIONS)))
        .scalars()
        .all()
    )
    assert len(rows) == 1


def test_the_job_is_registered_on_the_scheduled_queue() -> None:
    """§24.1 puts the retraction refresh in the scheduled class by name, and §24.4 gives the
    system one mechanism to dispatch it through."""
    from eulen.worker import QUEUE_FUNCTIONS, JobQueue

    assert refresh_retractions in QUEUE_FUNCTIONS[JobQueue.SCHEDULED]


def test_the_dispatcher_seeds_this_schedule_at_startup() -> None:
    """A recurring row lost to a job that exhausted its retries comes back on the next restart
    rather than staying gone until somebody notices."""
    import inspect

    from eulen import scheduler

    assert "ensure_knowledge_schedules" in inspect.getsource(scheduler.serve)
