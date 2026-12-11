"""Compaction — and the recursion rule that makes it safe on a thread retained forever
(§8.6, §32.31).

## Model Experience

**Model-visible text:** `COMPACTION_INSTRUCTION`, appended as one trailing user message
after the spans being summarised.

**Token effect:** about 230 tokens of instruction, plus the spans themselves, paid once per
compaction rather than per turn — which is the whole economics of the feature: it spends
one call to stop paying for a growing history on every call after it.

**KV cache effect:** none. §9.4's rule is that auxiliary calls **append, never prepend**,
and this replays the unchanged prefix and adds one trailing message. `deepseek-harness`'s
own pattern, and it exists specifically to preserve prefix-cache reuse (§8.6 rule 1).

---

**Merge, never copy-forward** (§8.6 rule 2, §32.31). A new compaction summarises **the
original spans plus the previous summary's source range** — producing one summary at each
level rather than a summary of a summary. Without that rule, summaries of summaries
degrade without bound over a conversation retained indefinitely (§4.6), which the research
named as a blind spot with no mitigation anywhere in Eulen's prior documents.

The rule is structural here rather than remembered: `sources_for` returns **messages**, and
nothing in this module accepts a previous summary as input. There is no parameter through
which a copy-forward could be expressed, so the degrading path cannot be written by
accident.

**The summary is derived data, cached rather than stored.** §4.2 lists no table for it and
this module adds none: the inputs are the thread's own messages, which are retained
indefinitely and never rewritten, so a summary can always be reproduced from them. Losing
the cache costs one model call, not a conversation — and §4.4's rule that every cached
value carries an explicit TTL is honoured with a long one, because a thread compacted this
term should not be recompacted next term.

**Written when the span moves, reused until it does.** A turn asks `SummaryCache.latest` for
the newest summary and the span it covers; while that summary still covers a prefix of the
turn's history, the turn sends it plus what came after, and nothing is computed. A new
summary is written when the messages *beyond* the covered prefix grow past
`COMPACTION_THRESHOLD`, or their text past `COMPACTION_TOKENS`, again — not on every turn,
because merge-never-copy-forward means each new summary re-reads the originals from the
thread's first message, and a thread that re-summarised itself every turn would pay for its
whole history on every turn. The
`Pending` a turn carries is that decision, already made: which span, and how many of the
messages it is about to send it will replace.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Final

from eulen.chat.models import Message as MessageRow
from eulen.data.redis import Cache
from eulen.inference.context import VERBATIM_TAIL
from eulen.inference.tokens import count_text
from eulen.inference.wire import Message

logger = logging.getLogger(__name__)

COMPACTION_THRESHOLD: Final = 40
"""How many messages a thread carries before its older spans are compacted.

Delegated engineering: §8.6 fixes the *rules* — append, and merge rather than copy forward
— and names no trigger. Forty is roughly twenty exchanges, well past the point where the
earliest messages still earn their place on every turn, and comfortably inside the budget
so that compaction is an economy rather than a rescue. It fires long before §8.4's
truncation would, which is the intended order: summarising is a better answer than
dropping, and dropping is what happens if nothing summarised first.
"""

COMPACTION_TOKENS: Final = 64_000
"""How much text a thread's older messages may hold before they are compacted, however few.

Counting messages alone missed the threads that need this most. A student working through a
thesis chapter writes and receives thousands of tokens at a time: thirty such messages can pass
the whole context budget, and what did not fit was then dropped oldest first with nothing standing
in for it, because forty had not been reached. A quarter of the budget (`context_budget_tokens`)
leaves room for the tail, the files a thread carries and the turn's passages.

Only what is older than the verbatim tail is counted, because only that can be compacted: six long
messages at the end of a thread must not make every turn pay for a summary that cannot shorten
them. Attachments are not counted either. They have a byte budget of their own (§9.3), and one
large file would otherwise have its whole discussion summarised from the second question on.
"""

SUMMARY_TTL: Final = timedelta(days=30)
"""How long a computed summary is kept (§4.4).

Long, because recomputing costs a model call and the inputs do not change — a compacted
span is made of messages that are never rewritten. Explicit, because §4.4 admits no cached
value without a TTL, and unbounded caching of derived content is how a stale summary
outlives the thread it described.
"""

CACHE_SEGMENT: Final = "compaction"

CURRENT_SEGMENT: Final = "current"
"""The cache segment a thread's newest span is recorded under (§4.4, §8.6).

A pointer rather than a second copy: the summary itself lives under its span's own key, and
this holds only the sequence that names it, so the two can never disagree about the text —
only about which span is newest, and a stale answer there costs one recomputation."""

COMPACTION_INSTRUCTION: Final = (
    "Write working notes on the conversation above for your own future reference. You will "
    "continue from these notes and the last few messages alone, so keep what would change how "
    "you answer later. Use these headings, leaving out any that has nothing under it:\n"
    "Working on: what the student is trying to produce or understand, and how far they have got.\n"
    "Asked of you: how they want you to work, and anything to do or avoid.\n"
    "Decided: each choice made, and the reason given for it.\n"
    "Established: the facts, figures, names, dates, definitions and wording that later work "
    "depends on, exactly as stated, each with the source it came from where one was named. Say "
    "which were only suggested or left unconfirmed.\n"
    "Set aside: what was tried or considered and rejected, and why, so it is not proposed again.\n"
    "Still open: unanswered questions and the next step.\n"
    "Write compact notes, not prose. Drop pleasantries and anything already superseded, and add "
    "nothing the conversation does not say. Do not address the student — they will never see this."
)
"""§8.6's instruction.

**Headings, because a long piece of work is resumed from these notes and little else.** Asked only
for "facts" and "decisions", a summary keeps conclusions and loses what makes them usable: the
source a figure came from, whether it was confirmed, and what was already ruled out, which is then
suggested again. Each heading is one of those. What they still compress away is brought back word
for word when a message asks about it (`chat/recall.py`).

"They will never see this" is load-bearing: without it the model writes a summary as a
message *to* the student, which then reads as Eulen inexplicably recapping the
conversation when it is replayed as context on the next turn.
"""


@dataclass(frozen=True, slots=True)
class Span:
    """The range of a thread a summary covers.

    Identified by depth rather than by message id, because §7.3's forking means two
    branches share a prefix: a span expressed as "everything up to sequence N" is true of
    whichever branch is active, while a list of ids would be true of one of them.
    """

    thread_id: str
    through_sequence: int

    @property
    def key(self) -> tuple[str, ...]:
        """The cache key segments for this span."""
        return (CACHE_SEGMENT, self.thread_id, str(self.through_sequence))


def due(path: Sequence[MessageRow]) -> bool:
    """Whether this thread has grown enough to compact (§8.6): by how many messages it holds, or
    by how much they say (`COMPACTION_TOKENS`)."""
    if len(path) > COMPACTION_THRESHOLD:
        return True
    older = [row.content for row in path[:-VERBATIM_TAIL]]
    # A token is at least one byte, so most threads are settled without counting anything.
    if sum(len(content.encode("utf-8", "surrogatepass")) for content in older) <= COMPACTION_TOKENS:
        return False
    return sum(count_text(content) for content in older) > COMPACTION_TOKENS


def sources_for(path: Sequence[MessageRow]) -> tuple[tuple[MessageRow, ...], Span | None]:
    """The **original messages** a compaction summarises, and the span they cover.

    **This is where merge-never-copy-forward lives** (§32.31). The return type is messages
    from the thread — never a previous summary — so a second compaction of a longer thread
    re-reads the originals across the wider range rather than folding an earlier summary
    into a new one. There is no parameter here that could carry a prior summary, which is
    what makes the rule structural rather than a convention someone maintains.

    Everything except the verbatim tail is summarised, because the tail is what §8.4 keeps
    word-for-word and summarising it would paraphrase the exchange the student is looking
    at.
    """
    if not due(path):
        return (), None
    head = tuple(path[:-VERBATIM_TAIL])
    if not head:
        return (), None
    return head, Span(thread_id=str(head[0].thread_id), through_sequence=head[-1].sequence)


def request_messages(history: Sequence[Message]) -> tuple[Message, ...]:
    """The compaction call's messages: the unchanged replay, plus one trailing instruction.

    `history` is the turn's own already-assembled prefix and message surface — everything
    the summary is to stand in for — and the instruction is appended after it. Appending
    rather than prepending is §9.4's rule and §8.6's first, and it is the difference between
    paying for a cached prefix and paying for the whole conversation twice.

    **One parameter, because one is what the call is made of.** An earlier signature also
    took the source rows and never read them, which made a caller believe the choice of
    sources was visible here; it is made by `sources_for`, and the messages are the whole of
    what this returns.
    """
    return (*history, Message.user(COMPACTION_INSTRUCTION))


@dataclass(frozen=True, slots=True)
class Pending:
    """A compaction a turn is to make, and what it will replace (§8.6).

    `covers` is how many of the turn's leading wire messages the new summary will stand in
    for — the head `sources_for` returned, counted in the messages the assembler will
    actually send, because that is the list the summary is spliced into.
    """

    span: Span
    covers: int


class SummaryCache:
    """Where a computed summary lives between turns (§4.4's application-cache role).

    **Two keys per summary, and the second is what makes the feature economical.** The
    summary itself is stored under its span (`Span.key`), and the span of the newest one is
    recorded under the thread (`CURRENT_SEGMENT`) so a later turn can *find* it: a span's key
    moves as the thread grows, so a lookup by the current head would miss every turn and
    recompute the whole conversation each time. `latest` is the read side of that pointer.
    """

    def __init__(self, cache: Cache) -> None:
        self._cache = cache

    async def get(self, span: Span) -> str | None:
        return await self._cache.get(*span.key)

    async def set(self, span: Span, summary: str) -> None:
        await self._cache.set(*span.key, value=summary, ttl=SUMMARY_TTL)
        await self._cache.set(
            CACHE_SEGMENT,
            span.thread_id,
            CURRENT_SEGMENT,
            value=str(span.through_sequence),
            ttl=SUMMARY_TTL,
        )

    async def latest(self, thread_id: str) -> tuple[Span, str] | None:
        """This thread's newest summary and the span it covers, or `None`.

        The pointer is a hint and is treated as one: a value that is absent, unparseable, or
        whose summary has expired says only that there is nothing to reuse, and the cost of
        believing it wrongly is one compaction call rather than a wrong answer.
        """
        recorded = await self._cache.get(CACHE_SEGMENT, thread_id, CURRENT_SEGMENT)
        if recorded is None:
            return None
        try:
            sequence = int(recorded)
        except ValueError:
            logger.warning(
                "A compaction pointer was not a sequence; the summary will be recomputed",
                extra={"thread_id": thread_id},
            )
            return None
        span = Span(thread_id=thread_id, through_sequence=sequence)
        summary = await self.get(span)
        return None if summary is None else (span, summary)
