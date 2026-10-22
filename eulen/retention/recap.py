"""§17.3's weekly study recap: everything in it actually happened, or it does not exist.

**Silence is the default; a result is the exception.** §17.3: "If a week had nothing
genuinely worth reporting, no recap generates for it. The generator returns `None` and no
notification fires — there is no hollow 'quiet week!' path in the code." `collect` below
returns `None` for such a week and nothing downstream can turn that into a row, which is
the mechanism rather than a promise.

**A fixed weekly cadence, not a rolling per-user timer** (§17.3). One scheduled job, one
window — the seven days prior — for everybody. Rolling per-user windows would make "your
week" mean a different seven days per student and would make the recap impossible to
reason about against the roll it is derived from.

**Every item is something that actually happened**, and the two halves are kept apart on
purpose. `Facts` is measured from rows: the streak, the days studied, the threads real
activity touched, what a monitoring task actually surfaced. `summary` is one model call
that *phrases* those facts and may introduce none of its own — which is checkable after
the fact precisely because both are stored (§17.3, and the never-fabricate line the whole
of §17 turns on).

**The full recap is the student's first, complete** (§17.3). There is no teaser, no
partial row, and no share requirement anywhere in this module. A share card is rendered
from the same content the student already has.

**Its model call has no triggering turn, so it is platform cost** — §18.9 Group A. It
runs through `MeteredInference.platform`, reaching §25.2's per-call stream with a
`purpose` and no student, and moving no bucket.

**Tier-gated to Mach and Escape** (§17.3, §10.2's matrix), and the monitoring half to
Escape alone — because Mach has no agent tasks to report on, so a "what your tasks found"
section for a Mach student would be a heading with nothing honest under it.

## Model Experience

**Model-visible text:** One trailing user message per generated recap, carrying the
already-measured facts as a compact list (days studied, streak length, up to
`MAX_TOPICS` thread titles, up to `MAX_TASK_RESULTS` surfaced monitoring results) plus a
fixed instruction to phrase them in the student's language without adding anything. No
system prompt, no history, no retrieved passages, and no message content — a thread's
*title* is the topic signal, never the conversation.

**Token effect:** Bounded by construction and small: the instruction is a fixed ~120
tokens and the facts are capped at `MAX_TOPICS` titles and `MAX_TASK_RESULTS` results, so
a recap request is a few hundred input tokens regardless of how heavy the student's week
was. One call per eligible student per week, and only in weeks with something to report —
§18.9 Group A's own "and only in weeks with something real to report".

**KV cache effect:** None to preserve and none destroyed. The request shares no prefix
with a conversation — it is a standalone call on a scheduled job with no thread behind it
— so there is no prefix-cache reuse to invalidate and no ordering rule to honour. §9.4's
append-never-prepend rule is about auxiliary calls that replay a conversation; this one
replays nothing.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.ledger import Purpose
from eulen.accounts.models import Language, ReasoningTemperature
from eulen.agent.models import ScheduledTask, TaskRun, TaskRunStatus
from eulen.chat.models import Message, Thread
from eulen.inference.client import InferenceRequest
from eulen.inference.reasoning import effort_for
from eulen.inference.wire import Message as WireMessage
from eulen.retention.models import Recap
from eulen.retention.streak import active_days, as_of, milestones_reached

logger = logging.getLogger(__name__)

MAX_TOPICS: Final = 6
"""Thread titles carried into the recap.

A bound on the model-visible payload and on what a student is shown. Six is enough to
recognise a week and few enough that the list reads as a summary rather than as a log —
and a student with thirty threads in a week does not want the thirty back.
"""

MAX_TASK_RESULTS: Final = 5
"""Surfaced monitoring results carried into the recap (Escape only)."""

RECAP_TEMPERATURE: Final = ReasoningTemperature.LOW
"""The rung §17.3's phrasing call runs at. See `build_request` for why it is fixed."""

MAX_SUMMARY_CHARACTERS: Final = 1_200
"""Ceiling on the phrased paragraph.

A recap is one paragraph a student reads on a dashboard card. The bound is enforced on the
model's output rather than requested in the prompt, because an instruction is a request
and a slice is a guarantee.
"""


def week_bounds(reference: date) -> tuple[date, date]:
    """The seven days prior to the week `reference` falls in (§17.3).

    Returns the Monday and Sunday of the *previous* week. §17.3 generates "once a week, at
    the start of the week, summarizing the seven days prior", so a job running on Monday
    reports the week that just ended rather than the one that just started — a recap of a
    week still in progress would be a recap that is wrong by Wednesday.
    """
    this_monday = reference - timedelta(days=reference.weekday())
    start = this_monday - timedelta(days=7)
    return start, start + timedelta(days=6)


@dataclass(frozen=True, slots=True)
class Facts:
    """What measurably happened in one student's week (§17.3).

    Every field is read from a row. Nothing here is inferred, rounded up, or filled in
    where the data is absent — an empty tuple means the week held none of that thing, and
    the phrasing step is given the empty tuple rather than a placeholder.
    """

    week_start: date
    week_end: date
    days_studied: int
    turns: int
    streak_days: int
    """The streak as it stood at the close of `week_end`, the student's own last day of the
    week (§17.2): zero unless that day was studied, since by its close a run it did not extend
    is broken.

    Not as it stands when the sweep runs: the recap is about the seven days it names, and a
    turn on the Monday it is generated is next week's — counting it would report a streak the
    week never had.
    """

    topics: tuple[str, ...]
    """Titles of threads real activity touched, capped at `MAX_TOPICS`.

    Titles rather than message content: §17.3 asks for "which courses/topics real thread
    activity touched", and a thread's title is exactly that signal already computed
    (§18.3's titler). Sending message text to a phrasing call would put a student's
    conversation in front of the model for a summary that does not need it.
    """

    task_results: tuple[str, ...]
    """What recurring-monitoring tasks surfaced, Escape only (§17.3, §14.3).

    Only runs that actually surfaced something. A monitoring run that found nothing is
    not a result, and a degraded run is reported through its own notification (§14.3)
    rather than dressed up as a weekly finding.
    """

    milestones: tuple[int, ...]
    """Streak milestones reached on a day of the week (§17.2), in order. Real, or absent."""

    def as_json(self) -> dict[str, Any]:
        """The stored `facts` column — what the summary must be checkable against."""
        return {
            "week_start": self.week_start.isoformat(),
            "week_end": self.week_end.isoformat(),
            "days_studied": self.days_studied,
            "turns": self.turns,
            "streak_days": self.streak_days,
            "topics": list(self.topics),
            "task_results": list(self.task_results),
            "milestones": list(self.milestones),
        }


async def collect(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    week_start: date,
    week_end: date,
    include_tasks: bool,
) -> Facts | None:
    """Measure one student's week, or return `None` where there is nothing to report.

    **Everything is measured as of `week_end`** — the student's own last day of the week,
    since the roll stores their local days (§17.2). The streak is the one they held at its
    close and the milestones are the ones reached on a day of the week (`streak.as_of`,
    `streak.milestones_reached`); nothing they did afterwards is read, so a sweep that runs on
    Monday, or is retried on Tuesday, reports the same week.

    **`None` is the ordinary outcome for an inactive week and is not a failure.** The
    threshold is one qualifying day: a student who studied at all has a week worth
    describing, and a student who did not has nothing that could be said about it without
    inventing something (§17.3).

    `include_tasks` is §17.3's Escape-only clause, resolved by the caller from the tier
    rather than re-derived here — entitlement lives in `accounts/entitlements.py` and a
    second copy of a tier rule is a second answer to it.
    """
    days = await active_days(session, user_id, since=week_start, until=week_end)
    if not days:
        return None

    topics = await _topics(session, user_id, week_start=week_start, week_end=week_end)
    results = (
        await _task_results(session, user_id, week_start=week_start, week_end=week_end)
        if include_tasks
        else ()
    )
    # `as_of` keeps a run that ended the day before alive, because a day in progress may
    # still extend it. `week_end` is over by the time a recap is made, so a run it did not
    # extend was broken by its close — what `streak.current` says on the Monday after.
    closing = await as_of(session, user_id, day=week_end)
    return Facts(
        week_start=week_start,
        week_end=week_end,
        days_studied=len(days),
        turns=sum(day.turns for day in days),
        streak_days=closing.days if closing.active_today else 0,
        topics=topics,
        task_results=results,
        milestones=await milestones_reached(session, user_id, since=week_start, until=week_end),
    )


async def _topics(
    session: AsyncSession, user_id: uuid.UUID, *, week_start: date, week_end: date
) -> tuple[str, ...]:
    """Titles of the threads this week's activity touched (§17.3).

    **The student's own activity, wherever it happened**: every thread they wrote in this
    week, including a group's shared thread someone else started (§16.5.1) — a week spent
    studying with a group is a week of study. What others wrote in a thread of theirs is
    not the student's activity, so it does not put a thread in their recap on its own.

    Soft-deleted messages are excluded, for the reason §4.6 excludes them from context
    assembly: a message a student deleted is one Eulen does not bring back, and a recap
    naming a thread only through a deleted turn would do exactly that.
    """
    since, until = _window(week_start, week_end)
    rows = await session.execute(
        select(Thread.title)
        .join(Message, Message.thread_id == Thread.id)
        .where(func.coalesce(Message.author_user_id, Thread.user_id) == user_id)
        .where(Thread.title.is_not(None))
        .where(Message.deleted_at.is_(None))
        .where(Message.created_at >= since)
        .where(Message.created_at < until)
        .group_by(Thread.id, Thread.title)
        .order_by(Thread.title)
        .limit(MAX_TOPICS)
    )
    return tuple(title for title in rows.scalars().all() if title)


async def _task_results(
    session: AsyncSession, user_id: uuid.UUID, *, week_start: date, week_end: date
) -> tuple[str, ...]:
    """What this student's monitoring tasks actually surfaced (§17.3, §14.3).

    Named by the task's own instruction, truncated: a `scheduled_tasks` row carries an
    instruction rather than a title (§14.2), and the student's own words for what they
    asked Eulen to watch are the most recognisable label available. Truncation bounds the
    model-visible payload this module's `## Model Experience` block declares.
    """
    since, until = _window(week_start, week_end)
    rows = await session.execute(
        select(ScheduledTask.instruction)
        .join(TaskRun, TaskRun.task_id == ScheduledTask.id)
        .where(ScheduledTask.user_id == user_id)
        .where(TaskRun.status == TaskRunStatus.SUCCEEDED)
        .where(TaskRun.surfaced.is_(True))
        .where(TaskRun.finished_at >= since)
        .where(TaskRun.finished_at < until)
        .group_by(ScheduledTask.id, ScheduledTask.instruction)
        .order_by(ScheduledTask.instruction)
        .limit(MAX_TASK_RESULTS)
    )
    return tuple(label(instruction) for instruction in rows.scalars().all())


MAX_LABEL_CHARACTERS: Final = 120
"""How much of a task's instruction names it in a recap or a notification."""


def label(instruction: str) -> str:
    """One task's instruction, collapsed and bounded.

    Public because the Dashboard's deadline and monitoring cards name a task the same
    way (§17.1) — one truncation rule, so a task does not read differently on a card than
    it does in the recap that mentions it.
    """
    text = " ".join(instruction.split())
    return text if len(text) <= MAX_LABEL_CHARACTERS else text[: MAX_LABEL_CHARACTERS - 1] + "…"


def _window(week_start: date, week_end: date) -> tuple[datetime, datetime]:
    """The week as a half-open UTC instant range.

    **Deliberately UTC here, although the roll's days are local** (§17.2). The roll answers
    "which of the student's days had activity" and is computed in their timezone; these two
    queries filter *rows* by their `created_at`, which is an instant. Converting the window
    per student would shift a Sunday-evening message into or out of the week depending on
    where they were sitting, without changing which local day it counted for — a
    difference no reader could reconcile against the roll.
    """
    return (
        datetime.combine(week_start, time.min, tzinfo=UTC),
        datetime.combine(week_end + timedelta(days=1), time.min, tzinfo=UTC),
    )


INSTRUCTION_EN: Final = (
    "Write one short paragraph summarising this student's week, in English. "
    "Use only the facts listed below. Do not add, estimate, or embellish anything, "
    "and do not congratulate or encourage. Second person, plain, no exclamation marks."
)
INSTRUCTION_AR: Final = (
    "اكتب فقرة قصيرة واحدة تلخّص أسبوع هذا الطالب، بالعربية الفصحى. "
    "استخدم الحقائق المذكورة أدناه فقط. لا تُضِف ولا تُقدّر ولا تُبالغ في شيء، "
    "ولا تُهنّئ ولا تُشجّع. بصيغة المخاطب، بأسلوب بسيط، ودون علامات تعجب."
)
"""The phrasing instruction, in both languages (§22.1).

**"Use only the facts listed below" is the load-bearing clause**, and it is why the facts
are also stored: an instruction is a request, so the durable check on whether the summary
invented anything is that `facts` sits beside it in the same row.

"Do not congratulate or encourage" is the same rule §17.2 applies to the streak, arriving
in the one place where a model could otherwise supply enthusiasm nobody asked for.
"""


def request_messages(facts: Facts, language: Language) -> tuple[WireMessage, ...]:
    """The one message the phrasing call sends (§9.4's append rule, trivially).

    A single user-role message carrying the instruction and the facts. No system prompt:
    this call replays no conversation, so there is no shared prefix to preserve and
    nothing a system message would buy except tokens.
    """
    instruction = INSTRUCTION_AR if language is Language.AR else INSTRUCTION_EN
    lines = [
        instruction,
        "",
        f"Days studied: {facts.days_studied} of 7",
        f"Messages exchanged: {facts.turns}",
        f"Current streak: {facts.streak_days} days",
    ]
    if facts.topics:
        lines.append("Topics: " + "; ".join(facts.topics))
    if facts.task_results:
        lines.append("Task findings: " + "; ".join(facts.task_results))
    if facts.milestones:
        lines.append("Milestones reached: " + ", ".join(str(rung) for rung in facts.milestones))
    return (WireMessage.user("\n".join(lines)),)


def build_request(facts: Facts, language: Language) -> InferenceRequest:
    """The phrasing call (§17.3, §18.9 Group A).

    `purpose = agent_task`, and the choice is forced rather than convenient. §9.4's enum is
    **closed** and none of its members names a recap; §17.3 itself says "generation
    is a scheduled job (§14.2)", which is what `agent_task` classifies. The recap stays
    independently summable despite sharing the member, because §18.9's register separates
    it on the other axis: a recap call has no student, and every real agent task does —
    `purpose = 'agent_task' AND user_id IS NULL` is the recap and nothing else.

    **The reasoning rung is fixed at Low and is deliberately not the student's dial**
    (§9.5). §9.5 makes the dial a per-user default for *their* turns; this call has no turn
    and no student paying for it — §18.9 Group A makes it Aimware's own cost — so honouring
    a High setting here would let a preference about answer quality spend platform money on
    a paragraph that phrases numbers it was handed. Low is the honest rung for work that
    does not reason.
    """
    return InferenceRequest(
        messages=request_messages(facts, language),
        purpose=Purpose.AGENT_TASK,
        effort=effort_for(Purpose.AGENT_TASK, RECAP_TEMPERATURE),
    )


def clean(summary: str) -> str | None:
    """The phrased paragraph, bounded — or `None` where the model produced nothing usable.

    `None` means no recap, not an empty one. A row with a blank summary would be the
    hollow "quiet week" §17.3 forbids, arriving through a provider hiccup instead of
    through a design decision.
    """
    text = " ".join(summary.split())
    if not text:
        return None
    return text[:MAX_SUMMARY_CHARACTERS]


async def stored(session: AsyncSession, user_id: uuid.UUID, *, week_start: date) -> bool:
    """Whether this student already holds their recap for the week starting `week_start`."""
    found = await session.scalar(
        select(Recap.id).where(Recap.user_id == user_id).where(Recap.week_start == week_start)
    )
    return found is not None


async def store(
    session: AsyncSession, user_id: uuid.UUID, *, facts: Facts, summary: str
) -> Recap | None:
    """Write the recap. Returns `None` where one already exists for that week.

    Idempotent per `(user_id, week_start)` under §24.3's at-least-once execution: a
    retried job finds the row and declines rather than producing a second recap and a
    second notification for the same seven days. **One statement, an insert that does
    nothing on the unique pair**, so two sweeps writing the same student's week at once
    produce one row and one `None` rather than a unique violation: the second waits for the
    first and then finds it.
    """
    statement = (
        pg_insert(Recap)
        .values(
            id=uuid.uuid4(),
            user_id=user_id,
            week_start=facts.week_start,
            facts=facts.as_json(),
            summary=summary,
        )
        .on_conflict_do_nothing(index_elements=["user_id", "week_start"])
        .returning(Recap)
    )
    recap: Recap | None = (await session.execute(statement)).scalars().first()
    await session.flush()
    return recap


async def latest(session: AsyncSession, user_id: uuid.UUID) -> Recap | None:
    """The most recent recap, for the Dashboard widget (§17.1).

    `None` where the student has never had a reportable week, which the Dashboard renders
    as the widget being absent rather than as an empty recap — the same distinction §17.1
    draws for Idle's dashboard as a whole.
    """
    found = await session.execute(
        select(Recap).where(Recap.user_id == user_id).order_by(Recap.week_start.desc()).limit(1)
    )
    return found.scalars().first()


async def listing(session: AsyncSession, user_id: uuid.UUID, *, limit: int = 12) -> Sequence[Recap]:
    """A student's recaps, newest first."""
    found = await session.execute(
        select(Recap).where(Recap.user_id == user_id).order_by(Recap.week_start.desc()).limit(limit)
    )
    return found.scalars().all()


__all__ = [
    "INSTRUCTION_AR",
    "INSTRUCTION_EN",
    "MAX_LABEL_CHARACTERS",
    "MAX_SUMMARY_CHARACTERS",
    "MAX_TASK_RESULTS",
    "MAX_TOPICS",
    "Facts",
    "build_request",
    "clean",
    "collect",
    "label",
    "latest",
    "listing",
    "request_messages",
    "store",
    "stored",
    "week_bounds",
]
