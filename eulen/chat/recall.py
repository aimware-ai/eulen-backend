"""Bringing back what a turn needs from earlier in its own conversation (§8.6, §10.12).

## Model Experience

**Model-visible text:** where a message asks about something said before the verbatim tail, one
user-role block of the original words: `RECALL_OPEN`, `RECALL_NOTE`, each excerpt under a line
saying who wrote it and which message it was (`STUDENT_LINE`, `ANSWER_LINE`), and `RECALL_CLOSE`.
Passages an earlier answer cited are chosen here too, but `knowledge/passages.py` writes their
block, as it writes every passage's.

**Token effect:** nothing on most turns. A turn whose thread has no compacted span gets no
excerpt, and neither does one whose message shares too little with that span. Where there is
something, the excerpts are at most `RECALL_TOKENS` (1,200) and the earlier passages at most
`CITED_PASSAGES` (3), each about 350 tokens. The measured averages are in
`eval/context/README.md`. `accounts.pricing.holds.TURN_CONTEXT_TOKENS` covers the most both can
add.

**KV cache effect:** none on the conversation. The block is different on every turn that has one,
so it is emitted behind the history with the other per-turn blocks, and the prefix in front of it
is the one the turn would have sent without it.

---

**Compaction keeps a long conversation affordable and loses its detail.** A summary says a
threshold was agreed; it rarely says the number, and after it has replaced the messages the model
cannot look. The same happens to evidence: passages are sent on the turn that retrieved them and
on no other, so "what did that paper say about dosage?" one message later was answered from the
answer, not from the paper. Both are still in the database. This module decides when a turn needs
them and puts back the few that matter, in their original words.

**Keeping is not showing.** The alternative, carrying everything forward in case it is needed,
costs its tokens on every later turn and buries what matters among what does not. So the default is
to show nothing: the summary and the tail are what a turn carries, and an excerpt has to earn its
place by accounting for enough of the question (`MINIMUM_SHARE`).

**Words decide, not a model.** A follow-up that needs an earlier detail names what it is about, and
the words it uses for it are the conversation's own. `knowledge.lexical` finds those in
milliseconds, for nothing, and gives the same answer every time. What it cannot do is written down
rather than papered over: a question that shares no word with what it refers to finds nothing, and
the turn is then exactly what it would have been without this module.

**An exchange is found by its question as much as by its answer.** "How many took part in the yoga
study?" is answered by a paragraph that says fourteen players and never says yoga, because the
message before it did. Each piece of an answer is therefore judged together with the question it
answered, at `QUESTION_WEIGHT`. A piece that shares no word of its own with the message is left out,
or one matching question would bring a whole essay, except the opening of an answer: an answer that
never repeats its subject would otherwise leave its question shown alone, which tells nobody
anything.

**It adds no authority.** An excerpt is a message already in this conversation, said by the person
it was said by. A cited passage is read back through the rules a new citation passes
(`corpus.chunk_texts_readable`): a source since deleted is not shown again, and nor is another
student's.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from eulen.inference.tokens import count_text
from eulen.inference.wire import Message, WireRole
from eulen.knowledge import citations, lexical
from eulen.knowledge.passages import Passage

RECALL_OPEN: Final = "[from earlier in this conversation]"
RECALL_CLOSE: Final = "[end of earlier messages]"
RECALL_NOTE: Final = (
    "These are the original words of messages the summary above stands in for, brought back "
    "because they bear on the message below. Where the two differ, these are right."
)
STUDENT_LINE: Final = "Message {number}, from the student:"
ANSWER_LINE: Final = "Message {number}, your answer:"

RECALL_TOKENS: Final = 1_200
"""The most the excerpts may cost, in tokens: three or four paragraphs. The detail a follow-up asks
for is a sentence or two, so past the best few an excerpt is likelier to distract than to help."""

CITED_PASSAGES: Final = 3
"""The most passages brought back from what earlier answers cited."""

CITED_ANSWERS: Final = 20
"""How many of the latest answers' citations are looked through for them."""

MINIMUM_SHARE: Final = 0.4
"""How much of the question a text must account for to be shown (`lexical.Match.share`).

Chosen on the development half of `eval/context` and checked on the other half; the README there
has the curve. Lower, unrelated messages bring back text they have no use for. Higher, follow-ups
that name their subject in passing find nothing."""

QUESTION_WEIGHT: Final = 0.5
"""How much the question an excerpt answered counts beside the excerpt's own words."""

PIECE_CHARACTERS: Final = 900
"""About how long one excerpt is. Long enough to hold a claim with its qualification, short enough
that one good sentence does not bring a whole essay with it."""

_PARAGRAPHS: Final = re.compile(r"\n\s*\n")
_SENTENCE_END: Final = re.compile(r"(?<=[.!?؟؛])\s+|\n")
_SENT_BY: Final = re.compile(r"\A\[from [^\]\n]*\]\n")
"""`inference.context.attributed`'s mark on a shared thread's student messages."""

_DELIMITER_LOOKALIKE: Final = re.compile(
    r"\[(\s*(?:from\s+earlier\s+in\s+this|end\s+of\s+earlier)[^\]\n]{0,80})\]", re.IGNORECASE
)

_SOURCE_WORDS: Final = frozenset(
    lexical.stems(
        "source cite citation citing quote quotation reference passage "
        "مصدر مصادر مرجع "
        "مراجع اقتباس "
        "استشهاد"
    )
)
"""The words a student asks about the evidence itself with, in both languages: source, citation,
quotation, reference. A message holding one is about what the last cited answer rested on, whatever
else it says."""


_TALK_WORDS: Final = frozenset(
    lexical.stems(
        """
        i me my mine you your yours we us our he she they them it hi hello hey thanks thank okay
        mean meaning meant say said saying talk talked mentioned told ask asked
        make made turn put rewrite rephrase translate fix repeat shorter longer simpler
        thing things kind kinds sort point points part message messages sentence sentences
        paragraph word words table list answer reply response previous last earlier above
        everything anything something sure right wrong correct help called number numbers
        one two three four five first second third
        ok got now like again understand didn't different differently english arabic
        أنا أنت انت انتي نحن مرحبا أهلا اهلا شكرا
        شو وين ليش كيفك بدي ممكن هيك هاد هاي طيب تمام يلا وهل
        قصدك قصدت تقصد قلت حكيت ذكرت ذكرني سألت ترجم اختصر أعد اعد صياغة
        نقطة نقاط رسالة جملة جملتين فقرة كلمة جدول قائمة إجابة إجابتك جواب رد
        سابق سابقة سبق أخير أخيرة فوق كله متأكد صح غلط رقم أرقام هالرقم
        كثير أكثر أقل ساعدتني ساعدني أهلين مرة لو سمحت عشان اكتب اكتبها شكل أسلوب بأسلوب
        اختصرها تختصرها رسمي إنجليزي عربي
        واحد واحدة اثنان اثنين ثلاثة أول أولى ثاني ثانية ثالث ثالثة
        """
    )
)
"""Words about the talking rather than about anything talked of, in both languages: pronouns,
greetings, "what did you mean by the second point", "make that shorter". Every long conversation
holds them, so a message made of nothing else would match one, and it asks for nothing the turn
does not already have in front of it."""


def _subject(text: str) -> tuple[str, ...]:
    """What a message is about, as `lexical.stems`, without the words about the talking, or the
    name a shared thread marks it with."""
    return tuple(word for word in lexical.stems(_SENT_BY.sub("", text)) if word not in _TALK_WORDS)


@dataclass(frozen=True, slots=True)
class Cited:
    """A passage an earlier answer cited, and how many cited answers ago that was (0: the last)."""

    passage: Passage
    answers_ago: int


@dataclass(frozen=True, slots=True)
class _Piece:
    """One stretch of one earlier message, as it would be shown."""

    number: int
    role: WireRole
    text: str
    own: tuple[str, ...]
    question: tuple[str, ...]
    opening: bool
    """Whether an answer starts here."""


def _split(text: str) -> list[str]:
    """`text` in stretches of about `PIECE_CHARACTERS`, cut between paragraphs, and inside one
    only where it is itself longer, between sentences or lines."""
    blocks: list[str] = []
    for paragraph in _PARAGRAPHS.split(text):
        if len(paragraph) <= PIECE_CHARACTERS:
            blocks.append(paragraph.strip())
            continue
        current = ""
        for sentence in _SENTENCE_END.split(paragraph):
            for start in range(0, len(sentence), PIECE_CHARACTERS):
                part = sentence[start : start + PIECE_CHARACTERS].strip()
                if current and len(current) + len(part) > PIECE_CHARACTERS:
                    blocks.append(current)
                    current = ""
                current = f"{current} {part}".strip()
        blocks.append(current)
    pieces: list[str] = []
    for block in blocks:
        if not block:
            continue
        if pieces and len(pieces[-1]) + len(block) <= PIECE_CHARACTERS:
            pieces[-1] = f"{pieces[-1]}\n\n{block}"
        else:
            pieces.append(block)
    return pieces


def _pieces(messages: Sequence[Message]) -> list[_Piece]:
    pieces: list[_Piece] = []
    question: tuple[str, ...] = ()
    for number, message in enumerate(messages, start=1):
        text = message.content
        about: tuple[str, ...] = ()
        if message.role is WireRole.USER:
            question = lexical.stems(text)
        else:
            # An old answer's citation numbers point into a list this turn does not have.
            text, about = citations.strip_all(text), question
        pieces.extend(
            _Piece(
                number, message.role, part, lexical.stems(part), about, bool(about) and not place
            )
            for place, part in enumerate(_split(text))
        )
    return pieces


def _matches(question: Sequence[str], pieces: Sequence[_Piece]) -> list[lexical.Match]:
    """Each piece judged by its own words and, at less weight, by what it was an answer to."""
    alone = lexical.match(question, [piece.own for piece in pieces])
    together = lexical.match(question, [(*piece.own, *piece.question) for piece in pieces])
    return [
        lexical.Match(
            score=(1 - QUESTION_WEIGHT) * first.score + QUESTION_WEIGHT * second.score
            if first.score or piece.opening
            else 0.0,
            share=second.share,
        )
        for piece, first, second in zip(pieces, alone, together, strict=True)
    ]


def excerpts(question: str, hints: Sequence[str], earlier: Sequence[Message]) -> str | None:
    """The block of original words `question` needs from `earlier`, or `None`.

    `earlier` is the span a summary stands in for, as the conversation's first messages, so a
    message's place in it is its number. `hints` are the search terms the classifier gave the
    question: they let an Arabic question find an English answer, and they can only help, because
    the question is judged without them as well.

    Shown in the conversation's order, not by score: it is a conversation, and a correction read
    before what it corrects reads as the opposite.
    """
    if not earlier:
        return None
    asked = _subject(question)
    pieces = _pieces(earlier)
    found = _matches(asked, pieces)
    if hints:
        translated = _matches(lexical.stems(" ".join(hints)), pieces)
        found = [max(a, b, key=lambda m: m.share) for a, b in zip(found, translated, strict=True)]
    ranked = sorted(
        (index for index, m in enumerate(found) if m.score > 0 and m.share >= MINIMUM_SHARE),
        key=lambda index: (-found[index].share, -found[index].score, -pieces[index].number),
    )
    chosen: list[int] = []
    spent = 0
    for index in ranked:
        cost = count_text(_shown(pieces[index]))
        if spent + cost > RECALL_TOKENS:
            break
        chosen.append(index)
        spent += cost
    if not chosen:
        return None
    body = "\n\n".join(_shown(pieces[index]) for index in sorted(chosen))
    return f"{RECALL_OPEN}\n{RECALL_NOTE}\n\n{body}\n{RECALL_CLOSE}"


def _shown(piece: _Piece) -> str:
    line = STUDENT_LINE if piece.role is WireRole.USER else ANSWER_LINE
    text = _DELIMITER_LOOKALIKE.sub(lambda match: f"({match.group(1)})", piece.text)
    return f"{line.format(number=piece.number)}\n{text}"


def evidence(
    question: str, hints: Sequence[str], cited: Sequence[Cited], *, held: Sequence[uuid.UUID] = ()
) -> tuple[Passage, ...]:
    """Which of the passages earlier answers `cited` this message needs again, best first.

    A message that names its subject gets the passages about it. One that asks about the evidence
    itself ("quote the source for that") names no subject, so it gets what the last cited answer
    rested on. Anything else, a thank you or a request to rephrase, gets nothing. `held` are the
    chunks the turn already has.
    """
    fresh = [entry for entry in cited if entry.passage.chunk_id not in set(held)]
    if not fresh:
        return ()
    asked = _subject(question)
    subject = tuple(word for word in asked if word not in _SOURCE_WORDS)
    texts = [
        lexical.stems(f"{entry.passage.document_title}\n{entry.passage.text}") for entry in fresh
    ]
    found = list(lexical.match(subject, texts))
    if hints:
        translated = lexical.match(lexical.stems(" ".join(hints)), texts)
        found = [max(a, b, key=lambda m: m.share) for a, b in zip(found, translated, strict=True)]
    about_sources = len(subject) < len(asked)
    chosen = sorted(
        (
            index
            for index, entry in enumerate(fresh)
            if found[index].share >= MINIMUM_SHARE or (about_sources and entry.answers_ago == 0)
        ),
        key=lambda index: (-found[index].share, fresh[index].answers_ago, -found[index].score),
    )
    return tuple(fresh[index].passage for index in chosen[:CITED_PASSAGES])


__all__ = [
    "CITED_ANSWERS",
    "CITED_PASSAGES",
    "MINIMUM_SHARE",
    "RECALL_CLOSE",
    "RECALL_NOTE",
    "RECALL_OPEN",
    "RECALL_TOKENS",
    "Cited",
    "evidence",
    "excerpts",
]
