"""Thread titling — one auxiliary call on a thread's first turn (§9.4, §18.3).

## Model Experience

**Model-visible text:** `TITLE_INSTRUCTION`, appended as one trailing user message after
the turn it titles.

**Token effect:** about 45 tokens of instruction and a handful of output, once per thread
rather than once per turn. It is billed to the triggering turn through `w_aux` (§18.3),
which is what `credit_weight_auxiliary` already covers — "title generation on a thread's
first turn" is named there explicitly.

**KV cache effect:** none. Appended after the unchanged prefix (§9.4, §32.32), so the
conversation in front of it is read from cache.

---

**Once per thread, and never over a name the student chose.** `Thread.title_generated` is
the flag, and `chat/service.record_generated_title` is what respects it: a student who
renamed a thread has answered the question this call exists to ask.

**Off the response path.** The title is produced after the answer has streamed, so a
titling failure costs a thread its name rather than a student their turn.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from eulen.inference.wire import Message

MAX_TITLE_LENGTH: Final = 80
"""How long a stored title may be.

A ceiling rather than a target. The instruction asks for something short; this is what
stops a model that ignored it from writing a paragraph into a column the client renders
on one line.
"""

TITLE_INSTRUCTION: Final = (
    "Give this conversation a short title — at most six words, in the language the "
    "student is writing in. Describe what they are working on, not what you did. No "
    "quotation marks, no trailing punctuation, no prefix like 'Title:'. Reply with the "
    "title alone."
)
"""§18.3's title call, as its instruction.

"In the language the student is writing in" rather than the interface language: §22.3
keeps two registers apart, and a thread about Arabic coursework titled in English would
be the interface leaking into the student's own content.

The three negatives are there because each is a thing a model reliably does to a
one-line request, and each would be stored verbatim into a column the client renders raw.
"""


def request_messages(history: Sequence[Message]) -> tuple[Message, ...]:
    """The titling call: the unchanged replay, plus one trailing instruction (§32.32)."""
    return (*history, Message.user(TITLE_INSTRUCTION))


def clean(raw: str) -> str | None:
    """The model's answer as a storable title, or `None` if it produced nothing usable.

    Strips the quoting and prefixes the instruction already forbids, because an
    instruction is not a guarantee and this value is rendered to a student unedited.
    Returns `None` rather than a fallback: a thread with no title renders as untitled,
    which is honest, while a fabricated one would be Eulen naming a conversation after
    nothing.
    """
    title = raw.strip().strip("\"'").strip()
    for prefix in ("title:", "Title:", "TITLE:"):
        if title.startswith(prefix):
            title = title[len(prefix) :].strip()
    title = title.rstrip(".!?،؛").strip().strip("\"'").strip()
    if not title:
        return None
    return title[:MAX_TITLE_LENGTH].strip()
