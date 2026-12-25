"""Thread titling — one auxiliary call on a thread's first turn (§9.4, §18.3).

## Model Experience

**Model-visible text:** `TITLE_INSTRUCTION`, appended as one trailing user message after
region A and the turn it titles.

**Token effect:** about 45 tokens of instruction and a handful of output, once per thread
rather than once per turn. It is charged exactly to the triggering turn, through that
turn's retention (§18.6).

**KV cache effect:** positive. The call opens with region A and the history, the prefix the
turn's own router call sent and the provider persisted, and the instruction is appended after
them (§9.4, §32.32). Without region A it began with nothing any earlier call had persisted, and
was read almost wholly uncached (`eval/launch/deepseek_api_contract.json`, `context_caching`).

**Eulen's own call, not the provider's built-in title.** Compared on the same first turns, a
blind judge preferred these titles four to two, and the built-in one was in the student's
language five times in six (`eval/reservations/probe/49597848634/report.json`, `titles`).

---

**Once per thread, and never over a name the student chose.** `Thread.title_generated` is
the flag, and `chat/service.record_generated_title` is what respects it: a student who
renamed a thread has answered the question this call exists to ask.

**Off the response path.** The title is produced after the answer has streamed, so a
titling failure costs a thread its name rather than a student their turn.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final

from eulen.inference.wire import Message
from eulen.knowledge.external.sanitize import is_blank, strip_invisible_characters

_ESCAPE_SEQUENCE: Final = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])"
)
"""ECMA-48's escape sequences, removed whole — before the character rule below runs.

An introducer removed on its own leaves its parameters behind as literal text: `\x1b[31m`
becomes `[31m`, which is junk in a student's thread list rather than terminal colour. The
grammar is the standard's — CSI, a two-character sequence, and OSC up to its terminator —
rather than a list of the codes a model has been seen to emit, so the next escape form is
covered by the rule instead of by an update.

**Not the control that keeps a title safe.** That is `strip_invisible_characters`, which
works by Unicode category and would remove a lone `ESC` in any case; this exists so the
sequence leaves no debris behind."""

MAX_TITLE_LENGTH: Final = 80
"""How long a stored title may be.

A ceiling rather than a target. The instruction asks for something short; this is what
stops a model that ignored it from writing a paragraph into a column the client renders
on one line.
"""

TITLE_INSTRUCTION: Final = (
    "Give this conversation a short title — at most six words, in the language they "
    "are writing in. Describe what they are working on, not what you did. No "
    "quotation marks, no trailing punctuation, no prefix like 'Title:'. Reply with the "
    "title alone."
)
"""§18.3's title call, as its instruction.

"In the language they are writing in" rather than the interface language: §22.3
keeps two registers apart, and a thread about Arabic coursework titled in English would
be the interface leaking into the student's own content.

The three negatives are there because each is a thing a model reliably does to a
one-line request, and each would be stored verbatim into a column the client renders raw.
"""


def request_messages(history: Sequence[Message]) -> tuple[Message, ...]:
    """The titling call: the unchanged replay — region A and the history — plus one trailing
    instruction (§32.32)."""
    return (*history, Message.user(TITLE_INSTRUCTION))


TITLE_PREFIXES: Final = ("title:", "عنوان:")
"""The prefix the instruction forbids, in both languages this product writes in.

Case-folded before the comparison, so one entry covers every spelling of it. `عنوان` is here
for §22.3's reason read the other way round: the instruction says "in the language the
student is writing in", so an Arabic answer prefixes it in Arabic, and a rule that only knew
the English spelling would store the one thing the instruction asked the model not to write.
"""

TRAILING_PUNCTUATION: Final = ".!?،؛؟"
"""What a one-line title never ends with, in either script.

`؟` (`U+061F`) is the Arabic question mark, the counterpart of the `?`: without it every
Arabic title the model punctuated as a question kept its question mark.
"""


def safe(raw: str) -> str:
    """`raw` as one line of plain text: what any title is stored as, whoever wrote it.

    Escape sequences go whole (`_ESCAPE_SEQUENCE`), then every character §21.4's policy
    removes from fetched text (`strip_invisible_characters`) — controls by category, format
    characters by category except the orthographic ones Arabic needs — and whitespace
    collapses to single spaces, because the column is rendered on one line. Tab, newline and
    carriage return survive the character rule as whitespace, so the words either side of a
    line break stay two words. Empty where a reader would see nothing.

    **A student's own rename goes through this too** (`schemas.ThreadTitle`): a title renders
    inside the client's own chrome, and in a shared thread (§16.5) one participant's title
    renders for everybody, so a bidi override typed into a rename is the same hazard as one a
    model wrote.
    """
    line = " ".join(strip_invisible_characters(_ESCAPE_SEQUENCE.sub("", raw)).split())
    return "" if is_blank(line) else line


def clean(raw: str) -> str | None:
    """The model's answer as a storable title, or `None` if it produced nothing usable.

    **Every character that is invisible, padded or directional is removed before anything
    else, by the same policy §21.4 applies to fetched text** (`strip_invisible_characters`):
    control characters by category (so NUL, ESC and the C1 block go), format characters by
    category except the short orthographic list. The exceptions are what make the rule
    survivable in a bilingual product — `U+200C`/`U+200D` carry orthography, `U+200E`/
    `U+200F`/`U+061C` are the marks that make a mixed Arabic-English line render correctly,
    and two Arabic answers in the recorded runs contain them. A regression test (§14.4's
    advice to validate adversarially) would have to be built on a title that *legitimately*
    contains them, which is why a blanket directional strip — the reference
    implementation's rule — was not adopted.

    What that removes is the pair that matters for a value rendered unedited into a
    one-line field: the bidirectional **overrides, embeddings and isolates**
    (`U+202A`–`U+202E`, `U+2066`–`U+2069`), whose only effect on a title is to make a human
    read something other than what is stored, and the zero-width padding a model adds when
    it is unsure of a character. Whitespace is then collapsed, because a title is one line:
    a newline in the column the client renders raw is the defect this function exists for.

    Then the quoting and prefixes the instruction already forbids, because an instruction is
    not a guarantee. Returns `None` rather than a fallback: a thread with no title renders as
    untitled, which is honest, while a fabricated one would be Eulen naming a conversation
    after nothing.
    """
    title = safe(raw).strip("\"'").strip()
    for prefix in TITLE_PREFIXES:
        if title.casefold().startswith(prefix):
            title = title[len(prefix) :].strip()
            break
    title = title.rstrip(TRAILING_PUNCTUATION).strip().strip("\"'").strip()
    if not title:
        return None
    return title[:MAX_TITLE_LENGTH].strip()
