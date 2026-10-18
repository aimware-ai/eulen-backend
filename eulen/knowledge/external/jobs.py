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
`CredibilityStore.upsert` is `True`-sticky on `retracted`, so a re-run cannot un-retract
anything. The one thing that clears a flag is the verification pass below, and running that
twice asks Crossref the same question twice.

**Paced, and as background work** (§32.73). Every page passes the same gate every vendor call
passes, and it passes it as *background*: the sweep has a schedule and no student waiting, so
it may spend what the turn path leaves rather than competing with a turn for the last token.
That is also why a sweep that reaches the vendor's ceiling stops rather than continues
unpaced — its convergence is already spread across runs by `BOOTSTRAP_PAGES`.

**A failed sweep leaves the stored exclusions alone.** The list is never cleared and then
rebuilt: a Crossref outage mid-rebuild would silently disarm the one hard gate in the
credibility stack, which is far worse than a list that is a day stale. The walk above only
adds.

**Flags are checked against Crossref too, because the walk can only ever add** (§32.40:
"status refreshed on a schedule against Crossref"). A notice that is withdrawn leaves the
feed without a trace, and OpenAlex's `is_retracted` — a corroborating signal, not the
authority — sets the flag on retraction *notices* that Crossref never lists as retracted. So
each run also asks Crossref about the flags it has gone longest without asking about, and
clears one only when Crossref returns the work and lists no retraction against it. A work it
does not return, a failed request and a work still listed all leave the flag as it was; this
is the same rule that keeps an outage from disarming the gate, applied to the one place the
gate can be lowered.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from eulen.data.engine import Database
from eulen.data.scheduling import DueWorkRepository
from eulen.knowledge.external.credibility import CredibilityStore
from eulen.knowledge.external.pacing import ProviderPacer
from eulen.knowledge.external.providers.crossref import NAME as CROSSREF
from eulen.knowledge.external.providers.crossref import CrossrefProvider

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
    pacer: ProviderPacer
    interval: timedelta
    timeout_seconds: float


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

LOOKBACK_DAYS: Final = 7
"""How far back an ordinary sweep asks Crossref to look.

`from-update-date` narrows the walk to what has changed recently, which is what makes a daily
sweep cheap. Seven days rather than one gives six days of overlap: a sweep that failed and
retried on a later day still covers the window it missed, and §24.3's at-least-once execution
means overlap is free.
"""

BOOTSTRAP_PAGES: Final = 20
"""How many pages a sweep may walk in one run.

Bounded because the first sweep faces the entire retraction corpus rather than a week of it.
Twenty pages of two hundred is four thousand DOIs per run — so a fresh deployment converges
over several daily runs rather than pulling everything in one job that would hit
`JOB_TIMEOUT_SECONDS`. Converging slowly is correct; not converging would not be.

**§32.73 paces the walk too, and each page takes its own slot**, which is the second reason
the page count has a ceiling rather than being unbounded: at the configured one request per
second, twenty pages is twenty seconds of wall clock even before Crossref answers. A run that
reaches the ceiling stops cleanly and resumes the same window next time.
"""

VERIFY_BATCH: Final = 50
"""How many flagged DOIs one verification request asks Crossref about.

Every DOI is written into one request's filter, so this bounds its length; fifty keeps it a few
kilobytes and the answer to one page."""

VERIFY_BATCHES: Final = 80
"""How many verification requests one run may make: four thousand DOIs, the same ceiling as the
walk's `BOOTSTRAP_PAGES`, for the same reason.

The first sweep catalogues the whole retraction corpus, so the flags to verify number in the
tens of thousands and a pass that tried them all would hit `JOB_TIMEOUT_SECONDS`. Oldest first
(`CredibilityStore.oldest_retractions`), a flag's age is bounded by the corpus over this budget
rather than being open-ended; and §32.73 paces each request as it does each page."""


async def _verify_flags(sweep: RetractionSweep, *, started: datetime) -> int:
    """Ask Crossref about the oldest flags and clear what it no longer lists (§32.40).

    `started` keeps the pass off what this run has itself just marked, which Crossref listed
    minutes ago and has nothing to add about. Each batch is committed on its own, so a failure
    part-way costs the batches not yet asked and leaves every flag as it was.
    """
    store = CredibilityStore()
    cleared = 0
    for _ in range(VERIFY_BATCHES):
        async with sweep.database.session() as session:
            held = await store.oldest_retractions(session, before=started, limit=VERIFY_BATCH)
        if not held:
            break
        async with sweep.pacer.reserve(
            CROSSREF, timeout_seconds=sweep.timeout_seconds, background=True
        ) as decision:
            if not decision.allowed:
                logger.info(
                    "The retraction verification reached the vendor's own ceiling; "
                    "the next run continues with the oldest flags",
                    extra={"cleared_so_far": cleared},
                )
                break
            verdicts = await sweep.crossref.retraction_status(held, timeout=sweep.timeout_seconds)
        async with sweep.database.session() as session:
            cleared += await store.settle_retractions(
                session, held, verdicts, now=datetime.now(UTC)
            )
    return cleared


async def refresh_retractions(ctx: dict[str, Any]) -> int:
    """Ask Crossref what has been retracted and record it, then check the flags it holds
    against Crossref (§32.40).

    Returns how many DOIs were marked, which is what ARQ records as the job's result and what
    makes "the sweep ran and found nothing new" distinguishable from "the sweep ran" in the
    worker's own log. The flags the verification pass cleared are logged beside it.
    """
    sweep: RetractionSweep = ctx[CONTEXT_KNOWLEDGE]
    started = datetime.now(UTC)

    async with sweep.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            REFRESH_RETRACTIONS,
            datetime.now(UTC) + sweep.interval,
            reference=REFRESH_RETRACTIONS,
        )

    since = (datetime.now(UTC) - timedelta(days=LOOKBACK_DAYS)).date().isoformat()
    found: list[str] = []
    cursor: str | None = "*"
    for _ in range(BOOTSTRAP_PAGES):
        if cursor is None:
            break
        async with sweep.pacer.reserve(
            CROSSREF, timeout_seconds=sweep.timeout_seconds, background=True
        ) as decision:
            if not decision.allowed:
                # Stopping here is not a failure. The walk is convergent over runs by design
                # (`BOOTSTRAP_PAGES`), and the next sweep covers the same window because
                # `since` is derived from the clock rather than from where this run stopped.
                # Background is what keeps a sweep from taking the token a turn needs.
                logger.info(
                    "The retraction sweep reached the vendor's own ceiling; "
                    "the next run continues the same window",
                    extra={"retracted_so_far": len(found)},
                )
                break
            page, next_cursor = await sweep.crossref.retraction_page(
                cursor=cursor, since=since, timeout=sweep.timeout_seconds
            )
        found.extend(page)
        cursor = next_cursor

    marked = 0
    if found:
        async with sweep.database.session() as session:
            marked = await CredibilityStore().set_retracted(session, found, now=datetime.now(UTC))
    else:
        logger.info("Retraction sweep found nothing new", extra={"retracted_count": 0})

    cleared = await _verify_flags(sweep, started=started)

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
    async with database.session() as session:
        inserted = await DueWorkRepository(session).ensure_scheduled(
            REFRESH_RETRACTIONS,
            now,
            reference=REFRESH_RETRACTIONS,
        )
    if inserted:
        logger.info("System schedule created", extra={"due_work_kind": REFRESH_RETRACTIONS})


__all__ = [
    "BOOTSTRAP_PAGES",
    "CONTEXT_KNOWLEDGE",
    "LOOKBACK_DAYS",
    "REFRESH_RETRACTIONS",
    "VERIFY_BATCH",
    "VERIFY_BATCHES",
    "RetractionSweep",
    "ensure_knowledge_schedules",
    "refresh_retractions",
]
