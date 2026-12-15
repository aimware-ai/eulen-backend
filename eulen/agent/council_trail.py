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


_DIACRITICS: Final = re.compile("[\u064b-\u0652\u0670\u0640]")
"""Arabic short vowels, the dagger alif and the tatweel, which a phrase may or may not carry."""

_UNSHOWABLE: Final = re.compile(
    # A marker or a label: a passage number, code, a take or an answer named by number, a nested
    # label.
    r"\[\s*\d|`|\btakes?\s*#?\s*\d|\btake\s+(?:one|two|three|four|five)\b|\bsummary\s*:"
    r"|\b(?:answer|response|perspective)\s*#?\s*\d"
    # Speaking as, or of, a model, an assistant, a system or its instructions.
    r"|\bas\s+an?\s+(?:AI|artificial\s+intelligence|(?:large\s+)?language\s+model|assistant"
    r"|chatbot)\b"
    r"|\b(?:large\s+)?language\s+models?\b|\bLLMs?\b|\bchatbots?\b"
    r"|\b(?:GPT|ChatGPT|OpenAI|Anthropic|Claude|Gemini|DeepSeek|Llama|Mistral|Qwen)\b"
    r"|\b(?:the|my|this|your|system)\s+prompts?\b|\bsystem\s+message\b"
    r"|\bmy\s+(?:role|instructions?|posture|framing|take|answer|review|response|critique)\b"
    # Speaking as a panelist, or of the panel and its takes: Council's own vocabulary, never the
    # subject's.
    r"|\bpanelists?\b|\b(?:the|this|our)\s+panel\b"
    r"|\b(?:other|another|each|every|all|these|those|the)\s+(?:agents?|takes?|reviewers?)\b"
    r"|\b(?:first|second|third|fourth|last|both)\s+takes?\b"
    r"|\bindependent\s+thinkers?\b|\bwhat\s+(?:the\s+)?others\s+(?:will|would|might)\s+say\b"
    r"|\b(?:as|speaking\s+as)\s+the\s+(?:precise|precision|lateral|practical|skeptic|sceptic"
    r"|skeptical|sceptical)\b"
    r"|\b(?:I|we)\s+(?:was|were|am|are|have\s+been)\s+(?:asked|told|instructed|given|tasked)\b"
    r"|\bbeing\s+(?:asked|told|instructed|tasked)\s+to\b"
    r"|\b(?:this|my)\s+(?:review|critique)\b|\bthe\s+deliberation\b"
    # The instructions' own phrasings too common in their words for an echo to catch.
    r"|\bwhat\s+would\s+a\s+skeptic\s+say\b|\bwhere\s+would\s+it\s+break\b"
    r"|\bwhat\s+is\s+strong\s+in\s+what\b|\bin\s+(?:your|my)\s+own\s+voice\b"
    r"|\bsummary\s+of\s+a\s+discussion\b|\boriented\s+toward\s+what\b"
    # The same in Arabic, read without diacritics.
    r"|نموذج\s*(?:ال)?لغوي|النموذج\s+اللغوي|نماذج\s+(?:ال)?لغوية|بصفتي|كوني\s+(?:ذكاء|نموذج|مساعد)"
    r"|أنا\s+(?:مجرد\s+)?(?:ذكاء|نموذج|مساعد)|طلب\s+مني|موجه\s+النظام"
    r"|كمفكر|مفكرين?\s+مستقل"
    r"|(?:الآراء|الإجابات|الأجوبة|الردود|المداخلات|المشاركات|وجهات\s+النظر|الإسهامات)\s+الأخرى"
    r"|بقية\s+المشاركين|المشاركين\s+الآخرين|المشاركون\s+الآخرون|مراجعتي|إجابتي"
    r"|(?:الإجابة|الرأي|الطرح|المداخلة)\s*(?:رقم\s*)?[0-9٠-٩]",
    re.IGNORECASE,
)
"""What a sentence shown to the student must not contain: a marker, a model or a system speaking,
or the take speaking as a panelist or of the panel's own working (§26.3). Narrow by decision
(re-review of #198, 2026-12-15): the trail openly shows perspectives and reviews, so a sentence
that mentions answers, views, thinkers or reviews as its subject is shown; what is withheld is
what only Council's own machinery would say."""

ECHO_WORDS: Final = 4
"""How many consecutive words a sentence may share with an instruction before it is taken to be
repeating it (`echoes`)."""

_WORD: Final = re.compile(r"\w+")

_STOPWORDS: Final = frozenset(
    [
        "a",
        "about",
        "above",
        "after",
        "again",
        "all",
        "also",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "doing",
        "down",
        "during",
        "each",
        "few",
        "for",
        "from",
        "had",
        "has",
        "have",
        "having",
        "he",
        "her",
        "here",
        "hers",
        "him",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "just",
        "me",
        "more",
        "most",
        "my",
        "no",
        "nor",
        "not",
        "now",
        "of",
        "off",
        "on",
        "once",
        "only",
        "or",
        "other",
        "others",
        "our",
        "out",
        "over",
        "own",
        "same",
        "she",
        "should",
        "so",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "too",
        "under",
        "until",
        "up",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
        "yours",
    ]
)
"""English function words, which an echo's words must mostly not be (`ECHO_CONTENT_WORDS`)."""

ECHO_CONTENT_WORDS: Final = 3
"""How many of an instruction's run of `ECHO_WORDS` words must be other than function words for
the run to count as an echo. Fewer leave runs such as "final answer to the" or "is easy to miss"
that ordinary sentences share; the instructions' own phrasings that such runs would have caught
are named in `_UNSHOWABLE` instead."""


def _words(text: str) -> list[str]:
    plain = _DIACRITICS.sub("", unicodedata.normalize("NFC", text)).casefold()
    return _WORD.findall(plain)


def echoes(*instructions: str) -> frozenset[tuple[str, ...]]:
    """Every run of `ECHO_WORDS` consecutive words in `instructions`, casefolded and without
    punctuation, that holds `ECHO_CONTENT_WORDS` words other than function words: what
    `shown_sentence` withholds a sentence for repeating."""
    runs: set[tuple[str, ...]] = set()
    for instruction in instructions:
        words = _words(instruction)
        for start in range(len(words) - ECHO_WORDS + 1):
            run = tuple(words[start : start + ECHO_WORDS])
            if sum(word not in _STOPWORDS for word in run) >= ECHO_CONTENT_WORDS:
                runs.add(run)
    return frozenset(runs)


def shown_sentence(
    said: str, *, language: str, instructions: frozenset[tuple[str, ...]] = frozenset()
) -> str | None:
    """`said` as the student is shown it, on one line — or `None` where it cannot be: empty,
    longer than one sentence (`findings.MAX_SUMMARY_CHARACTERS`), carrying a marker or speaking as
    a model, a system or a panelist (`_UNSHOWABLE`), repeating `ECHO_WORDS` words in a row of an
    instruction it was given (`instructions`, built by `echoes`), or not in `language`, the
    question's."""
    sentence = " ".join(said.strip().strip("*_").split())
    if not sentence or len(sentence) > MAX_SUMMARY_CHARACTERS:
        return None
    plain = _DIACRITICS.sub("", unicodedata.normalize("NFC", sentence))
    if _UNSHOWABLE.search(plain):
        return None
    words = _words(sentence)
    if any(
        tuple(words[start : start + ECHO_WORDS]) in instructions
        for start in range(len(words) - ECHO_WORDS + 1)
    ):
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
    "echoes",
    "shown_sentence",
    "snapshot",
    "split_conclusion",
    "step",
    "written",
]
