"""A Council session's activity trail: what its student is shown while it deliberates (§13.2).

A deliberation takes minutes. Since Council became a mode of Chat (founder, 2026-12-15) it runs
in the background of the thread it was asked in, and the trail is what that thread shows of it in
the student's terms: the perspectives convened, each one's take as it is kept and its review of
the others, a sentence for each where one can be shown, and the moment the answer begins to be
written. Every step is published on the session's own stream as it happens
(`EventKind.COUNCIL_TRAIL`) and kept, so a page opened later reads the same steps
(`GET /v1/council/sessions/{id}/trail`). The machinery a trail needs — ordered publishing,
retries, the read's last position, the delivered answer streamed after its commit — is shared
with Deep Research's (`trail.py`).

## What a step may say

Only what the student would see anyway or what was written for them (§26.3): a perspective's
stable label (`council.PANELIST_LABELS`, which the client words in the student's language), and
the closing sentence a take or a review wrote for the student (`split_conclusion`), shown only
where it passes `shown_sentence`. Never a prompt or role instruction, a model's reasoning, a
model or provider, or an internal identifier: `perspective_id` is the panelist's `position`, the
same number `GET /v1/council/sessions/{id}` returns its take and review under, so a client can
offer "read this perspective" from it.

**Who may read it.** Reading and following a session by id are its student's alone, so the trail
is too. The rest of a shared thread sees the session start and end on the thread's activity
stream (`EventKind.COUNCIL_PROGRESS`) and its answer in the thread.

## Order, bounds and resumption

`seq` gives every step a position, one higher than the last. **A step is written in the
transaction that keeps the work it reports** — a take or a review with its `council_takes` row,
fenced by the session's lease — and `convened` and `writing` are written once a session under its
row lock. A resumed session therefore never redoes a step it has shown: the takes and reviews it
reads back already carry theirs, and positions are contiguous without anything to reset. One
executor publishes its steps in the order of their positions (`trail.StepLog`); an executor that
lost the session cannot write one. A session's trail is bounded by its panel: one `convened`, a
`take` and a `review` per perspective, one `writing` — `2 * council_panelist_count + 2` steps, 10
at the default.

**A step's sentence costs no call.** It is one closing line the take or review writes anyway
(`council.CONCLUSION_INSTRUCTION`, `council.REVIEW_NOTE_INSTRUCTION`), cut from what is stored, so
neither the reviews, the synthesis nor a reader of the take reads it twice.
"""

from __future__ import annotations

import logging
import re
import unicodedata
import uuid
from enum import StrEnum
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.agent import trail
from eulen.agent.findings import MAX_SUMMARY_CHARACTERS, summary_line
from eulen.agent.models import CouncilSession, CouncilStatus, CouncilTrailItem
from eulen.knowledge.text import query_language

logger = logging.getLogger(__name__)


class CouncilTrailKind(StrEnum):
    """What one step of the trail is. May grow: a client ignores a kind it does not know."""

    CONVENED = "convened"
    """The perspectives the deliberation brings together, before the first take."""

    TAKE = "take"
    """One perspective's independent take is in."""

    REVIEW = "review"
    """One perspective has weighed the others' takes."""

    WRITING = "writing"
    """The answer has begun to be written."""


class Perspective(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    """What every step about this perspective carries as `perspective_id`: its take's and its
    review's `position` in `GET /v1/council/sessions/{id}`."""

    label: str
    """The posture's stable machine label — `precision`, `lateral`, `practical` or `skeptic`
    (`council.PANELIST_LABELS`) — which the client words in the student's language."""


class _Step(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    seq: int
    """The step's position in the session's trail: one higher than the step before it."""

    perspective_id: str | None
    """The perspective the step is about, or null for a step about the whole deliberation
    (`convened`, `writing`)."""


class ConvenedStep(_Step):
    kind: Literal["convened"] = "convened"
    perspectives: tuple[Perspective, ...]


class TakeStep(_Step):
    kind: Literal["take"] = "take"
    conclusion: str | None
    """This perspective's conclusion in one plain sentence, in the language of the question — or
    null wherever it could not be shown as written (`shown_sentence`). The client then says, in
    its own words, that this perspective's take is in."""


class ReviewStep(_Step):
    kind: Literal["review"] = "review"
    note: str | None
    """Where the question stands for this perspective once the others' takes are weighed, in one
    plain sentence — or null, by `TakeStep.conclusion`'s rule."""


class WritingStep(_Step):
    kind: Literal["writing"] = "writing"


TrailStep = Annotated[
    ConvenedStep | TakeStep | ReviewStep | WritingStep, Field(discriminator="kind")
]
_STEP: Final[TypeAdapter[TrailStep]] = TypeAdapter(TrailStep)


class CouncilTrailResponse(BaseModel):
    """`GET /v1/council/sessions/{id}/trail`: the session's trail so far, in order, and where it
    stands.

    **Following it live from here** is `DeepResearchTrailResponse`'s rule, over
    `GET /v1/council/sessions/{id}/stream`: read the stream from its beginning, keep `high` from
    `last_seq`, ignore a `council_trail` event at or below it, apply the one at `high + 1`, read
    this again on a jump (holding what arrives meanwhile and applying it by the same rule against
    the new `last_seq`), and read once more when the session ends (`done`, `stopped` or `error`).

    **The answer.** Its `delta`s arrive after it is delivered and before `done`, whose
    `message_id` is the answer's message in the thread; a stream is a courtesy, so on `done` that
    message is the answer and the deltas before it may be missing or partial."""

    model_config = ConfigDict(frozen=True)

    session_id: uuid.UUID
    status: CouncilStatus
    items: tuple[TrailStep, ...]
    last_seq: int
    """The highest position this read accounts for."""


_KINDS: Final = frozenset(kind.value for kind in CouncilTrailKind)


def describe(row: CouncilTrailItem) -> TrailStep | None:
    """A stored step as a client is given it, or `None` for a kind this release does not know."""
    if row.kind not in _KINDS:
        return None
    try:
        return _STEP.validate_python(
            {
                **row.data,
                "id": row.id,
                "seq": row.seq,
                "kind": row.kind,
                "perspective_id": str(row.perspective) if row.perspective is not None else None,
            }
        )
    except ValidationError:
        logger.warning(
            "A stored step of a session's trail cannot be read; it is left out",
            exc_info=True,
            extra={"council_session_id": str(row.session_id), "trail_seq": row.seq},
        )
        return None


async def snapshot(session: AsyncSession, council: CouncilSession) -> CouncilTrailResponse:
    """The session's trail as it stands, for its own student (see `CouncilTrailResponse`)."""
    issued = council.trail_seq
    rows = await session.execute(
        select(CouncilTrailItem)
        .where(CouncilTrailItem.session_id == council.id)
        .order_by(CouncilTrailItem.seq)
    )
    stored = rows.scalars().all()
    return CouncilTrailResponse(
        session_id=council.id,
        status=council.status,
        items=tuple(item for row in stored if (item := describe(row)) is not None),
        last_seq=trail.last_position(issued, [row.seq for row in stored]),
    )


def step(
    council: CouncilSession,
    kind: CouncilTrailKind,
    data: dict[str, Any],
    *,
    perspective: int | None = None,
) -> CouncilTrailItem:
    """The session's next step. The caller holds the session's row lock, adds the row in the same
    transaction as the work it reports, and publishes it once that has committed."""
    council.trail_seq += 1
    return CouncilTrailItem(
        id=uuid.uuid4(),
        session_id=council.id,
        seq=council.trail_seq,
        kind=kind.value,
        perspective=perspective,
        data=data,
    )


async def written(session: AsyncSession, session_id: uuid.UUID, kind: CouncilTrailKind) -> bool:
    """Whether the session's trail already holds a step of `kind` — for the steps written once."""
    found = await session.scalar(
        select(CouncilTrailItem.id)
        .where(CouncilTrailItem.session_id == session_id, CouncilTrailItem.kind == kind.value)
        .limit(1)
    )
    return found is not None


# ---------------------------------------------------------------- the one sentence ---


def split_conclusion(text: str) -> tuple[str, str]:
    """A take or review without its closing `Summary:` line, and what that line said.

    The line is the answer's last (or the label alone, with its sentence on the line after), as
    `council.CONCLUSION_INSTRUCTION` asks; a `Summary:` anywhere else is part of the answer and
    stays. Where nothing but the line was written, the answer is its sentence. Returns the text
    unchanged, and an empty sentence, where there is no closing line."""
    lines = text.rstrip().split("\n")
    written_lines = [index for index, line in enumerate(lines) if line.strip()]
    if not written_lines:
        return text, ""
    last = written_lines[-1]
    said = summary_line(lines[last])
    cut, sentence = None, ""
    if said is not None:
        cut, sentence = last, said
    elif len(written_lines) > 1:
        before = written_lines[-2]
        label = summary_line(lines[before])
        if label is not None and not label.strip():
            cut, sentence = before, lines[last]
    if cut is None:
        return text, ""
    body = "\n".join(lines[:cut]).rstrip()
    return (body or " ".join(sentence.split())), sentence


_DIACRITICS: Final = re.compile("[ً-ْٰـ]")
"""Arabic short vowels, the dagger alif and the tatweel, which a phrase may or may not carry."""

_UNSHOWABLE: Final = re.compile(
    # A marker or a label: a passage number, code, a take named by number, a nested label.
    r"\[\s*\d|`|\btakes?\s*#?\s*\d|\btake\s+(?:one|two|three|four|five)\b|\bsummary\s*:"
    # Speaking as, or of, a model or an assistant.
    r"|\bas\s+an?\s+(?:AI|artificial\s+intelligence|(?:large\s+)?language\s+model|assistant"
    r"|chatbot)\b"
    r"|\b(?:large\s+)?language\s+models?\b|\bLLMs?\b|\bchatbots?\b"
    r"|\b(?:GPT|ChatGPT|OpenAI|Anthropic|Claude|Gemini|DeepSeek|Llama|Mistral|Qwen)\b"
    r"|\b(?:the|my|this|your|system)\s+prompts?\b"
    # The deliberation's own machinery: its panel, the other takes, the speaker's own part in it.
    r"|\bpanelists?\b|\b(?:the|this|our)\s+panel\b"
    r"|\b(?:other|another|each|every|all|these|those|the)\s+(?:agents?|thinkers?|takes?"
    r"|reviewers?|participants?)\b"
    r"|\b(?:other|another)\s+(?:answers?|responses?|views?|perspectives?)\b"
    r"|\b(?:first|second|third|fourth|last|both|all)\s+(?:takes?|answers?|responses?)\b"
    r"|\b(?:answer|response|perspective)\s*#?\s*\d"
    r"|\bmy\s+(?:role|instructions?|posture|framing|take|answer|review|response|critique)\b"
    r"|\b(?:I|we)\s+(?:was|were|am|are|have\s+been)\s+(?:asked|told|instructed|given)\b"
    r"|\b(?:this|my)\s+(?:review|critique)\b|\bthe\s+deliberation\b"
    # Any other way of referring to the deliberation rather than the subject: its thinkers, the
    # others, the answers and responses as a group, being asked or instructed, reviewing.
    r"|\b(?:independent|several|other|many|most|some|all|both|few|two|three|four)\s+"
    r"thinkers?\b"
    r"|\bthe\s+others\b|\bwhat\s+(?:the\s+)?others\b"
    r"|\b(?:several|most|some|many|all|both|each|every|few|two|three|four|other|another|these"
    r"|those|of\s+the)\s+(?:answers?|takes?|responses?|views?|thinkers?|perspectives?|reviews?)\b"
    r"|\bthe\s+(?:answers|takes|responses|reviews|perspectives)\b"
    r"|\b(?:being|was|were|been|am|are|is)\s+(?:asked|told|instructed|tasked)\b"
    r"|\breview(?:ing|ed)?\s+(?:the|these|those|other|each)\b"
    # The same in Arabic, read without diacritics.
    r"|مفكر|بقية\s+(?:الآراء|الإجابات|الأجوبة|الردود)"
    r"|مراجعة\s+(?:الإجابات|الآراء|الأجوبة|الردود)"
    r"|(?:معظم|بعض|كل|جميع|أغلب|بقية)\s+(?:الإجابات|الآراء|الأجوبة|الردود|المشاركين)"
    r"|نموذج\s*(?:ال)?لغوي|النموذج\s+اللغوي|نماذج\s+(?:ال)?لغوية|بصفتي|كوني\s+(?:ذكاء|نموذج|مساعد)"
    r"|أنا\s+(?:مجرد\s+)?(?:ذكاء|نموذج|مساعد)|طلب\s+مني|موجه\s+النظام"
    r"|(?:الآراء|الإجابات|الأجوبة|الردود|المداخلات|المشاركات|وجهات\s+النظر|الإسهامات)\s+الأخرى"
    r"|المشاركين|المشاركون|مراجعتي|إجابتي"
    r"|(?:الإجابة|الرأي|الطرح|المداخلة)\s*(?:رقم\s*)?[0-9٠-٩]",
    re.IGNORECASE,
)
"""What a sentence shown to the student must not contain: a marker, or the take speaking of
itself, of the other takes, of a model or of its instructions rather than of the question
(§26.3). It looks for the take speaking about the deliberation, not for the words, so a sentence
about language models or panels as its subject may be withheld too: a cheap guard, not a
classifier, it withholds a sentence that may be fine rather than show one that is not."""


def shown_sentence(said: str, *, language: str) -> str | None:
    """`said` as the student is shown it, on one line — or `None` where it cannot be: empty,
    longer than one sentence (`findings.MAX_SUMMARY_CHARACTERS`), carrying a marker or speaking
    about the deliberation (`_UNSHOWABLE`), or not in `language`, the question's."""
    sentence = " ".join(said.strip().strip("*_").split())
    if not sentence or len(sentence) > MAX_SUMMARY_CHARACTERS:
        return None
    plain = _DIACRITICS.sub("", unicodedata.normalize("NFC", sentence))
    if _UNSHOWABLE.search(plain):
        return None
    if query_language(sentence, fallback=language) != language:
        return None
    return sentence


__all__ = [
    "ConvenedStep",
    "CouncilTrailKind",
    "CouncilTrailResponse",
    "Perspective",
    "ReviewStep",
    "TakeStep",
    "TrailStep",
    "WritingStep",
    "describe",
    "shown_sentence",
    "snapshot",
    "split_conclusion",
    "step",
    "written",
]
