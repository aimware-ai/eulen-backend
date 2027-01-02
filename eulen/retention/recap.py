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
activity touched, what an agent task actually surfaced. `summary` is one model call
that *phrases* those facts and may introduce none of its own — which is checkable after
the fact precisely because both are stored (§17.3, and the never-fabricate line the whole
of §17 turns on).

**The full recap is the student's first, complete** (§17.3). There is no teaser, no
partial row, and no share requirement anywhere in this module. A share card is rendered
from the same content the student already has.

**Its model call has no triggering turn, so it is platform cost** — §18.9 Group A. It
runs through `MeteredInference.platform`, reaching §25.2's per-call stream with a
`purpose` and no student, and moving no bucket.

**Tier-gated to Plus, Pro and Max** (§17.3, §10.2's matrix), and the agent-task half to
Max alone — because Plus has no agent tasks to report on, so a "what your tasks found"
section for a Plus student would be a heading with nothing honest under it.

## Model Experience

**Model-visible text:** One trailing user message per generated recap, carrying the
already-measured facts as a compact list (days studied; messages exchanged, study cards
reviewed and pages read, each where there were any; streak length, up to
`MAX_COURSES` course names, up to `MAX_TOPICS` thread titles, up to `MAX_TASK_RESULTS`
surfaced task results) plus a
fixed instruction to phrase them in the student's language without adding anything. No
system prompt, no history, no retrieved passages, and no message content — a thread's
*title* is the topic signal, never the conversation.

**Token effect:** Bounded by construction and small: the instruction is a fixed ~120
tokens and the facts are capped at `MAX_COURSES` course names, `MAX_TOPICS` titles and
`MAX_TASK_RESULTS` results, so
a recap request is a few hundred input tokens regardless of how heavy the student's week
was. One call per eligible student per week, and only in weeks with something to report —
§18.9 Group A's own "and only in weeks with something real to report". Where the paragraph
holds Chinese characters the facts do not, at most four short calls write those passages again
before it is stored, platform cost like the phrasing (`chat.script_guard`, §32.154).

**KV cache effect:** None to preserve and none destroyed. The request shares no prefix
with a conversation — it is a standalone call on a scheduled job with no thread behind it
— so there is no prefix-cache reuse to invalidate and no ordering rule to honour. §9.4's
append-never-prepend rule is about auxiliary calls that replay a conversation; this one
replays nothing.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.ledger import Purpose
from eulen.accounts.models import Course, Language
from eulen.chat import service as chat_service
from eulen.chat.agent_reads import agent_reads
from eulen.chat.models import Message, Thread
from eulen.inference.client import InferenceRequest
from eulen.inference.reasoning import ReasoningLevels, effort_for
from eulen.inference.wire import Message as WireMessage
from eulen.retention.streak import active_days, as_of, milestones_reached
from eulen.services import pagination
from eulen.services.labels import label
from eulen.services.models import Recap

logger = logging.getLogger(__name__)

MAX_TOPICS: Final = 6
"""Thread titles carried into the recap.

A bound on the model-visible payload and on what a student is shown. Six is enough to
recognise a week and few enough that the list reads as a summary rather than as a log —
and a student with thirty threads in a week does not want the thirty back.
"""

MAX_TASK_RESULTS: Final = 5
"""Surfaced task results, of any task kind, carried into the recap (Max only; D18)."""

MAX_COURSES: Final = 6
"""Course names carried into the recap — `MAX_TOPICS`' bound, for `MAX_TOPICS`' reason: a student
takes a handful of courses a term, and a list longer than that reads as a log."""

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
    """What the student's agent tasks surfaced, of every task kind, Max only (§17.3; founder
    decision D18, 2026-12-10).

    Only runs that actually surfaced something. A monitoring run that found nothing is
    not a result, and a degraded run is reported through its own notification (§14.3)
    rather than dressed up as a weekly finding.
    """

    milestones: tuple[int, ...]
    """Streak milestones reached on a day of the week (§17.2), in order. Real, or absent."""

    courses: tuple[str, ...] = ()
    """The catalogue courses the week's conversations were filed under, by the catalogue's own
    names, in the recap's language (founder instruction, 2026-12-22), capped at `MAX_COURSES`.

    §17.3 asks for "which courses/topics real thread activity touched", and a conversation's
    title is only a topic: the course a student filed it under (`threads.course_id`, §32.127) is
    the course itself, named as the university names it rather than as the titler phrased the
    first message. Read by `_topics`' rule — the student's own surviving messages of the week —
    so a course is named only where they studied in it. Defaulted, so a week before courses
    existed, or one spent outside them, carries none and is phrased exactly as before."""

    cards_reviewed: int = 0
    """Cards answered in the week's saved reviews (§16.3), from the same roll as `turns`. A week
    can be studied on cards alone (§17.2), and then this is what there is to say of it."""

    pages_read: int = 0
    """Pages of their own files read on the week's days that had enough to count (§17.2, §32.142),
    from the same roll. A week can be studied by reading alone, for `cards_reviewed`'s reason."""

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
            "courses": list(self.courses),
            "cards_reviewed": self.cards_reviewed,
            "pages_read": self.pages_read,
        }


async def collect(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    week_start: date,
    week_end: date,
    include_tasks: bool,
    language: Language,
) -> Facts | None:
    """Measure one student's week, or return `None` where there is nothing to report.

    **Everything is measured as of `week_end`** — the student's own last day of the week,
    since the roll stores their local days (§17.2). The streak is the one they held at its
    close and the milestones are the ones reached on a day of the week (`streak.as_of`,
    `streak.milestones_reached`); nothing they did afterwards is read, so a sweep that runs on
    Monday, or is retried on Tuesday, reports the same week.

    **`None` is the ordinary outcome for an inactive week and is not a failure.** The
    threshold is one day that counted: a student who studied at all has a week worth
    describing, and a student who did not has nothing that could be said about it without
    inventing something (§17.3).

    `include_tasks` is §17.3's Max-only clause, resolved by the caller from the tier
    rather than re-derived here — entitlement lives in `accounts/entitlements.py` and a
    second copy of a tier rule is a second answer to it.

    `language` is the one the summary will be phrased in (`users.preferred_language`), and the
    one each course is named in: a course published in only one language is named in that one.
    """
    days = await active_days(session, user_id, since=week_start, until=week_end)
    if not days:
        return None

    topics = await _topics(session, user_id, week_start=week_start, week_end=week_end)
    courses = await _courses(
        session, user_id, week_start=week_start, week_end=week_end, language=language
    )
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
        courses=courses,
        cards_reviewed=sum(day.cards_reviewed for day in days),
        pages_read=sum(day.pages_read for day in days),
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
        .where(Thread.title.is_not(None), chat_service.in_app())
        .where(Message.deleted_at.is_(None))
        .where(Message.created_at >= since)
        .where(Message.created_at < until)
        .group_by(Thread.id, Thread.title)
        .order_by(Thread.title)
        .limit(MAX_TOPICS)
    )
    return tuple(title for title in rows.scalars().all() if title)


async def _courses(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    week_start: date,
    week_end: date,
    language: Language,
) -> tuple[str, ...]:
    """The courses this week's conversations were filed under, named in `language` (§17.3).

    **The same activity `_topics` reads** — the student's own surviving messages in the week,
    wherever they wrote them — narrowed to the conversations filed under a course. A shared
    thread is never filed under a course (§32.127), so in practice these are the student's own.
    Ordered by name in `language`, so the list reads the same however the week's rows came
    back, and capped at `MAX_COURSES`."""
    since, until = _window(week_start, week_end)
    rows = await session.scalars(
        select(Course)
        .where(
            Course.id.in_(
                select(Thread.course_id)
                .join(Message, Message.thread_id == Thread.id)
                .where(func.coalesce(Message.author_user_id, Thread.user_id) == user_id)
                .where(Thread.course_id.is_not(None), chat_service.in_app())
                .where(Message.deleted_at.is_(None))
                .where(Message.created_at >= since)
                .where(Message.created_at < until)
            )
        )
        .order_by(Course.id)
    )
    arabic = language is Language.AR
    names = sorted({course.name(arabic) for course in rows.all()} - {""})
    return tuple(names[:MAX_COURSES])


async def _task_results(
    session: AsyncSession, user_id: uuid.UUID, *, week_start: date, week_end: date
) -> tuple[str, ...]:
    """What this student's agent tasks actually surfaced, of every task kind (§17.3; D18).

    Named by the task's own instruction, truncated: a `scheduled_tasks` row carries an
    instruction rather than a title (§14.2), and the student's own words for what they
    asked Eulen to watch are the most recognisable label available. Truncation bounds the
    model-visible payload this module's `## Model Experience` block declares.

    The query — surfaced runs in the week, grouped by task — lives in `agent.queries`
    (B6), beside the tables it reads. The Dashboard cards name a task the same way (§17.1),
    so `label` is the platform tier's, and one truncation rule keeps the two identical.
    """
    since, until = _window(week_start, week_end)
    return tuple(
        label(instruction)
        for instruction in await agent_reads().surfaced_instructions(
            session, user_id=user_id, since=since, until=until, limit=MAX_TASK_RESULTS
        )
    )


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
    "Write one short paragraph summarising this person's week, in English. "
    "Use only the facts listed below. Do not add, estimate, or embellish anything, "
    "and do not congratulate or encourage. Second person, plain, no exclamation marks."
)
INSTRUCTION_AR: Final = (
    "اكتب فقرة قصيرة واحدة تلخّص أسبوع هذا الشخص، بالعربية الفصحى. "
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
    ]
    if facts.turns:
        lines.append(f"Messages exchanged: {facts.turns}")
    if facts.cards_reviewed:
        lines.append(f"Study cards reviewed: {facts.cards_reviewed}")
    if facts.pages_read:
        lines.append(f"Pages read: {facts.pages_read}")
    lines.append(f"Current streak: {facts.streak_days} days")
    if facts.courses:
        lines.append("Courses: " + "; ".join(facts.courses))
    if facts.topics:
        lines.append("Topics: " + "; ".join(facts.topics))
    if facts.task_results:
        lines.append("Task findings: " + "; ".join(facts.task_results))
    if facts.milestones:
        lines.append("Milestones reached: " + ", ".join(str(rung) for rung in facts.milestones))
    return (WireMessage.user("\n".join(lines)),)


def build_request(facts: Facts, language: Language, levels: ReasoningLevels) -> InferenceRequest:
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
        effort=effort_for(Purpose.AGENT_TASK, levels.internal, levels),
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
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    facts: Facts,
    summary: str,
    language: Language,
) -> Recap | None:
    """Write the recap. Returns `None` where one already exists for that week.

    `language` is the one `summary` was phrased in — the request's, not the account's as it may
    be by the time the row is written — stored so a reader can mark the paragraph's language
    (`Recap.language`).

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
            language=language,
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


async def listing(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    limit: int,
    cursor: pagination.Cursor | None = None,
) -> pagination.Page[Recap]:
    """A page of a student's recaps, the latest week first (§17.3, §32.142).

    Keyset on the week alone, which is unique to a student; the platform's cursor carries it as
    that day's first instant."""
    statement = (
        select(Recap)
        .where(Recap.user_id == user_id)
        .order_by(Recap.week_start.desc())
        .limit(limit + 1)
    )
    if cursor is not None:
        statement = statement.where(Recap.week_start < cursor.at.astimezone(UTC).date())
    found = await session.scalars(statement)
    return pagination.paged(
        found.all(),
        limit,
        lambda row: pagination.Cursor(
            datetime.combine(row.week_start, time.min, tzinfo=UTC), row.id
        ),
    )


__all__ = [
    "INSTRUCTION_AR",
    "INSTRUCTION_EN",
    "MAX_SUMMARY_CHARACTERS",
    "MAX_TASK_RESULTS",
    "MAX_TOPICS",
    "Facts",
    "build_request",
    "clean",
    "collect",
    "latest",
    "listing",
    "request_messages",
    "store",
    "stored",
    "week_bounds",
]
