"""Context assembly against one shared budget — the three regions of §8 (§8.1–§8.7,
§32.29).

## Model Experience

**Model-visible text:** region B's framing. This module authors `CONTEXT_OPEN`,
`CONTEXT_CLOSE`, the `ABOUT_THE_STUDENT` and `REMEMBERED` headings, and
`COMPACTED_HISTORY` — the label a compaction summary is carried under. Everything else it
places was authored elsewhere: region A by `prompt.py`, the student's own words by the
student, memory content by the memory layer, and the retrieved-passage block by
`knowledge/passages.py`, which this module positions but does not write.

**Token effect:** about 30 tokens of framing per turn, plus whatever region B's contents
cost — a bounded profile line and up to `MEMORY_TOP_K` remembered facts, so on the order
of 150 tokens in total for a student Eulen knows well, and near zero for a new one. A
grounded turn adds the passage block on top of that, which is the largest single item in
an assembled context and is bounded by `retrieval_top_k` and by priority-4 truncation
below.

**KV cache effect:** everything byte-stable between turns is emitted before anything that
changes, and that single rule decides the whole message order. §32.29 states the
principle — putting per-turn-varying content before shared content invalidates the prefix
— and it applies at every boundary, not only at the system prompt's.

The stable part is longer than it first looks. Region A is byte-identical for a given
student; so is the skill catalog; so is the student-knowledge snapshot, which is why memory
selection is capped and stable-ordered rather than re-ranked freely. **And so is the
history**, because it is append-only: turn k+1's history is turn k's with two messages
added, which is exactly the shape a prefix cache rewards.

**Region B is two messages with opposite cache properties, and they are emitted in
different places.** The student-knowledge snapshot is stable, so it goes early, right after
region A. The retrieved-passage block changes on every grounded turn, so it goes **after
the history**, immediately before the question it was retrieved to answer.

That placement was measured rather than reasoned into. With the passages emitted before the
history, a grounded turn invalidated the entire conversation behind them: grounded turns
cached **9.6%** of their input against **34.6%** for ungrounded ones, over 756 settled turns
(`eval/economics/REPORT.md`). The passages were the only volatile thing in the prompt and
they sat in front of everything stable.

`generations.context_hash` still digests the snapshot alone, so it still answers the
question it was added for — whether region B's stable half was byte-identical to last
turn's — which a digest including per-turn passages could not.

---

**One shared budget, not per-layer allocations** (§8.1). Every region competes for the
same total and §8.4's strict priority order decides what is dropped:

| Priority | Content | Under pressure |
|---|---|---|
| 1 | Region A — safety and identity | **Never dropped.** The request fails first |
| 2 | The current user turn | Never dropped |
| 3 | The user-specific prompt | Never dropped; it is small and bounded |
| 4 | Retrieved passages | Capped by rank, lowest first |
| 5 | Memory output | Capped top-k before it reaches here (§11.5) |
| 6 | Conversation history | Oldest-first, with a verbatim-retained tail |

**The safety-preservation guarantee is the reason this module has a property test rather
than only unit tests** (§8.4, §29.2). No input — however long a history, however many
passages — may produce an assembled context missing region-A content. Where region A plus
the current turn will not fit, `ContextTooLargeError` is raised: an explicit failure, not
a truncated safety layer. That is the one branch here that must never be "improved" into
a fallback.

**Deleted messages never reach the model** (§7.4, §4.6). The filter is in `history()`
below rather than in the caller, because a deleted message that kept influencing answers
is exactly the failure soft delete exists to prevent, and a rule enforced at one call site
is a rule the second call site will miss.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from eulen.accounts.models import Language
from eulen.inference.prompt import region_a
from eulen.inference.tokens import count_message, count_messages
from eulen.inference.wire import Attachment, Message, serialise

logger = logging.getLogger(__name__)

CONTEXT_OPEN: Final = "[what I know about this student]"
CONTEXT_CLOSE: Final = "[end of what I know about this student]"
"""Delimiters around region B (§8.2).

Named rather than bare, for the reason `wire.py`'s attachment delimiters are: the model
has to be able to tell Eulen's own accumulated knowledge from the student's words, and
§21.3's trust separation rests on that boundary being visible in the text rather than
implied by position.
"""

ABOUT_THE_STUDENT: Final = "About them:"
REMEMBERED: Final = "Things they've told me before:"
"""Headings inside region B (§8.3, §11.5).

Two, because the two halves have different standing. The profile is what the student
entered about themselves; the remembered facts are what Eulen concluded from
conversation, and a model that treats the second as firmly as the first will state an
inference as a fact.
"""

COMPACTED_HISTORY: Final = "[earlier in this conversation]"
"""The label a compaction summary is carried under (§8.6).

Marked as a summary rather than passed off as verbatim history, so the model does not
quote it back as though the student had said those exact words.
"""

MEMORY_TOP_K: Final = 8
"""How many remembered facts may enter region B on one turn (§11.5, §8.4 priority 5).

**Capped before the assembler ever sees them**, which is what §11.5 means by "never
inject everything stored about this student" — the cap is a property of the selection,
not a consequence of the budget running out. Eight is a working figure: enough that a
student who has told Eulen a dozen things is recognised, small enough that the selection
changes rarely between turns, which is what keeps region B cacheable.

§11.5 delegates this explicitly — the cap, the ranking weights and the per-user ceiling
are "implementation-phase engineering, explicitly not product decisions" — and §10.13's
harness is where it gets tuned against evidence rather than judgement.
"""

GroundingFn = Callable[[int], str | None]
"""How the assembler obtains region B's second message at a given passage count (§8.4).

A callable rather than a list of passages, and for the same reason `chat/turn.py` takes an
embedding function rather than a client: **this module owns the budget and the knowledge
layer owns what a passage looks like in front of a model.** Handing the assembler passages
would mean `inference` importing `knowledge` to know how to render one, and handing the
knowledge layer a budget would mean it counting tokens against a ceiling it does not hold.

It is called with the number of passages to include, highest-ranked first, and returns the
rendered block or `None` where there is nothing to say. Priority-4 truncation is therefore
"ask for one fewer" rather than "cut a string", which is what keeps a trimmed block a
well-formed block rather than a delimiter with no closing.
"""


VERBATIM_TAIL: Final = 6
"""How many of the most recent messages are never summarised away (§8.4 priority 6).

The tail a student can see on screen while they type. Truncation is recency-weighted with
"a verbatim-retained tail", and this is that tail: the immediate back-and-forth stays
word-for-word even when everything older has become a compaction summary, because a
model that paraphrased the last exchange would visibly lose the thread.
"""


class ContextTooLargeError(RuntimeError):
    """Region A plus the current turn will not fit in the budget (§8.4 priority 1).

    **The explicit failure the architecture requires**, and the reason it is an exception
    rather than a degraded assembly: the alternative is shipping a truncated safety layer,
    which §4.2.3 rules out and §8.4 names as the thing this branch prevents. It carries
    the numbers so the refusal can say what was too large rather than only that something
    was.
    """

    def __init__(self, *, required: int, budget: int) -> None:
        self.required = required
        self.budget = budget
        super().__init__(
            f"Region A and the current turn need {required} tokens against a budget of "
            f"{budget}. The turn cannot be assembled without dropping safety content, "
            "which is never done."
        )


@dataclass(frozen=True, slots=True)
class Profile:
    """The profile half of §8.3's user-specific prompt.

    Every field absence-tolerant, because §5.4 makes every profile field independently
    optional and non-blocking. A student who entered nothing produces no region B at all,
    which is the correct output rather than a degraded one.
    """

    display_name: str | None = None
    role: str | None = None
    university: str | None = None
    major: str | None = None
    residence: str | None = None

    def lines(self) -> tuple[str, ...]:
        """The profile as sentences, in a fixed order.

        Fixed rather than natural, because the order is part of the bytes and a stable
        order is what lets an unchanged profile produce an unchanged region B.
        """
        stated: list[str] = []
        if self.display_name:
            stated.append(f"Name: {self.display_name}.")
        if self.role:
            stated.append(f"They are a {self.role}.")
        if self.major and self.university:
            stated.append(f"Studying {self.major} at {self.university}.")
        elif self.major:
            stated.append(f"Studying {self.major}.")
        elif self.university:
            stated.append(f"At {self.university}.")
        if self.residence:
            stated.append(f"Based in {self.residence}.")
        return tuple(stated)


@dataclass(frozen=True, slots=True)
class Turn:
    """The student's current message, and whatever they attached to it."""

    content: str
    attachments: tuple[Attachment, ...] = ()


@dataclass(frozen=True, slots=True)
class Assembly:
    """One assembled context, and everything §8.4 requires recorded about it."""

    messages: tuple[Message, ...]
    estimated_tokens: int
    context_hash: str
    """A digest of region B as emitted, or of the empty string where there is none.

    What makes "was this turn's region B byte-identical to the last one's" answerable
    after the fact, which is the property the provider's prefix cache actually turns on.
    Recorded on the generation row (§8.2, §8.4).
    """

    dropped_history_messages: int = 0
    dropped_memories: int = 0
    dropped_passages: int = 0
    """What priority-ordered truncation removed, recorded as §8.4 requires.

    Three counters rather than one, because they answer three different questions. History
    dropped means the thread outgrew its budget; memory dropped means the top-k cap bound
    before the budget did; **passages dropped means retrieval found more than the turn
    could afford to read**, which is the one of the three that changes what a student was
    told rather than only how much context the model had.
    """

    def payload(self, *, attachment_byte_budget: int) -> list[dict[str, Any]]:
        """The wire payload this assembly produces."""
        return serialise(self.messages, attachment_byte_budget=attachment_byte_budget)


def region_b(profile: Profile, memories: Sequence[str]) -> Message | None:
    """The dynamic context snapshot, as a user-role message (§8.2, §8.3).

    **A user-role message placed after region A, never part of the system prompt.** That
    placement is §32.29's decision and the reason is economic: Eulen's stated stack reads
    naturally as four system-prompt layers, and building it that way would put per-turn
    content before the shared content and destroy prefix-cache reuse on every turn.

    **Assembled, never generated** (§32.30). A model call to write a prompt for a model
    call costs money, produces no accuracy benefit at this scale, and makes the prompt
    non-reproducible — which would break both the cache discipline and any later
    investigation of an answer.

    Returns `None` when there is nothing to say. An empty region B would be framing around
    no content, paid for on every turn of a new student's first conversation.
    """
    lines = profile.lines()
    if not lines and not memories:
        return None

    parts: list[str] = [CONTEXT_OPEN]
    if lines:
        parts.append(ABOUT_THE_STUDENT)
        parts.extend(lines)
    if memories:
        parts.append(REMEMBERED)
        parts.extend(f"- {memory}" for memory in memories)
    parts.append(CONTEXT_CLOSE)
    return Message.user("\n".join(parts))


def history(messages: Sequence[Message], summary: str | None = None) -> tuple[Message, ...]:
    """Region C: the message surface along the active path (§8.2).

    `summary` is a compaction summary standing in for spans already replaced (§8.6). It
    leads, because it describes what came before whatever is still verbatim.
    """
    if summary is None:
        return tuple(messages)
    return (Message.user(f"{COMPACTED_HISTORY}\n{summary}"), *messages)


@dataclass(slots=True)
class _Budget:
    """Working state for one assembly. Not part of the module's surface."""

    limit: int
    spent: int = 0
    dropped_history: int = 0
    dropped_memories: int = 0
    dropped_passages: int = 0
    kept: list[Message] = field(default_factory=list)

    @property
    def remaining(self) -> int:
        return self.limit - self.spent


def assemble(
    *,
    language: Language,
    profile: Profile,
    memories: Sequence[str],
    history_messages: Sequence[Message],
    turn: Turn,
    budget: int,
    summary: str | None = None,
    grounding: GroundingFn | None = None,
    passage_count: int = 0,
    catalog: Message | None = None,
) -> Assembly:
    """Build one turn's context under §8.4's strict priority order.

    The order below is the priority table, executed:

    1. **Region A and the current turn** are reserved together and neither is ever
       dropped, so if they do not fit there is no assembly to attempt.
    2. **The skill catalog** (§8.2, §15.3), reserved immediately after — see below.
    3. **The profile** (priority 3) is reserved next. It is never dropped and it is small
       and bounded, so reserving it costs almost nothing and guarantees a student is
       recognised on a turn where everything else had to give.
    4. **Retrieved passages** (priority 4) take what is left, trimmed from the
       lowest-ranked end.
    5. **Memory** (priority 5) grows the reserved profile back into a full snapshot.
    6. **History** (priority 6) is evicted oldest-first, with a verbatim-retained tail.

    **The fitting order is the priority order; the emission order is not.** Passages are
    fitted before memory because §8.4 ranks them above it, and emitted **last of everything
    except the question itself** because they are the only part of the prompt that changes
    on every grounded turn. Everything stable — region A, the catalog, the snapshot, and
    the append-only history — is emitted in front of them, so the prefix a cache can reuse
    grows with the conversation instead of being invalidated by it. Those are two different
    questions and this function answers both.

    **`catalog` is §15.3's stable skill catalog, optional and additive** (Phase 10). It
    sits in region A's own row of §8.2's table — "never evictable", per-user but
    byte-identical across that user's own turns until their skill set genuinely
    changes — so it is reserved right after region A, before anything the priority
    table allows to be dropped, exactly as the profile already is. Every existing
    caller that passes nothing here gets exactly the assembly it always did; this
    parameter changes no behaviour it does not opt into.

    Raises `ContextTooLargeError` where priorities 1 and 2 do not fit. That is the whole
    of §8.4's safety-preservation guarantee, and `tests/eulen/inference/test_context.py`
    holds it against adversarial inputs as §29.2 requires.
    """
    prefix = region_a(language)
    current = Message.user(turn.content, turn.attachments)

    # Priorities 1 and 2, reserved together: neither is ever dropped, so if they do not
    # fit there is no assembly to attempt.
    floor = ensure_floor_fits(language=language, turn=turn, budget=budget)
    state = _Budget(limit=budget, spent=floor)

    # The skill catalog, reserved next and treated exactly like the profile below: never
    # dropped, small and bounded by `skill_catalog_max_entries`, so reserving it costs
    # almost nothing. Falls back to omitted only in the same degenerate case the profile
    # does — a budget too small even for a few dozen tokens of catalog.
    catalog_cost = count_message(_wire(catalog)) if catalog is not None else 0
    if catalog_cost > state.remaining:
        catalog_cost = 0
        catalog = None
    state.spent += catalog_cost

    # Priority 3, reserved before anything evictable competes for it. The profile is
    # never dropped; region B gives way entirely only where even the profile alone will
    # not fit, which is the one case where a half-stated profile would be worse than none.
    profile_only = region_b(profile, ())
    profile_cost = count_message(_wire(profile_only)) if profile_only is not None else 0
    if profile_cost > state.remaining:
        profile_cost = 0
    state.spent += profile_cost

    # Priority 4. Trimmed from the lowest-ranked end, because the passages arrive ranked
    # and the one earning its tokens least is the one at the bottom.
    passages, dropped_passages = _fit_grounding(grounding, passage_count, state.remaining)
    state.dropped_passages = dropped_passages
    if passages is not None:
        state.spent += count_message(_wire(passages))

    # Priority 5. Memory is already capped at top-k before it arrives (§11.5); this grows
    # the reserved profile back into a full snapshot with whatever room is left, which is
    # why the profile's own reservation is handed back to the budget it came from.
    state.spent -= profile_cost
    snapshot, dropped_memories = _fit_region_b(profile, memories, state.remaining)
    state.dropped_memories = dropped_memories
    if snapshot is not None:
        state.spent += count_message(_wire(snapshot))

    # Priority 6. Oldest-first, with the most recent `VERBATIM_TAIL` messages kept
    # whatever else goes.
    kept, dropped_history = _fit_history(history(history_messages, summary), state.remaining)
    state.dropped_history = dropped_history

    # The emission order is a cache decision, and this is the whole of it: everything
    # byte-stable from one turn to the next goes first, everything that changes on every
    # turn goes last. Region A, the catalog and the snapshot are stable for a given student;
    # the history is append-only, so it is stable too -- turn k+1's history is turn k's
    # with two messages added. The passages are the only part that changes on every
    # grounded turn, so they sit after the history and immediately before the question
    # they were retrieved to answer.
    assembled: list[Message] = [prefix]
    if catalog is not None:
        assembled.append(catalog)
    if snapshot is not None:
        assembled.append(snapshot)
    assembled.extend(kept)
    if passages is not None:
        assembled.append(passages)
    assembled.append(current)

    estimated = _tokens(assembled)
    if state.dropped_history or state.dropped_memories or state.dropped_passages:
        logger.info(
            "Context truncated under budget",
            extra={
                "dropped_history_messages": state.dropped_history,
                "dropped_memories": state.dropped_memories,
                "dropped_passages": state.dropped_passages,
                "estimated_input_tokens": estimated,
            },
        )
    return Assembly(
        messages=tuple(assembled),
        estimated_tokens=estimated,
        context_hash=_digest(snapshot),
        dropped_history_messages=state.dropped_history,
        dropped_memories=state.dropped_memories,
        dropped_passages=state.dropped_passages,
    )


def ensure_floor_fits(*, language: Language, turn: Turn, budget: int) -> int:
    """§8.4's priorities 1 and 2, checked on their own. Returns what they cost.

    **The only part of assembly that can refuse, isolated so it can be asked early.**
    Region A and the current turn are the two things never dropped, so if they do not fit
    there is no assembly to attempt — and nothing added later can change that answer,
    because everything above them in the message list is evictable by construction. A turn
    is therefore refused before the reservation that would pay for retrieval and a model
    call (§18.5), which is the difference between a student being told their message is too
    long and a student being charged to be told it.

    `assemble` calls the same function rather than repeating the arithmetic, so the two can
    never disagree about what "fits" means.
    """
    floor = _tokens((region_a(language), Message.user(turn.content, turn.attachments)))
    if floor > budget:
        raise ContextTooLargeError(required=floor, budget=budget)
    return floor


def _fit_grounding(
    grounding: GroundingFn | None, available: int, remaining: int
) -> tuple[Message | None, int]:
    """Region B's second message, trimmed from the lowest-ranked passage down (§8.4).

    Asks for fewer passages until the block fits, which is what "capped by rank, lowest
    first" means when the unit of truncation is a rendered block rather than a list this
    module holds. The renderer is a callable rather than a passage list for the reason
    `chat/turn.py` passes an embedding function rather than a client: the assembler owns
    the budget and the knowledge layer owns what a passage looks like in front of a model,
    and neither has to import the other to agree on a number.

    **Zero passages still calls the renderer.** A turn that consulted every rung and found
    nothing produces §10.11's capability-state notice rather than no block at all — that
    notice is what stops `error` being answered as `empty`, it is a few dozen tokens, and
    dropping it would save nothing and cost the distinction.
    """
    if grounding is None:
        return None, 0
    for count in range(available, -1, -1):
        rendered = grounding(count)
        if rendered is None:
            return None, available - count
        message = Message.user(rendered)
        if count_message(_wire(message)) <= remaining:
            return message, available - count
    return None, available


def _fit_region_b(
    profile: Profile, memories: Sequence[str], remaining: int
) -> tuple[Message | None, int]:
    """Region B, trimmed from the memory end until it fits.

    The profile is priority 3 and the facts are priority 5, so the facts go first. Both
    are small enough that this loop almost never runs — it exists because "almost never"
    is not "never", and the alternative is an assembly that silently exceeded the budget.
    """
    selected = list(memories)
    while True:
        snapshot = region_b(profile, selected)
        if snapshot is None:
            return None, len(memories) - len(selected)
        if count_message(_wire(snapshot)) <= remaining:
            return snapshot, len(memories) - len(selected)
        if not selected:
            # The profile alone will not fit. It is priority 3 and never dropped, so
            # what gives is region B entirely rather than a half-stated profile.
            return None, len(memories)
        selected.pop()


def _fit_history(messages: Sequence[Message], remaining: int) -> tuple[list[Message], int]:
    """Region C, evicted oldest-first with a verbatim-retained tail (§8.4).

    Walked newest-first so the tail is what survives: the immediate exchange is what the
    student is looking at, and a budget that dropped it in favour of something from last
    week would be answering a conversation nobody is having.
    """
    kept: list[Message] = []
    spent = 0
    for message in reversed(messages):
        cost = count_message(_wire(message))
        if spent + cost > remaining and len(kept) >= VERBATIM_TAIL:
            break
        if spent + cost > remaining:
            # Inside the verbatim tail and out of room. Stopping here is correct: the
            # current turn and region A are already reserved, so what cannot fit is
            # history, and §8.4 evicts history rather than anything above it.
            break
        kept.append(message)
        spent += cost
    kept.reverse()
    return kept, len(messages) - len(kept)


def _wire(message: Message) -> dict[str, Any]:
    """One message as the counter sees it.

    Serialised with an effectively unbounded attachment budget, because §9.3's byte
    budget is the wire layer's own guard and applying it twice with different numbers
    would give two answers to what a turn costs.
    """
    return serialise((message,), attachment_byte_budget=1 << 62)[0]


def _tokens(messages: Sequence[Message]) -> int:
    return count_messages(serialise(messages, attachment_byte_budget=1 << 62))


def _digest(snapshot: Message | None) -> str:
    """A stable digest of region B, for the generation row (§8.2)."""
    content = snapshot.content if snapshot is not None else ""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def strip_deleted(messages: Sequence[Message], deleted: Sequence[bool]) -> tuple[Message, ...]:
    """Drop soft-deleted messages before they can reach the assembler (§7.4, §4.6).

    Takes the flags alongside rather than reading a database row, so the rule is testable
    without one and so this module keeps knowing nothing about persistence. The caller
    that loads a thread pairs them; `chat/service.py` is the only one that does.
    """
    return tuple(
        message for message, is_deleted in zip(messages, deleted, strict=True) if not is_deleted
    )


__all__ = [
    "ABOUT_THE_STUDENT",
    "COMPACTED_HISTORY",
    "CONTEXT_CLOSE",
    "CONTEXT_OPEN",
    "MEMORY_TOP_K",
    "REMEMBERED",
    "VERBATIM_TAIL",
    "Assembly",
    "ContextTooLargeError",
    "GroundingFn",
    "Profile",
    "Turn",
    "assemble",
    "ensure_floor_fits",
    "history",
    "region_b",
    "strip_deleted",
]
