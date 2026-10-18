"""§17's background work: the streak roll, the weekly recap, and the schedules behind them.

**Two jobs, on two of §24.1's classes, because they have opposite shapes.**
`record_activity` is post-turn work measured in milliseconds that must not block a
response (§24.1's post-turn class). `generate_weekly_recaps` is a scheduled sweep that
makes one model call per eligible student (§24.4's scheduled class, dispatched from the
one due-work table §32.8 gives the system).

**Both are idempotent, as §24.3 requires.** The roll *counts* rather than increments
(§17.2's own reasoning is in `streak.py`), and a recap is unique per
`(user_id, week_start)` so a retried sweep produces neither a second recap nor a second
notification for the same seven days.

**The recap sweep never selects a student with nothing to report.** §17.3: "If a week had
nothing genuinely worth reporting, no recap generates for it." That is implemented as the
eligibility query rather than as a check after the fact — a student with no activity in
the window is not selected, so there is no path on which the sweep spends a model call to
discover it has nothing to say.

**The sweep schedules its own successor before it does any work**, following
`security/jobs.py` and for the same reason: the dispatcher deletes a due-work row once it
has been enqueued, so a job that scheduled its next run at the end would lose the schedule
entirely on a failure that exhausted ARQ's retries.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

from sqlalchemy import distinct, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.models import Language, User
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat.models import ANSWERED, Generation
from eulen.data.engine import Database
from eulen.data.scheduling import DueWorkRepository
from eulen.inference.client import InferenceError, answer_of
from eulen.inference.metered import MeteredInference
from eulen.retention import recap as recaps
from eulen.retention import streak as streaks
from eulen.retention.models import DailyActivity, NotificationCategory, Recap
from eulen.retention.notifications import Notifier

logger = logging.getLogger(__name__)

RECORD_ACTIVITY: Final = "record_activity"
GENERATE_WEEKLY_RECAPS: Final = "generate_weekly_recaps"
"""The two job names, each the same string in the ARQ registry, the `due_work.kind`
column the dispatcher enqueues by, and — for the sweep — the `reference` that makes its
recurring row unique."""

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

WEEKLY_INTERVAL: Final = timedelta(days=7)
"""§17.3's fixed cadence: once a week, summarising the seven days prior."""


@dataclass(frozen=True, slots=True)
class RetentionJobs:
    """What §17's jobs need, built once per worker process."""

    database: Database
    notifier: Notifier
    metered: MeteredInference
    """§18.9 Group A's path to the provider. The recap's phrasing call has no triggering
    turn, so it runs through `MeteredInference.platform` — reaching §25.2's per-call stream
    with a `purpose` and no student, and moving no bucket."""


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
    (§17.2's ladder is in `streak.py`). There is no counterpart for a broken streak, and
    `NotificationCategory` contains no member that could express one.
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

    milestone = streaks.milestone_reached(streak)
    if milestone is None:
        return "rolled"

    await jobs.notifier.raise_for(
        user_id,
        category=NotificationCategory.STREAK_MILESTONE,
        payload={"days": milestone},
        at=datetime.now(UTC),
    )
    return "milestone"


# -------------------------------------------------------------------------- recap ---


async def eligible_for_recap(
    session: AsyncSession, *, week_start: date, week_end: date, limit: int
) -> list[uuid.UUID]:
    """Students who studied in the window and have no recap for it yet (§17.3).

    Three conditions, and each one is a requirement rather than an optimisation:

    - **Activity in the window.** §17.3's "no recap generates for a week with nothing
      genuinely worth reporting", implemented where it costs nothing rather than after a
      model call has already been spent.
    - **No recap already stored.** What makes the sweep re-runnable, and what stops a full
      batch's successor from regenerating the batch before it.
    - **A tier that has recaps.** §10.2's matrix puts the weekly recap on Mach and Escape;
      the tier is re-derived through `entitlements_for` at generation time rather than
      filtered on `subscriptions.tier` here, because a paused subscriber's row still says
      Escape and only the resolver knows that means Idle today (§32.58).
    """
    active = (
        select(distinct(DailyActivity.user_id))
        .where(DailyActivity.local_day >= week_start)
        .where(DailyActivity.local_day <= week_end)
        .scalar_subquery()
    )
    already = (
        select(Recap.id)
        .where(Recap.user_id == Subscription.user_id)
        .where(Recap.week_start == week_start)
        .correlate(Subscription)
    )
    rows = await session.execute(
        select(Subscription.user_id)
        .where(Subscription.user_id.in_(active))
        .where(~exists(already))
        .order_by(Subscription.user_id)
        .limit(limit)
    )
    return list(rows.scalars().all())


async def generate_weekly_recaps(ctx: dict[str, Any]) -> str:
    """§17.3's fixed weekly sweep.

    Schedules its own successor first — the weekly one always, and an immediate follow-up
    where this batch filled up — then generates one recap per eligible student.

    A student whose facts turn out to be empty after all is skipped silently. That path is
    reachable only through a race (their activity row was written after the eligibility
    query and their turns were all deleted, say) and it costs nothing: `collect` returns
    `None` before any model call is made.
    """
    jobs = _jobs(ctx)
    now = datetime.now(UTC)
    week_start, week_end = recaps.week_bounds(now.date())

    async with jobs.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            GENERATE_WEEKLY_RECAPS,
            _next_monday(now),
            reference=GENERATE_WEEKLY_RECAPS,
        )

    async with jobs.database.session() as session:
        candidates = await eligible_for_recap(
            session, week_start=week_start, week_end=week_end, limit=RECAP_BATCH
        )

    generated = 0
    for user_id in candidates:
        if await _generate_one(jobs, user_id, week_start=week_start, week_end=week_end, now=now):
            generated += 1

    if len(candidates) == RECAP_BATCH:
        async with jobs.database.session() as session:
            await DueWorkRepository(session).ensure_scheduled(
                GENERATE_WEEKLY_RECAPS,
                now + FOLLOW_UP_DELAY,
                reference=f"{GENERATE_WEEKLY_RECAPS}:{week_start.isoformat()}",
            )

    logger.info(
        "Weekly recaps generated",
        extra={"recap_week": week_start.isoformat(), "recaps_generated": generated},
    )
    return f"{generated}"


async def _generate_one(
    jobs: RetentionJobs,
    user_id: uuid.UUID,
    *,
    week_start: date,
    week_end: date,
    now: datetime,
) -> bool:
    """One student's recap, or `False` where none was generated.

    `False` covers every honest reason not to produce one — the tier no longer has recaps,
    the week held nothing, the phrasing call failed, a recap already exists — and none of
    them is an error. §17.3's default is silence.
    """
    async with jobs.database.session() as session:
        user = await session.get(User, user_id)
        if user is None or user.deleted_at is not None:
            return False
        subscription = await resolve_subscription(session, user_id)
        entitlements = entitlements_for(subscription)
        if not entitlements.weekly_recap:
            return False

        streak = await streaks.current(session, user_id, at=now, timezone_name=user.timezone)
        facts = await recaps.collect(
            session,
            user_id,
            week_start=week_start,
            week_end=week_end,
            streak=streak,
            # §17.3: monitoring results are Escape only, because Mach has no agent tasks
            # to report on. Read from the resolver, never re-derived here.
            include_tasks=entitlements.agent_tasks,
        )
        language: Language = user.preferred_language
        session.expunge_all()

    if facts is None:
        return False

    summary = await _phrase(jobs, facts, language)
    if summary is None:
        return False

    async with jobs.database.session() as session:
        stored = await recaps.store(session, user_id, facts=facts, summary=summary)
    if stored is None:
        return False

    await jobs.notifier.raise_for(
        user_id,
        category=NotificationCategory.WEEKLY_RECAP,
        payload={"recap_id": str(stored.id), "week_start": facts.week_start.isoformat()},
        at=now,
    )
    return True


async def _phrase(jobs: RetentionJobs, facts: recaps.Facts, language: Language) -> str | None:
    """The one model call §17.3 allows, as platform cost (§18.9 Group A).

    A provider failure costs this student's recap and nothing else — the sweep continues,
    and the week is retried on the follow-up or simply not reported. §17.3 makes silence
    the default, so a failed phrasing call degrades to exactly the product's own default
    rather than to an error somebody has to handle.
    """
    try:
        async with jobs.metered.platform() as work:
            completion = await work.complete(recaps.build_request(facts, language))
        phrased = answer_of(completion)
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
    async with database.session() as session:
        inserted = await DueWorkRepository(session).ensure_scheduled(
            GENERATE_WEEKLY_RECAPS,
            _next_monday(now),
            reference=GENERATE_WEEKLY_RECAPS,
        )
    if inserted:
        logger.info("System schedule created", extra={"due_work_kind": GENERATE_WEEKLY_RECAPS})


__all__ = [
    "CONTEXT_RETENTION",
    "FOLLOW_UP_DELAY",
    "GENERATE_WEEKLY_RECAPS",
    "RECAP_BATCH",
    "RECORD_ACTIVITY",
    "RetentionJobs",
    "eligible_for_recap",
    "ensure_retention_schedules",
    "generate_weekly_recaps",
    "record_activity",
]
