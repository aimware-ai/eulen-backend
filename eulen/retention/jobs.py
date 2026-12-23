"""§17's background work: the streak roll, the weekly recap, and the schedules behind them.

**Three jobs, on two of §24.1's classes, because they have opposite shapes.**
`record_activity` and `record_card_review` are work measured in milliseconds that must not
block a response (§24.1's post-turn class). `generate_weekly_recaps` is a scheduled sweep that
makes one model call per eligible student (§24.4's scheduled class, dispatched from the
one due-work table §32.8 gives the system).

**Both are idempotent, as §24.3 requires.** The roll *counts* rather than increments
(§17.2's own reasoning is in `streak.py`), and a milestone notification is unique on the
streak and rung it is for; a recap is unique per `(user_id, week_start)`, and its
notification is recorded in the same transaction, so a retried sweep produces neither a
second recap nor a second notification for the same seven days.

**The recap sweep never selects a student with nothing to report.** §17.3: "If a week had
nothing genuinely worth reporting, no recap generates for it." That is implemented as the
eligibility query rather than as a check after the fact — a student with no activity in
the window is not selected, so there is no path on which the sweep spends a model call to
discover it has nothing to say.

**The sweep schedules its own successors before it does any work**, following
`security/jobs.py` and for the same reason: the dispatcher deletes a due-work row once it
has been enqueued, so a job that scheduled its next run at the end would lose the schedule
entirely on a failure that exhausted ARQ's retries. Its next page travels in the successor's
reference, as the usage rollup's cursor does (`analytics/jobs.py`).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

from sqlalchemy import distinct, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.models import Language, User
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat.models import ANSWERED, Generation
from eulen.data.engine import Database
from eulen.data.scheduling import DueWorkRepository, ensure_system_schedule
from eulen.inference.client import InferenceError, answer_of
from eulen.inference.metered import AdmissionDeadlineError, MeteredInference
from eulen.retention import recap as recaps
from eulen.retention import streak as streaks
from eulen.services.models import DailyActivity, NotificationCategory, Recap
from eulen.services.notifications import Notifier

logger = logging.getLogger(__name__)

GENERATE_WEEKLY_RECAPS: Final = "generate_weekly_recaps"
"""The sweep's job name: the same string in the ARQ registry, the `due_work.kind` column the
dispatcher enqueues by, and the `reference` that makes its recurring row unique."""

CONTEXT_RETENTION: Final = "retention"
"""Key under which the worker parks the collaborators these jobs need."""

RECAP_BATCH: Final = 200
"""Students one sweep generates recaps for.

A bound on one job's duration and on one burst of provider calls, not a cap on how many
recaps a week produces: a full batch schedules an immediate successor, so the sweep walks
the eligible population in bounded pieces instead of holding one job open across
thousands of model calls and a 900-second timeout (`eulen/worker.py`).
"""

FOLLOW_UP_DELAY: Final = timedelta(minutes=2)
"""How soon a full batch's successor becomes due.

Short, because the work is already late by definition — the week ended — and long enough
that the successor is dispatched by the next poll rather than racing the row that
scheduled it.
"""

RECAP_PASSES: Final = 3
"""How many times one week's sweep walks its population: the first pass and two retries.

**Delegated engineering, stated once.** No document fixes a retry policy for §17.3. A
later pass reaches only the students an earlier one did not serve — a phrasing call the
provider failed, a page whose worker was lost — because everybody served is dropped before
any model call, so a pass over a healthy week costs reads and nothing else. Bounded, because
a recap that fails three times costs that student their week's recap, which is §17.3's own
default, rather than a model call on every pass for the rest of the week.
"""

RETRY_PASS_DELAY: Final = timedelta(hours=6)
"""How long after a pass begins the next one does.

Long enough to outlast an ordinary provider outage and, at any population this sweep's
pages reach in a morning, the pass before it — a pass that overlaps one still running costs
a duplicated look, never a second recap (`recap.store`). Short enough that the last retry
still lands on the Monday the recap describes the week before.
"""

RECAP_PAGE_BUDGET: Final = timedelta(minutes=30)
"""The longest one page spends on its students before it hands the rest on.

**What bounds a page, rather than the job's timeout.** Each phrasing call waits for provider
capacity (§20.2), and under load that wait has no deadline by design (§20.1) — so a page of
`RECAP_BATCH` calls could outlast its job, and a job cut off by its timeout fails as a whole:
the students it had not reached waited for the next pass, and on the last pass lost their
week. A page instead stops starting work once its budget is spent, stops waiting for a call
not yet admitted at that moment (`PlatformWork.complete(admit_by=...)`; an admitted call
always finishes), and schedules a remainder page for exactly the students it did not finish
(`_SweepPage.until`). Thirty minutes is delegated engineering: far more than a healthy
page needs (one short call per student), and short enough that a remainder starts within the
same morning. `page_budget` shortens it for a worker whose job ceiling is lower.
"""

RECAP_HORIZON: Final = timedelta(days=14)
"""How long after a week begins its sweep may still hand work on.

A remainder page is scheduled whenever a page runs out of time, including one that could not
serve anybody because the provider stayed saturated for the whole budget — which is waiting,
not failing (§20.1). This is what ends that chain: once the next week's sweep has begun and
run its own passes, a recap for the week before it is no longer worth a model call.
"""


@dataclass(frozen=True, slots=True)
class RetentionJobs:
    """What §17's jobs need, built once per worker process."""

    database: Database
    notifier: Notifier
    metered: MeteredInference
    """§18.9 Group A's path to the provider. The recap's phrasing call has no triggering
    turn, so it runs through `MeteredInference.platform` — reaching §25.2's per-call stream
    with a `purpose` and no student, and moving no bucket."""

    cards: streaks.ReviewedCards
    """`workspace`'s count of cards reviewed (`workspace.cards.ReviewedCards`), for the streak."""

    page_budget: timedelta = RECAP_PAGE_BUDGET
    """How long one sweep page may spend before handing on (`RECAP_PAGE_BUDGET`). Set by the
    worker from its job ceiling (`page_budget`), so a page always hands on before its job is
    cut off."""


def page_budget(ceiling: timedelta) -> timedelta:
    """The page budget for a worker that cuts a recap job off at `ceiling`.

    `RECAP_PAGE_BUDGET`, or half the ceiling where that is shorter: the other half is the
    margin in which a page that ran out of time cancels its queued call and schedules its
    remainder, so the hand-on can never itself be what the timeout interrupts.
    """
    return min(RECAP_PAGE_BUDGET, ceiling / 2)


def _jobs(ctx: dict[str, Any]) -> RetentionJobs:
    jobs = ctx[CONTEXT_RETENTION]
    if not isinstance(jobs, RetentionJobs):  # pragma: no cover — wiring defect
        raise RuntimeError("The worker context carries no retention collaborators.")
    return jobs


# ------------------------------------------------------------------------- streak ---


async def record_activity(ctx: dict[str, Any], generation_id: str) -> str:
    """Roll the student's day forward after a turn was answered (§17.2).

    Keyed on the **generation** rather than on the message, because §17.2's definition is
    "a message sent and answered" and a generation is the only row that knows whether the
    second half happened. A generation that failed, was cancelled or is still streaming
    counts for nothing, and this job says so rather than rolling the day anyway.

    A milestone notification fires only where the streak *just* reached a rung today
    (§17.2's ladder is in `streak.py`), and **once for that streak and rung**: every answered
    turn that day runs this job, and so does every retry of each, and all of them find the
    streak at the rung. The occurrence — the run's first day and the rung — is what the
    notification is unique on, so the first records it and the rest find it recorded. There is
    no counterpart for a broken streak, and `NotificationCategory` contains no member that
    could express one.
    """
    jobs = _jobs(ctx)
    identifier = uuid.UUID(generation_id)

    async with jobs.database.session() as session:
        generation = await session.get(Generation, identifier)
        if generation is None:
            return "missing"
        if generation.status not in ANSWERED:
            return "not_qualifying"
        user = await session.get(User, generation.user_id)
        if user is None or user.deleted_at is not None:
            return "missing"
        timezone_name = user.timezone
        user_id = user.id
        at = generation.created_at

    async with jobs.database.session() as session:
        rolled = await streaks.record_turn(session, user_id, at=at, timezone_name=timezone_name)
        if rolled is None:  # pragma: no cover — the generation above is complete
            return "not_qualifying"
        streak = await streaks.current(session, user_id, at=at, timezone_name=timezone_name)
    return await _told(jobs, user_id, streak)


async def record_card_review(ctx: dict[str, Any], user_id: str, reviewed_at: str) -> str:
    """Roll the student's day forward after a card review was saved (§17.2, §32.135).

    Keyed on the student and the review's own instant, not on an attempt, because one saved review
    across several sets is one attempt per set. A retry, or a client repeating its request, counts
    the same day again and finds the same number. A milestone is told as `record_activity` tells it.
    """
    jobs = _jobs(ctx)
    at = datetime.fromisoformat(reviewed_at)
    async with jobs.database.session() as session:
        user = await session.get(User, uuid.UUID(user_id))
        if user is None or user.deleted_at is not None:
            return "missing"
        rolled = await streaks.record_reviews(
            session, user.id, jobs.cards, at=at, timezone_name=user.timezone
        )
        if rolled is None:
            return "not_qualifying"
        streak = await streaks.current(session, user.id, at=at, timezone_name=user.timezone)
        identifier = user.id
    return await _told(jobs, identifier, streak)


async def _told(jobs: RetentionJobs, user_id: uuid.UUID, streak: streaks.Streak) -> str:
    """Raise the milestone `streak` just reached, if any, once (`record_activity`)."""
    milestone = streaks.milestone_reached(streak)
    if milestone is None or streak.started_on is None:
        return "rolled"

    raised = await jobs.notifier.raise_for(
        user_id,
        category=NotificationCategory.STREAK_MILESTONE,
        payload={"days": milestone},
        at=datetime.now(UTC),
        occurrence=f"{streak.started_on.isoformat()}:{milestone}",
    )
    return "milestone" if raised is not None else "rolled"


# -------------------------------------------------------------------------- recap ---


@dataclass(frozen=True, slots=True)
class RecapPage:
    """One page of a week's sweep (§17.3): who in it still needs their recap, and where the
    next page starts."""

    candidates: tuple[uuid.UUID, ...]
    """The page's students who hold no recap for the week yet, in id order."""

    next_after: uuid.UUID | None
    """The cursor the next page starts after, or `None` where this page is the last."""


async def eligible_for_recap(
    session: AsyncSession,
    *,
    week_start: date,
    week_end: date,
    limit: int,
    after: uuid.UUID | None = None,
    until: uuid.UUID | None = None,
) -> RecapPage:
    """One page of the students who studied in the window, and which of them hold no recap
    for it yet (§17.3).

    Three conditions, and each one is a requirement rather than an optimisation:

    - **Activity in the window.** §17.3's "no recap generates for a week with nothing
      genuinely worth reporting", implemented where it costs nothing rather than after a
      model call has already been spent.
    - **No recap already stored.** What makes the sweep re-runnable.
    - **A tier that has recaps.** §10.2's matrix puts the weekly recap on Plus, Pro and Max;
      the tier is re-derived through `entitlements_for` at generation time rather than
      filtered on `subscriptions.tier` here, because a paused subscriber's row still says
      Max and only the resolver knows that means Idle today (§32.58).

    **The page is cut from the population, not from who is still waiting.** It is the
    `limit` active, undeleted students after `after` in id order, and only then are the ones
    already recapped dropped from it. Cut from the waiting students instead, a page would
    hold whoever had not been served yet — so a student the generator declines (a tier
    without recaps) or fails for would stay in the first page forever, and a full page of
    them would stop the sweep from ever reaching anybody else. Cut from the population, the
    next page always starts past this one, a retried page covers exactly the students it
    covered the first time, and a declined student costs one look per pass.

    `until` closes a remainder page (`_SweepPage.until`): the students after `after` up to and
    including `until`, which an earlier page reached but did not finish. It never continues
    past them — the page that cut it short had already scheduled the population's next page.
    """
    active = (
        select(distinct(DailyActivity.user_id))
        .where(DailyActivity.local_day >= week_start)
        .where(DailyActivity.local_day <= week_end)
        .scalar_subquery()
    )
    population = (
        select(Subscription.user_id)
        .join(User, User.id == Subscription.user_id)
        .where(User.deleted_at.is_(None))
        .where(Subscription.user_id.in_(active))
        .order_by(Subscription.user_id)
        # One more than the page: finding it is what tells this page the population
        # continues, so the walk ends with the last student rather than one page later.
        .limit(limit + 1)
    )
    if after is not None:
        population = population.where(Subscription.user_id > after)
    if until is not None:
        population = population.where(Subscription.user_id <= until)
    selected = list((await session.execute(population)).scalars().all())
    page = selected[:limit]
    if not page:
        return RecapPage(candidates=(), next_after=None)
    recapped = set(
        (
            await session.execute(
                select(Recap.user_id)
                .where(Recap.week_start == week_start)
                .where(Recap.user_id.in_(page))
            )
        )
        .scalars()
        .all()
    )
    return RecapPage(
        candidates=tuple(user_id for user_id in page if user_id not in recapped),
        next_after=page[-1] if len(selected) > limit else None,
    )


@dataclass(frozen=True, slots=True)
class _SweepPage:
    """Where one run of the sweep is in its week: which week, which pass, after whom."""

    week_start: date
    attempt: int
    """Which walk over the week's population this is, from 1 to `RECAP_PASSES`."""

    after: uuid.UUID | None

    until: uuid.UUID | None = None
    """The last student of a remainder page, or `None` for a page cut from the population.

    A page that ran out of time (`RECAP_PAGE_BUDGET`) hands on the students it did not finish
    as `(after, until]`; the population's next page was scheduled before it began."""

    def reference(self) -> str:
        """The due-work reference this page is scheduled under, and the only place it lives.

        Unique per week, pass, cursor and — for a remainder — its last student, so a retried
        run scheduling the same successor finds it already there (`ensure_scheduled`), and each
        page is its own job.
        """
        cursor = "" if self.after is None else str(self.after)
        week = self.week_start.isoformat()
        reference = f"{GENERATE_WEEKLY_RECAPS}:{week}:{self.attempt}:{cursor}"
        return reference if self.until is None else f"{reference}:{self.until}"


def _sweep_page(reference: str | None, now: datetime) -> _SweepPage:
    """The page a run walks: the one its reference names, or the first of this week's sweep.

    The recurring Monday row carries no cursor — its reference is the job's name — so it
    starts the week that has just ended. A reference this cannot read starts the same way
    rather than guessing: every page is idempotent, so a restart costs a repeated look, never
    a second recap.
    """
    first = _SweepPage(week_start=recaps.week_bounds(now.date())[0], attempt=1, after=None)
    prefix = f"{GENERATE_WEEKLY_RECAPS}:"
    if reference is None or not reference.startswith(prefix):
        return first
    parts = reference[len(prefix) :].split(":")
    if len(parts) not in (3, 4):
        return first
    week, attempt, cursor = parts[:3]
    try:
        return _SweepPage(
            week_start=date.fromisoformat(week),
            attempt=int(attempt),
            after=uuid.UUID(cursor) if cursor else None,
            until=uuid.UUID(parts[3]) if len(parts) == 4 else None,
        )
    except ValueError:
        return first


async def generate_weekly_recaps(
    ctx: dict[str, Any],
    _due_work_id: str | None = None,
    *,
    _due_work_reference: str | None = None,
) -> str:
    """§17.3's fixed weekly sweep, one page per run.

    **Everything that continues the sweep is scheduled before any work**, so a run that dies
    — on its last retry, or with its worker — loses nothing beyond itself: the weekly row
    always; the next page where this one is not the last, its cursor in its reference
    (`_SweepPage.reference`), because the dispatcher deletes a due row the moment it enqueues
    it; and, from a pass's first page, the next pass.

    **A later pass is the sweep's retry** (`RECAP_PASSES`). It walks the same population and
    finds the students an earlier pass did not serve — a phrasing call the provider failed, a
    page lost to a worker — while everybody served is dropped by `eligible_for_recap` before
    any model call. One student's failure is that student's: it is logged and the page goes
    on, and the next pass tries them again.

    **A page is bounded in time, not only in size** (`RECAP_PAGE_BUDGET`). Once its budget is
    spent it starts no one else, stops waiting for capacity for a call not yet admitted, and
    schedules a remainder page for the students it did not finish — so a saturated provider
    delays a page's students rather than dropping them, and no page runs into its job's
    timeout. Every recap is committed as it is made, so nothing finished is redone.

    A student whose facts turn out to be empty after all is skipped silently. That path is
    reachable only through a race (their activity row was written after the eligibility
    query and their turns were all deleted, say) and it costs nothing: `collect` returns
    `None` before any model call is made.
    """
    jobs = _jobs(ctx)
    now = datetime.now(UTC)
    page = _sweep_page(_due_work_reference, now)
    week_start = page.week_start
    week_end = week_start + timedelta(days=6)

    async with jobs.database.session() as session:
        schedules = DueWorkRepository(session)
        await schedules.ensure_scheduled(
            GENERATE_WEEKLY_RECAPS,
            _next_monday(now),
            reference=GENERATE_WEEKLY_RECAPS,
        )
        if page.after is None and page.until is None and page.attempt < RECAP_PASSES:
            await schedules.ensure_scheduled(
                GENERATE_WEEKLY_RECAPS,
                now + RETRY_PASS_DELAY,
                reference=replace(page, attempt=page.attempt + 1).reference(),
            )

    async with jobs.database.session() as session:
        found = await eligible_for_recap(
            session,
            week_start=week_start,
            week_end=week_end,
            limit=RECAP_BATCH,
            after=page.after,
            until=page.until,
        )
        if found.next_after is not None:
            await DueWorkRepository(session).ensure_scheduled(
                GENERATE_WEEKLY_RECAPS,
                now + FOLLOW_UP_DELAY,
                reference=replace(page, after=found.next_after).reference(),
            )

    clock = asyncio.get_running_loop()
    deadline = clock.time() + jobs.page_budget.total_seconds()
    generated = failed = 0
    # The last student this page is done with — served, declined or failed — so a remainder
    # starts after exactly them.
    finished = page.after
    handed_on = False
    for user_id in found.candidates:
        try:
            if clock.time() >= deadline:
                raise _PageOutOfTimeError
            if await _generate_one(
                jobs, user_id, week_start=week_start, week_end=week_end, now=now, deadline=deadline
            ):
                generated += 1
        except _PageOutOfTimeError:
            handed_on = await _hand_on(
                jobs, page, finished, found.candidates[-1], now=datetime.now(UTC)
            )
            break
        except Exception:
            failed += 1
            logger.warning(
                "A weekly recap failed; a later pass tries it again",
                exc_info=True,
                extra={"recap_week": week_start.isoformat(), "recap_pass": page.attempt},
            )
        finished = user_id

    logger.info(
        "Weekly recaps generated",
        extra={
            "recap_week": week_start.isoformat(),
            "recap_pass": page.attempt,
            "recaps_generated": generated,
            "recaps_failed": failed,
            "recap_page_handed_on": handed_on,
        },
    )
    return f"{generated}"


class _PageOutOfTimeError(Exception):
    """The page's budget ran out before a student's phrasing call was admitted.

    Raised in place of the admission wait's `TimeoutError`, so the page can tell its budget
    expiring from a timeout inside the provider client — the first hands the student on, the
    second is that student's failure.
    """


async def _hand_on(
    jobs: RetentionJobs,
    page: _SweepPage,
    finished: uuid.UUID | None,
    last: uuid.UUID,
    *,
    now: datetime,
) -> bool:
    """Schedule the students after `finished` up to `last` as a remainder page of the same pass.

    Returns whether it did. Not past `RECAP_HORIZON`: by then the next week's sweep has run its
    own passes, and this week's recaps are no longer worth a model call — the students left
    are logged as unserved rather than chased for ever.
    """
    began = datetime.combine(page.week_start, datetime.min.time(), tzinfo=UTC)
    if now >= began + RECAP_HORIZON:
        logger.warning(
            "A weekly recap page ran out of time past the week's horizon; the rest are unserved",
            extra={"recap_week": page.week_start.isoformat(), "recap_pass": page.attempt},
        )
        return False
    async with jobs.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            GENERATE_WEEKLY_RECAPS,
            now + FOLLOW_UP_DELAY,
            reference=replace(page, after=finished, until=last).reference(),
        )
    logger.info(
        "A weekly recap page ran out of time; the rest of it is handed on",
        extra={"recap_week": page.week_start.isoformat(), "recap_pass": page.attempt},
    )
    return True


async def _generate_one(
    jobs: RetentionJobs,
    user_id: uuid.UUID,
    *,
    week_start: date,
    week_end: date,
    now: datetime,
    deadline: float,
) -> bool:
    """One student's recap, or `False` where none was generated.

    `False` covers every honest reason not to produce one — the tier no longer has recaps,
    the week held nothing, the phrasing call failed, a recap already exists — and none of
    them is an error. §17.3's default is silence.

    **The recap and its notification are one transaction** (§32.56): a worker lost between
    the two would otherwise leave a recap nobody is told about, and the next pass would skip
    it as served. Delivery follows the commit.
    """
    async with jobs.database.session() as session:
        user = await session.get(User, user_id)
        if user is None or user.deleted_at is not None:
            return False
        if await recaps.stored(session, user_id, week_start=week_start):
            # Served meanwhile — by a pass running beside this one, say — so no model call.
            return False
        subscription = await resolve_subscription(session, user_id)
        entitlements = entitlements_for(subscription)
        if not entitlements.weekly_recap:
            return False

        # The summary is phrased in the account's language, and the week's courses are named in
        # it too, so the paragraph and the facts it was phrased from read alike (§22.1).
        language: Language = user.preferred_language
        facts = await recaps.collect(
            session,
            user_id,
            week_start=week_start,
            week_end=week_end,
            # §17.3: task results are Max only, because Plus and Pro have no agent tasks
            # to report on. Read from the resolver, never re-derived here.
            include_tasks=entitlements.agent_tasks,
            language=language,
        )
        session.expunge_all()

    if facts is None:
        return False

    summary = await _phrase(jobs, user_id, facts, language, deadline=deadline)
    if summary is None:
        return False

    async with jobs.database.session() as session:
        stored = await recaps.store(
            session, user_id, facts=facts, summary=summary, language=language
        )
        if stored is None:
            return False
        notice = await jobs.notifier.record_for(
            session,
            user_id,
            category=NotificationCategory.WEEKLY_RECAP,
            payload={"recap_id": str(stored.id), "week_start": facts.week_start.isoformat()},
        )
    if notice is not None:
        await jobs.notifier.deliver(notice, at=now)
    return True


async def _phrase(
    jobs: RetentionJobs,
    user_id: uuid.UUID,
    facts: recaps.Facts,
    language: Language,
    *,
    deadline: float,
) -> str | None:
    """The one model call §17.3 allows, as platform cost (§18.9 Group A).

    A provider failure costs this student's recap and nothing else — the sweep continues,
    and the week is retried on the next pass or simply not reported. §17.3 makes silence
    the default, so a failed phrasing call degrades to exactly the product's own default
    rather than to an error somebody has to handle.

    **Admission is bounded by the page's `deadline`** (the event loop's clock): the one step
    of a recap that can wait without limit, because admission queues rather than refuses
    (§20.1). Reaching it before the call is admitted raises `_PageOutOfTimeError`, and the page
    hands this student on; nothing was sent, so nothing was billed. A call already admitted is
    never cut off — it runs, is billed and recorded, and its recap is kept. No transaction is
    open here, so nothing half-written is left behind.
    """
    try:
        async with jobs.metered.platform(on_behalf_of=user_id) as work:
            completion = await work.complete(
                recaps.build_request(facts, language, jobs.metered.client.levels),
                admit_by=deadline,
            )
        phrased = answer_of(completion)
    except AdmissionDeadlineError:
        raise _PageOutOfTimeError from None
    except InferenceError:
        logger.warning("A weekly recap could not be phrased; none was stored", exc_info=True)
        return None
    return recaps.clean(phrased)


def _next_monday(now: datetime) -> datetime:
    """The next weekly run: 00:00 UTC on the coming Monday (§17.3).

    A fixed instant rather than "seven days from whenever this ran", so a sweep delayed by
    an outage does not permanently shift the cadence — §17.3 makes the recap "a fixed
    weekly cadence, not a rolling per-user timer", and a schedule that drifted by its own
    lateness would become exactly that.
    """
    days_ahead = 7 - now.weekday()
    monday = (now + timedelta(days=days_ahead)).date()
    return datetime.combine(monday, datetime.min.time(), tzinfo=UTC)


async def ensure_retention_schedules(database: Database, now: datetime) -> None:
    """Make sure §17.3's weekly sweep has a pending row (§24.4).

    Called by the dispatcher at startup, like every other recurring schedule. Due at the
    next Monday rather than immediately: a fresh deployment has no week of history to
    summarise, and running the sweep at boot would only walk an empty eligibility query.
    """
    await ensure_system_schedule(database, GENERATE_WEEKLY_RECAPS, _next_monday(now))


__all__ = [
    "CONTEXT_RETENTION",
    "FOLLOW_UP_DELAY",
    "GENERATE_WEEKLY_RECAPS",
    "RECAP_BATCH",
    "RECAP_HORIZON",
    "RECAP_PAGE_BUDGET",
    "RECAP_PASSES",
    "RETRY_PASS_DELAY",
    "RecapPage",
    "RetentionJobs",
    "eligible_for_recap",
    "ensure_retention_schedules",
    "generate_weekly_recaps",
    "page_budget",
    "record_activity",
    "record_card_review",
]
