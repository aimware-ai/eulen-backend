"""Compaction — and the recursion rule that makes it safe on a thread retained forever
(§8.6, §32.31).

## Model Experience

**Model-visible text:** `COMPACTION_INSTRUCTION`, appended as one trailing user message
after the spans being summarised.

**Token effect:** about 70 tokens of instruction, plus the spans themselves, paid once per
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

SUMMARY_TTL: Final = timedelta(days=30)
"""How long a computed summary is kept (§4.4).

Long, because recomputing costs a model call and the inputs do not change — a compacted
span is made of messages that are never rewritten. Explicit, because §4.4 admits no cached
value without a TTL, and unbounded caching of derived content is how a stale summary
outlives the thread it described.
"""

CACHE_SEGMENT: Final = "compaction"

COMPACTION_INSTRUCTION: Final = (
    "Summarise the conversation above for your own future reference. Keep what would "
    "change how you answer later: what the student is working on, decisions reached, "
    "facts established, and anything they asked you to do or avoid. Drop pleasantries "
    "and anything already superseded. Write it as compact notes, not as prose, and do "
    "not address the student — they will never see this."
)
"""§8.6's instruction.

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
    """Whether this thread has grown enough to compact (§8.6)."""
    return len(path) > COMPACTION_THRESHOLD


def retained(path: Sequence[MessageRow]) -> tuple[MessageRow, ...]:
    """The messages §8.4 keeps word-for-word — everything a summary does **not** stand in for.

    The complement of `sources_for`'s head, and it has to come from the same slice: a
    replacement surface derived from the *wire* form instead would cut at a message boundary
    rather than a row boundary, and the rows `wire_history` drops (a `system_note`, an
    assistant row that never answered) make those two boundaries disagree — leaving the model
    either an exchange the summary already described or a gap between the two.
    """
    return tuple(path[-VERBATIM_TAIL:])


def sources_for(path: Sequence[MessageRow]) -> tuple[tuple[MessageRow, ...], Span | None]:
    """The **original messages** a compaction summarises, and the span they cover.

    **This is where merge-never-copy-forward lives** (§32.31). The return type is messages
    from the thread — never a previous summary — so a second compaction of a longer thread
    re-reads the originals across the wider range rather than folding an earlier summary
    into a new one. There is no parameter here that could carry a prior summary, which is
    what makes the rule structural rather than a convention someone maintains.

    Everything except the verbatim tail is summarised, because the tail is what §8.4 keeps
    word-for-word and summarising it would paraphrase the exchange the student is
    looking at.

    **The span is what a summary is cached and identified by**, and `chat/turn.py` is the
    caller that matters: a turn asks for it before it assembles anything, so "which messages
    is this summary about" is answered once, from the rows, rather than inferred later from a
    message list that has already been through `wire_history`.
    """
    if not due(path):
        return (), None
    head = tuple(path[:-VERBATIM_TAIL])
    if not head:
        return (), None
    return head, Span(thread_id=str(head[0].thread_id), through_sequence=head[-1].sequence)


def request_messages(history: Sequence[Message]) -> tuple[Message, ...]:
    """The compaction call's messages: the unchanged replay, plus one trailing instruction.

    `history` is the turn's own already-assembled prefix and message surface, and the
    instruction is appended after it. Appending rather than prepending is §9.4's rule and
    §8.6's first, and it is the difference between paying for a cached prefix and paying for
    the whole conversation twice.

    **Nothing here takes the spans being summarised as an argument**, and that is deliberate
    rather than an oversight: the model has to read them to summarise them, the replay is what
    it reads them *in*, and a second copy appended after the instruction would be the same
    tokens twice. What `sources_for` decides is the span — which messages the summary is
    about, and therefore what it is cached under — and this function's contract is the replay
    that produces it.
    """
    return (*history, Message.user(COMPACTION_INSTRUCTION))


class SummaryCache:
    """Where a computed summary lives between turns (§4.4's application-cache role)."""

    def __init__(self, cache: Cache) -> None:
        self._cache = cache

    async def get(self, span: Span) -> str | None:
        return await self._cache.get(*span.key)

    async def set(self, span: Span, summary: str) -> None:
        await self._cache.set(*span.key, value=summary, ttl=SUMMARY_TTL)
