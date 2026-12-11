"""What a Deep Research run has been asked to find, and what it has actually established
(§12.3).

A run's question is split into sub-questions ("angles"), and the work into **tasks**, each
serving one of them. A task ends in a note. This module reads that note against the passages the
task was shown and keeps only what they literally say, so everything a later task, the next plan
or the report is told "has been established" rests on a quotation code has found in a source.

**Nothing here asks a model anything.** Which sub-questions are supported, which have been looked
into and came back empty, and whether any is still owed a look are computed from the kept
findings, for the reason §12.3 computes the stop condition: a model asked whether its own work is
complete says yes.

**What the check proves, and what it does not.** A kept finding's quotation is in the passage it
is attributed to (`text.contains`, the report's own citation rule, §10.12). Whether the sentence
around it is a fair reading of those words is not something a substring can show, so the report is
always written from the passages, with the findings as its map to them.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from pydantic import BaseModel

from eulen.knowledge import text as text_tools
from eulen.knowledge.citations import QUOTATION_MARKS
from eulen.knowledge.passages import Passage

TASKS_PER_ROUND: Final = 3
"""The most investigations one round runs at once. A run may ask `deep_research_query_budget`
searches in all, so a wider round would leave each task less than one search of its own."""

MAX_ANGLES: Final = 8
"""The most sub-questions a run keeps, those its evidence raised included."""

FINDINGS_PER_TASK: Final = 6
MAX_LINE_CHARACTERS: Final = 600
"""A note's line longer than this is not one finding. It is dropped rather than cut, because a
cut line could lose the quotation that supports it."""

MINIMUM_QUOTED_WORDS: Final = 3
"""A shorter span in quotation marks is a term or a title being named, not evidence: one or two
words would be found in almost any passage on the subject."""

SUPPORTING_SOURCES: Final = 2
"""How many distinct sources settle a sub-question: one source's word is a lead."""

ATTEMPTS_PER_ANGLE: Final = 2
"""How many finished tasks a sub-question is owed before finding too little is itself the
answer, and the report says so."""


class ResearchTask(BaseModel):
    """One bounded piece of a run's research, as the plan sets it.

    Every field but the question has a default, so a plan that leaves one out is still a plan."""

    angle: int = 0
    """The sub-question this serves, counted from 1; 0 is the question as a whole."""

    question: str = ""
    look_for: str = ""
    boundary: str = ""
    """What is left to the other tasks, which is what keeps two of them from doing one job."""

    deliverable: str = ""
    scholarly_only: bool = False
    """Whether general web pages are left out of this task's searches (enforced in
    `research_tools`, not requested)."""


@dataclass(frozen=True, slots=True)
class Quote:
    text: str
    chunk_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class Finding:
    """One line of a task's note whose every quotation was found in a passage it was shown."""

    text: str
    quotes: tuple[Quote, ...]


@dataclass(frozen=True, slots=True)
class Note:
    """A task's note, read: what it established, what it says is missing, what was dropped."""

    findings: tuple[Finding, ...] = ()
    missing: str = ""
    dropped: int = 0


@dataclass(frozen=True, slots=True)
class TaskRecord:
    """One task a round ran, and what came of it."""

    round: int
    task: ResearchTask
    finished: bool
    """False for a task the provider failed: it established nothing and is not an attempt."""

    findings: tuple[Finding, ...] = ()
    missing: str = ""


@dataclass(frozen=True, slots=True)
class AngleState:
    """Where one sub-question stands, computed from the tasks that served it."""

    number: int
    angle: str
    attempts: int
    findings: tuple[Finding, ...]
    sources: int
    """Distinct documents behind the findings: two passages of one book are one source."""

    missing: str

    @property
    def settled(self) -> bool:
        return self.sources >= SUPPORTING_SOURCES or self.attempts >= ATTEMPTS_PER_ANGLE


_QUOTED: Final = re.compile(
    "|".join(
        f"{re.escape(opening)}([^{re.escape(closing)}]+){re.escape(closing)}"
        for opening, closing in QUOTATION_MARKS
    )
)
_BULLET: Final = re.compile(r"^\s*(?:[-*•]|\d{1,2}[.)])\s+")
_MISSING: Final = re.compile(r"^\W*missing\W*?:\W*(.*)$", re.IGNORECASE)
_NOTHING_MISSING: Final = frozenset({"", "nothing", "none", "n/a"})
_MARKER: Final = re.compile(r"\s*\[\s*\d[^\]\n]*\]")
"""A bracketed number. Passages are numbered afresh in every search result, so a number a task
wrote means nothing outside it; the quotation is what identifies the passage."""


def quotations(line: str) -> tuple[str, ...]:
    """The spans of a line that are quoted as evidence, in order."""
    found = (next(group for group in match.groups() if group) for match in _QUOTED.finditer(line))
    return tuple(quote for quote in found if len(quote.split()) >= MINIMUM_QUOTED_WORDS)


def read_note(note: str, shown: Sequence[Passage]) -> Note:
    """Keep the lines of a task's note that its passages support, word for word.

    A line is kept when it quotes something and everything it quotes is in a passage the task was
    shown; a list item that quotes nothing, or quotes words no passage has, is dropped and
    counted. Prose around the list is neither: it claims nothing the record would carry.
    """
    findings: list[Finding] = []
    missing = ""
    dropped = 0
    for raw in note.splitlines():
        line = _MARKER.sub("", _BULLET.sub("", raw)).strip()
        if not line:
            continue
        said = _MISSING.match(line)
        if said is not None:
            text = said.group(1).strip()
            if text.rstrip(".").casefold() not in _NOTHING_MISSING:
                missing = text[:MAX_LINE_CHARACTERS]
            continue
        quoted = quotations(line)
        if not quoted:
            dropped += _BULLET.match(raw) is not None
            continue
        sources = [_source_of(quote, shown) for quote in quoted]
        if (
            len(line) > MAX_LINE_CHARACTERS
            or len(findings) >= FINDINGS_PER_TASK
            or any(source is None for source in sources)
        ):
            dropped += 1
            continue
        findings.append(
            Finding(
                text=line,
                quotes=tuple(
                    Quote(text=quote, chunk_id=source.chunk_id)
                    for quote, source in zip(quoted, sources, strict=True)
                    if source is not None
                ),
            )
        )
    return Note(findings=tuple(findings), missing=missing, dropped=dropped)


def _source_of(quote: str, shown: Sequence[Passage]) -> Passage | None:
    return next((p for p in shown if text_tools.contains(p.text, quote) >= 0), None)


def assess(
    angles: Sequence[str],
    records: Sequence[TaskRecord],
    passages: Mapping[uuid.UUID, Passage],
) -> tuple[AngleState, ...]:
    """Where every sub-question stands after the tasks so far.

    A task that took the question as a whole (angle 0) looked into all of them, so it is an
    attempt at each; which of them its findings answer is not recorded, so they support none by
    name (`general_findings`).
    """
    states: list[AngleState] = []
    for number, angle in enumerate(angles, start=1):
        finished = [r for r in records if r.finished and r.task.angle in (0, number)]
        own = [r for r in finished if r.task.angle == number]
        found = _distinct([finding for record in own for finding in record.findings])
        states.append(
            AngleState(
                number=number,
                angle=angle,
                attempts=len(finished),
                findings=found,
                sources=len(
                    {
                        passages[quote.chunk_id].document_id
                        for finding in found
                        for quote in finding.quotes
                        if quote.chunk_id in passages
                    }
                ),
                missing=next((r.missing for r in reversed(own)), ""),
            )
        )
    return tuple(states)


def general_findings(records: Sequence[TaskRecord]) -> tuple[Finding, ...]:
    """What the tasks that took the question as a whole established."""
    return _distinct([f for r in records if r.finished and r.task.angle == 0 for f in r.findings])


def _distinct(findings: Sequence[Finding]) -> tuple[Finding, ...]:
    """Findings with one entry per set of quotations: two tasks that quoted the same words found
    one thing, however each put it."""
    kept: dict[tuple[str, ...], Finding] = {}
    for finding in findings:
        key = tuple(text_tools.comparable(quote.text).casefold() for quote in finding.quotes)
        kept.setdefault(key, finding)
    return tuple(kept.values())


def question_key(question: str) -> str:
    """A question's identity for telling a repeat from a new one: case and spacing aside."""
    return " ".join(question.split()).casefold()


def extend_angles(angles: Sequence[str], raised: Sequence[str]) -> list[str]:
    """The sub-questions with the new ones the evidence raised, up to `MAX_ANGLES`."""
    extended = list(angles)
    known = {question_key(angle) for angle in extended}
    for angle in raised:
        key = question_key(angle)
        if key and key not in known and len(extended) < MAX_ANGLES:
            known.add(key)
            extended.append(" ".join(angle.split()))
    return extended


def accept_tasks(
    proposed: Sequence[ResearchTask],
    angles: list[str],
    records: Sequence[TaskRecord],
) -> list[ResearchTask]:
    """The proposed tasks a round will run, at most `TASKS_PER_ROUND`.

    Dropped: a task with no question, and one whose question a finished task already took or
    another proposal repeats. A task that names no existing sub-question raises its own, added
    to `angles` while there is room, so its findings have somewhere to be counted.
    """
    taken = {question_key(record.task.question) for record in records if record.finished}
    accepted: list[ResearchTask] = []
    for task in proposed:
        key = question_key(task.question)
        if not key or key in taken or len(accepted) >= TASKS_PER_ROUND:
            continue
        number = task.angle
        if not 1 <= number <= len(angles):
            if len(angles) >= MAX_ANGLES:
                continue
            angles.append(" ".join(task.question.split()))
            number = len(angles)
        taken.add(key)
        accepted.append(task.model_copy(update={"angle": number}))
    return accepted


def tasks_for_gaps(states: Sequence[AngleState]) -> list[ResearchTask]:
    """One task for each sub-question still owed a look, the least supported first — what a round
    does when no usable plan for it was made."""
    owed = sorted(
        (state for state in states if not state.settled),
        key=lambda state: (state.sources, state.attempts, state.number),
    )
    return [
        ResearchTask(angle=state.number, question=state.angle, look_for=state.missing)
        for state in owed[:TASKS_PER_ROUND]
    ]


__all__ = [
    "ATTEMPTS_PER_ANGLE",
    "FINDINGS_PER_TASK",
    "MAX_ANGLES",
    "MAX_LINE_CHARACTERS",
    "MINIMUM_QUOTED_WORDS",
    "SUPPORTING_SOURCES",
    "TASKS_PER_ROUND",
    "AngleState",
    "Finding",
    "Note",
    "Quote",
    "ResearchTask",
    "TaskRecord",
    "accept_tasks",
    "assess",
    "extend_angles",
    "general_findings",
    "question_key",
    "quotations",
    "read_note",
    "tasks_for_gaps",
]
