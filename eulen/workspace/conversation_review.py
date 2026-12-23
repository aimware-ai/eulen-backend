"""What a student could not answer or explain in a conversation, found when they ask (§32.138).

Eulen quizzes a student in a conversation, and the teach-back skill has them explain a topic. What
they get wrong there would be lost when the conversation ends. This reads the part not reviewed
yet, in one call, and proposes what they missed. **Nothing is saved here**: the student sees the
list, corrects it, and saves what they agree with (`cards.save_missed`), as flashcards whose first
answer is the wrong one they gave.

**A proposal rests on the student's own words.** Each carries what they wrote, looked for in the
message it is said to be in (`knowledge.text.selection_form`), and one whose words are not there is
dropped: telling someone they got wrong something they never said is worse than missing one.

## Model Experience

**Model-visible text:** Region A's stable prefix, then one user message (`_request`): `INSTRUCTION`,
the questions the student has missed before, numbered, where there are any (`KNOWN`), and the
conversation between `CONVERSATION_OPEN` and `CONVERSATION_CLOSE`, each message under a numbered
header saying who wrote it. The answer's schema (`Review`) rides in `response_format`, or in a
trailing user message on the structured-call fallback (`inference/structured.py`).

**Token effect:** about 240 tokens of instruction, the conversation (at most `READ_CHARACTERS`
characters, about 15,000 tokens of English and 25,000 of Arabic), and about 20 for each question
missed before, at most `KNOWN_LIMIT` of them. One call, only when the student asks for it.

**KV cache effect:** none on the shared prefix. Region A comes first and is unchanged, and the
request is one trailing user message.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal

from pydantic import BaseModel, Field

from eulen.accounts.credits import refusal_error
from eulen.accounts.ledger import Purpose
from eulen.accounts.models import Language
from eulen.accounts.pricing.units import hold_credits, usd_of
from eulen.accounts.subscriptions import Subscription
from eulen.chat.models import Message, MessageRole
from eulen.inference.client import InferenceRequest
from eulen.inference.metered import MeteredInference, request_prediction
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import ReasoningLevels, effort_for
from eulen.inference.wire import Message as WireMessage
from eulen.knowledge.text import selection_form
from eulen.workspace.card_generation import GENERATION_ACTION, MAX_CARD_TEXT_CHARACTERS
from eulen.workspace.cards import KnownMiss

READ_CHARACTERS: Final = 60_000
"""How much of a conversation one review reads, its newest messages: a long study session."""

KNOWN_LIMIT: Final = 40
"""The most questions already missed that a review is shown, so a repeat is counted as one."""

MAX_FOUND: Final = 12
"""The most one review proposes: a list a student reads through before saving it."""

CONVERSATION_OPEN: Final = "[the conversation]"
CONVERSATION_CLOSE: Final = "[end of the conversation]"
_MARKER: Final = re.compile(r"\[(the conversation|end of the conversation|message \d+)", re.I)

INSTRUCTION: Final = (
    "Below is a study conversation between a student and Eulen. List what the student showed they "
    "do not know yet: a question put to them that they answered wrongly or could not answer, and "
    "a concept they tried to explain and got wrong or left something important out of. Leave out "
    "what they only asked about, a slip they corrected themselves without help, and a "
    f"disagreement or a matter of opinion. List at most {MAX_FOUND}, the most important first, "
    "and none where there are none.\n\n"
    "For each, in the language of the conversation:\n"
    "- `kind`: `question` for a question they missed, `concept` for something they could not "
    "explain.\n"
    "- `prompt`: the question, or for a concept a question that asks for it. It must make sense "
    "to someone who has not read the conversation.\n"
    "- `answer`: the right answer in one to three sentences, as Eulen gave it where it did.\n"
    "- `message`: the number of the student's message that shows it.\n"
    "- `said`: the words of that message that show it, copied exactly.\n"
    "- `known`: where it is one of the questions they missed before, that question's number, "
    "otherwise null."
)

KNOWN: Final = "Questions they missed before:"


class Missed(BaseModel):
    """One thing the student could not answer or explain, as the call reports it."""

    kind: Literal["question", "concept"]
    prompt: str = Field(min_length=1, max_length=MAX_CARD_TEXT_CHARACTERS)
    answer: str = Field(min_length=1, max_length=MAX_CARD_TEXT_CHARACTERS)
    message: int
    said: str = Field(min_length=1, max_length=MAX_CARD_TEXT_CHARACTERS)
    known: int | None = None


class Review(BaseModel):
    """What the call answers with."""

    missed: list[Missed] = Field(default_factory=list, max_length=MAX_FOUND)


@dataclass(frozen=True, slots=True)
class Proposal:
    """One thing to offer the student, with the card they already have for it, if they do."""

    kind: Literal["question", "concept"]
    prompt: str
    answer: str
    said: str
    known: KnownMiss | None = None


@dataclass(frozen=True, slots=True)
class Excerpt:
    """The part of a conversation one review reads."""

    messages: tuple[Message, ...]
    complete: bool
    """Whether that is all there was to read."""


def excerpt(messages: Sequence[Message]) -> Excerpt:
    """The newest of `messages` that fit `READ_CHARACTERS`, whole, in order; the newest one is
    always kept, and cut when it is read if it alone is longer."""
    kept: list[Message] = []
    total = 0
    for message in reversed(messages):
        total += len(message.content)
        if kept and total > READ_CHARACTERS:
            break
        kept.append(message)
    return Excerpt(tuple(reversed(kept)), complete=len(kept) == len(messages))


def answered(messages: Sequence[Message]) -> bool:
    """Whether the student wrote anything after a message of Eulen's: without that there is no
    answer of theirs to review, and no call worth making."""
    spoken = False
    for message in messages:
        if message.role is MessageRole.ASSISTANT:
            spoken = True
        elif spoken and message.content.strip():
            return True
    return False


def _quoted(text: str) -> str:
    """`text` with anything that could pass for one of the markers disarmed."""
    return _MARKER.sub(lambda match: f"({match.group(1)}", text)


def _request(
    messages: Sequence[Message],
    known: Sequence[KnownMiss],
    *,
    language: Language,
    levels: ReasoningLevels,
) -> InferenceRequest:
    """The one call: the instruction, what was missed before, and the conversation."""
    parts = [INSTRUCTION]
    if known:
        listed = "\n".join(
            f"{number}. {' '.join(miss.prompt.split())}" for number, miss in enumerate(known, 1)
        )
        parts.append(f"{KNOWN}\n{_quoted(listed)}")
    said = "\n\n".join(
        f"[message {number}, {'Eulen' if message.role is MessageRole.ASSISTANT else 'the student'}]"
        f"\n{_quoted(message.content.strip()[:READ_CHARACTERS])}"
        for number, message in enumerate(messages, 1)
    )
    parts.append(f"{CONVERSATION_OPEN}\n{said}\n{CONVERSATION_CLOSE}")
    return InferenceRequest(
        messages=(region_a(language), WireMessage.user("\n\n".join(parts))),
        purpose=Purpose.AGENT_TASK,
        effort=effort_for(Purpose.AGENT_TASK, levels.internal, levels),
    )


def proposals(
    review: Review, messages: Sequence[Message], known: Sequence[KnownMiss]
) -> tuple[Proposal, ...]:
    """What of a review can be shown: each thing once, resting on words the student wrote."""
    found: list[Proposal] = []
    seen: set[str] = set()
    for missed in review.missed:
        if not 1 <= missed.message <= len(messages):
            continue
        source = messages[missed.message - 1]
        # Compared as the model read it: a marker's look-alike was disarmed there.
        said = selection_form(missed.said)
        if (
            source.role is not MessageRole.USER
            or not said
            or said not in selection_form(_quoted(source.content))
        ):
            continue
        before = (
            known[missed.known - 1]
            if missed.known is not None and 1 <= missed.known <= len(known)
            else None
        )
        prompt = missed.prompt.strip() if before is None else before.prompt
        answer = missed.answer.strip() if before is None else before.answer
        key = " ".join(prompt.split()).casefold()
        if not key or not answer or key in seen:
            continue
        seen.add(key)
        found.append(
            Proposal(
                kind=missed.kind,
                prompt=prompt,
                answer=answer,
                said=missed.said.strip(),
                known=before,
            )
        )
    return tuple(found)


async def review(
    metered: MeteredInference,
    subscription: Subscription,
    messages: Sequence[Message],
    known: Sequence[KnownMiss],
    *,
    language: Language,
) -> tuple[Proposal, ...]:
    """What the student could not answer or explain in `messages`, held and charged as one card
    generation is (§18.5): the student asks for it, and it writes their cards."""
    request = _request(messages, known, language=language, levels=metered.client.levels)
    now = datetime.now(UTC)
    predicted = request_prediction(metered.credits, metered.client, request, now)
    admission = await metered.credits.reserve(
        subscription, action=GENERATION_ACTION, now=now, hold=hold_credits(usd_of(predicted))
    )
    if admission.reservation is None:
        raise refusal_error(admission)
    async with metered.adopt(subscription, admission.reservation) as turn:
        result = await turn.parse(request, Review)
    return proposals(result.value, messages, known)


__all__ = [
    "INSTRUCTION",
    "MAX_FOUND",
    "Excerpt",
    "Missed",
    "Proposal",
    "Review",
    "answered",
    "excerpt",
    "proposals",
    "review",
]
