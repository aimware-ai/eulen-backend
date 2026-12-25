"""What a Deep Research run has been asked to find, and what it has actually established
(§12.3).

## Model Experience

**Model-visible text:** the field names of `ResearchTask`, which the plan and every next plan
answer with, and `FIGURES_NOT_FOUND`, the mark on a finding that states a figure its source does
not. The findings themselves are the model's own lines, shown again by
`deep_research.research_record`.

**Token effect:** sets how much there is to show. At most `TASKS_PER_ROUND` tasks a round,
`MAX_ANGLES` sub-questions and `FINDINGS_PER_TASK` findings of `MAX_LINE_CHARACTERS` each; the
record built from them is kept near `deep_research.RECORD_CHARACTERS`.

**KV cache effect:** none of its own. The record is rewritten each round and trails the prefix
every call of a run shares (`deep_research`).

---

A run's question is split into sub-questions ("angles"), and the work into **tasks**, each
serving one of them. A task ends in a note. This module reads that note against the passages the
task was shown and keeps only what they literally say, so everything a later task, the next plan
or the report is told "has been established" rests on a quotation code has found in a source.

**Nothing here asks a model anything.** Which sub-questions are supported, which have been looked
into and came back empty, and whether any is still owed a look are computed from the kept
findings, for the reason §12.3 computes the stop condition: a model asked whether its own work is
complete says yes.

**What the check proves, and what it does not.** A kept finding's quotation is in the passage it
is attributed to (`text.contains`, the report's own citation rule, §10.12). A figure in the words
around it that the source does not contain is marked, not dropped: it may be a fair conversion or
an invention, and the report is told to look. Whether the rest of the sentence is a fair reading is
not something a comparison of strings can show, so the report is always written from the passages,
with the findings as its map to them.
"""

from __future__ import annotations

import re
import unicodedata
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
    """A task's note, read: what it established, what it says is missing, what was dropped, and
    the sentence it wrote for the student (`summary`, empty where it wrote none that is usable)."""

    findings: tuple[Finding, ...] = ()
    missing: str = ""
    dropped: int = 0
    summary: str = ""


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
        f"{opening}([^{closing}]{{1,{MAX_LINE_CHARACTERS}}}){closing}"
        for opening, closing in QUOTATION_MARKS
    )
)
_BULLET: Final = re.compile(r"^\s*(?:[-*•]|\d{1,2}[.)])\s+")
_MISSING: Final = re.compile(r"^\W*missing\W*?:\W*(.*)$", re.IGNORECASE)
_SUMMARY_LABEL: Final = r"(?:summary|الملخص|ملخص)"
_SUMMARY: Final = re.compile(rf"^\W*{_SUMMARY_LABEL}\W*?:[\s*_]*+((?:.*[^\s*_])?)", re.IGNORECASE)
"""The note's last line, its sentence for the student; markdown emphasis around it is not part of
it. The label is asked for in English, and accepted in Arabic as well."""
_BRACKETED_NUMBER: Final = r"\[\s*\d[^\]\n]{0,200}\]"
_SUMMARY_WITHIN: Final = re.compile(
    rf"(?:(?<=[.!?؟])|(?<![*_])[*_]+)(?:\s*{_BRACKETED_NUMBER})*\s*"
    rf"{_SUMMARY_LABEL}[*_]*\s*:[\s*_]*",
    re.IGNORECASE,
)
"""A summary run onto the end of the `Missing:` line rather than given a line of its own: the label
after a sentence's end or behind emphasis, so a gap that merely mentions a summary ("a chapter
summary: not found") stays the gap. The gap's own passage number may stand between the two."""
_INTERNAL: Final = re.compile(
    r"\[\s*\d"
    r"|\b(?:I|we)\s+(?:searched|queried|looked\s+up)\b"
    r"|\b(?:my|our)\s+(?:search(?:es)?|quer(?:y|ies)|tools?)\b"
    r"|\bthe\s+(?:search(?:es)?|passages?|snippets?|search\s+tool|tool)\b"
    r"|\bthe\s+quer(?:y|ies)\s+(?:I|we|returned|found|made|ran|run|gave|showed)\b"
    r"|\bsearch\s+(?:results?|tool|engine)\b"
    r"|\bno\s+(?:search|query)\b"
    r"|عمليات البحث|محرك البحث|أداة البحث|نتائج البحث",
    re.IGNORECASE,
)
"""What a sentence for the student must not contain: a citation marker, or a phrase about the run's
own work — its searches, queries, tools or passages — rather than about what it found (§26.3). It
looks for the run speaking of itself, not for the words, so a sentence about indexes or databases
as a subject is shown. A cheap guard, not a classifier: it withholds a sentence that may be fine
rather than show one that is not."""
_NOTHING_MISSING: Final = frozenset(
    {"", "nothing", "none", "n/a", "لا شيء", "لاشيء", "لا شىء", "لا يوجد"}
)
"""A gap that is no gap. The label is asked for in English (`deep_research.NOTE_INSTRUCTION`), and
a note written in Arabic may answer it in Arabic."""
_CLOSING: Final = " \t.!?؟۔،,؛;"
"""Sentence punctuation in either script, which says nothing about whether a gap is one."""
_MARKER: Final = re.compile(rf"(?<!\s)\s*{_BRACKETED_NUMBER}")
"""A bracketed number. Passages are numbered afresh in every search result, so a number a task
wrote means nothing outside it; the quotation is what identifies the passage."""


_FIGURE: Final = re.compile(r"\d+(?:[.,\u066b\u066c]\d+)*")
_GROUPED: Final = re.compile(r"[,\u066c](?=\d{3}(?!\d))")
"""A separator of thousands, as against a decimal comma."""

FIGURES_NOT_FOUND: Final = "(not in the quoted source: {figures})"

MAX_SUMMARY_CHARACTERS: Final = 300
"""How long the sentence a note writes for the student may be. A longer one is not one sentence,
and is dropped rather than cut, for `MAX_LINE_CHARACTERS`' reason: a cut sentence can say
something the whole one did not."""


def _figures(text: str) -> dict[str, str]:
    """The numbers in `text` by value, each with how it was written: `1,200` and `١٢٠٠` are one."""
    found: dict[str, str] = {}
    for match in _FIGURE.finditer(text):
        value = re.sub(r"[,\u066b\u066c]", ".", _GROUPED.sub("", match.group()))
        digits = "".join(c if c == "." else str(unicodedata.decimal(c)) for c in value)
        found.setdefault(digits, match.group())
    return found


def _unsupported_figures(line: str, sources: Sequence[Passage]) -> tuple[str, ...]:
    """The figures a finding states in its own words that nothing it quotes from contains."""
    stated = _figures(_QUOTED.sub(" ", line))
    present = _figures(" ".join(f"{source.document_title} {source.text}" for source in sources))
    return tuple(written for value, written in stated.items() if value not in present)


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
    summary = ""
    dropped = 0
    awaiting = False
    for raw in note.splitlines():
        if not raw.strip():
            continue
        unmarked = _BULLET.sub("", raw).strip()
        if awaiting:
            awaiting = False
            # `Summary:` alone on its line, and the sentence on the next — unless the next line is
            # the note's own (a finding, a gap, another label), which is read as it always is.
            if not (
                _BULLET.match(raw)
                or quotations(unmarked)
                or _MISSING.match(unmarked)
                or _SUMMARY.match(unmarked)
            ):
                summary = _summary(unmarked)
                continue
        line = _MARKER.sub("", unmarked).strip()
        summarised = _SUMMARY.match(unmarked)
        if summarised is not None:
            summary = _summary(summarised.group(1))
            awaiting = not summarised.group(1).strip()
            continue
        said = _MISSING.match(line)
        if said is not None:
            within = _SUMMARY_WITHIN.search(unmarked)
            if within is not None:
                line = _MARKER.sub("", unmarked[: within.start()]).strip()
                summary = _summary(unmarked[within.end() :])
            text = line[said.start(1) :].strip()
            if text.rstrip(_CLOSING).casefold() not in _NOTHING_MISSING:
                missing = text[:MAX_LINE_CHARACTERS]
            continue
        quoted = quotations(line)
        if not quoted:
            dropped += _BULLET.match(raw) is not None
            continue
        sources = [source for quote in quoted if (source := _source_of(quote, shown)) is not None]
        if (
            len(line) > MAX_LINE_CHARACTERS
            or len(findings) >= FINDINGS_PER_TASK
            or len(sources) < len(quoted)
        ):
            dropped += 1
            continue
        unsupported = _unsupported_figures(line, sources)
        if unsupported:
            line = f"{line} {FIGURES_NOT_FOUND.format(figures=', '.join(unsupported))}"
        findings.append(
            Finding(
                text=line,
                quotes=tuple(
                    Quote(text=quote, chunk_id=source.chunk_id)
                    for quote, source in zip(quoted, sources, strict=True)
                ),
            )
        )
    return Note(findings=tuple(findings), missing=missing, dropped=dropped, summary=summary)


def _summary(said: str) -> str:
    """The note's sentence for the student, as they are shown it: on one line, or nothing where it
    is too long to be the one sentence it was asked for, or where it cites a passage or speaks of
    how the work was done (`_INTERNAL`)."""
    sentence = " ".join(said.strip().strip("*_").split())
    if len(sentence) > MAX_SUMMARY_CHARACTERS or _INTERNAL.search(sentence):
        return ""
    return sentence


def summary_line(line: str) -> str | None:
    """What a `Summary:` line says — empty for the label alone — or `None` for a line that is not
    one. The label is read as `read_note` reads it, so a Council take's closing line
    (`council_trail.split_conclusion`) is recognised exactly as a task note's is."""
    said = _SUMMARY.match(_BULLET.sub("", line).strip())
    return None if said is None else said.group(1)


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
    "FIGURES_NOT_FOUND",
    "FINDINGS_PER_TASK",
    "MAX_ANGLES",
    "MAX_LINE_CHARACTERS",
    "MAX_SUMMARY_CHARACTERS",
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
    "summary_line",
    "tasks_for_gaps",
]
