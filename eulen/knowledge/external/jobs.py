"""§32.40's scheduled retraction sweep (§10.7, §24.1, §24.3, §24.4, §32.40).

**Why this is a schedule and not a lookup, stated once because it is the whole design.**
§32.40 excludes retracted sources from grounding *entirely* rather than down-ranking them,
and the reason the exclusion needs a schedule is in the decision record itself: *"a source
can become retracted after Eulen first cited it."* A status read once at first encounter
would keep citing a withdrawn paper for as long as the row lived. A status read per turn
would put a third-party round trip inside every grounded answer for a fact that changes daily
at most.

**One scheduling mechanism, and this uses it** (§24.4, §32.8). No cron and no distributed
periodic-task scheduler: due work lives in `due_work` with a `next_run_at`, the dispatcher
claims rows with `FOR UPDATE SKIP LOCKED`, and recurring platform maintenance uses the same
table under a system-owned reference. §24.1 lists "retraction refresh" in the scheduled class
by name.

**The job schedules its successor before it does any work**, exactly as
`eulen/security/jobs.py` does and for the same reason: the dispatcher deletes a row once it
has been enqueued, so a job that scheduled its next run at the *end* would lose the schedule
entirely on a failure that exhausted ARQ's retries. Scheduling first means the worst case is
a skipped sweep rather than a sweep that never happens again — and for this job that
difference is the difference between a stale exclusion list and no exclusion list.

**Idempotent, as §24.3 requires.** Running it twice marks the same DOIs retracted twice,
which is the same state; the successor insert is `ON CONFLICT DO NOTHING`; and
`CredibilityStore.record` is `True`-sticky on `retracted`, so a re-run cannot un-retract
anything. The one thing that clears a flag is the verification pass below, and running that
twice asks Crossref the same question twice.

**The last seven days on every run, and the whole feed at once on a new deployment and then
every week** (`WHOLE_FEED`). Until the feed has been read to its end, §32.40's exclusion knows
only part of what is retracted, so the first run reads all of it: tens of requests, where an
ordinary run is one. With it, OpenAlex is asked for the retracted works it holds no abstract of
(`_learn_from_openalex`, §32.164): a search never returns them, and Crossref does not list them all.

**Paced, and as background work** (§32.73). Every page passes the same gate every vendor call
passes, and it passes it as *background*: the sweep has a schedule and no student waiting, so
it may spend what the turn path leaves rather than competing with a turn for the last token.
It waits for a rate to refill (`_slot`); at any other ceiling it stops, and the next run goes
on.

**A failed sweep leaves the stored exclusions alone.** The list is never cleared and then
rebuilt: a Crossref outage mid-rebuild would silently disarm the one hard gate in the
credibility stack, which is far worse than a list that is a day stale. The walk above only
adds, and it stores each page as it arrives, so a page that fails costs none before it.

**Flags are checked against their sources too, because the walk can only ever add** (§32.40:
"status refreshed on a schedule"). A notice that is withdrawn leaves the feed without a trace,
and OpenAlex's `is_retracted` sets the flag without Crossref ever listing it. But neither source
is complete, and silence from one is not evidence: of 300 abstract-bearing works OpenAlex flags,
measured on 2026-10-18, Crossref lists a retraction against 153, records none against 30 that are
plainly retracted (IEEE papers whose title begins "Retracted:", with no update relation), and
the other 110 are retraction notices OpenAlex itself types `retraction`. A pass that cleared on
Crossref's silence would have put the 30 back in front of students. So each run asks *both*
sources about the flags it has gone longest without checking, and clears one only when every
source that holds a view on the work now says it is not retracted (`_withdrawn`). A work a
source does not return, a failed request, an unkeyed OpenAlex and a work either still flags all
leave the flag as it was; this is the rule that keeps an outage from disarming the gate, applied
to the one place the gate can be lowered. The notices stay excluded, and because they are never
cleared they are never set again.

**Last, the titles of the works flagged** (`_learn_titles`, §32.167), by which a student's own PDF
is told to be one of them. Crossref is asked for the title of every retracted work in turn, never
for those that somebody has uploaded: which those are is nobody's business but the student's.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import accumulate
from typing import Any, Final
from urllib.parse import quote

from sqlalchemy import select

from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import Purpose
from eulen.accounts.pricing.vendors import Vendor
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork, DueWorkRepository, ensure_system_schedule
from eulen.knowledge.external.credibility import NO_RECORD, CredibilityStore, FlaggedWork
from eulen.knowledge.external.pacing import PacingDecision, PacingRefusal, ProviderPacer
from eulen.knowledge.external.providers import ProviderError, ProviderRejectedError
from eulen.knowledge.external.providers.crossref import NAME as CROSSREF
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from eulen.knowledge.external.providers.openalex import NAME as OPENALEX
from eulen.knowledge.external.providers.openalex import OpenAlexProvider

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RetractionSweep:
    """Everything the sweep needs, assembled once per worker process.

    One object parked under one context key, following `eulen/chat/jobs.py`'s pattern rather
    than reaching for another package's context constants: ARQ builds one `ctx` dict and a
    job that pulled `settings` and `database` out of `eulen.security.jobs`' keys would make
    the `knowledge` package depend on the `security` package for two strings.
    """

    database: Database
    crossref: CrossrefProvider
    openalex: OpenAlexProvider
    pacer: ProviderPacer
    metering: CreditService
    """Where the sweep's billed OpenAlex requests are recorded, as Eulen's: no student
    caused them (`eulen.knowledge.charging`)."""
    interval: timedelta


REFRESH_RETRACTIONS: Final = "refresh_retractions"
"""The job's name.

One string in three places by necessity — the ARQ registry, the `due_work.kind` column the
dispatcher enqueues by, and the `reference` that makes the recurring row unique — so it is a
constant rather than three literals that can drift apart.
"""

CONTEXT_KNOWLEDGE: Final = "knowledge_external"
"""Key under which the worker parks this package's collaborators.

ARQ builds one `ctx` dict per process and there is no constructor to inject through, so the
worker and the job have to agree on a name; naming it here is that agreement.
"""

RETRACTION_JOB_TIMEOUT_SECONDS: Final = 3600
"""The sweep's time limit. The whole feed alone is ten minutes of answers (83 pages, about seven
seconds each, measured 2026-12-24), the verification follows it, and a run cut short has all of
it to read again."""

REQUEST_SECONDS: Final = 60.0
"""How long one request may take. Nobody waits on this job, and the first page of a walk has
taken Crossref twenty seconds (measured 2026-12-24)."""

LOOKBACK_DAYS: Final = 7
"""How far back an ordinary sweep asks Crossref to look.

`from-update-date` narrows the walk to what has changed recently, which is what makes a daily
sweep cheap. Seven days rather than one gives six days of overlap: a sweep that failed and
retried on a later day still covers the window it missed, and §24.3's at-least-once execution
means overlap is free.
"""

WHOLE_FEED: Final = f"{REFRESH_RETRACTIONS}:whole"
"""The reference of the sweep's second `due_work` row: when the whole feed is next read.

Only a run that read the feed to its end inserts it, so it is also the record that the corpus
has been learned. Where there is none — a new deployment, or a whole walk that was cut short —
the next run reads the whole feed."""

WHOLE_FEED_DAYS: Final = 7
"""How often the whole feed is read again.

It finds what the daily window missed, and it confirms every flag Crossref still lists, which
leaves the ones it no longer does as the oldest and so the next verified."""

RETRIES: Final = 5
"""How many times, in all, one read of OpenAlex's list asks again for a page it was not given.

For the whole read rather than for each page, so that a bad hour cannot take the time the
verification after it needs: five waits, and the requests that led to them, are at most twelve
minutes of the job's sixty."""

RETRY_SECONDS: Final = 75.0
"""The wait before each. Longer than the pacer leaves OpenAlex alone after a failure
(`ProviderPolicy.penalty_seconds`), so that the next request is not refused for the last one."""

VERIFY_BATCH: Final = 50
"""How many flagged works one verification round asks about.

Every DOI or id is written into one request's filter, so this bounds its length; fifty keeps it a
few kilobytes and the answer to one page. OpenAlex bills a list request one credit
($0.0001) whatever it holds, so it is also the unit of cost."""

VERIFY_BATCHES: Final = 80
"""How many rounds one run may make: four thousand flags.

The sweep catalogues the whole retraction corpus, so the flags to verify number in the tens of
thousands and a pass that tried them all would hit the job's time limit. Oldest first
(`CredibilityStore.oldest_retractions`), a flag's age is bounded by the corpus over this budget
rather than being open-ended; and §32.73 paces each request as it does each page. A round is at
most one Crossref request and two billed OpenAlex ones, so a run costs at most $0.016 and takes
at most 160 of OpenAlex's 900 daily calls. A run that reads the whole feed takes about 335 more
(33,457 works on 2026-12-31, `PER_PAGE_MAXIMUM` to a page)."""

TITLES_AT_ONCE: Final = 100
"""How many works one request asks the titles of: two and a half seconds (measured 2027-01-01)."""

TITLES_ADDRESS: Final = 6_000
"""The most characters their DOIs may take in its address. Crossref answered an address of 7,731
and refused one of 9,630, a hundred of Wiley's from before 2000, as too long (measured
2027-01-01)."""

TITLE_FAILURES: Final = 3
"""How many requests for titles may go unanswered before a run stops asking. The pacer leaves
Crossref alone after as many in a row (`ProviderPolicy.failure_threshold`)."""

REFUSED: Final = frozenset({400, 404, 413, 414, 422, 431})
"""The statuses by which a source refuses the request itself. Asking it again changes nothing."""

TITLE_REFUSALS: Final = 5
"""After how many works refused one after another, each asked about alone, a work that Crossref is
known to answer for is asked about: whether it refuses these works, or every request."""

CONTROL_WORK: Final = "10.1038/171737a0"
"""That work while no title is stored: the article on the structure of DNA, of 1953."""

TITLES_UNTIL: Final = timedelta(minutes=45)
"""How long into a run another request for titles may start, so that the run ends within its limit
(`RETRACTION_JOB_TIMEOUT_SECONDS`). The 84,700 works flagged on 2027-01-01 are some 850 requests, or
35 minutes: a run that finds none of them asked asks for most or all, and the next for the rest."""


def _withdrawn(
    work: FlaggedWork, crossref: Mapping[str, bool], openalex: Mapping[str, bool]
) -> bool:
    """Whether every source that holds a view on this work now says it is not retracted.

    A work with a DOI has two: Crossref by DOI and OpenAlex by DOI. A work with none has one,
    OpenAlex by its id, because Crossref cannot be asked about it at all. A source that did not
    return the work has said nothing, and nothing is not "not retracted".
    """
    if work.doi is not None:
        return crossref.get(work.doi) is False and openalex.get(f"doi:{work.doi}") is False
    return openalex.get(f"openalex:{work.openalex}") is False


async def _record_openalex_cost(sweep: RetractionSweep, calls: int) -> None:
    """File the billed OpenAlex requests as Eulen's own spend (§18.9 Group F).

    Recording never gates the work (§32.44): a sweep that has already asked OpenAlex does not
    lose its answers to a failed ledger write, and the nightly reconciliation is what makes a
    persistent one visible.
    """
    if calls <= 0:
        return
    try:
        await sweep.metering.record_vendor_call(
            vendor=Vendor.OPENALEX, units=calls, purpose=Purpose.CHAT, at=datetime.now(UTC)
        )
    except Exception:
        logger.warning("The retraction sweep's OpenAlex spend could not be recorded", exc_info=True)


@asynccontextmanager
async def _slot(sweep: RetractionSweep, vendor: str) -> AsyncIterator[PacingDecision]:
    """A background slot at `vendor`, waited for where its rate is all that is spent.

    That refusal clears within one token's refill and nobody waits on this job. Any other is
    the caller's to stop at."""
    refill = 1.0 / sweep.pacer.policy(vendor).rate_per_second
    while True:
        async with sweep.pacer.reserve(
            vendor, timeout_seconds=REQUEST_SECONDS, background=True
        ) as decision:
            if decision.refusal is not PacingRefusal.RATE:
                yield decision
                return
        await asyncio.sleep(refill)


async def _walk(sweep: RetractionSweep, since: str | None) -> tuple[int, bool]:
    """Mark what the feed lists from `since`, or all of it, storing each page as it arrives.

    Returns how many DOIs were marked, and whether the walk reached the end of the feed."""
    marked = 0
    cursor: str | None = "*"
    while cursor is not None:
        async with _slot(sweep, CROSSREF) as decision:
            if not decision.allowed:
                logger.info(
                    "The retraction sweep reached the vendor's ceiling; the next run walks again",
                    extra={"retracted_so_far": marked},
                )
                return marked, False
            page, cursor = await sweep.crossref.retraction_page(
                cursor=cursor, since=since, timeout=REQUEST_SECONDS
            )
        async with sweep.database.session() as session:
            marked += await CredibilityStore().set_retracted(session, page, now=datetime.now(UTC))
    return marked, True


async def _learn_from_openalex(sweep: RetractionSweep) -> None:
    """Store the retracted works OpenAlex holds no abstract of, which no search returns, each page
    as it arrives.

    Crossref lists most of them by DOI. The rest, and every other name of all of them, are learnt
    here alone. **Nothing here stops the rest of the sweep**, and a page that cannot be stored is
    passed over: the next whole walk starts at the beginning, so what ended one at a page would end
    the next there too. A page that is not given is asked for again (`RETRIES`).
    """
    if not sweep.openalex.available():
        return
    listed = unstored = calls = 0
    retries = RETRIES
    cursor: str | None = "*"
    try:
        while cursor is not None:
            page = refusal = None
            try:
                async with _slot(sweep, OPENALEX) as decision:
                    refusal = decision.refusal
                    if decision.allowed:
                        page = await sweep.openalex.retracted_without_abstract(
                            cursor=cursor, timeout=REQUEST_SECONDS
                        )
            except ProviderRejectedError:
                raise
            except ProviderError:
                if not retries:
                    raise
                logger.info("OpenAlex did not give a page of its retracted works", exc_info=True)
            if page is None:
                if not retries or refusal not in (None, PacingRefusal.COOLDOWN):
                    break
                retries -= 1
                await asyncio.sleep(RETRY_SECONDS)
                continue
            works, cursor = page
            calls += 1
            try:
                async with sweep.database.session() as session:
                    await CredibilityStore().record(session, works, now=datetime.now(UTC))
            except Exception:
                unstored += len(works)
                logger.warning(
                    "A page of OpenAlex's retracted works could not be stored", exc_info=True
                )
            else:
                listed += len(works)
        logger.info(
            "OpenAlex's retracted works were read"
            if cursor is None
            else "OpenAlex's retracted works were read in part; the rest wait a week",
            extra={"works_listed": listed, "works_not_stored": unstored},
        )
    except Exception:
        logger.warning(
            "OpenAlex's retracted works could not all be read; the rest wait a week",
            exc_info=True,
            extra={"works_listed": listed, "works_not_stored": unstored},
        )
    finally:
        await _record_openalex_cost(sweep, calls)


async def _verify_flags(sweep: RetractionSweep, *, started: datetime) -> int:
    """Ask Crossref and OpenAlex about the oldest flags and clear what neither holds (§32.40).

    `started` keeps the pass off what this run has itself just marked, which Crossref listed
    minutes ago and has nothing to add about. Each round is committed on its own, so a failure
    part-way costs the rounds not yet asked and leaves every flag as it was. A deployment with
    no OpenAlex key asks nobody and clears nothing: with one voice missing, silence from the
    other is exactly what must not be believed.
    """
    if not sweep.openalex.available():
        logger.info("The retraction verification needs an OpenAlex key; no flag was checked")
        return 0
    store = CredibilityStore()
    cleared = 0
    for _ in range(VERIFY_BATCHES):
        async with sweep.database.session() as session:
            held = await store.oldest_retractions(session, before=started, limit=VERIFY_BATCH)
        if not held:
            return cleared
        dois = [work.doi for work in held if work.doi is not None]
        ids = [work.openalex for work in held if work.doi is None and work.openalex is not None]

        crossref: dict[str, bool] = {}
        if dois:
            async with _slot(sweep, CROSSREF) as decision:
                if not decision.allowed:
                    break
                crossref = await sweep.crossref.retraction_status(dois, timeout=REQUEST_SECONDS)
        async with _slot(sweep, OPENALEX) as decision:
            if not decision.allowed:
                break
            answer = await sweep.openalex.retraction_status(
                dois=dois, ids=ids, timeout=REQUEST_SECONDS
            )
        await _record_openalex_cost(sweep, answer.billed_calls)

        withdrawn = {work.id for work in held if _withdrawn(work, crossref, answer.retracted)}
        async with sweep.database.session() as session:
            cleared += await store.settle_retractions(
                session, held, withdrawn, now=datetime.now(UTC)
            )
    else:
        return cleared
    logger.info(
        "The retraction verification reached a vendor's own ceiling; "
        "the next run continues with the oldest flags",
        extra={"cleared_so_far": cleared},
    )
    return cleared


def _addressable(dois: list[str]) -> list[str]:
    """The first of these DOIs, as many as one address has room for (`TITLES_ADDRESS`)."""
    lengths = accumulate(len(quote(f"doi:{doi},", safe="")) for doi in dois)
    return dois[: max(1, sum(length <= TITLES_ADDRESS for length in lengths))]


async def _titles(sweep: RetractionSweep, works: list[str]) -> dict[str, str] | None:
    """What Crossref holds as the titles of these works, or `None` where it refuses the request.

    A refusal is an answer, and is not reported as a failure: three of those would have the pacer
    leave Crossref alone, for the students asking it too."""
    try:
        return await sweep.crossref.titles(works, timeout=REQUEST_SECONDS)
    except ProviderError as error:
        if error.status not in REFUSED:
            raise
        return None


async def _learn_titles(sweep: RetractionSweep, *, started: datetime, again: bool) -> None:
    """Store the title of every retracted work that has not been asked for (§32.167).

    **A record without a title is an answer, and a work without a record is not one**: Crossref
    does not hold every retracted work, and an answer can be incomplete. Such a work is marked
    (`NO_RECORD`) and asked for again with the whole feed (`again`), once a week.

    **No work keeps the others from theirs.** A request that is refused is asked again in halves,
    until the one DOI that is refused stands alone, and is marked too once another request is
    answered. After `TITLE_REFUSALS` of those in a row that other request is made at once, for a
    work whose title is stored (`CONTROL_WORK` while none is). Where that is refused too it is no
    fault of theirs: none of them is marked, and the run ends. A request that is not answered is
    passed over and left for the next run, and only `TITLE_FAILURES` of them end this one. Each
    answer is committed on its own, and nothing here fails the sweep.
    """
    store = CredibilityStore()
    asked = ""
    learnt = failures = 0
    batches: list[list[str]] = []
    refused: list[str] = []
    control: str | None = None
    try:
        while datetime.now(UTC) - started < TITLES_UNTIL:
            if not batches:
                async with sweep.database.session() as session:
                    works = await store.untitled(
                        session, after=asked, limit=TITLES_AT_ONCE, again=again
                    )
                if not works:
                    break
                batches.append(_addressable(works))
                asked = batches[-1][-1]
            works = batches.pop()
            try:
                async with _slot(sweep, CROSSREF) as decision:
                    if not decision.allowed:
                        break
                    titles = await _titles(sweep, works)
            except ProviderError:
                failures += 1
                if failures == TITLE_FAILURES:
                    raise
                continue
            if titles is None and len(works) > 1:
                half = len(works) // 2
                batches += [works[half:], works[:half]]
                continue
            if titles is None:
                refused += works
                if len(refused) > TITLE_REFUSALS:
                    logger.warning("Crossref refuses to give titles; the next run asks again")
                    break
                if len(refused) == TITLE_REFUSALS:
                    async with sweep.database.session() as session:
                        control = await store.titled(session) or CONTROL_WORK
                    batches.append([control])
                continue
            asked_of = [*refused, *(doi for doi in works if doi != control)]
            async with sweep.database.session() as session:
                await store.entitle(session, {doi: titles.get(doi, NO_RECORD) for doi in asked_of})
            refused.clear()
            learnt += len(titles.keys() & set(asked_of))
    except Exception:
        logger.warning(
            "The titles of retracted works could not all be read; the next run goes on",
            exc_info=True,
        )
    if learnt:
        logger.info("The titles of retracted works were read", extra={"titles_read": learnt})


async def refresh_retractions(ctx: dict[str, Any]) -> int:
    """Ask Crossref what has been retracted and record it, then check the flags held against
    Crossref and OpenAlex (§32.40).

    Returns how many DOIs were marked, which is what ARQ records as the job's result and what
    makes "the sweep ran and found nothing new" distinguishable from "the sweep ran" in the
    worker's own log. The flags the verification pass cleared are logged beside it.
    """
    sweep: RetractionSweep = ctx[CONTEXT_KNOWLEDGE]
    started = datetime.now(UTC)

    async with sweep.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            REFRESH_RETRACTIONS, started + sweep.interval, reference=REFRESH_RETRACTIONS
        )
        # A claimed row is due: it is the one this run, or one beside it, was dispatched from.
        whole_feed_read = await session.scalar(
            select(DueWork.id).where(
                DueWork.kind == REFRESH_RETRACTIONS,
                DueWork.reference == WHOLE_FEED,
                DueWork.claimed_at.is_(None),
            )
        )

    # The recent days first, so that a feed too slow to finish never costs what is new.
    since = (started - timedelta(days=LOOKBACK_DAYS)).date().isoformat()
    marked, finished = await _walk(sweep, since)
    whole = finished and whole_feed_read is None
    if whole:
        more, finished = await _walk(sweep, None)
        marked += more
        if finished:
            async with sweep.database.session() as session:
                # An hour behind that day's own run, which would find this row claimed and read
                # the whole feed beside it.
                await DueWorkRepository(session).ensure_scheduled(
                    REFRESH_RETRACTIONS,
                    started + timedelta(days=WHOLE_FEED_DAYS, hours=1),
                    reference=WHOLE_FEED,
                )
            await _learn_from_openalex(sweep)

    try:
        cleared = await _verify_flags(sweep, started=started)
    except Exception:
        # It asks OpenAlex too, whose bad day is no reason for a work to go without its title.
        await _learn_titles(sweep, started=started, again=whole)
        raise
    await _learn_titles(sweep, started=started, again=whole)

    logger.info(
        "Retraction sweep complete",
        extra={"retracted_count": marked, "cleared_count": cleared},
    )
    return marked


async def ensure_knowledge_schedules(database: Database, now: datetime) -> None:
    """Make sure §32.40's sweep has a pending row (§24.4).

    Called by the dispatcher at startup, alongside the other system schedules. A bootstrap
    *and* a self-heal: the first deploy has no row, and a row lost to a job that exhausted its
    retries comes back on the next restart rather than staying gone until somebody notices
    that nothing has been excluded in a month.

    **Due immediately on insert**, and that choice matters more here than for the other
    system schedules. Until the first sweep runs, `source_records` holds no retractions and
    §32.40's exclusion excludes nothing — so a fresh deployment that waited a day would spend
    that day able to ground answers in withdrawn papers.
    """
    await ensure_system_schedule(database, REFRESH_RETRACTIONS, now)


__all__ = [
    "CONTEXT_KNOWLEDGE",
    "LOOKBACK_DAYS",
    "REFRESH_RETRACTIONS",
    "RETRACTION_JOB_TIMEOUT_SECONDS",
    "VERIFY_BATCH",
    "VERIFY_BATCHES",
    "WHOLE_FEED",
    "WHOLE_FEED_DAYS",
    "RetractionSweep",
    "ensure_knowledge_schedules",
    "refresh_retractions",
]
