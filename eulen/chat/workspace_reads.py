"""What a conversation reads of the student's own work in `workspace`: the Writer documents a turn
names as its source (§10.6), and the practice questions they recently got wrong (§16.3).

## Model Experience

**Model-visible text:** `practice_block`, folded behind `audience.guidance` directly before the
question. It holds up to `MISSES` practice questions the student last answered wrongly, each with
the right answer and theirs where they gave one, between `PRACTICE_OPEN` and `PRACTICE_CLOSE`, and
one line on how to use them. A Writer document named as a source is an attachment of the turn
(`inference.wire`), which this module gives its title and its text and authors nothing of.

**Token effect:** nothing on most turns. The practice block is written only for a student, in a
private conversation about a course, on a message about an exam or practice for one, and only where
they have such answers: about 60 tokens of framing and at most `MISSES` lines of up to
`PROMPT_CHARACTERS` + 2 × `ANSWER_CHARACTERS` characters, so at most about 450 tokens of English
and 650 of Arabic. A document costs its text, on the turn that names it only, within
`inference_attachment_byte_budget`.

**KV cache effect:** none on any shared prefix. Both sit behind the history, in the part of the
request that is new on every turn.

---

**`workspace` owns these rows and sits above `chat`**, so this module states the two reads as a
protocol and `workspace.chat_reads.ChatReads` fills it at the composition root, as
`retention.dashboard.DueCards` is filled (D3(a)).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.inference.wire import Attachment, AttachmentState

MISSES: Final = 5
"""The most practice questions a turn is shown: enough to see what they keep missing."""

PROMPT_CHARACTERS: Final = 160
ANSWER_CHARACTERS: Final = 80

PRACTICE_OPEN: Final = "[their recent practice on this course]"
PRACTICE_CLOSE: Final = "[end of their recent practice]"

MISSING_DOCUMENT_LABEL: Final = "A Writer document that has since been deleted"


@dataclass(frozen=True, slots=True)
class Miss:
    """One practice question whose latest answer was wrong."""

    prompt: str
    answer: str
    given: str | None
    """What the student answered, or `None` where they only marked themselves wrong."""


@dataclass(frozen=True, slots=True)
class WrittenDocument:
    """One Writer document's current text."""

    id: uuid.UUID
    title: str
    text: str


class WorkspaceReads(Protocol):
    """The reads `workspace` answers for a conversation."""

    async def recent_misses(
        self, session: AsyncSession, *, user_id: uuid.UUID, course_id: uuid.UUID, limit: int
    ) -> Sequence[Miss]:
        """The student's practice questions on the course whose latest answer was wrong, the most
        recently answered first."""
        ...

    async def documents(
        self, session: AsyncSession, *, user_id: uuid.UUID, document_ids: Sequence[uuid.UUID]
    ) -> Sequence[WrittenDocument]:
        """The student's own documents among `document_ids`, without any they deleted."""
        ...


def _line(text: str, characters: int) -> str:
    """`text` on one line, cut at `characters`."""
    flat = " ".join(text.split())
    return flat if len(flat) <= characters else f"{flat[: characters - 1].rstrip()}…"


def practice_block(misses: Sequence[Miss]) -> str | None:
    """What the student recently got wrong, or `None` where there is nothing."""
    if not misses:
        return None
    lines = [
        PRACTICE_OPEN,
        "They last answered these wrongly. Where they bear on the message, come back to them "
        "with a fresh question rather than the same one. These are the only results you know.",
    ]
    for miss in misses:
        given = f" They answered: {_line(miss.given, ANSWER_CHARACTERS)}." if miss.given else ""
        lines.append(
            f"- {_line(miss.prompt, PROMPT_CHARACTERS)} Right answer: "
            f"{_line(miss.answer, ANSWER_CHARACTERS)}.{given}"
        )
    lines.append(PRACTICE_CLOSE)
    return "\n".join(lines)


def attached(
    wanted: Sequence[uuid.UUID], found: Sequence[WrittenDocument]
) -> tuple[Attachment, ...]:
    """The documents a turn named, as the model sees them, in the order they were named.

    One deleted since the message was sent is said to be missing, for the reason a file that could
    not be read is (`wire.ATTACHMENT_UNREADABLE`): the turn never answers as though it had read it.
    """
    by_id = {document.id: document for document in found}
    return tuple(
        Attachment(id=str(identifier), label=document.title, text=document.text)
        if (document := by_id.get(identifier)) is not None
        else Attachment(
            id=str(identifier), label=MISSING_DOCUMENT_LABEL, state=AttachmentState.UNREADABLE
        )
        for identifier in wanted
    )


__all__ = [
    "MISSES",
    "Miss",
    "WorkspaceReads",
    "WrittenDocument",
    "attached",
    "practice_block",
]
