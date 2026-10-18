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

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import Environment, load_settings
from eulen.analytics.vendors import Vendor
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.data.scheduling import DueWork
from eulen.knowledge.external import jobs as sweep_jobs
from eulen.knowledge.external.credibility import (
    CredibilitySignals,
    CredibilityStore,
    FlaggedWork,
    excluded,
)
from eulen.knowledge.external.jobs import (
    CONTEXT_KNOWLEDGE,
    REFRESH_RETRACTIONS,
    VERIFY_BATCH,
    RetractionSweep,
    ensure_knowledge_schedules,
    refresh_retractions,
)
from eulen.knowledge.external.models import SourceRecord
from eulen.knowledge.external.pacing import ProviderPacer
from eulen.knowledge.external.providers import ProviderError
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from eulen.knowledge.external.providers.openalex import OpenAlexProvider
from tests.eulen.knowledge.external.conftest import RecordingCredits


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
            timeout_seconds=5.0,
        )
    }


def _unreachable(request: httpx2.Request) -> httpx2.Response:
    raise AssertionError("an unkeyed OpenAlex must not be asked anything")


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
    from eulen.worker import QUEUE_FUNCTIONS, JobQueue

    assert refresh_retractions in QUEUE_FUNCTIONS[JobQueue.SCHEDULED]


def test_the_dispatcher_seeds_this_schedule_at_startup() -> None:
    """A recurring row lost to a job that exhausted its retries comes back on the next restart
    rather than staying gone until somebody notices."""
    import inspect

    from eulen import scheduler

    assert "ensure_knowledge_schedules" in inspect.getsource(scheduler.serve)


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
    OpenAlex does not return. The filter is `doi:a|b` or `openalex:W1|W2`.
    """
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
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
    await CredibilityStore().upsert(
        session,
        CredibilitySignals(doi=doi, external_ids=external_ids or {}, retracted=True),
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
    assert [r for r in seen if "doi:" in r.url.params.get("filter", "")] == []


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
    assert [r for r in seen if "doi:" in r.url.params.get("filter", "")] == []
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

    [recorded] = ledger.vendor_calls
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
    with_doi = FlaggedWork(id=uuid.uuid4(), key="doi:10.1/x", doi="10.1/x", openalex="W1")
    without = FlaggedWork(id=uuid.uuid4(), key="openalex:W2", doi=None, openalex="W2")

    assert sweep_jobs._withdrawn(with_doi, {"10.1/x": False}, {"doi:10.1/x": False})
    assert not sweep_jobs._withdrawn(with_doi, {"10.1/x": False}, {"doi:10.1/x": True})
    assert not sweep_jobs._withdrawn(with_doi, {"10.1/x": True}, {"doi:10.1/x": False})
    assert not sweep_jobs._withdrawn(with_doi, {}, {"doi:10.1/x": False})
    assert not sweep_jobs._withdrawn(with_doi, {"10.1/x": False}, {})
    assert sweep_jobs._withdrawn(without, {}, {"openalex:W2": False})
    assert not sweep_jobs._withdrawn(without, {}, {"openalex:W2": True})
    assert not sweep_jobs._withdrawn(without, {}, {})
