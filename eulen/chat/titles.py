"""Thread titling — one auxiliary call on a thread's first turn (§9.4, §18.3).

## Model Experience

**Model-visible text:** `TITLE_INSTRUCTION`, appended as one trailing user message after
the turn it titles.

**Token effect:** about 45 tokens of instruction and a handful of output, once per thread
rather than once per turn. It is charged exactly to the triggering turn, through that
turn's retention (§18.6).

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

import unicodedata
from collections.abc import Sequence
from typing import Final

from eulen.inference.wire import Message

MAX_TITLE_LENGTH: Final = 80
"""How long a stored title may be.

A ceiling rather than a target. The instruction asks for something short; this is what
stops a model that ignored it from writing a paragraph into a column the client renders
on one line.
"""

DIRECTIONAL_CONTROLS: Final[frozenset[str]] = frozenset(
    "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)
"""The bidi embeddings, overrides and isolates: dropped from a title, always.

These reorder the text *around* them, which is what makes them a spoofing tool rather than
a typographic one: an override in a stored title reorders the client's own chrome beside it,
and in a shared thread (§16.5) one participant's title renders for everybody. Dropped whole
rather than escaped, because a title is one line of plain text and none of them carries any.

**The directional *marks* are deliberately not here** — `LRM` (`U+200E`), `RLM` (`U+200F`) and
`ALM` (`U+061C`). They fix the display order of a genuinely mixed string instead of overriding
it, Arabic text uses them, and the measured corpus contains them in real Arabic answers
(`dossier/deepseek-harness.md` §2, R19: 2 of 981). A rule that stripped them would damage the
language this product is half written in to remove a hazard they do not create.
"""

INVISIBLE_CONTROLS: Final[frozenset[str]] = frozenset("\u200b\u2060\ufeff")
"""Zero-width characters with no orthographic function, dropped for `DIRECTIONAL_CONTROLS`'
reason in a smaller size: nothing renders, so nothing is lost, and a title that is not the
length it looks is a title nobody can search for.

**`ZWNJ` and `ZWJ` (`U+200C`, `U+200D`) are deliberately not here.** They *do* have an
orthographic function in Arabic-script text — a joiner decides whether letters ligate — so
removing one would silently misspell a word the model got right.
"""

UNSAFE_CATEGORIES: Final[frozenset[str]] = frozenset({"Cc", "Cs", "Co", "Cn"})
"""Unicode general categories that are never text: control, surrogate, private-use, unassigned.

Through `unicodedata` rather than a code-point list, because a list would have to enumerate
`C0`, `C1` and `DEL` and would still be wrong the day a category gains a member — and `Cc`
covers the escape sequences and the NUL the harness's P8 probe found stored verbatim.
"""


def safe(raw: str) -> str:
    """`raw` as one line of plain text, with nothing unsafe or invisible left in it.

    Four transformations, each answering a failure that was executed against the previous
    implementation (`dossier/deepseek-harness.md` §3.2, P8: every control and directional
    character was retained in the stored title):

    1. Nothing in `DIRECTIONAL_CONTROLS`, `INVISIBLE_CONTROLS` or `UNSAFE_CATEGORIES`
       survives. That is the whole unsafe set, and it removes a bidi override that would
       reorder the client's own chrome, an escape sequence, and a NUL alike.
    2. Every remaining run of whitespace becomes one space, so a newline, a tab or a
       multi-line injection collapses instead of reaching a one-line column. `U+00A0` and the
       other space separators are folded in too: a non-breaking space in a title is a title
       whose words do not wrap where they should.
    3. The ends are stripped, so a title never renders with a leading or trailing space.
    4. Nothing else changes. Letters, punctuation, emoji, digits in either numeral system and
       the directional marks Arabic needs are all text, and a normaliser that touched them
       would be rewriting the model's answer rather than protecting the surface it lands on.
    """
    kept: list[str] = []
    for character in raw:
        if character in DIRECTIONAL_CONTROLS or character in INVISIBLE_CONTROLS:
            continue
        # **Whitespace before the category check, and the order is load-bearing.** `\n`, `\r`
        # and `\t` are `Cc`, so testing the category first would *drop* them — joining the
        # words they separate rather than admitting that they separate words, which turns
        # "titration\ncurves" into "titrationcurves".
        if character.isspace():
            kept.append(" ")
            continue
        if unicodedata.category(character) in UNSAFE_CATEGORIES:
            continue
        kept.append(character)
    return " ".join("".join(kept).split())


TITLE_PREFIXES: Final = ("title:", "عنوان:")
"""The prefix the instruction forbids, in both languages this product writes in.

Case-folded on both sides before the comparison, so one entry covers every spelling of it
rather than the three the first version listed. `عنوان` is here for §22.3's reason read the
other way round: the instruction says "in the language the student is writing in", so an
Arabic answer prefixes it in Arabic, and a rule that only knew the English spelling would
store the one thing the instruction asked the model not to write — which is the failure the
docstring on `clean` says this whole step exists to catch.
"""

TRAILING_PUNCTUATION: Final = ".!?،؛؟"
"""What a one-line title never ends with, in either script.

`؟` (`U+061F`) is the Arabic question mark, the counterpart of the `?` already in the list;
without it every Arabic title the model punctuated as a question kept its question mark, and
the list looked complete while covering one script.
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

    **`safe` runs first, and everything below it runs on what survived.** Order matters
    here: the quoting and prefix rules are string surgery that assumes one line of plain
    text, and running them over a string that still carried an escape sequence or a bidi
    override would be deciding where a title ends using characters that lie about where it
    ends. Normalising first means the rules below read the title the student would see.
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
