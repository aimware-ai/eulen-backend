"""Deep Research — a durable, resumable, cancellable job over the tool-calling loop
(§12).

## Model Experience

**Model-visible text:** `PLANNING_INSTRUCTION` (one structured call, appended after
region A and the triggering query, with `PLAN_SKILL_LEAD`, `services.skills.MENU` and its
selection rule where the student left a skill category free) and the field names of
`DeepResearchPlan`, `NextTasks` and `findings.ResearchTask`, which are the answers' schemas;
`REPLANNING_INSTRUCTION` (one structured call between rounds, behind the record);
`TASK_INSTRUCTION` or `BATCH_INSTRUCTION_TEMPLATE`, each ending in `NOTE_INSTRUCTION` (one per
task); the record of what the research has established (`research_record`: sub-questions, quoted
findings, gaps and searches made); and `SYNTHESIS_INSTRUCTION` (the final write-up call, carrying
the run's whole deduplicated bibliography exactly as a grounded chat turn's passage block does,
then the record, behind the instructions of the skills the run follows).

**Token effect:** the largest single generation this backend produces — up to
`deep_research_batch_ceiling` rounds of at most `findings.TASKS_PER_ROUND` tasks, each a
tool-calling loop whose searches are bounded by the run's hidden budgets (`research_tools.py`),
one planning call before each round after the first, plus one synthesis pass over the accumulated
bibliography. Charged exactly what every call it made cost at catalogued prices (§18.6), like
an ordinary turn. A task is sent the question, the record and its own brief, never another task's
conversation, so what a round re-reads does not grow with everything earlier rounds were shown.
The record is kept near `RECORD_CHARACTERS`. The plan's skill choice adds 274 tokens to the
planning call (measured with `inference/tokens.py`, 2026-11-12), and each skill the run follows
adds its body — 468 to 550 tokens — to the synthesis and its corrective regeneration only. The
note's `Summary:` line, the activity trail's sentence for the student, adds 65 tokens to
`NOTE_INSTRUCTION` (159 to 224), so to every call of a task's loop, where they sit in the cached
prefix after the first; and one line of output per task, 19 tokens for a typical English sentence
and 40 for its Arabic counterpart (measured with `inference/tokens.py`, 2026-12-15). No other
call reads it. Where a plan, a task's note or the report holds Chinese characters its call was
not given, at most four short calls write those passages again (`chat.script_guard`, §32.154): 3
of 208 recorded responses, one of them a note written almost wholly in Chinese. They are the
run's own cost, the corrected report's included: only the regeneration itself is Eulen's.

**KV cache effect:** every call of a run opens with the same region A, conversation and question,
and what differs trails it (§9.4): a round's tasks share the record as well and part only at
their briefs. Within a task the tool-calling loop appends only (`toolloop.py`).

---

## How a run works

1. **Plan.** One call splits the question into sub-questions and sets the first tasks. Each task
   states what to find out, what to search for, what it leaves to the others and what it must
   bring back (`findings.ResearchTask`). A narrow question gets one task.
2. **Investigate.** A round runs its tasks at once, each in a context of its own with its share
   of the round's allowance. Each ends in a note, and only the lines whose quotations are
   literally in a passage the task was shown are kept (`findings.read_note`).
3. **Re-plan.** Between rounds one call reads the record — what is supported and by how many
   sources, what came back empty, which searches were made — and sets the next tasks, raising a
   new sub-question where the evidence calls for one. **It decides where to look next and never
   whether to stop**: when it sets nothing usable, the sub-questions still owed a look are the
   next tasks.
4. **Report.** Written from the passages, with the record as its map, and held to the citation
   check every grounded answer is (§10.12).

A run whose plan set no tasks — the planning call failed, or the run began before plans set them —
researches the question as a whole, one task a round, with no re-planning.

**One task's provider failure costs that task.** Its siblings finish, their work is kept, and its
sub-question stays open for the next plan. Only a round in which every task failed is retried.

**The stop condition is computed, never asked for** (§12.3, `stopcondition.py`) — no
model call decides when a run has read enough, and what it is computed from is the passages
the model was shown, never the scaffolding around them. The evidence repeating itself is not
enough on its own: every sub-question must also be supported by `findings.SUPPORTING_SOURCES`
sources or have had `findings.ATTEMPTS_PER_ANGLE` tasks, so a run never stops on one well-covered
part of a question while another was not looked into. **A hard batch ceiling and a hard
search allowance bound every run regardless of what the confidence signal says** (§12.3): a
run that cannot search any more stops with `SEARCH_CEILING`, which is not saturation.

**Charged for what it did, once it has ended** (§12.3, §18.5, §18.6, §32.155). `start` takes
nothing: a run is admitted while the student's windows have something left, researches to
its end and is charged what its calls cost. A window that is spent while a run works does
not end it: a run the student started always delivers what it researched.

**The report is left room under the student's 31-day ceiling** (§32.108), at the most it
can cost (`report_bound`): a run is refused at the start where one research call and its
report would not both fit, and its research stops while the report still does
(`CREDIT_CEILING`), so the report is written from what was found. Something else the
student is running can take that room first; the run then fails at once and is charged
nothing, because the ceiling lifts over days and a retry would only be refused again.

**What a run costs depends on how it ended, and whose doing that was.** A run that
completes, or that the student cancels, is charged exactly what its calls cost (§12.3:
"cancellation... settles the ledger against work actually done"). A run that fails on
Eulen's or the provider's side is released and its calls recorded as Eulen's (§20.5).

**Confirmation is a server-enforced precondition, not client courtesy** (§12.2).
`start` refuses outright, before any reservation, when `confirmed` is not `True`.

## What its student sees while it works

`research_progress` once a round, on the run's own stream and on its thread's activity stream;
and, on the run's own stream only, its **activity trail** (`trail.py`): the sub-questions the plan
set, each search as it is made, each source read into the evidence, a note as each task ends —
its sentence for the student and where its sub-question stands — and the moment the report starts
being written. Each step is kept as it happens, so `GET /v1/deep-research/{id}/trail` gives a
reopened page the same. Once the report is delivered it follows on the same stream as `delta`s,
then `done` — after the citation check and the delivering commit, so nothing streamed can be
retracted.

## Durable, resumable, and settled once

**Every call is in the ledger when it completes** (`Turn.enable_write_ahead`), so an
interruption loses progress and never cost. What it lost is done again at Eulen's cost, so
the student pays for work once (`_claim`). **Every finished round is a checkpoint**
(`checkpoint.py`), written in the transaction that records it and fenced by the run's lease
(`runs.py`), so a run that is stopped — a deploy, a crash, a lost lease — is picked up again
by the next worker to claim it and continues from its last round, with its allowances, its
findings, its planned tasks and its evidence as they were. A transient failure is retried the
same way (the job is retried with backoff and resumes); only the **last** attempt, or running
past the longest an action may run (`admitted_work_ceiling`), fails the run, which is then
charged nothing.

**A run ends in exactly one transaction.** Delivering the report, marking the run complete and
charging it are one commit that re-reads the cancellation request under the row lock: a
run is completed *or* cancelled, never both, nothing is delivered after a Cancel was honoured,
and a job redelivered after the commit finds a terminal run and does nothing. A failure at
that point is not terminal: the draft is already checkpointed, so the retry delivers it
without another provider call.

**A resumed run's trail is never doubled.** The checkpoint records how far along the trail it
reaches; a claim that resumes drops the steps after that — the unfinished round it is about to
redo — in its own transaction, and tells a live client to drop them too (`trail.rewind`).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final, Protocol

from pydantic import BaseModel, Field
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts import errors
from eulen.accounts.credits import CreditService, refusal_error
from eulen.accounts.entitlements import (
    DeepResearchAccess,
    deep_research_run_cap,
    effective_tier,
    entitlements_for,
    permits,
)
from eulen.accounts.ledger import (
    ComputePurpose,
    Purpose,
    Reservation,
    absorb_lines,
    lock_account,
    reservation_for,
)
from eulen.accounts.metering import AbsorbedCause, Action, LedgerLine
from eulen.accounts.models import Language, User
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.agent import context as agent_context
from eulen.agent import research_tools, runs, trail
from eulen.agent.checkpoint import RoundRecord, RunCheckpoint, UnsupportedCheckpointError
from eulen.agent.findings import (
    FIGURES_NOT_FOUND,
    MAX_ANGLES,
    TASKS_PER_ROUND,
    AngleState,
    Finding,
    Note,
    ResearchTask,
    TaskRecord,
    accept_tasks,
    assess,
    extend_angles,
    general_findings,
    read_note,
    tasks_for_gaps,
)
from eulen.agent.models import (
    DeepResearchRun,
    DeepResearchStatus,
    DeepResearchStopReason,
    TaskRun,
    TaskRunFailure,
)
from eulen.agent.research_tools import (
    SCHOLARLY_SOURCES,
    ResearchBudget,
    SearchContext,
    build_search_tool,
    build_skill_tool,
)
from eulen.agent.runs import Outcome
from eulen.agent.stopcondition import (
    Evidence,
    RunTermStatistics,
    StopWeights,
    new_statistics,
    semantic_coverage,
    unit,
)
from eulen.agent.toolloop import StopRequestedError, ToolLoopResult, ToolRunSet, run_tool_loop
from eulen.agent.trail import SubQuestionState, TrailWriter
from eulen.chat import kit_threads, script_guard
from eulen.chat import service as chat_service
from eulen.chat.models import Thread
from eulen.chat.streaming import (
    Event,
    GenerationStream,
    NotificationStream,
    ThreadActivity,
    done,
    error,
    research_progress,
    stopped,
)
from eulen.data.engine import Database
from eulen.inference.admission import AdmissionController
from eulen.inference.client import InferenceClient, InferenceError, InferenceRequest, answer_of
from eulen.inference.metered import (
    CostCeilingReachedError,
    call_bound,
    request_bound,
)
from eulen.inference.metered import (
    Turn as MeteredTurn,
)
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import ReasoningLevels, effort_for
from eulen.inference.structured import StructuredOutput
from eulen.inference.tokens import count_text
from eulen.inference.wire import Message as WireMessage
from eulen.knowledge import citations as citation_rules
from eulen.knowledge import corpus, passages, retraction
from eulen.knowledge.passages import Passage
from eulen.knowledge.runtime import KnowledgeRuntime
from eulen.knowledge.text import query_language
from eulen.services import skills as skill_library
from eulen.services.models import Notification, NotificationCategory
from eulen.services.notifications import Notifier
from eulen.services.skills import Skill

logger = logging.getLogger(__name__)

CHECK_SECONDS: Final = 2.0
"""How long one check of the run's evidence for retractions may take. It is three short reads, 63 ms
at most with 150,000 `source_records` (measured 2026-12-31)."""

MAX_CITATION_ATTEMPTS: Final = 2
"""Mirrors §10.12's own constant for a chat turn: the report, and one corrective
regeneration, before the terminal uncited degradation."""


class DeepResearchPlan(BaseModel):
    """§12.3's structured plan, stored on `deep_research_runs.plan` (§9.6)."""

    angles: list[str] = Field(default_factory=list)
    """A handful of distinct angles or sub-questions worth researching, in the
    student's own framing."""

    tasks: list[ResearchTask] = Field(default_factory=list)
    """The first round's investigations, each serving one of the angles. Kept on the run's
    checkpoint, with what came of them, rather than in the column (`RunCheckpoint.pending`)."""

    skills: list[str] = Field(default_factory=list)
    """The skills the report should follow, by identifier — the run's automatic choice, made on
    the call the plan already is (§15.6). Read against the library and merged under the student's
    own choice (`services.skills.combine`); an invented identifier is dropped."""


class NextTasks(BaseModel):
    """What the next round should look into, given what the last one established (§12.3)."""

    angles: list[str] = Field(default_factory=list)
    """Sub-questions the evidence raised that the plan did not have."""

    tasks: list[ResearchTask] = Field(default_factory=list)


TASK_FIELDS: Final = (
    "Give each task:\n"
    "- `angle`: the number of the sub-question it serves, counting from 1 in the order listed.\n"
    "- `question`: the one thing it must find out, precise enough that someone who has read only "
    "the person's question could do it.\n"
    "- `look_for`: what to search for — the terms, names, works, kinds of study, periods or "
    "places — and which kind of source would settle it: the original study or review, the text "
    "itself and the scholarship on it, the official document.\n"
    "- `boundary`: what it leaves to the other tasks, so that no two do the same work.\n"
    "- `deliverable`: what it must bring back, such as a figure with its date and population, "
    "the strongest evidence on each side, or a definition and where it comes from.\n"
    "- `scholarly_only`: true where a general web page would not be acceptable evidence."
)

PLANNING_INSTRUCTION: Final = (
    "The person wants a deep, multi-source research pass on the question above. "
    "Before searching anything, break it down into a small number of distinct angles "
    "or sub-questions worth investigating separately — the kind of breakdown a "
    "thorough researcher would sketch before starting. Do not answer the question "
    "itself yet.\n\n"
    "Then set the first `tasks`: at most "
    f"{TASKS_PER_ROUND}, carried out at the same time by researchers who cannot see each "
    "other's work, so none may depend on another's result. A narrow question needs one task; a "
    "comparison or a broad question needs two or three. Take the sub-questions the rest of the "
    "answer depends on first. The next tasks are set once these have reported.\n\n" + TASK_FIELDS
)

REPLANNING_INSTRUCTION: Final = (
    "That is where the research stands. Set the next `tasks`: at most "
    f"{TASKS_PER_ROUND}, carried out at the same time by researchers who cannot see each other's "
    "work. Put them where the answer is weakest: a sub-question nothing supports yet, a claim "
    "resting on one source, findings that contradict each other, or something the findings show "
    "matters that nobody asked. Where earlier searches came back empty, take a different route — "
    "other terms, another language, a broader or an older source — rather than the same one again. "
    "Add to `angles` only a new sub-question the evidence raises; number it after those listed. "
    "Do not answer the question.\n\n" + TASK_FIELDS
)

PLAN_SKILL_LEAD: Final = "Also list in `skills` the skills the report should follow."
"""Where the run's skill choice joins the plan (§15.6): the lead-in to `services.skills.MENU`
and its selection rule, appended to `PLANNING_INSTRUCTION` in the same message."""

NOTE_INSTRUCTION: Final = (
    "Start with a broad query, read what comes back, then narrow to what is missing; ask for "
    "separate things as separate searches at the same time. Judge each source as you read: "
    "prefer the original study, text or document over an account of it, and scholarly work over a "
    "general web page. Where sources disagree, report each side.\n\n"
    "When you have what you need, or searching stops producing anything new, stop and write a "
    "note — not the final answer. Give each finding its own line starting with a dash: the claim, "
    "and after it the exact words that support it, copied from a passage, in quotation marks. A "
    "finding without such a quotation is discarded. After the findings, write a line starting "
    "with Missing: that says what you could not establish, or Missing: nothing. The note's last "
    "line, on its own, starts with Summary: and is one short sentence for the person, in the "
    "language of their question, on what this part of the research established, or that it found "
    "nothing usable. Say only what your quoted findings show, and nothing about how you worked."
)
"""How a task works and what it hands back, in both kinds of task. `findings.read_note` reads
the note, so the two change together. The `Summary:` line is the one thing a task writes for the
student rather than for the research: it is shown on the run's activity trail (`trail.py`) only
where the quotation check took nothing from the note (`_sentence`), and passed to no other call."""

BATCH_INSTRUCTION_TEMPLATE: Final = (
    "Continue researching the person's question using the search tool. "
    "The angles worth covering are: {angles}. "
    "Search for what is still missing rather than repeating earlier searches."
)
"""The question as a whole, as one task: what a run does when its plan set none."""

TASK_INSTRUCTION: Final = (
    "Research one part of the person's question above, using the search tool. Others are working "
    "on the other parts at the same time, so stay within yours."
)

RECORD_LEAD: Final = (
    "What the research has established so far, by sub-question. Every quotation below was found "
    "word for word in a source."
)
SEARCHES_LEAD: Final = "Searches already made"

SYNTHESIS_INSTRUCTION: Final = (
    "Write the final research answer to the person's original question, using "
    "everything found across every search above. Be thorough and well-organised, "
    "and honest about where the material is thinner than the question deserves — "
    "present this as well-evidenced rather than as an exhaustive literature review. "
    "Cover every sub-question listed above. Give most weight to what several independent "
    "sources support, say when something rests on a single source, set out disagreements between "
    "sources rather than choosing one silently, and say plainly what could not be established "
    "instead of filling the gap. The passages are the evidence and the findings listed after them "
    "are a guide to it; where the two differ, follow the passage. " + passages.CITATION_INSTRUCTION
)
"""§10.8's framing constraint carried into Deep Research too: Elicit's own measured
recall is well below its marketed figure, so the same "well-evidenced, never
exhaustive" posture governs a Deep Research report exactly as it governs any other
grounded answer that drew on academic sources."""


RECORD_CHARACTERS: Final = 6_000
"""How long the record may grow. Past this every sub-question keeps fewer of its findings, down
to its first, before any sub-question is left out."""

RECORD_TOKENS: Final = 2_000
"""What the record is expected to add to the report's prompt, for its room under the ceiling."""


def research_record(
    states: Sequence[AngleState],
    general: Sequence[Finding],
    *,
    numbers: Mapping[uuid.UUID, int] | None = None,
    searches: Mapping[str, tuple[uuid.UUID, ...] | None] | None = None,
) -> str:
    """Where the research stands, as the next plan, the next tasks and the report read it.

    Built from kept findings only, so nothing a source did not literally say is passed on as
    established. `numbers` gives each passage the number the report cites it by; `searches` is
    for the calls that will search again, so they do not go back over the same ground.

    Findings quote sources, so the whole of it sits inside the delimiters that mark retrieved
    material as data, with any imitation of them in a quotation disarmed (§21.3).
    """
    most = max([1, len(general), *(len(state.findings) for state in states)])
    while True:
        lines = [RECORD_LEAD]
        for state in states:
            lines.append(f"\n{state.number}. {state.angle} — {_support(state)}")
            lines.extend(_finding_line(finding, numbers) for finding in state.findings[:most])
            if state.missing:
                lines.append(f"Still missing: {state.missing}")
        if general:
            lines.append("\nOn the question as a whole:")
            lines.extend(_finding_line(finding, numbers) for finding in general[:most])
        record = "\n".join(lines)
        if len(record) <= RECORD_CHARACTERS or most == 1:
            break
        most -= 1
    if searches:
        made = "; ".join(
            f"{query} (found nothing)" if found == () else query
            for query, found in searches.items()
        )
        record = f"{record}\n\n{SEARCHES_LEAD}: {made}"
    return "\n\n".join((passages.GROUNDING_OPEN, passages.defang(record), passages.GROUNDING_CLOSE))


def _support(state: AngleState) -> str:
    """One sub-question's standing. "No quoted finding" rather than "nothing found": what was
    read may bear on it all the same, and the report reads the passages themselves."""
    if state.findings:
        return f"supported by {state.sources} source{'' if state.sources == 1 else 's'}"
    return "looked into, no quoted finding" if state.attempts else "not looked into yet"


def _finding_line(finding: Finding, numbers: Mapping[uuid.UUID, int] | None) -> str:
    """A finding, with each quotation followed by its passage's number where there is one — the
    form the report's own citations take."""
    text = finding.text
    if numbers is not None:
        for quote in dict.fromkeys(finding.quotes):
            number = numbers.get(quote.chunk_id)
            at = text.find(quote.text)
            if number is not None and at >= 0:
                end = at + len(quote.text) + 1  # the closing mark
                text = f"{text[:end]} [{number}]{text[end:]}"
    return f"- {text}"


def task_brief(task: ResearchTask, angles: Sequence[str]) -> str:
    """What one task is told: its question, its sources, its boundary and what to bring back."""
    if not 1 <= task.angle <= len(angles):
        whole = BATCH_INSTRUCTION_TEMPLATE.format(angles=", ".join(angles))
        return f"{whole}\n\n{NOTE_INSTRUCTION}"
    lines = [
        TASK_INSTRUCTION,
        f"Find out: {task.question}",
        f"This serves the sub-question: {angles[task.angle - 1]}",
    ]
    for label, value in (
        ("Look for", task.look_for),
        ("Leave to the others", task.boundary),
        ("Bring back", task.deliverable),
    ):
        if value.strip():
            lines.append(f"{label}: {value.strip()}")
    return "\n".join(lines) + f"\n\n{NOTE_INSTRUCTION}"


_FIGURES_MARK: Final = FIGURES_NOT_FOUND.split("{", 1)[0]


def _sentence(note: Note) -> str | None:
    """The note's sentence for the student, where the run can stand behind it — or `None`.

    The sentence is written with the note, before the quotation check reads the note, so it is
    shown only where that check took nothing away: at least one finding kept, no line dropped,
    and no kept finding stating a figure its source does not. A sentence over less than that
    could claim what the check discarded."""
    if not note.summary or not note.findings or note.dropped:
        return None
    if any(_FIGURES_MARK in finding.text for finding in note.findings):
        return None
    return note.summary


def _state_of(state: AngleState) -> SubQuestionState:
    """Where a sub-question stands, for the student: supported by a quoted finding; or not yet,
    and still owed a look; or not, after every look it was owed."""
    if state.findings:
        return SubQuestionState.SUPPORTED
    if state.settled:
        return SubQuestionState.UNRESOLVED
    return SubQuestionState.OPEN


def _stop_weights(settings: AppSettings, *, arabic: bool) -> StopWeights:
    """§12.3's weights and one language's calibration of them."""
    return StopWeights(
        coverage=settings.deep_research_stop_weight_coverage,
        consistency=settings.deep_research_stop_weight_consistency,
        saturation=settings.deep_research_stop_weight_saturation,
        threshold=(
            settings.deep_research_stop_threshold_ar
            if arabic
            else settings.deep_research_stop_threshold
        ),
        min_sources=(
            settings.deep_research_stop_min_sources_ar
            if arabic
            else settings.deep_research_stop_min_sources
        ),
        min_batches=settings.deep_research_stop_min_batches,
        # These thresholds belong to the semantic calibration even if its measurement
        # is disabled. They must never be applied to lexical coverage instead.
        semantic=True,
    )


async def _plus_runs_in_window(
    session: AsyncSession, user_id: uuid.UUID, *, since: datetime
) -> int:
    """How many Deep Research runs this student has started in the trailing window
    (§12.4), counting the ones that consumed the allowance.

    **A run that failed on Eulen's or the provider's side does not count** (founder,
    2026-10-13). The allowance is for the capability the student actually drew on; a run they
    never received a report from because Eulen could not deliver one — a provider failure, an
    internal error, its action closed under it, a checkpoint it could not resume from — must
    not burn their single Plus slot, and excluding it here *is* the refund, atomically: the
    run's terminal `failed` state and this count are the same row read at different times, so
    there is no separate credit to return and no window in which the two disagree. A run the
    student **cancelled** counts, because that is the student's own choice to have drawn on it
    (§12.3 settles a cancelled run against the work it performed).

    Read under the account lock `start` takes before calling this, so two concurrent starts
    cannot both see room for the one run (§12.4).
    """
    count = await session.scalar(
        select(func.count())
        .select_from(DeepResearchRun)
        .where(
            DeepResearchRun.user_id == user_id,
            DeepResearchRun.created_at >= since,
            DeepResearchRun.status != DeepResearchStatus.FAILED,
        )
    )
    return int(count or 0)


def _planning_request(
    language: Language,
    query: str,
    dial: str,
    levels: ReasoningLevels,
    context: Sequence[WireMessage] = (),
    *,
    skill_choice: bool = True,
) -> InferenceRequest:
    """The plan call, with the thread's conversation ahead of the query where the run carries
    one (§12.2). No region B and no memory — see `eulen/agent/context.py`.

    The skill choice rides it unless `skill_choice` is false: a run whose student chose a skill
    in every category has nothing left to pick (§15.6). A run's room under the ceiling is sized
    with it, which is the most the call can carry."""
    asked = [PLANNING_INSTRUCTION]
    if skill_choice:
        asked.extend((PLAN_SKILL_LEAD, skill_library.MENU, skill_library.selection_clause()))
    return InferenceRequest(
        messages=(
            region_a(language),
            *context,
            WireMessage.user(query),
            WireMessage.user("\n\n".join(asked)),
        ),
        purpose=Purpose.DEEP_RESEARCH_PLAN,
        effort=effort_for(Purpose.DEEP_RESEARCH_PLAN, dial, levels),
    )


def _report_input(metering: CreditService, effort: str, at: datetime) -> int:
    """The tokens a report is expected to read. Its prompt does not exist yet, so its size is
    what syntheses have measurably read, and only where nothing was measured the context budget
    — a ceiling a real synthesis never approaches, since it reads at most
    `deep_research_search_result_budget` passages.

    A measured report carries the most skill text a report can (`services.skills.
    WORST_CASE_TOKENS`) and the record of the research (`RECORD_TOKENS`) on top: which skills it
    follows is decided as the run goes (§15.6), and the reports that were measured carried
    neither.
    """
    measured = metering.predicted_input(Purpose.DEEP_RESEARCH_SYNTHESIS.value, effort, at)
    if measured is None:
        return metering.settings.context_budget_tokens
    return measured + skill_library.WORST_CASE_TOKENS + RECORD_TOKENS


def report_bound(
    metering: CreditService,
    client: InferenceClient,
    dial: str,
    at: datetime,
) -> Decimal:
    """The most a run's report can cost: the room left for it under the student's 31-day
    ceiling while the run researches (§32.108)."""
    effort = effort_for(Purpose.DEEP_RESEARCH_SYNTHESIS, dial, client.levels)
    return call_bound(
        metering,
        input_tokens=_report_input(metering, effort, at),
        max_output_tokens=client.max_output_tokens(effort),
        at=at,
    )


def run_bound(
    metering: CreditService,
    client: InferenceClient,
    *,
    language: Language,
    query: str,
    dial: str,
    at: datetime,
    context: Sequence[WireMessage] = (),
) -> Decimal:
    """The room a run asks of the ceiling to start: one research call, which reads what the plan
    reads, and the report."""
    plan = _planning_request(language, query, dial, client.levels, context)
    return request_bound(metering, client, plan, at) + report_bound(metering, client, dial, at)


async def start(
    session: AsyncSession,
    *,
    user: User,
    subscription: Subscription,
    thread_id: uuid.UUID,
    query: str,
    confirmed: bool,
    credit_service: CreditService,
    client: InferenceClient,
    settings: AppSettings,
    now: datetime | None = None,
    origin: dict[str, str] | None = None,
    skills: Sequence[Skill] = (),
    prepared: agent_context.Prepared | None = None,
    idempotency_key: str | None = None,
) -> DeepResearchRun:
    """§12.2's one entry point for both doors: refuse, admit, then open the run.

    Refuses in this order, each a distinct honest reason (§26.3): unconfirmed, then
    not entitled, then Plus's own rolling allowance, then the general pool's own
    admission. The admission takes nothing: the run is charged what it cost once it has
    ended (§18.5).

    The reasoning dial and language the run was admitted at are recorded on its
    checkpoint, so the run executes at the setting the student confirmed whatever they
    change while it waits. `origin` names the scheduled-task occurrence that launched the run,
    if one did, so the run can report back to it when it ends. `skills` are the student's own
    choice, already checked (§15.6): they shape the report the run writes and nothing the run
    searches for, and the plan and the research may add to them, never replace them.

    `prepared` is what a caller of the Eulen Kit sent for this one answer (§16.7), with who its key
    may say is asking: taken as it is in place of the thread's own.

    **A retried request with the same `idempotency_key` is the same run** (§26.3): a
    double-click, or a client that resends after a dropped response, finds the run it already
    started and is handed it back — no second admission, no second run. The key is looked up
    before the entitlement and allowance checks and before the admission, so the retry is cheap; the
    unique `(user_id, idempotency_key)` constraint is what makes two genuinely concurrent
    requests resolve to one run rather than two.
    """
    if not confirmed:
        raise errors.confirmation_required()

    # A blank key names no request.
    idempotency_key = idempotency_key or None
    if idempotency_key is not None:
        # The student's own row, locked before the key is looked up, so two retries that arrive
        # at once serialise: the second waits for the first's run to commit and finds it, rather
        # than both missing it and racing the unique constraint to a `500`. The same lock the
        # Plus allowance takes below; re-taking it in one transaction is free.
        await lock_account(session, user.id)
        existing = await session.scalar(
            select(DeepResearchRun).where(
                DeepResearchRun.user_id == user.id,
                DeepResearchRun.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            return existing

    moment = now if now is not None else datetime.now(UTC)
    entitlements = entitlements_for(subscription)
    if not permits(entitlements, Action.DEEP_RESEARCH):
        raise errors.not_entitled()

    if entitlements.deep_research is DeepResearchAccess.LIMITED:
        # Serialise this student's Plus admissions for the rest of the transaction, so the
        # count and the insert it permits are one decision: two concurrent starts would
        # otherwise both read room for the single run and both take it. This is the caller's
        # own transaction, and the row it locks is the student's — the admission itself
        # serialises separately, on `lock_admission` (`eulen.data.locks`), because it cannot
        # hold the row a caller's transaction is already waiting to commit.
        await lock_account(session, user.id)
        window_start = moment - timedelta(days=5)
        if await _plus_runs_in_window(
            session, user.id, since=window_start
        ) >= deep_research_run_cap(settings, effective_tier(subscription)):
            raise errors.deep_research_allowance_exhausted()

    # The thread's own recent messages, region C and nothing else — part of what the plan reads
    # and therefore of the room the run asks for (§12.2, `eulen/agent/context.py`). Read once,
    # here, and kept on the checkpoint, so what the run sends is what it was admitted with. The
    # caller has already proved the student may post in this thread.
    if prepared is None:
        reader = user
        context = await agent_context.conversation(
            session, thread_id, user=user, limit=settings.agent_context_max_messages
        )
        dial = client.levels.resolve(user.reasoning_default)
        room = run_bound(
            credit_service,
            client,
            language=user.preferred_language,
            query=query,
            dial=dial,
            at=moment,
            context=context,
        )
    else:
        reader, context = prepared.reader, prepared.context
        dial, room = prepared.dial, prepared.room
    admission = await credit_service.reserve(
        subscription,
        action=Action.DEEP_RESEARCH,
        now=moment,
        room=room,
    )
    if admission.reservation is None:
        raise refusal_error(admission)

    run = DeepResearchRun(
        user_id=user.id,
        thread_id=thread_id,
        status=DeepResearchStatus.QUEUED,
        query=query,
        idempotency_key=idempotency_key,
        reservation_id=admission.reservation.id,
        checkpoint=RunCheckpoint(
            dial=dial,
            language=reader.preferred_language.value,
            context=list(context),
            origin=origin,
            skills=skill_library.identifiers(skills),
        ).to_json(),
    )
    session.add(run)
    try:
        await session.flush()
    except BaseException:
        # The admission is committed already, and no run will name it.
        await asyncio.shield(credit_service.abandon(subscription, admission.reservation.id, moment))
        raise
    return run


def skills_of(run: DeepResearchRun) -> tuple[str, ...]:
    """The skills a run follows so far, by identifier, as its checkpoint records them (§15.6) —
    read without parsing the rest of the checkpoint, which a status read has no use for."""
    stored = (run.checkpoint or {}).get("skills", [])
    return tuple(str(item) for item in stored) if isinstance(stored, list) else ()


class RunCollaborators:
    """The worker-process collaborators one run needs, held together so `execute`'s
    signature stays readable — the same shape `AttachmentIngestor` and
    `BookLibraryIngestor` already take their own collaborators in."""

    def __init__(
        self,
        *,
        database: Database,
        client: InferenceClient,
        structured: StructuredOutput,
        admission: AdmissionController,
        credit_service: CreditService,
        knowledge: KnowledgeRuntime,
        stream: GenerationStream,
        notifications: NotificationStream,
        activity: ThreadActivity,
        settings: AppSettings,
        notifier: Notifier | None = None,
        embed: research_tools.EmbedFn | None = None,
    ) -> None:
        self.database = database
        self.client = client
        self.structured = structured
        self.admission = admission
        self.credits = credit_service
        self.knowledge = knowledge
        self.stream = stream
        self.notifications = notifications
        self.activity = activity
        self.settings = settings
        self.notifier = notifier
        self.embed = embed


async def request_cancel(
    metering: CreditService,
    session: AsyncSession,
    run: DeepResearchRun,
    subscription: Subscription,
    *,
    now: datetime | None = None,
) -> bool:
    """A student's Cancel (§12.3). The caller holds the run's row lock.

    Records the request, and — when no executor is alive to see it — closes the run itself:
    it is charged for the work it performed (nothing, for a run that never
    started) and nothing is delivered. Returns whether the run was closed here; `False`
    means a live executor will close it at its next step, or that the run had already ended.
    """
    moment = now if now is not None else datetime.now(UTC)
    if run.status not in (DeepResearchStatus.QUEUED, DeepResearchStatus.RUNNING):
        return False
    if run.cancel_requested_at is None:
        run.cancel_requested_at = moment
    if runs.lease_is_live(run, moment):
        return False
    await _close_cancelled(metering, session, run, subscription, at=moment)
    return True


async def _close_cancelled(
    metering: CreditService,
    session: AsyncSession,
    run: DeepResearchRun,
    subscription: Subscription,
    *,
    at: datetime,
    turn: MeteredTurn | None = None,
) -> None:
    """Finish a run as cancelled, settling what it did. The caller holds the row lock.

    Settled rather than released: a run that performed work is charged for exactly that
    (§12.3), and one that performed none is charged nothing.
    """
    run.status = DeepResearchStatus.CANCELLED
    run.stop_reason = DeepResearchStopReason.CANCELLED
    run.finished_at = at
    runs.surrender(run)
    await runs.settle_or_release(metering, session, run, subscription, at=at, turn=turn)


@dataclass(slots=True)
class _Claimed:
    """Everything an executor needs, read once under the claim's row lock."""

    run_id: uuid.UUID
    token: uuid.UUID
    user_id: uuid.UUID
    thread_id: uuid.UUID
    query: str
    plan: DeepResearchPlan | None
    language: Language
    university_id: uuid.UUID | None
    major_id: uuid.UUID | None
    dial: str
    shared: bool
    in_app: bool
    subscription: Subscription
    reservation: Reservation
    checkpoint: RunCheckpoint
    lost: Sequence[ColumnElement[bool]]
    """Which of the run's ledger lines are for work an earlier executor lost: what began after the
    checkpoint this one resumes from, and before the claim."""

    trail_reset: Event | None
    """The reset to publish before resuming, where the claim dropped steps (`trail.rewind`)."""

    trail_known: trail.Known
    """What the run's trail has already named (`trail.known`)."""


async def _claim(run_id: uuid.UUID, collaborators: RunCollaborators) -> _Claimed | Outcome:
    """Take the lease on a run, or say why there is nothing for this executor to do.

    Under the row lock, in one transaction: a finished run is left alone (§24.3's at-least-once
    delivery); a run another executor is working is left to it; a run whose action was closed by
    someone else is failed rather than run unpaid; a run whose student cancelled while nobody
    was executing it, or was shut out by an operator (§5.8), or whose Eulen Kit key may no longer
    have it done (`kit_threads.refused`), is closed as cancelled; and
    anything else is given to this executor, with the state it needs read back — the
    action from the ledger (only the ledger records whether purchased credits pay for it, and
    the charge has to be taken from them there) and its checkpoint.
    """
    settings = collaborators.settings
    now = datetime.now(UTC)
    ended: tuple[str, uuid.UUID, uuid.UUID, Notification | None] | None = None
    async with collaborators.database.session() as session:
        run = await session.get(DeepResearchRun, run_id, with_for_update=True)
        if run is None or run.status not in (DeepResearchStatus.QUEUED, DeepResearchStatus.RUNNING):
            return Outcome("terminal")
        if runs.lease_is_live(run, now):
            assert run.lease_expires_at is not None
            return Outcome("leased", retry_after=(run.lease_expires_at - now).total_seconds() + 1)
        user = await session.get(User, run.user_id)
        if user is None or run.reservation_id is None:  # pragma: no cover — invariant
            return Outcome("terminal")
        subscription = await resolve_subscription(session, run.user_id)
        reservation = await reservation_for(session, run.reservation_id)
        checkpoint: RunCheckpoint | None
        thread = await session.get_one(Thread, run.thread_id)
        in_app = thread.kit_key_id is None
        refused = await kit_threads.refused(
            session, thread, subscription, started=run.status is DeepResearchStatus.RUNNING
        )
        try:
            checkpoint = RunCheckpoint.from_json(run.checkpoint)
        except UnsupportedCheckpointError:
            checkpoint = None
        if checkpoint is None:
            # Written by a version of the code this worker is not: it cannot be resumed from, and
            # retrying would only meet it again. Fail the run and close its action rather than
            # leaving it to be dispatched, and to fail, for as long as the action stays open.
            logger.error(
                "A run's checkpoint is of a version this worker cannot read; failing the run",
                extra={"deep_research_run_id": str(run.id)},
            )
            run.status = DeepResearchStatus.FAILED
            run.stop_reason = DeepResearchStopReason.FAILED
            run.finished_at = now
            runs.surrender(run)
            if reservation is not None:
                await collaborators.credits.release(
                    session, subscription, reservation=reservation, at=now
                )
            ended = ("failed", run.thread_id, run.user_id, None)
        elif reservation is None:
            # Closed already — settled or released by whoever closed it — so there is
            # nothing left to charge this run against, and running it would be unpaid work.
            run.status = DeepResearchStatus.FAILED
            run.stop_reason = DeepResearchStopReason.FAILED
            run.finished_at = now
            runs.surrender(run)
            report = await _report_origin(session, checkpoint.origin, "failed", None)
            notice = None
            if report is not None and collaborators.notifier is not None:
                notice = await collaborators.notifier.record_for(
                    session,
                    run.user_id,
                    category=NotificationCategory.AGENT_TASK_RESULT,
                    payload=report,
                )
            ended = ("failed", run.thread_id, run.user_id, notice)
        elif run.cancel_requested_at is not None or user.is_shut_out or refused is not None:
            await _close_cancelled(collaborators.credits, session, run, subscription, at=now)
            ended = ("cancelled", run.thread_id, run.user_id, None)
        else:
            token = runs.grant(run, now, settings.agent_run_lease_seconds)
            run.status = DeepResearchStatus.RUNNING
            run.started_at = run.started_at or now
            if checkpoint.dial is None:
                checkpoint.dial = collaborators.client.levels.resolve(user.reasoning_default)
                checkpoint.language = user.preferred_language.value
                run.checkpoint = checkpoint.to_json()
            # Whatever the trail shows past the checkpoint is work this executor redoes, and
            # what it cost the first time is Eulen's.
            reset = await trail.rewind(session, run, checkpoint.trail_seq)
            lost: list[ColumnElement[bool]] = [LedgerLine.occurred_at <= now]
            if checkpoint.saved_at is not None:
                lost.append(LedgerLine.occurred_at > checkpoint.saved_at)
            await absorb_lines(session, reservation.id, *lost)
            reader = kit_threads.reader_of(thread, user, run.query)
            return _Claimed(
                run_id=run.id,
                token=token,
                user_id=run.user_id,
                thread_id=run.thread_id,
                query=run.query,
                plan=DeepResearchPlan.model_validate(run.plan) if run.plan is not None else None,
                language=Language(checkpoint.language or user.preferred_language.value),
                university_id=reader.university_id,
                major_id=reader.major_id,
                dial=collaborators.client.levels.resolve(checkpoint.dial),
                # Read as the run starts rather than when it was requested: a report lands
                # where the thread is *now*, so a thread shared since the request is a
                # group's report (§16.5). A Kit run whose key may not know its owner reads none of
                # the owner's material either (§16.7).
                shared=not thread.draws_on_its_owner,
                in_app=in_app,
                subscription=subscription,
                reservation=reservation,
                checkpoint=checkpoint,
                lost=lost,
                trail_reset=reset,
                trail_known=await trail.known(session, run.id),
            )

    assert ended is not None
    status, thread_id, user_id, notice = ended
    await announce(
        collaborators,
        run_id,
        thread_id,
        user_id,
        status,
        batches=0,
        confidence=0.0,
        message_id=None,
        in_app=in_app,
    )
    await _notify_origin(collaborators, notice)
    return Outcome(status)


RESEARCH_FAILED_REASON: Final = "The research run could not be completed."


async def _report_origin(
    session: AsyncSession,
    origin: dict[str, str] | None,
    status: str,
    message_id: uuid.UUID | None,
) -> dict[str, Any] | None:
    """Tell the scheduled-task occurrence that launched a run how it ended, in the run's own
    ending transaction, and return the payload to record durably in that same transaction.

    A completed run gives its occurrence its result; a failed one gives it the reason, so the
    occurrence's history never reads as a launch that went nowhere. A run the student cancelled
    reports nothing: the student's own Cancel is not news to the student.

    The typed facts move with the prose (`task_runs.result_message_id`, `failure_code`): the
    report's message replaces the run's id in `result_ref`, as it always has, while
    `research_run_id` — written when the occurrence launched this run — is left as it is, so
    the occurrence still names the run it launched after the run has ended.
    """
    if not origin or status not in ("completed", "failed"):
        return None
    task_run = await session.get(TaskRun, uuid.UUID(origin["task_run_id"]))
    degraded = status == "failed"
    if task_run is not None:
        if degraded:
            task_run.failure_reason = RESEARCH_FAILED_REASON
            task_run.failure_code = TaskRunFailure.RESEARCH_FAILED
        else:
            task_run.surfaced = True
            task_run.result_ref = str(message_id)
            task_run.result_message_id = message_id
    return {
        "task_id": origin["task_id"],
        "task": origin["label"],
        "result_ref": str(message_id) if message_id is not None else None,
        "degraded": degraded,
    }


async def _notify_origin(collaborators: RunCollaborators, notice: Notification | None) -> None:
    """Deliver channels after commit; the scheduled student's notification is already durable."""
    if notice is None or collaborators.notifier is None:
        return
    try:
        await collaborators.notifier.deliver(notice, at=datetime.now(UTC))
    except Exception:
        logger.warning(
            "A task's research result could not be notified; its row says it",
            exc_info=True,
            extra={"scheduled_task_id": notice.payload.get("task_id")},
        )


class Channels(Protocol):
    """The three streams a run's ending is announced on — carried by a worker's
    `RunCollaborators` and by the API process's `AgentRuntime` alike, because a Cancel the
    route itself carried out is announced from the route."""

    @property
    def stream(self) -> GenerationStream: ...

    @property
    def notifications(self) -> NotificationStream: ...

    @property
    def activity(self) -> ThreadActivity: ...


async def announce(
    collaborators: Channels,
    run_id: uuid.UUID,
    thread_id: uuid.UUID,
    user_id: uuid.UUID,
    status: str,
    *,
    batches: int,
    confidence: float,
    message_id: uuid.UUID | None,
    delivered_in: uuid.UUID | None = None,
    in_app: bool = True,
) -> None:
    """Tell everyone watching how a run ended — on the run's own stream (for the student who
    started it) and on its thread's activity stream (for everyone who shares the thread).

    A report `delivered_in` another thread than the one it was asked for in (§16.5.1) ends the
    run for both, and only the thread that holds it is told which message it is.

    `in_app` is false for a run the Eulen Kit asked for (§16.7): the app is told nothing of it.

    After the commit that decided it, and never able to fail the run: a stream is a courtesy
    on top of rows that already say the same thing.
    """

    def progress(message: uuid.UUID | None) -> Event:
        return research_progress(
            batches_completed=batches,
            confidence=confidence,
            run_id=str(run_id),
            status=status,
            message_id=str(message) if message is not None else None,
        )

    if status == "completed" and message_id is not None:
        terminal = done(message_id=str(message_id))
    elif status == "cancelled":
        terminal = stopped(message_id="", by=str(user_id))
    else:
        terminal = error(errors.ErrorCode.PROVIDER_UNAVAILABLE.value)
    try:
        await collaborators.stream.publish(str(run_id), progress(message_id))
        await collaborators.stream.publish(str(run_id), terminal)
        if delivered_in not in (None, thread_id):
            await collaborators.activity.publish(str(delivered_in), progress(message_id))
            message_id = None
        await collaborators.activity.publish(str(thread_id), progress(message_id))
        if in_app:
            await collaborators.notifications.publish(str(user_id), done(message_id=str(run_id)))
    except Exception:
        logger.warning(
            "A run's ending could not be announced; its row says it",
            exc_info=True,
            extra={"deep_research_run_id": str(run_id)},
        )


@dataclass(frozen=True, slots=True)
class _Report:
    text: str
    citations: tuple[citation_rules.Citation, ...]


class _Execution:
    """One executor's work on one claimed run: research, then the report, then the ending."""

    def __init__(self, collaborators: RunCollaborators, claimed: _Claimed) -> None:
        self.c = collaborators
        self.claimed = claimed
        self.settings = collaborators.settings
        self.checkpoint = claimed.checkpoint
        if not claimed.shared:
            # This executor searches with the thread private, so it may read the student's own
            # uploads; the run's report must not later land in front of a group (`_complete`).
            self.checkpoint.read_private = True
        self.dial = claimed.dial
        self.prefix: tuple[WireMessage, ...] = (
            region_a(claimed.language),
            *claimed.checkpoint.context,
            WireMessage.user(claimed.query),
        )
        self.plan = claimed.plan or DeepResearchPlan(angles=[claimed.query])
        self.research_language = query_language(claimed.query, fallback=claimed.language.value)
        self.weights = _stop_weights(self.settings, arabic=self.research_language == "ar")

        self.turn = MeteredTurn(
            client=collaborators.client,
            structured=collaborators.structured,
            admission=collaborators.admission,
            metering=collaborators.credits,
            database=collaborators.database,
            subscription=claimed.subscription,
            reservation=claimed.reservation,
        )
        self.turn.protect_final_step(
            report_bound(collaborators.credits, collaborators.client, self.dial, datetime.now(UTC))
        )
        self.turn.enable_write_ahead()

        self.budget = ResearchBudget(
            queries_remaining=self.settings.deep_research_query_budget,
            results_remaining=self.settings.deep_research_search_result_budget,
            calls_remaining=self.settings.deep_research_tool_call_ceiling,
            round_characters=self.settings.deep_research_output_character_budget,
        )
        self.checkpoint.restore(self.budget)

        # The statistic is rebuilt from the evidence of the rounds already finished, in order.
        # That needs the embedder when this calibration's coverage term is the semantic one, so it
        # happens in `_load_statistics` at the top of the run rather than here (§32.47).
        self.query_text = claimed.query
        self.query_vector: tuple[float, ...] | None = None
        self.source_sums: dict[str, list[float]] = {}
        self.semantic_ok = self.settings.deep_research_stop_semantic and self.c.embed is not None

        self.search_context = SearchContext(
            user_id=claimed.user_id,
            thread_id=claimed.thread_id,
            typed=claimed.query,
            shared=claimed.shared,
            language=claimed.language.value,
            university_id=claimed.university_id,
            major_id=claimed.major_id,
            descent_seconds=collaborators.knowledge.descent_seconds,
            embed=self._meter_embedding if collaborators.embed is not None else None,
            reservation_id=claimed.reservation.id,
            record=None,  # `_meter_embedding` writes the receipt before returning.
            withdrawn=self._withdrawn,
        )
        self.skill_tool = build_skill_tool(self.checkpoint)
        self.guard = runs.RunGuard(
            collaborators.database,
            DeepResearchRun,
            claimed.run_id,
            claimed.token,
            running=DeepResearchStatus.RUNNING,
            lease_seconds=self.settings.agent_run_lease_seconds,
            heartbeat_seconds=self.settings.agent_run_heartbeat_seconds,
        )
        self.trail = TrailWriter(
            database=collaborators.database,
            stream=collaborators.stream,
            run_id=claimed.run_id,
            lock=self._lock,
            checkpoint=self.checkpoint,
            known=claimed.trail_known,
        )

    # ------------------------------------------------------------------------ running ---

    async def run(self, *, final_attempt: bool) -> Outcome:
        try:
            async with self.guard:
                if self.claimed.trail_reset is not None:
                    await self.trail.publish([self.claimed.trail_reset])
                # No action may outlive its lease (`admitted_work_ceiling`): one still
                # working when `release_stranded` reached it would be closed under it.
                # Running out is a provider failure like any other.
                deadline = asyncio.timeout(
                    self.c.credits.seconds_left(self.claimed.reservation, datetime.now(UTC))
                )
                try:
                    async with deadline:
                        await self._research()
                        report = await self._report()
                except TimeoutError:
                    if not deadline.expired():
                        raise
                    logger.warning(
                        "Deep Research ran past the longest an action may run",
                        extra={"deep_research_run_id": str(self.claimed.run_id)},
                    )
                    return await self._fail()
                return await self._complete(report)
        except runs.LeaseLostError:
            return Outcome("lost")
        except StopRequestedError:
            if self.guard.lost:
                return Outcome("lost")
            return await self._cancel()
        except asyncio.CancelledError:
            # The worker is shutting down or the job was cancelled: the run is not over. Give
            # the lease back so the redelivered job takes it at once, and let the next
            # executor continue from the last checkpoint.
            await asyncio.shield(self._yield_lease())
            raise
        except CostCeilingReachedError:
            logger.warning(
                "A run's report no longer fits its student's 31-day ceiling",
                extra={"deep_research_run_id": str(self.claimed.run_id)},
            )
            return await self._fail()
        except Exception:
            logger.exception(
                "Deep Research run failed",
                extra={"deep_research_run_id": str(self.claimed.run_id)},
            )
            if not final_attempt:
                await self._yield_lease()
                raise
            await self._fail()
            raise

    # ----------------------------------------------------------------------- research ---

    async def _save(self, **fields: object) -> None:
        """Write the checkpoint and the given columns, fenced by the lease.

        The calls made since the last write go to the ledger first, so a round that is
        checkpointed has every call it made on the ledger -- a search's query embedding is made
        between provider calls and would otherwise wait for the next one to be written.
        """
        await self.turn.persist()
        self.checkpoint.saved_at = datetime.now(UTC)
        async with self.c.database.session() as session:
            run = await self._lock(session)
            run.checkpoint = self.checkpoint.to_json()
            for name, value in fields.items():
                setattr(run, name, value)

    async def _plan_run(self) -> None:
        await self.guard.check()
        request = _planning_request(
            self.claimed.language,
            self.claimed.query,
            self.dial,
            self.c.client.levels,
            self.checkpoint.context,
            skill_choice=skill_library.selectable(skill_library.recall(self.checkpoint.skills)),
        )
        try:
            planned = await self._guarded(request).value(
                (await self.turn.parse(request, DeepResearchPlan)).value
            )
            if planned.angles:
                self.plan = planned
                del self.plan.angles[MAX_ANGLES:]
                self.checkpoint.pending = accept_tasks(planned.tasks, self.plan.angles, ())
                await self.trail.plan(1, list(enumerate(self.plan.angles, start=1)))
            # The plan's skill choice, under the student's own (§15.6).
            self.checkpoint.skills = skill_library.identifiers(
                skill_library.combine(
                    skill_library.recall(self.checkpoint.skills),
                    skill_library.automatic(planned.skills),
                )
            )
        except InferenceError:
            logger.warning(
                "Deep Research planning call failed; continuing unplanned", exc_info=True
            )
        self.checkpoint.planned = True
        await self._save(plan=self._plan_column())

    def _guarded(
        self, request: InferenceRequest, shown: Sequence[WireMessage] = ()
    ) -> script_guard.Guard:
        """The check on what `request`'s call wrote (`script_guard.Guard`, §32.154): Chinese
        characters found nowhere in what it was sent, nor in `shown`, what its tool calls brought
        back, are written again by a call of the run's own, under the same purpose. A run Chinese
        belongs in is not checked (`script_guard.belongs`)."""
        return script_guard.Guard(
            script_guard.shown((*request.messages, *shown)),
            request.purpose,
            self.turn.complete,
            self.turn.levels,
            person=self.claimed.query,
        )

    def _plan_column(self) -> dict[str, Any]:
        """The column is what the run researches. Its tasks, with what came of them, and the
        skills it chose, read against the library, are the checkpoint's."""
        return self.plan.model_dump(mode="json", include={"angles"})

    def _standing(self) -> tuple[AngleState, ...]:
        return assess(self.plan.angles, self.checkpoint.tasks, self.budget.gathered)

    def _record(self, *, report: bool = False) -> WireMessage | None:
        """The record of the research so far, or nothing where none has been done."""
        if not self.checkpoint.tasks and not self.budget.asked:
            return None
        numbers = {chunk_id: n for n, chunk_id in enumerate(self.budget.gathered, start=1)}
        return WireMessage.user(
            research_record(
                self._standing(),
                general_findings(self.checkpoint.tasks),
                numbers=numbers if report else None,
                searches=None if report else self.budget.asked,
            )
        )

    async def _set_tasks(self, number: int) -> None:
        """Decide what round `number` looks into (§12.3), from what is still missing.

        Where to look is a judgement, so a model makes it, with the record in front of it.
        Whether to go on is not asked: a plan that sets nothing new, or that could not be made,
        leaves the sub-questions still owed a look as the next tasks, and where none is owed the
        question as a whole. A sub-question it adds is shown on the trail before the round runs.
        """
        checkpoint = self.checkpoint
        known = len(self.plan.angles)
        whole = ResearchTask(question=self.claimed.query)
        record = self._record()
        if record is None or not any(done.task.angle for done in checkpoint.tasks):
            checkpoint.pending = [whole]
            return
        await self.guard.check()
        request = InferenceRequest(
            messages=(*self.prefix, record, WireMessage.user(REPLANNING_INSTRUCTION)),
            purpose=Purpose.DEEP_RESEARCH_PLAN,
            effort=effort_for(Purpose.DEEP_RESEARCH_PLAN, self.dial, self.c.client.levels),
        )
        proposed: list[ResearchTask] = []
        try:
            planned = await self._guarded(request).value(
                (await self.turn.parse(request, NextTasks)).value
            )
            self.plan.angles = extend_angles(self.plan.angles, planned.angles)
            proposed = planned.tasks
        except CostCeilingReachedError:
            raise
        except InferenceError:
            logger.warning(
                "Deep Research could not plan its next round; taking the open sub-questions",
                exc_info=True,
            )
        checkpoint.pending = (
            accept_tasks(proposed, self.plan.angles, checkpoint.tasks)
            or tasks_for_gaps(self._standing())
            or [whole]
        )
        added = list(enumerate(self.plan.angles, start=1))[known:]
        await self.trail.plan(number, added)
        await self._save(plan=self._plan_column())

    # ------------------------------------------------------------------- statistics ---

    async def _load_statistics(self) -> RunTermStatistics:
        """Rebuild the statistic from the checkpoint, measuring coverage semantically if this
        language's calibration uses it (§32.47).

        Finished rounds use cached vectors and their recorded coverage, without provider calls.
        An old checkpoint without these measurements retains the research ceiling fallback.
        Anything that goes wrong leaves `semantic_ok` false rather than substituting a signal
        whose threshold was never calibrated.
        """
        statistics = new_statistics(self.query_text, language=self.research_language)
        by_id = {passage.chunk_id: passage for passage in self.checkpoint.passages}
        if self.semantic_ok:
            await self._embed_query()
        for record in self.checkpoint.rounds:
            evidence = research_tools.evidence_of(
                tuple(by_id[chunk_id] for chunk_id in record.passage_ids if chunk_id in by_id)
            )
            await self._cover(evidence, replaying=True)
            statistics.observe_batch(evidence, searched=record.searched, coverage=record.coverage)
        return statistics

    async def _embed_query(self) -> None:
        """The question's vector, or nothing — a failure leaves the run without a semantic term."""
        vector = await self._stop_embedding(
            self.query_text, cached_only=bool(self.checkpoint.rounds)
        )
        if vector is None:
            self.semantic_ok = False
            return
        self.query_vector = tuple(vector)

    async def _stop_embedding(
        self, text: str, *, cached_only: bool = False
    ) -> tuple[float, ...] | None:
        """Check cancellation and durably meter a stopping measurement, including failures."""
        await self.guard.check()
        key = hashlib.sha256(f"{self.settings.embedding_model}\0{text}".encode()).hexdigest()
        cached = self.checkpoint.stop_embeddings.get(key)
        if cached is not None:
            try:
                vector = unit(cached)
            except ValueError:
                return None
            if self.query_vector is None or len(vector) == len(self.query_vector):
                return vector
            return None
        if cached_only:
            return None
        try:
            answered = await self._meter_embedding(text)
        except InferenceError:
            logger.warning("Stopping embedding unavailable; retaining remaining research rounds")
            return None
        if not answered.vectors or len(answered.vectors) != 1:
            return None
        try:
            vector = unit(answered.vectors[0])
        except ValueError:
            logger.warning("Invalid stopping embedding; retaining remaining research rounds")
            return None
        if self.query_vector is not None and len(vector) != len(self.query_vector):
            logger.warning("Stopping embedding dimension changed; retaining research rounds")
            return None
        self.checkpoint.stop_embeddings[key] = list(vector)
        async with self.c.database.session() as session:
            run = await self._lock(session)
            # Do not checkpoint a partly finished round's findings or budget here.
            # Only the vector cache advances; the round still commits through `_save`.
            stored = dict(run.checkpoint or self.claimed.checkpoint.to_json())
            stored["stop_embeddings"] = dict(self.checkpoint.stop_embeddings)
            run.checkpoint = stored
        return vector

    async def _meter_embedding(self, text: str) -> corpus.Embedded:
        """Clear, cancel-check and persist every retrieval or stopping embedding receipt.

        An embedding the 31-day ceiling has no room for is not made (§32.108), and reads as
        any vector that did not come back: the words alone are searched.
        """
        await self.guard.check()
        assert self.c.embed is not None
        model = self.settings.embedding_model
        if model is None:
            raise ValueError("A research embedder requires its configured model to be cleared.")
        if not await self.turn.clear_compute(
            ComputePurpose.EMBEDDING,
            model=model,
            estimated_input_tokens=count_text(text),
            at=datetime.now(UTC),
        ):
            return corpus.Embedded(vectors=None, calls=())
        answered = await self.c.embed(text)
        for call in answered.calls:
            self.turn.record_call(call)
        await self.turn.persist()
        await self.guard.check()
        return answered

    async def _cover(
        self, evidence: Sequence[Evidence], *, replaying: bool = False
    ) -> float | None:
        """The semantic coverage after `evidence`, or None when it cannot be measured.

        Every passage is embedded once and summed into its source, so a document that arrived in
        two passages is one source here as it is everywhere else. A failure turns the semantic
        term off for the rest of the run rather than freezing the last number it produced — a
        stale coverage is a coverage that no longer describes what the run has read.
        """
        if not self.semantic_ok or self.query_vector is None or self.c.embed is None:
            return None
        for item in evidence:
            vector = await self._stop_embedding(item.text, cached_only=replaying)
            if vector is None:
                self.semantic_ok = False
                return None
            running = self.source_sums.get(item.source)
            if running is None:
                self.source_sums[item.source] = list(vector)
            else:
                for index, value in enumerate(vector):
                    running[index] += value
        if not self.source_sums:
            return None
        try:
            return semantic_coverage(
                self.query_vector, tuple(self.source_sums.values()), self.weights.min_sources
            )
        except ValueError:
            self.semantic_ok = False
            logger.warning("Invalid pooled stopping vector; retaining remaining research rounds")
            return None

    async def _research(self) -> None:
        checkpoint = self.checkpoint
        ceiling = self.settings.deep_research_batch_ceiling
        if checkpoint.stop is not None:
            return
        if not checkpoint.planned:
            await self._plan_run()
        stats = await self._load_statistics()

        while checkpoint.rounds_done < ceiling and checkpoint.stop is None:
            await self.guard.check()
            number = checkpoint.rounds_done + 1
            try:
                if not checkpoint.pending:
                    await self._set_tasks(number)
                all_cleared = await self._investigate(number, ceiling)
            except CostCeilingReachedError:
                # The student's 31-day ceiling has room for the report and no more: the
                # research ends here and the report is written from what was found (§12.3,
                # §32.108).
                checkpoint.stop = DeepResearchStopReason.CREDIT_CEILING.value
                checkpoint.capture(self.budget)
                await self._save()
                return
            if not all_cleared:
                # Part of the round did not fit under the ceiling. What the rest found is kept.
                checkpoint.stop = DeepResearchStopReason.CREDIT_CEILING.value

            shown = self.budget.round_evidence()
            searched = self.budget.searches_this_round > 0
            evidence = research_tools.evidence_of(shown)
            coverage = await self._cover(evidence)
            stats.observe_batch(evidence, searched=searched, coverage=coverage)
            checkpoint.rounds.append(
                RoundRecord(
                    number=number,
                    searched=searched,
                    passage_ids=tuple(passage.chunk_id for passage in shown),
                    coverage=coverage,
                )
            )
            checkpoint.capture(self.budget)
            confidence = stats.confidence(self.weights)
            if checkpoint.stop is not None:
                pass
            elif stats.satisfied(self.weights) and all(state.settled for state in self._standing()):
                checkpoint.stop = DeepResearchStopReason.SATURATED.value
            elif self.budget.exhausted:
                checkpoint.stop = DeepResearchStopReason.SEARCH_CEILING.value
            elif number >= ceiling:
                checkpoint.stop = DeepResearchStopReason.BATCH_CEILING.value

            await self._save(
                batches_completed=number, confidence=Decimal(str(round(confidence, 5)))
            )
            await self._progress(number, confidence)

    async def _investigate(self, number: int, ceiling: int) -> bool:
        """Run one round's tasks at once and keep what they established.

        Returns whether every task's calls fit under the cost ceiling. A task is left to end at
        its own next step rather than cancelled when another fails: a call cancelled in flight is
        paid for with nothing to show. What ends the round for all of them is raised once they have
        ended: a shutdown, a lost lease, a Cancel, or a failure that left no task's work to keep.
        """
        checkpoint = self.checkpoint
        self.budget.begin_round(number, ceiling - number + 1, tasks=len(checkpoint.pending))
        running = checkpoint.pending[: max(1, self.budget.round_queries_remaining)]
        shares = self.budget.split(len(running), rounds=ceiling)
        record = self._record()
        opening = self.prefix if record is None else (*self.prefix, record)
        outcomes = await asyncio.gather(
            *(
                self._run_task(task, share, opening, number)
                for task, share in zip(running, shares, strict=True)
            ),
            return_exceptions=True,
        )
        failures = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
        for failure in failures:
            if not isinstance(failure, InferenceError):
                raise failure
        self.budget.absorb(shares)
        await self._leave_out_withdrawn(shares)
        refused = [failure for failure in failures if isinstance(failure, CostCeilingReachedError)]
        if len(failures) == len(outcomes):
            # Every task's part of the trail still ends in its note, before the round does.
            await self._note(
                number,
                [TaskRecord(round=number, task=task, finished=False) for task in running],
                [None] * len(running),
            )
            raise (refused or failures)[0]

        finished: list[TaskRecord] = []
        summaries: list[str | None] = []
        calls = dropped = 0
        for task, share, outcome in zip(running, shares, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                logger.warning("A research task failed; its round goes on", exc_info=outcome)
                calls += share.searches_this_round
                finished.append(TaskRecord(round=number, task=task, finished=False))
                summaries.append(None)
                continue
            note = read_note(outcome.final.message.content, tuple(share.gathered.values()))
            calls += outcome.tool_calls_made
            dropped += note.dropped
            finished.append(
                TaskRecord(
                    round=number,
                    task=task,
                    finished=True,
                    findings=note.findings,
                    missing=note.missing,
                )
            )
            summaries.append(_sentence(note))
        self.budget.calls_remaining = max(0, self.budget.calls_remaining - calls)
        checkpoint.tasks.extend(finished)
        checkpoint.pending = checkpoint.pending[len(running) :]
        await self._note(number, finished, summaries)
        logger.info(
            "Deep Research round finished",
            extra={
                "deep_research_run_id": str(self.claimed.run_id),
                "research_round": number,
                "research_tasks": len(running),
                "research_tasks_failed": len(failures),
                "research_searches": self.budget.searches_this_round,
                "research_findings_kept": sum(len(done.findings) for done in finished),
                "research_findings_dropped": dropped,
            },
        )
        return not refused

    async def _withdrawn(self, documents: Collection[uuid.UUID]) -> Collection[uuid.UUID]:
        """Which of these the run may no longer rest on (`retraction.withdrawn`, §32.164).

        None where it cannot be read, or not within `CHECK_SECONDS`: every search has already left
        out what it knew of, and a run is not lost to one failed read."""
        user_id = None if self.claimed.shared else self.claimed.user_id
        try:
            async with asyncio.timeout(CHECK_SECONDS):
                return await retraction.withdrawn(self.c.database, documents, user_id=user_id)
        except Exception:
            logger.warning(
                "A run's evidence could not be checked for retractions",
                exc_info=True,
                extra={"deep_research_run_id": str(self.claimed.run_id)},
            )
            return ()

    async def _leave_out_withdrawn(self, shares: Sequence[ResearchBudget] = ()) -> None:
        """Take what rests on a paper retracted since it was shown out of the run: its passages, in
        `shares` too, and every finding that quotes one. Before a round's notes are read, so none
        of them is kept for it, and before the report is written."""
        gone = await self._withdrawn({p.document_id for p in self.budget.gathered.values()})
        if not gone:
            return
        lost = self.budget.leave_out(gone)
        for share in shares:
            share.leave_out(gone)
        self.checkpoint.tasks = [
            replace(
                done,
                findings=tuple(
                    finding
                    for finding in done.findings
                    if lost.isdisjoint(quote.chunk_id for quote in finding.quotes)
                ),
            )
            for done in self.checkpoint.tasks
        ]

    async def _note(
        self, number: int, finished: Sequence[TaskRecord], summaries: Sequence[str | None]
    ) -> None:
        """Close each task's part of the trail with its note: its sentence for the student, where
        its sub-question stands now that the round's findings are counted, and where every other
        listed one does — a task on the question as a whole can move any of them."""
        states = {state.number: _state_of(state) for state in self._standing()}
        await self.trail.notes(
            number,
            [
                (record.task.angle, summary, states.get(record.task.angle))
                for record, summary in zip(finished, summaries, strict=True)
            ],
            states,
        )

    async def _run_task(
        self,
        task: ResearchTask,
        share: ResearchBudget,
        opening: tuple[WireMessage, ...],
        number: int,
    ) -> ToolLoopResult:
        """One task, in a context of its own: the question, the record, and its brief."""
        context = (
            replace(self.search_context, eligible=SCHOLARLY_SOURCES)
            if task.scholarly_only
            else self.search_context
        )
        search = build_search_tool(
            self.c.knowledge,
            context=context,
            budget=share,
            observer=self.trail.for_task(number, task.angle),
        )
        request = InferenceRequest(
            messages=(*opening, WireMessage.user(task_brief(task, self.plan.angles))),
            purpose=Purpose.DEEP_RESEARCH_ROUND,
            effort=effort_for(Purpose.DEEP_RESEARCH_ROUND, self.dial, self.c.client.levels),
        )
        outcome = await run_tool_loop(
            self.turn,
            messages=request.messages,
            purpose=request.purpose,
            effort=request.effort,
            tools=ToolRunSet((search, self.skill_tool)),
            call_ceiling=share.calls_remaining,
            default_timeout_seconds=self.settings.tool_call_timeout_seconds,
            should_stop=self.guard.stopped,
        )
        # The note is what the record, the trail and so every later call read of this task.
        written = outcome.final.message
        note = await self._guarded(request, outcome.messages).text(written.content)
        outcome.final = replace(outcome.final, message=replace(written, content=note))
        return outcome

    async def _progress(self, batches: int, confidence: float) -> None:
        event = research_progress(
            batches_completed=batches,
            confidence=confidence,
            run_id=str(self.claimed.run_id),
            status="running",
        )
        try:
            await self.c.stream.publish(str(self.claimed.run_id), event)
            await self.c.activity.publish(str(self.claimed.thread_id), event)
        except Exception:
            logger.warning("A run's progress could not be published", exc_info=True)

    # ------------------------------------------------------------------ the report ---

    async def _report(self) -> _Report:
        """§12.3's final pass, §10.12's citation guarantee applied to the whole run's report.

        Each draft is checkpointed the moment it exists, so a run interrupted after the report
        was written — the most expensive call it makes — delivers that report on resumption
        rather than writing another.
        """
        checkpoint = self.checkpoint
        if checkpoint.stop is None:
            checkpoint.stop = DeepResearchStopReason.BATCH_CEILING.value
        self.turn.release_protection()
        if checkpoint.draft is None:
            # Not once there is a draft: its citations are numbered by the passages it was given.
            await self._leave_out_withdrawn()
            # A saved paper stays. One found before its retraction was known does not say so yet.
            shown = self.budget.gathered
            said = await retraction.noted(self.c.database, tuple(shown.values()))
            self.budget.gathered = dict(zip(shown, said, strict=True))
            checkpoint.capture(self.budget)
        gathered: tuple[Passage, ...] = tuple(self.budget.gathered.values())
        rendered = passages.block(list(gathered), evidence_only=True)
        body = rendered if rendered is not None else "No passages were retrieved."
        instruction = skill_library.fold(
            skill_library.recall(checkpoint.skills), SYNTHESIS_INSTRUCTION
        )
        record = self._record(report=True)
        evidence = body if record is None else f"{body}\n\n{record.content}"
        base = (*self.prefix, WireMessage.user(f"{evidence}\n\n{instruction}"))
        effort = effort_for(Purpose.DEEP_RESEARCH_SYNTHESIS, self.dial, self.c.client.levels)

        if checkpoint.draft is None:
            await self.guard.check()
            await self.trail.writing(checkpoint.rounds_done)
            request = InferenceRequest(
                messages=base, purpose=Purpose.DEEP_RESEARCH_SYNTHESIS, effort=effort
            )
            checkpoint.draft = await self._guarded(request).text(
                answer_of(await self.turn.complete(request))
            )
            checkpoint.draft_attempts = 1
            await self._save()

        async with self.c.database.session() as session:
            chunks = await corpus.chunk_texts(session, tuple(p.chunk_id for p in gathered))

        current = checkpoint.draft
        while True:
            verification = citation_rules.verify(current, list(gathered), chunks)
            citation_rules.log_outcome(verification, attempt=checkpoint.draft_attempts)
            checked = verification.citations
            if verification.passed:
                break
            if checkpoint.draft_attempts >= MAX_CITATION_ATTEMPTS:
                current = citation_rules.strip_all(current, gathered)
                checked = citation_rules.withdrawn(checked)
                break
            await self.guard.check()
            correction = await asyncio.to_thread(
                citation_rules.corrective, verification.violations, list(gathered)
            )
            corrective = InferenceRequest(
                messages=(*base, WireMessage.assistant(current), WireMessage.user(correction)),
                purpose=Purpose.DEEP_RESEARCH_SYNTHESIS,
                effort=effort,
            )
            try:
                # Eulen's own error to correct, so Eulen's cost (§18.9 Group B) — made only
                # while the student's absorbed budget can cover it.
                current = await self._guarded(corrective).text(
                    answer_of(
                        await self.turn.complete(
                            corrective, absorbed=AbsorbedCause.CITATION_REGENERATION
                        )
                    )
                )
            except InferenceError:
                current = citation_rules.strip_all(current, gathered)
                checked = citation_rules.withdrawn(checked)
                break
            checkpoint.draft = current
            checkpoint.draft_attempts += 1
            await self._save()
        return _Report(text=citation_rules.strip_bare(current, gathered), citations=checked)

    # ------------------------------------------------------------------------ endings ---

    async def _lock(self, session: AsyncSession) -> DeepResearchRun:
        """The run, row-locked — or `LeaseLostError` if it is no longer this executor's."""
        run = await session.get(DeepResearchRun, self.claimed.run_id, with_for_update=True)
        if (
            run is None
            or run.status is not DeepResearchStatus.RUNNING
            or not runs.holds(run, self.claimed.token)
        ):
            raise runs.LeaseLostError
        return run

    async def _lock_to_charge(self, session: AsyncSession) -> DeepResearchRun:
        """The run, for an ending its student pays for. A call an earlier executor still had out
        when this one took over may have been filed since, and is Eulen's too."""
        run = await self._lock(session)
        await absorb_lines(session, self.turn.reservation.id, *self.claimed.lost)
        return run

    async def _complete(self, report: _Report) -> Outcome:
        """Deliver the report, complete the run and charge it: one transaction.

        The cancellation request is read under the same row lock the cancel route writes it
        under, so a run is completed or cancelled and never both, and a report is never
        delivered after a Cancel was honoured. Settlement is last, so the only failure that
        can separate it from the delivery is the commit itself — and then neither happened.
        """
        now = datetime.now(UTC)
        message_id: uuid.UUID | None = None
        delivered_in: uuid.UUID | None = None
        notice: Notification | None = None
        async with self.c.database.session() as session:
            run = await self._lock_to_charge(session)
            if run.cancel_requested_at is not None:
                await self._finish_cancelled(session, run, now)
            else:
                # Where the thread is *now* decides where a report lands (§16.5) — unless the run
                # searched while it was private and it has been shared since: those rounds may
                # have read the student's own uploads, which a shared thread never shows, so the
                # report goes to their own copy rather than in front of the group (§16.5.1).
                # Read under the thread's lock, which a share takes too.
                thread = await session.get(Thread, run.thread_id, with_for_update=True)
                private = (
                    self.checkpoint.read_private
                    and thread is not None
                    and thread.shared_thread_id is not None
                )
                message = await chat_service.deliver(
                    session,
                    run.thread_id,
                    author=run.user_id,
                    content=report.text,
                    title=run.query,
                    private=private,
                    skills=skill_library.identifiers(skill_library.recall(self.checkpoint.skills)),
                )
                chat_service.record_citations(session, message.id, report.citations)
                run.status = DeepResearchStatus.COMPLETED
                run.stop_reason = DeepResearchStopReason(
                    self.checkpoint.stop or DeepResearchStopReason.BATCH_CEILING.value
                )
                run.message_id = message.id
                run.finished_at = now
                run.checkpoint = self.checkpoint.to_json()
                runs.surrender(run)
                await self.c.credits.settle(
                    session,
                    self.claimed.subscription,
                    reservation=self.turn.reservation,
                    calls=self.turn.recorded,
                    resolved=self.turn.resolved,
                    unresolved=self.turn.unresolved,
                    at=now,
                )
                message_id, delivered_in = message.id, message.thread_id
                report_back = await _report_origin(
                    session, self.checkpoint.origin, "completed", message.id
                )
                if report_back is not None and self.c.notifier is not None:
                    notice = await self.c.notifier.record_for(
                        session,
                        self.claimed.user_id,
                        category=NotificationCategory.AGENT_TASK_RESULT,
                        payload=report_back,
                    )
            batches, confidence = run.batches_completed, float(run.confidence or 0)
        status = "completed" if message_id is not None else "cancelled"
        if message_id is not None:
            await self._stream_report(report.text)
        await self._announce(status, batches, confidence, message_id, delivered_in)
        await _notify_origin(self.c, notice)
        return Outcome(status)

    async def _stream_report(self, text: str) -> None:
        """The delivered report, on the run's own stream, as `delta`s ahead of its `done`
        (`trail.stream_delivered`): only now, once it has passed the citation check and its
        delivery is committed."""
        await trail.stream_delivered(
            self.c.stream,
            self.claimed.run_id,
            text,
            failure="A run's report could not be streamed; its message holds it",
            extra={"deep_research_run_id": str(self.claimed.run_id)},
        )

    async def _finish_cancelled(
        self, session: AsyncSession, run: DeepResearchRun, now: datetime
    ) -> None:
        await _close_cancelled(
            self.c.credits, session, run, self.claimed.subscription, at=now, turn=self.turn
        )

    async def _cancel(self) -> Outcome:
        """The student cancelled: charge for the work done, deliver nothing."""
        now = datetime.now(UTC)
        async with self.c.database.session() as session:
            run = await self._lock_to_charge(session)
            await self._finish_cancelled(session, run, now)
            batches, confidence = run.batches_completed, float(run.confidence or 0)
        await self._announce("cancelled", batches, confidence, None)
        return Outcome("cancelled")

    async def _fail(self) -> Outcome:
        """The run failed on Eulen's or the provider's side: nothing is charged, and what it
        had cost is recorded as Eulen's (§20.5)."""
        now = datetime.now(UTC)
        notice: Notification | None = None
        try:
            async with self.c.database.session() as session:
                run = await self._lock(session)
                run.status = DeepResearchStatus.FAILED
                run.stop_reason = DeepResearchStopReason.FAILED
                run.finished_at = now
                run.checkpoint = self.checkpoint.to_json()
                runs.surrender(run)
                await self.c.credits.release(
                    session,
                    self.claimed.subscription,
                    reservation=self.turn.reservation,
                    calls=self.turn.recorded,
                    resolved=self.turn.resolved,
                    unresolved=self.turn.unresolved,
                    at=now,
                )
                report_back = await _report_origin(session, self.checkpoint.origin, "failed", None)
                if report_back is not None and self.c.notifier is not None:
                    notice = await self.c.notifier.record_for(
                        session,
                        self.claimed.user_id,
                        category=NotificationCategory.AGENT_TASK_RESULT,
                        payload=report_back,
                    )
                batches, confidence = run.batches_completed, float(run.confidence or 0)
        except runs.LeaseLostError:
            return Outcome("lost")
        await self._announce("failed", batches, confidence, None)
        await _notify_origin(self.c, notice)
        return Outcome("failed")

    async def _yield_lease(self) -> None:
        """Hand the run back, still `running`, for the next executor to continue.

        A call that failed or was cut off is not on the ledger until something writes it, and
        the next executor knows nothing of it."""
        try:
            await self.turn.persist()
            async with self.c.database.session() as session:
                run = await session.get(DeepResearchRun, self.claimed.run_id, with_for_update=True)
                if run is not None and runs.holds(run, self.claimed.token):
                    runs.surrender(run)
        except Exception:
            logger.warning(
                "A run's lease could not be handed back; it lapses by itself",
                exc_info=True,
                extra={"deep_research_run_id": str(self.claimed.run_id)},
            )

    async def _announce(
        self,
        status: str,
        batches: int,
        confidence: float,
        message_id: uuid.UUID | None,
        delivered_in: uuid.UUID | None = None,
    ) -> None:
        await announce(
            self.c,
            self.claimed.run_id,
            self.claimed.thread_id,
            self.claimed.user_id,
            status,
            batches=batches,
            confidence=confidence,
            message_id=message_id,
            delivered_in=delivered_in,
            in_app=self.claimed.in_app,
        )


async def execute(
    run_id: uuid.UUID, collaborators: RunCollaborators, *, final_attempt: bool = True
) -> Outcome:
    """The worker job body: claim the run, research, report, and end it exactly once.

    Idempotent against a redelivery (§24.3): a run that is terminal is left alone, one another
    executor holds is left to it, and one an earlier executor left part-way is continued from
    its checkpoint. `final_attempt` is whether the job will not be retried if this raises: on
    any attempt but the last a failure hands the lease back and re-raises, so the retry
    resumes; on the last it fails the run, which is charged nothing.
    """
    claimed = await _claim(run_id, collaborators)
    if isinstance(claimed, Outcome):
        return claimed
    return await _Execution(collaborators, claimed).run(final_attempt=final_attempt)


__all__ = [
    "BATCH_INSTRUCTION_TEMPLATE",
    "PLANNING_INSTRUCTION",
    "SYNTHESIS_INSTRUCTION",
    "Channels",
    "DeepResearchPlan",
    "Outcome",
    "RunCollaborators",
    "announce",
    "execute",
    "request_cancel",
    "skills_of",
    "start",
]
