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

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx2
import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.pricing.vendors import Vendor
from eulen.blocks import seeders
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork, DueWorkRepository
from eulen.knowledge.external import jobs as sweep_jobs
from eulen.knowledge.external.credibility import (
    NO_RECORD,
    CredibilitySignals,
    CredibilityStore,
    FlaggedWork,
    excluded,
)
from eulen.knowledge.external.jobs import (
    CONTEXT_KNOWLEDGE,
    REFRESH_RETRACTIONS,
    VERIFY_BATCH,
    WHOLE_FEED,
    WHOLE_FEED_DAYS,
    RetractionSweep,
    ensure_knowledge_schedules,
    refresh_retractions,
)
from eulen.knowledge.external.models import SourceRecord
from eulen.knowledge.external.pacing import (
    PacingDecision,
    PacingRefusal,
    ProviderPacer,
    ProviderPolicy,
)
from eulen.knowledge.external.providers import ProviderError
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from eulen.knowledge.external.providers.openalex import OpenAlexProvider
from eulen.registry import MANIFESTS
from tests.eulen.knowledge.external.conftest import RecordingCredits, unpaced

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


def sweep(
    database: Database,
    crossref: CrossrefProvider,
    openalex: OpenAlexProvider | None = None,
    *,
    ledger: RecordingCredits | None = None,
) -> dict[str, Any]:
    """The sweep's collaborators. An OpenAlex that is not given is one with no key, so the
    verification asks nobody and the tests of the walk see only the walk."""
    return {
        CONTEXT_KNOWLEDGE: RetractionSweep(
            database=database,
            crossref=crossref,
            openalex=openalex
            or OpenAlexProvider(
                httpx2.AsyncClient(transport=httpx2.MockTransport(_unreachable)),
                api_key=None,
                mailto=None,
            ),
            pacer=unpaced(),
            metering=(ledger or RecordingCredits()).as_service(),
            interval=timedelta(hours=24),
        )
    }


def _unreachable(request: httpx2.Request) -> httpx2.Response:
    raise AssertionError("an unkeyed OpenAlex must not be asked anything")


async def pending(session: AsyncSession) -> list[str | None]:
    """The references of the sweep's rows, which say what each of them is for."""
    rows = await session.execute(
        select(DueWork.reference)
        .where(DueWork.kind == REFRESH_RETRACTIONS)
        .order_by(DueWork.reference)
    )
    return list(rows.scalars())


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

    assert REFRESH_RETRACTIONS in await pending(session)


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

    assert len(rows) == 1
    assert await pending(session) == [REFRESH_RETRACTIONS, WHOLE_FEED]


async def test_a_failed_sweep_leaves_the_stored_exclusions_alone(
    session: AsyncSession, database: Database
) -> None:
    """**The property that makes the gate safe to depend on.**

    A sweep that cleared the list and rebuilt it would, on a Crossref outage mid-rebuild,
    silently disarm the only hard gate in the credibility stack. The walk only adds, so a
    failure costs freshness rather than the exclusion.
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
    from eulen.blocks import JobQueue
    from eulen.worker import QUEUE_FUNCTIONS

    assert refresh_retractions in QUEUE_FUNCTIONS[JobQueue.SCHEDULED]


def test_the_dispatcher_seeds_this_schedule_at_startup() -> None:
    """A recurring row lost to a job that exhausted its retries comes back on the next restart
    rather than staying gone until somebody notices — so the dispatcher, which runs every
    declared seeder before it polls, has to find this one in the registry."""
    assert ensure_knowledge_schedules in seeders(MANIFESTS)


# ------------------------------------------------------------------------ the whole feed ---


SECOND = "10.1016/j.retracted.2020.02"
THIRD = "10.1016/j.retracted.2021.03"


def crossref_paging(*dois: str | None) -> tuple[CrossrefProvider, list[str]]:
    """Crossref with one notice on each page of the whole feed, a page that is `None` failing,
    and nothing in the last days. With it, every filter its feed was asked with, in order."""
    asked: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if "cursor" not in request.url.params:
            return httpx2.Response(200, json={"message": {"items": []}})
        asked.append(request.url.params["filter"])
        if "from-update-date" in asked[-1]:
            return httpx2.Response(200, json={"message": {"items": []}})
        page = int(request.url.params["cursor"].replace("*", "0"))
        doi = dois[page]
        if doi is None:
            return httpx2.Response(503, text="unavailable")
        message: dict[str, Any] = {"items": [notice(doi)]}
        if page + 1 < len(dois):
            message["next-cursor"] = str(page + 1)
        return httpx2.Response(200, json={"message": message})

    provider = CrossrefProvider(
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler)), contact_email=None
    )
    return provider, asked


def whole(asked: list[str]) -> int:
    """How many of these requests were for a page of the whole feed."""
    return sum("from-update-date" not in request for request in asked)


async def test_a_new_deployment_learns_the_whole_feed_and_then_asks_for_the_last_days(
    session: AsyncSession, database: Database
) -> None:
    """§32.40's exclusion knows only what the feed has shown it, and the last seven days are a
    sliver of it."""
    crossref, asked = crossref_paging(RETRACTED, SECOND)

    assert await refresh_retractions(sweep(database, crossref)) == 2
    assert whole(asked) == 2
    assert await refresh_retractions(sweep(database, crossref)) == 0

    assert whole(asked) == 2
    for doi in (RETRACTED, SECOND):
        assert excluded(await stored(session, doi))


async def test_a_whole_walk_cut_short_keeps_its_pages_and_is_walked_again(
    session: AsyncSession, database: Database
) -> None:
    cut_short, _ = crossref_paging(RETRACTED, None)
    with pytest.raises(ProviderError):
        await refresh_retractions(sweep(database, cut_short))

    assert excluded(await stored(session, RETRACTED))
    assert await pending(session) == [REFRESH_RETRACTIONS]

    mended, _ = crossref_paging(RETRACTED, SECOND)
    await refresh_retractions(sweep(database, mended))

    assert excluded(await stored(session, SECOND))
    assert await pending(session) == [REFRESH_RETRACTIONS, WHOLE_FEED]


async def test_the_whole_feed_is_read_again_by_the_run_its_row_starts(
    session: AsyncSession, database: Database
) -> None:
    """The dispatcher claims the row, enqueues the run and only then deletes it, so the run
    may still see it: claimed, it is the reason for the walk and not a sign of one."""
    crossref, asked = crossref_paging(RETRACTED)
    await refresh_retractions(sweep(database, crossref))
    due = datetime.now(UTC) + timedelta(days=WHOLE_FEED_DAYS, minutes=61)
    async with database.session() as dispatcher:
        claimed = await DueWorkRepository(dispatcher).claim("dispatcher", due)
        assert {row.reference for row in claimed} == {REFRESH_RETRACTIONS, WHOLE_FEED}

    await refresh_retractions(sweep(database, crossref))

    assert whole(asked) == 2
    unclaimed = await session.scalars(
        select(DueWork.reference).where(DueWork.claimed_at.is_(None)).order_by(DueWork.reference)
    )
    assert list(unclaimed) == [REFRESH_RETRACTIONS, WHOLE_FEED]


class RefusingPacer:
    """The vendor gate, refusing for each reason it is given in turn and then admitting."""

    def __init__(self, *refusals: PacingRefusal) -> None:
        self._refusals = list(refusals)
        self.asked = 0

    def policy(self, vendor: str) -> ProviderPolicy:
        return ProviderPolicy(vendor=vendor, rate_per_second=1000.0, burst=2)

    @asynccontextmanager
    async def reserve(
        self, vendor: str, *, timeout_seconds: float, background: bool
    ) -> AsyncIterator[PacingDecision]:
        assert background, vendor
        self.asked += 1
        refusal = self._refusals.pop(0) if self._refusals else None
        yield PacingDecision(allowed=refusal is None, refusal=refusal)


async def test_a_walk_stores_each_page_waits_for_the_rate_and_stops_at_a_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept: list[str] = []

    async def keep(
        store: CredibilityStore, session: object, dois: Iterable[str], *, now: datetime
    ) -> int:
        kept.extend(dois)
        return 1

    monkeypatch.setattr(CredibilityStore, "set_retracted", keep)

    async def walk(pacer: RefusingPacer, *dois: str | None) -> tuple[int, bool]:
        kept.clear()
        crossref, _ = crossref_paging(*dois)
        database = cast("Database", SimpleNamespace(session=nullcontext))
        context = sweep(database, crossref)[CONTEXT_KNOWLEDGE]
        context = replace(context, pacer=cast("ProviderPacer", pacer))
        return await sweep_jobs._walk(context, None)

    spent = RefusingPacer(PacingRefusal.RATE, PacingRefusal.RATE)
    assert await walk(spent, RETRACTED, SECOND) == (2, True)
    assert (kept, spent.asked) == ([RETRACTED, SECOND], 4)

    with pytest.raises(ProviderError):
        await walk(RefusingPacer(), RETRACTED, SECOND, None, THIRD)
    assert kept == [RETRACTED, SECOND]

    assert await walk(RefusingPacer(PacingRefusal.COOLDOWN), RETRACTED) == (0, False)
    assert kept == []


# ------------------------------------------------------- flags are checked, not just set ---


FLAGGED = "10.1016/j.flagged.2019.02"
OPENALEX_ONLY = "W9000000001"
OLD = datetime(2026, 1, 1, tzinfo=UTC)


def crossref_answering(
    works: dict[str, list[str]], *, feed: tuple[dict[str, Any], ...] = ()
) -> tuple[CrossrefProvider, list[httpx2.Request]]:
    """Crossref as the two routes the sweep uses answer it.

    The feed walk (`filter=update-type:retraction`) returns `feed`, one page. The verification
    (`filter=doi:…`) returns, for each DOI asked about that is in `works`, its record with the
    notices that retract it on `updated-by`; a DOI not in `works` is one Crossref does not hold.
    """
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        filters = request.url.params.get("filter", "")
        if filters.startswith("update-type:retraction"):
            return httpx2.Response(200, json={"message": {"items": list(feed)}})
        asked = [part.removeprefix("doi:") for part in filters.split(",")]
        items = [
            {"DOI": doi, "updated-by": [{"type": kind} for kind in works[doi]]}
            for doi in asked
            if doi in works
        ]
        return httpx2.Response(200, json={"message": {"items": items}})

    provider = CrossrefProvider(
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler)), contact_email=None
    )
    return provider, seen


def openalex_answering(
    flags: dict[str, bool], *, api_key: str | None = "k", status: int = 200
) -> tuple[OpenAlexProvider, list[httpx2.Request]]:
    """OpenAlex's list route as the verification uses it.

    `flags` maps `doi:<doi>` or `openalex:<id>` to `is_retracted`; a work not in it is one
    OpenAlex does not return. The filter is `doi:a|b` or `openalex:W1|W2`. It lists no retracted
    work without an abstract, and is not recorded as asked for them.
    """
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if "cursor" in request.url.params:
            return httpx2.Response(200, json={"results": []})
        seen.append(request)
        if status != 200:
            return httpx2.Response(status, text="unavailable")
        field, _, listed = request.url.params["filter"].partition(":")
        results = []
        for value in listed.split("|"):
            retracted = flags.get(f"{field}:{value}")
            if retracted is None:
                continue
            identifier = value if field == "openalex" else "W1"
            item: dict[str, Any] = {
                "id": f"https://openalex.org/{identifier}",
                "is_retracted": retracted,
            }
            if field == "doi":
                item["doi"] = f"https://doi.org/{value}"
            results.append(item)
        return httpx2.Response(200, json={"results": results})

    provider = OpenAlexProvider(
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler)), api_key=api_key, mailto=None
    )
    return provider, seen


async def flag(
    session: AsyncSession,
    doi: str | None = FLAGGED,
    *,
    external_ids: dict[str, str] | None = None,
    at: datetime = OLD,
) -> None:
    """A retraction flag a provider set, as a turn would have stored it."""
    await CredibilityStore().record(
        session,
        [CredibilitySignals(doi=doi, external_ids=external_ids or {}, retracted=True)],
        now=at,
    )
    await session.commit()


async def stored(session: AsyncSession, doi: str = FLAGGED) -> SourceRecord:
    session.expire_all()
    return (await session.execute(select(SourceRecord).where(SourceRecord.doi == doi))).scalar_one()


async def stored_by_openalex(session: AsyncSession, identifier: str) -> SourceRecord:
    session.expire_all()
    return (
        await session.execute(
            select(SourceRecord).where(SourceRecord.external_ids["openalex"].astext == identifier)
        )
    ).scalar_one()


async def test_a_flag_both_sources_have_withdrawn_is_cleared(
    session: AsyncSession, database: Database
) -> None:
    """**What the sweep could not do before.** A flag set by OpenAlex alone, or by a notice
    since withdrawn, stayed for ever: nothing in the code set `retracted` back to false. It
    clears only when every source that holds a view says the work is not retracted."""
    await flag(session)
    crossref, _ = crossref_answering({FLAGGED: []})
    openalex, _ = openalex_answering({f"doi:{FLAGGED}": False})

    await refresh_retractions(sweep(database, crossref, openalex))

    assert not excluded(await stored(session))


async def test_crossrefs_silence_alone_clears_nothing(
    session: AsyncSession, database: Database
) -> None:
    """**The case that overturned the first design.** Crossref records no retraction against some
    papers that plainly are retracted - an IEEE paper whose title begins "Retracted:", with no
    update relation - and OpenAlex still flags them. Of 300 abstract-bearing works OpenAlex flags
    that was 30. Clearing on Crossref's silence put them back in front of students."""
    await flag(session)
    crossref, _ = crossref_answering({FLAGGED: []})
    openalex, _ = openalex_answering({f"doi:{FLAGGED}": True})

    await refresh_retractions(sweep(database, crossref, openalex))

    record = await stored(session)
    assert excluded(record)
    assert record.fetched_at > OLD, "it is still moved to the back of the queue"


async def test_openalexs_silence_alone_clears_nothing(
    session: AsyncSession, database: Database
) -> None:
    """The mirror: OpenAlex no longer flags it but Crossref still lists the retraction."""
    await flag(session)
    crossref, _ = crossref_answering({FLAGGED: ["retraction"]})
    openalex, _ = openalex_answering({f"doi:{FLAGGED}": False})

    await refresh_retractions(sweep(database, crossref, openalex))

    assert excluded(await stored(session))


async def test_a_notice_of_another_kind_does_not_keep_a_flag(
    session: AsyncSession, database: Database
) -> None:
    """The sweep's feed is `update-type:retraction` and nothing else, so what keeps a flag on
    Crossref's side is the same thing: an erratum on the work is not a retraction of it."""
    await flag(session)
    crossref, _ = crossref_answering({FLAGGED: ["erratum", "expression_of_concern"]})
    openalex, _ = openalex_answering({f"doi:{FLAGGED}": False})

    await refresh_retractions(sweep(database, crossref, openalex))

    assert not excluded(await stored(session))


async def test_a_work_a_source_does_not_return_keeps_its_flag(
    session: AsyncSession, database: Database
) -> None:
    """**"Not here" is not "not retracted", from either source.** The work is still marked as
    asked about, or the oldest unanswerable flags would be asked first on every run and starve
    the rest."""
    await flag(session)
    held, _ = crossref_answering({FLAGGED: []})
    missing, _ = openalex_answering({})
    absent, _ = crossref_answering({})
    answering, _ = openalex_answering({f"doi:{FLAGGED}": False})

    await refresh_retractions(sweep(database, held, missing))
    assert excluded(await stored(session))

    await refresh_retractions(sweep(database, absent, answering))
    record = await stored(session)
    assert excluded(record)
    assert record.fetched_at > OLD


async def test_a_flag_with_no_doi_is_settled_by_openalex_alone(
    session: AsyncSession, database: Database
) -> None:
    """Crossref cannot be asked about it at all, so it was permanently excluded with nobody able
    to withdraw it. OpenAlex, which set it, is asked by its own id; Crossref is not asked."""
    await flag(session, None, external_ids={"openalex": OPENALEX_ONLY})
    crossref, asked_crossref = crossref_answering({})
    openalex, asked_openalex = openalex_answering({f"openalex:{OPENALEX_ONLY}": True})

    await refresh_retractions(sweep(database, crossref, openalex))
    assert excluded(await stored_by_openalex(session, OPENALEX_ONLY))

    openalex, asked_openalex = openalex_answering({f"openalex:{OPENALEX_ONLY}": False})
    await refresh_retractions(sweep(database, crossref, openalex))

    assert not excluded(await stored_by_openalex(session, OPENALEX_ONLY))
    assert [r for r in asked_crossref if "doi:" in r.url.params.get("filter", "")] == []
    assert asked_openalex[0].url.params["filter"] == f"openalex:{OPENALEX_ONLY}"


async def test_without_an_openalex_key_nothing_is_asked_and_nothing_clears(
    session: AsyncSession, database: Database
) -> None:
    """With one voice missing, silence from the other is exactly what must not be believed."""
    await flag(session)
    crossref, seen = crossref_answering({FLAGGED: []})
    openalex, asked = openalex_answering({f"doi:{FLAGGED}": False}, api_key=None)

    await refresh_retractions(sweep(database, crossref, openalex))

    assert excluded(await stored(session))
    assert asked == []
    assert [r for r in seen if r.url.params.get("select") == "DOI,updated-by"] == []


async def test_an_outage_at_either_source_while_checking_clears_nothing(
    session: AsyncSession, database: Database
) -> None:
    """The property that makes it safe to lower the gate at all: an answer that did not arrive
    is not an answer, and every flag is exactly as it was."""
    await flag(session)

    def crossref_down(request: httpx2.Request) -> httpx2.Response:
        if request.url.params.get("filter", "").startswith("update-type:retraction"):
            return httpx2.Response(200, json={"message": {"items": []}})
        return httpx2.Response(503, text="unavailable")

    broken = CrossrefProvider(
        httpx2.AsyncClient(transport=httpx2.MockTransport(crossref_down)), contact_email=None
    )
    answering, _ = openalex_answering({f"doi:{FLAGGED}": False})
    with pytest.raises(ProviderError):
        await refresh_retractions(sweep(database, broken, answering))

    working, _ = crossref_answering({FLAGGED: []})
    down, _ = openalex_answering({}, status=503)
    with pytest.raises(ProviderError):
        await refresh_retractions(sweep(database, working, down))

    record = await stored(session)
    assert excluded(record)
    assert record.fetched_at == OLD


async def test_what_the_feed_just_marked_is_not_asked_about_again(
    session: AsyncSession, database: Database
) -> None:
    """Crossref listed it minutes ago and has nothing to add; asking would spend the pass on
    what the walk has already confirmed."""
    crossref, seen = crossref_answering({RETRACTED: []}, feed=(notice(RETRACTED),))
    openalex, asked = openalex_answering({f"doi:{RETRACTED}": False})

    await refresh_retractions(sweep(database, crossref, openalex))

    assert excluded(await stored(session, RETRACTED))
    assert [r for r in seen if r.url.params.get("select") == "DOI,updated-by"] == []
    assert asked == []


async def test_the_billed_openalex_requests_are_recorded_as_eulens_spend(
    session: AsyncSession, database: Database
) -> None:
    """A list request costs OpenAlex's one credit and no student caused it, so it is a
    platform line (§18.9 Group F); a DOI flag and an id-only flag are two requests."""
    await flag(session)
    await flag(session, None, external_ids={"openalex": OPENALEX_ONLY})
    crossref, _ = crossref_answering({FLAGGED: ["retraction"]})
    openalex, _ = openalex_answering({})
    ledger = RecordingCredits()

    await refresh_retractions(sweep(database, crossref, openalex, ledger=ledger))

    listed, recorded = ledger.vendor_calls
    assert listed.units == 1, "the page of retracted works without an abstract"
    assert recorded.vendor is Vendor.OPENALEX
    assert recorded.units == 2
    assert recorded.reservation_id is None and recorded.user_id is None


async def test_a_ledger_that_cannot_record_the_spend_does_not_stop_the_verification(
    session: AsyncSession, database: Database
) -> None:
    """§32.44: measuring what work cost never gates the work."""
    await flag(session)
    crossref, _ = crossref_answering({FLAGGED: []})
    openalex, _ = openalex_answering({f"doi:{FLAGGED}": False})

    await refresh_retractions(
        sweep(database, crossref, openalex, ledger=RecordingCredits(fails=True))
    )

    assert not excluded(await stored(session))


async def test_the_oldest_flags_are_asked_first_and_the_pass_moves_on(
    session: AsyncSession, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With one round a run, a batch of flags no source can answer for must not be asked about
    again before the flags behind it are reached."""
    monkeypatch.setattr(sweep_jobs, "VERIFY_BATCHES", 1)
    unanswerable = [f"10.1000/unanswerable.{index:03d}" for index in range(VERIFY_BATCH)]
    for index, doi in enumerate(unanswerable):
        await flag(session, doi, at=OLD + timedelta(minutes=index))
    await flag(session, FLAGGED, at=OLD + timedelta(hours=1))
    crossref, seen = crossref_answering({FLAGGED: []})
    openalex, asked = openalex_answering({f"doi:{FLAGGED}": False})

    await refresh_retractions(sweep(database, crossref, openalex))
    assert excluded(await stored(session))

    await refresh_retractions(sweep(database, crossref, openalex))

    assert not excluded(await stored(session))
    rounds = [r.url.params["filter"] for r in seen if "doi:" in r.url.params.get("filter", "")]
    assert f"doi:{unanswerable[0]}" in rounds[0].split(",")
    assert f"doi:{FLAGGED}" not in rounds[0].split(",")
    assert f"doi:{FLAGGED}" in rounds[1].split(",")
    assert len(asked) == 2


def test_only_every_voice_agreeing_withdraws_a_flag() -> None:
    """The rule, without a database: a source that is silent, or that still flags, keeps it."""
    with_doi = FlaggedWork(id=uuid.uuid4(), doi="10.1/x", openalex="W1")
    without = FlaggedWork(id=uuid.uuid4(), doi=None, openalex="W2")

    assert sweep_jobs._withdrawn(with_doi, {"10.1/x": False}, {"doi:10.1/x": False})
    assert not sweep_jobs._withdrawn(with_doi, {"10.1/x": False}, {"doi:10.1/x": True})
    assert not sweep_jobs._withdrawn(with_doi, {"10.1/x": True}, {"doi:10.1/x": False})
    assert not sweep_jobs._withdrawn(with_doi, {}, {"doi:10.1/x": False})
    assert not sweep_jobs._withdrawn(with_doi, {"10.1/x": False}, {})
    assert sweep_jobs._withdrawn(without, {}, {"openalex:W2": False})
    assert not sweep_jobs._withdrawn(without, {}, {"openalex:W2": True})
    assert not sweep_jobs._withdrawn(without, {}, {})


# ---------------------------------------- what OpenAlex flags and holds no abstract of ---


def openalex_listing(
    *pages: list[dict[str, Any]] | None,
) -> tuple[OpenAlexProvider, list[httpx2.Request]]:
    """OpenAlex with these pages of retracted works that have no abstract, one that is `None`
    failing, and with no answer about any flag."""
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if "cursor" not in request.url.params:
            return httpx2.Response(200, json={"results": []})
        seen.append(request)
        number = int(request.url.params["cursor"].replace("*", "0"))
        # As OpenAlex ends a walk: an empty page after the last, with no cursor.
        page = pages[number] if number < len(pages) else []
        if page is None:
            return httpx2.Response(503, text="unavailable")
        following = str(number + 1) if page else None
        return httpx2.Response(200, json={"results": page, "meta": {"next_cursor": following}})

    provider = OpenAlexProvider(
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler)), api_key="k", mailto=None
    )
    return provider, seen


def unquotable(number: int, doi: str | None = None) -> dict[str, Any]:
    return {
        "id": f"https://openalex.org/W{number}",
        "doi": f"https://doi.org/{doi}" if doi else None,
        "ids": {"pmid": f"https://pubmed.ncbi.nlm.nih.gov/{number}"},
        "is_retracted": True,
    }


async def test_what_openalex_flags_without_an_abstract_is_learnt_with_the_whole_feed(
    session: AsyncSession, database: Database
) -> None:
    """A search asks for works with an abstract, so it never returns these, and Crossref lists
    neither. Another provider may hold the text of one under any of its names."""
    openalex, asked = openalex_listing([unquotable(1, SECOND)], [unquotable(2)])
    ledger = RecordingCredits()

    for _ in range(2):
        await refresh_retractions(sweep(database, crossref_returning(), openalex, ledger=ledger))

    linked = await CredibilityStore().linked(session, [f"doi:{SECOND}", "pmid:1", "pmid:2"])
    assert len(linked.rows) == 2
    assert all(record.retracted for record in linked.rows)
    # Read once, by the run that read the whole feed, and paid for by Eulen.
    assert [r.url.params["cursor"] for r in asked] == ["*", "1", "2"]
    assert {r.url.params["filter"] for r in asked} == {"is_retracted:true,has_abstract:false"}
    assert ledger.vendor_calls[0].units == len(asked)


async def test_openalex_failing_part_way_keeps_what_it_gave_and_costs_the_sweep_nothing(
    session: AsyncSession, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sweep_jobs, "RETRY_SECONDS", 0)
    openalex, asked = openalex_listing([unquotable(1, SECOND)], None)

    await refresh_retractions(
        sweep(
            database,
            crossref_returning({"message": {"items": []}}, {"message": {"items": [notice(THIRD)]}}),
            openalex,
        )
    )

    assert excluded(await stored(session, SECOND))
    assert excluded(await stored(session, THIRD))
    assert await pending(session) == [REFRESH_RETRACTIONS, WHOLE_FEED]
    assert [r.url.params["cursor"] for r in asked] == ["*", *["1"] * (1 + sweep_jobs.RETRIES)]


async def test_a_page_openalex_failed_to_give_is_asked_for_again(
    session: AsyncSession, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise one bad minute leaves the rest of the list for a week, and the same rest."""
    monkeypatch.setattr(sweep_jobs, "RETRY_SECONDS", 0)
    openalex, _ = openalex_listing([unquotable(1)], [unquotable(2)])
    ask = openalex.retracted_without_abstract
    failures = [ProviderError("openalex", "a bad minute") for _ in range(2)]

    async def failing_twice(*, cursor: str, timeout: float) -> Any:
        if cursor == "1" and failures:
            raise failures.pop()
        return await ask(cursor=cursor, timeout=timeout)

    monkeypatch.setattr(openalex, "retracted_without_abstract", failing_twice)

    await refresh_retractions(sweep(database, crossref_returning(), openalex))

    assert len((await CredibilityStore().linked(session, ["pmid:1", "pmid:2"])).rows) == 2


@pytest.mark.parametrize(
    ("refusals", "asked_for"),
    [
        # What three failures leave behind them, which passes.
        ([PacingRefusal.COOLDOWN], ["*", "1"]),
        # The day's allowance does not come back within the run.
        ([PacingRefusal.DAILY_BUDGET], []),
    ],
)
async def test_openalex_left_alone_for_a_minute_is_waited_for_and_a_spent_day_is_not(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    refusals: list[PacingRefusal],
    asked_for: list[str],
) -> None:
    monkeypatch.setattr(sweep_jobs, "RETRY_SECONDS", 0)
    openalex, asked = openalex_listing([unquotable(1)])
    held = replace(
        sweep(database, crossref_returning(), openalex)[CONTEXT_KNOWLEDGE],
        pacer=cast(ProviderPacer, RefusingPacer(*refusals)),
    )

    await sweep_jobs._learn_from_openalex(held)

    assert [r.url.params["cursor"] for r in asked] == asked_for


async def test_a_page_that_cannot_be_stored_ends_neither_the_list_nor_the_sweep(
    session: AsyncSession, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It would fail there again next week, and everything after it would never be learnt."""
    openalex, _ = openalex_listing([unquotable(1)], [unquotable(2)])
    record = CredibilityStore.record

    async def refusing(self: CredibilityStore, on: Any, works: Any, *, now: datetime) -> None:
        if any(work.external_ids.get("pmid") == "1" for work in works):
            raise OSError("the database will not take it")
        await record(self, on, works, now=now)

    monkeypatch.setattr(CredibilityStore, "record", refusing)
    verified: list[datetime] = []

    async def verify(_: RetractionSweep, *, started: datetime) -> int:
        verified.append(started)
        return 0

    monkeypatch.setattr(sweep_jobs, "_verify_flags", verify)

    await refresh_retractions(sweep(database, crossref_returning(), openalex))

    assert len((await CredibilityStore().linked(session, ["pmid:1", "pmid:2"])).rows) == 1
    assert verified


@pytest.mark.parametrize("failure", [ValueError("not a page"), asyncio.CancelledError()])
async def test_only_being_stopped_goes_past_the_step_that_reads_openalexs_list(
    database: Database, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    openalex, _ = openalex_listing()
    monkeypatch.setattr(openalex, "retracted_without_abstract", AsyncMock(side_effect=failure))
    held = sweep(database, crossref_returning(), openalex)[CONTEXT_KNOWLEDGE]

    if isinstance(failure, Exception):
        await sweep_jobs._learn_from_openalex(held)
    else:
        with pytest.raises(asyncio.CancelledError):
            await sweep_jobs._learn_from_openalex(held)


# ------------------------------------------------------------------- the titles of the works ---


def crossref_entitling(
    titles: dict[str, str | None],
    *,
    refuses: Mapping[str, int] | None = None,
) -> tuple[CrossrefProvider, list[list[str]]]:
    """Crossref with an empty feed and these titles, `None` for a work whose record has none; each
    request that names one of `refuses` is answered with its status. And the DOIs each asked of."""
    asked: list[list[str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.params.get("select") != "DOI,title":
            return httpx2.Response(200, json={"message": {"items": []}})
        named = [part.removeprefix("doi:") for part in request.url.params["filter"].split(",")]
        asked.append(named)
        for doi, status in (refuses or {}).items():
            if doi in named:
                return httpx2.Response(status)
        items = [
            {"DOI": doi.upper(), **({"title": [title]} if (title := titles[doi]) else {})}
            for doi in named
            if doi in titles
        ]
        return httpx2.Response(200, json={"message": {"items": items}})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return CrossrefProvider(client, contact_email=None), asked


async def _titles(session: AsyncSession) -> dict[str | None, str | None]:
    session.expire_all()
    found = await session.execute(select(SourceRecord.doi, SourceRecord.title))
    return dict(found.tuples().all())


async def test_every_retracted_work_gets_its_title_once_and_a_failure_costs_its_own_a_day(
    session: AsyncSession, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sweep_jobs, "TITLES_AT_ONCE", 2)
    dois = [f"10.1016/j.titled.{number}" for number in range(5)]
    for doi in dois:
        await flag(session, doi)
    titles = {
        dois[0]: "RETRACTED: Mitosis in <i>E. coli</i> m<scp>RNA</scp>",
        dois[1]: None,
        dois[2]: "&lt;p&gt;Cells &amp;amp; Tissues&lt;/p&gt;",
        dois[3]: "A third title",
        dois[4]: "A fourth title",
    }

    crossref, asked = crossref_entitling(titles, refuses={dois[2]: 503})
    await refresh_retractions(sweep(database, crossref))
    assert asked == [dois[:2], dois[2:4], dois[4:]]
    assert await _titles(session) == {
        dois[0]: "RETRACTED: Mitosis in E. coli mRNA",
        dois[1]: "",
        dois[2]: None,
        dois[3]: None,
        dois[4]: "A fourth title",
    }

    crossref, asked = crossref_entitling(titles)
    await refresh_retractions(sweep(database, crossref))
    await refresh_retractions(sweep(database, crossref))
    assert asked == [dois[2:4]]
    assert (await _titles(session))[dois[2]] == "Cells & Tissues"


async def test_a_doi_crossref_refuses_costs_no_other_its_title(
    session: AsyncSession, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refused request is asked again in halves, and the one DOI is passed over (§32.167)."""
    monkeypatch.setattr(sweep_jobs, "TITLES_AT_ONCE", 4)
    dois = [f"10.1016/j.refused.{number}" for number in range(6)]
    for doi in dois:
        await flag(session, doi)
    titles: dict[str, str | None] = dict.fromkeys(dois, "A title")
    crossref, asked = crossref_entitling(titles, refuses={dois[1]: 400})
    held = sweep(database, crossref)

    await refresh_retractions(held)

    assert asked == [dois[:4], dois[:2], dois[:1], dois[1:2], dois[2:4], dois[4:]]
    assert await _titles(session) == titles | {dois[1]: NO_RECORD}
    await refresh_retractions(held)
    assert len(asked) == 6


@pytest.mark.parametrize("stored", [True, False])
async def test_crossref_refusing_every_request_marks_no_work(
    session: AsyncSession, database: Database, stored: bool
) -> None:
    """It is no fault of theirs, and the next run asks for them all."""
    dois = [f"10.1000/{number:03d}" for number in range(300)]
    for doi in dois:
        await flag(session, doi)
    titles: dict[str | None, str | None] = dict.fromkeys(dois)
    if stored:
        await CredibilityStore().entitle(session, {dois[9]: "A title"})
        await session.commit()
        titles[dois[9]] = "A title"
    refused = [*dois, sweep_jobs.CONTROL_WORK]
    crossref, asked = crossref_entitling({}, refuses=dict.fromkeys(refused, 400))

    await refresh_retractions(sweep(database, crossref))

    assert len(asked) < 20
    assert asked[-1] == [dois[9] if stored else sweep_jobs.CONTROL_WORK]
    assert await _titles(session) == titles


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(range(25, 30), id="neighbours"),
        pytest.param(range(5), id="the first, before any title is stored"),
        pytest.param(range(20, 33), id="more than are asked about before the control"),
        pytest.param(range(3, 60, 12), id="spread"),
    ],
)
async def test_works_refused_for_their_own_sake_keep_no_other_from_its_title(
    session: AsyncSession, database: Database, monkeypatch: pytest.MonkeyPatch, bad: range
) -> None:
    """In the run that meets them, and in the weekly one, which asks of the marked ones alone."""
    monkeypatch.setattr(sweep_jobs, "TITLES_AT_ONCE", 20)
    dois = [f"10.1000/{number:03d}" for number in range(60)]
    for doi in dois:
        await flag(session, doi)
    titles: dict[str, str | None] = dict.fromkeys(dois, "A title")
    refuses = {dois[number]: 400 for number in bad}
    crossref, _ = crossref_entitling(titles, refuses=refuses)
    held = sweep(database, crossref)
    told = titles | dict.fromkeys(refuses, NO_RECORD)

    await refresh_retractions(held)
    assert await _titles(session) == told

    late = "10.1000/999"
    await flag(session, late)
    crossref, asked = crossref_entitling({late: "A late title"}, refuses=refuses)
    await session.execute(delete(DueWork).where(DueWork.reference == WHOLE_FEED))
    await session.commit()
    await refresh_retractions(sweep(database, crossref))
    assert {*refuses, late} <= {doi for works in asked for doi in works}
    assert await _titles(session) == told | {late: "A late title"}


async def test_an_outage_ends_the_titles_of_the_day(
    session: AsyncSession, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sweep_jobs, "TITLES_AT_ONCE", 1)
    dois = [f"10.1016/j.down.{number}" for number in range(9)]
    for doi in dois:
        await flag(session, doi)
    crossref, asked = crossref_entitling({}, refuses=dict.fromkeys(dois, 502))

    await refresh_retractions(sweep(database, crossref))

    assert len(asked) == sweep_jobs.TITLE_FAILURES
    assert set((await _titles(session)).values()) == {None}


async def test_a_work_missing_from_the_answer_is_asked_for_again_with_the_whole_feed(
    session: AsyncSession, database: Database
) -> None:
    """Not every day, because Crossref does not hold every retracted work; and not never, because
    an answer can be incomplete."""
    await flag(session, RETRACTED)
    crossref, asked = crossref_entitling({})
    await refresh_retractions(sweep(database, crossref))
    await refresh_retractions(sweep(database, crossref))
    assert asked == [[RETRACTED]]
    assert await _titles(session) == {RETRACTED: NO_RECORD}

    await session.execute(delete(DueWork).where(DueWork.reference == WHOLE_FEED))
    await session.commit()
    crossref, asked = crossref_entitling({RETRACTED: "A title"})
    await refresh_retractions(sweep(database, crossref))
    assert asked == [[RETRACTED]]
    assert await _titles(session) == {RETRACTED: "A title"}


async def test_a_request_for_titles_is_no_longer_than_crossref_answers(
    session: AsyncSession, database: Database
) -> None:
    dois = [
        f"10.1002/(sici)1097-0142(19990101)85:1<{n:03d}::aid-cncr{n:03d}>3.0.co;2-#"
        for n in range(100)
    ]
    for doi in dois:
        await flag(session, doi)
    lengths: list[int] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.params.get("select") == "DOI,title":
            lengths.append(len(str(request.url)))
        return httpx2.Response(200, json={"message": {"items": []}})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    await refresh_retractions(
        sweep(database, CrossrefProvider(client, contact_email="a@b.example"))
    )

    assert len(lengths) == 2
    assert max(lengths) < 7_700
    assert set((await _titles(session)).values()) == {NO_RECORD}


async def test_a_failed_verification_costs_no_work_its_title(
    session: AsyncSession, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(*_: object, **__: object) -> int:
        raise ProviderError("openalex", "HTTP 500", status=500)

    monkeypatch.setattr(sweep_jobs, "_verify_flags", fails)
    await flag(session, RETRACTED)
    crossref, _ = crossref_entitling({RETRACTED: "A title"})

    with pytest.raises(ProviderError):
        await refresh_retractions(sweep(database, crossref))

    assert await _titles(session) == {RETRACTED: "A title"}


async def test_no_title_is_asked_for_once_the_run_has_had_its_time(
    session: AsyncSession, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sweep_jobs, "TITLES_UNTIL", timedelta(0))
    await flag(session, RETRACTED)
    crossref, asked = crossref_entitling({RETRACTED: "A title"})

    await refresh_retractions(sweep(database, crossref))

    assert asked == []
    assert await _titles(session) == {RETRACTED: None}
