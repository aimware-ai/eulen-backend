"""Context assembly against one shared budget — the three regions of §8 (§8.1–§8.7,
§32.29).

## Model Experience

**Model-visible text:** region B's framing. This module authors `CONTEXT_OPEN`,
`CONTEXT_CLOSE`, the `ABOUT_THEM` and `REMEMBERED` headings, and
`COMPACTED_HISTORY` — the label a compaction summary is carried under. In a thread shared
through a study group (§16.5.1) it also authors the conversation block — `SHARED_OPEN`,
the group and participant lines, `SHARED_CLOSE` — the asker's private block and its
`PRIVACY_INSTRUCTION`, and `attributed`'s `[from …]` label on each student message. Where
a turn redirected an interrupted answer (§7.9) it authors one `REDIRECTED` line.
Everything else it places was authored elsewhere: region A by `prompt.py`, the student's
own words by the student, what the person does and how to help them by `audience.py`, memory
content by the memory layer, what a university publishes by `campus.py`, and the
retrieved-passage block by `knowledge/passages.py`, which this module positions but does not write.

**Token effect:** about 30 tokens of framing per turn, plus whatever region B's contents
cost — the profile (`audience`, about 100 tokens for a person who finished setup), up to
`memory.service.STANDING_LIMIT` standing facts and up to `MEMORY_TOP_K` ranked ones, about 14
tokens each, so on the order of 400 tokens for a student whose store has grown toward its ceiling,
and near zero for a new one. A conversation about a catalogue course adds what is published of it,
a turn the person's saved exam dates bear on adds those (at most about 150 tokens), and a message
about an exam or marks the guidance for it, placed directly before the question
(`audience` states both costs). A message about their university adds what it publishes on that,
between the passages and the guidance (`campus` states its cost). A
grounded turn adds the passage block on top of that, which is the largest single item in
an assembled context and is bounded by `retrieval_top_k` and by priority-4 truncation
below. A shared thread adds about 90 tokens of framing and privacy instruction, one line
per participant (at most `MAX_LISTED_PARTICIPANTS`), and about five tokens of label per
student message in the history; its region B carries no memory at all.

**KV cache effect:** everything byte-stable between turns is emitted before anything that
changes, and that single rule decides the whole message order. §32.29 states the
principle — putting per-turn-varying content before shared content invalidates the prefix
— and it applies at every boundary, not only at the system prompt's.

The stable part is longer than it first looks. Region A is byte-identical for a given
student, **and so is the history**, because it is append-only:
turn k+1's history is turn k's with two messages added, which is exactly the shape a
prefix cache rewards. The student-knowledge snapshot is *not* among them — it carries
§11.5's per-message ranking, so on a student with a memory it changes whenever they say
anything (§32.93).

**Region B is two messages, and neither is emitted where it once was.** The
student-knowledge snapshot and the turn's own instant change from turn to turn, so both
sit **after the history**, in front of the retrieved passages. The retrieved-passage block
changes on every grounded turn and goes **last**, immediately before the question it was
retrieved to answer. Everything byte-stable — region A and the append-only history — stays
in front of all three.

That placement was measured rather than reasoned into. With the passages emitted before the
history, a grounded turn invalidated the entire conversation behind them: grounded turns
cached **9.6%** of their input against **34.6%** for ungrounded ones, over 766 settled turns
(`eval/economics/REPORT.md`). Per-turn-varying content was sitting in front of everything
stable.

`generations.context_hash` still digests the snapshot alone, so it still answers the
question it was added for — whether region B's stable half was byte-identical to last
turn's — which a digest including per-turn passages could not.

**A shared thread keeps both properties.** The conversation block is a pure function of
the group's membership and who is asking, so consecutive turns by one participant emit
the same bytes; a different participant asking changes region B, as a different student
always did. Each history label is a function of the message's own author, fixed when it
was written, so the history stays append-only in bytes as well as in rows.

---

**One shared budget, not per-layer allocations** (§8.1). Every region competes for the
same total and §8.4's strict priority order decides what is dropped:

| Priority | Content | Under pressure |
|---|---|---|
| 1 | Region A — safety and identity | **Never dropped.** The request fails first |
| 2 | The current user turn | Never dropped |
| 3 | The user-specific prompt | Never dropped; it is small and bounded |
| 4 | Retrieved passages | Capped by rank, lowest first |
| 4a | Earlier messages brought back word for word (`chat/recall.py`) | Dropped whole |
| 5 | Memory output | Capped top-k before it reaches here (§11.5) |
| 6 | Conversation history | Oldest-first; the verbatim tail is compaction's (`VERBATIM_TAIL`) |

**The safety-preservation guarantee is the reason this module has a property test rather
than only unit tests** (§8.4, §29.2). No input — however long a history, however many
passages — may produce an assembled context missing region-A content. Where region A plus
the current turn will not fit, `ContextTooLargeError` is raised: an explicit failure, not
a truncated safety layer. That is the one branch here that must never be "improved" into
a fallback.

**Deleted messages never reach the model** (§7.4, §4.6). The filter is in
`chat/service.py`'s `active_path` and `lineage` rather than repeated at every reader,
because a deleted message that kept influencing answers is exactly the failure soft delete
exists to prevent, and a rule enforced at one call site is a rule the second call site will
miss. What reaches this module is already an active path, so nothing here filters again.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from eulen.accounts.models import Language
from eulen.inference.audience import Audience
from eulen.inference.prompt import region_a
from eulen.inference.tokens import count_message, count_messages
from eulen.inference.wire import Attachment, Message, serialise

logger = logging.getLogger(__name__)

CONTEXT_OPEN: Final = "[what I know about this person]"
CONTEXT_CLOSE: Final = "[end of what I know about this person]"
"""Delimiters around region B (§8.2).

Named rather than bare, for the reason `wire.py`'s attachment delimiters are: the model
has to be able to tell Eulen's own accumulated knowledge from the student's words, and
§21.3's trust separation rests on that boundary being visible in the text rather than
implied by position.
"""

ABOUT_THEM: Final = "About them:"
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

SHARED_OPEN: Final = "[about this conversation]"
SHARED_CLOSE: Final = "[end of about this conversation]"
"""Delimiters around a shared thread's conversation block (§16.5.1).

What the whole group can know: which group this is, who is in it, and who is asking. The
asker's own profile is a separate block with its own delimiters, because the two have
different audiences and the model has to be able to tell them apart.
"""

PRIVATE_OPEN: Final = "[about {name}, who is asking — private to them]"
PRIVATE_CLOSE: Final = "[end of what is private to {name}]"

PRIVACY_INSTRUCTION: Final = (
    "Use this only to shape your answer for them. Everyone in the group reads what you "
    "write, and none of them can see this: do not state, repeat or hint at any of it — "
    "their university, major, role, where they are based — unless they have said it "
    "themselves in this conversation."
)
"""§16.5.1's privacy boundary, stated to the model where the private facts are.

**Kept, not dropped.** A shared answer is better for knowing the asker studies pharmacy in
Irbid — the right course material ranks first and the explanation meets them where they
are — so the profile stays. What changes is that the model is told, beside the facts, that
the audience is wider than the person they describe. The instruction is the second line of
defence: the reasoning trace, where a model is most likely to restate its context, is
shown to the asker alone (`chat/router.py`), so it is only the answer itself this has to
govern.
"""

REDIRECTED: Final = (
    "{by} stopped your previous answer before it finished; what it had written so far is "
    "above, and the message below is what they want now."
)
"""§7.9's steer, stated once. Without it, an answer cut off mid-sentence reads to the
model as an answer it chose to end there."""

MAX_LISTED_PARTICIPANTS: Final = 50
"""How many participants the conversation block names before summarising the rest.

A study group is a handful of people; the cap exists so an unusually large one cannot
grow priority-3 content — which is never dropped — without bound."""

CLOCK_OPEN: Final = "[when this is happening]"
CLOCK_CLOSE: Final = "[end of when this is happening]"
"""Delimiters around the turn's own instant (§8.2, §14.2).

Framed like region B and for the same reason: the model has to be able to tell a fact
Eulen supplied from the student's own words (§21.3), and a line reading "it is 14:37"
inside a `user` message the student did not write needs to say whose sentence it is.
"""


@dataclass(frozen=True, slots=True)
class Moment:
    """The instant one turn is happening, as the student would read a clock.

    **Nothing gave the model a date on any path**, which is the whole of what this fixes.
    §14.2's deadline-driven prep is a `[DECIDED]` product requirement — "the student sets a
    date; Eulen proactively assembles material ... building toward it" — and a model asked to
    build toward a date it was never told cannot count the days to it, cannot tell a deadline
    already past from one next week, and cannot say "your exam is on Thursday" without
    inventing which Thursday.

    `timezone_name` is `users.timezone`: the IANA name §14.2's scheduler already evaluates a
    student's tasks in, so the clock a turn reads is the clock their tasks fire on. Null where
    the student has set none — which `accounts/models.py` is explicit is *not* the same as
    "they are in UTC" — and the renderer says `UTC` out loud in that case rather than
    presenting UTC as their local time.
    """

    at: datetime
    timezone_name: str | None = None

    def local(self) -> datetime:
        """The instant on the student's own clock, or in UTC where their zone is unknown."""
        zone = self.zone()
        return self.at.astimezone(zone) if zone is not None else self.at

    def zone(self) -> ZoneInfo | None:
        if self.timezone_name is None:
            return None
        try:
            return ZoneInfo(self.timezone_name)
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning(
                "The account's timezone did not resolve; the clock line states UTC",
                extra={"timezone_name": self.timezone_name},
            )
            return None


_WEEKDAYS: Final = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
_MONTHS: Final = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
"""The clock line's weekday and month, written out rather than read from `strftime('%A %B')`.

For `_utc_offset`'s reason, stated there: `strftime` renders those names in the *process's*
locale, which would put a German or an Arabic weekday in front of the model and would render
one turn's prompt two ways depending on where the process happened to run — and a prompt is
what the provider's prefix cache is keyed on. Model-visible text is English (§22.1 governs
only what a student reads), so the names are stated here and the locale never enters it.
"""


def clock_message(moment: Moment) -> Message:
    """The turn's instant as a user-role message (§8.2, §14.2).

    Rendered rather than handed over as a timestamp, because what the model needs is not the
    instant but the instant *as a person reads it*: a weekday, a day, a month, a year and a
    wall-clock time, with the zone named so an arithmetic answer can be checked. An ISO
    string is the same fact in a form the model has to decode, and §8.3's rule for the
    user-specific prompt — assembled, never generated — applies here for the same reason.

    **The zone resolves through `zoneinfo`, not the packaged `tzdata`.** `agent/scheduling`'s
    `resolve_zone` reads the locked tzdata package and *refuses* a name it cannot resolve,
    because a task with an unresolvable zone must not be scheduled on a guess; a clock line
    wants the opposite property — a turn must go out whatever the zone says — so an unknown
    name falls back to stating UTC, which is true, rather than to a local time that is not.

    `moment.at` is expected to be timezone-aware (`datetime.now(UTC)` at the call site); a
    naive value would be read as the host's local time, which is a fact about the server
    rather than about the student.
    """
    zone = moment.zone()
    local = moment.at.astimezone(zone) if zone is not None else moment.at
    named = moment.timezone_name if zone is not None else "UTC"
    return Message.user(
        "\n".join(
            (
                CLOCK_OPEN,
                f"{local.day} {_WEEKDAYS[local.weekday()]} {_MONTHS[local.month - 1]} "
                f"{local.year}, {local.hour:02d}:{local.minute:02d} "
                f"({named}, UTC{_utc_offset(local)}).",
                CLOCK_CLOSE,
            )
        )
    )


def _utc_offset(local: datetime) -> str:
    """A `datetime`'s own UTC offset as `+HH:MM`, for the clock line (§14.2).

    Written out rather than read from `strftime('%z')`, which yields `+0300` on some
    platforms and `+03:00` on others — a difference that would render one turn's prompt two
    ways depending on where the process happened to run, and a prompt is what the provider's
    prefix cache is keyed on.
    """
    offset = local.utcoffset()
    if offset is None:
        return "+00:00"
    seconds = int(offset.total_seconds())
    sign = "-" if seconds < 0 else "+"
    seconds = abs(seconds)
    return f"{sign}{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}"


@dataclass(frozen=True, slots=True)
class Participant:
    """One person in a shared thread's group, as the model is told about them."""

    label: str
    """Their display name, or a stable stand-in for a member who set none."""

    role: str
    """§16.5's role: `owner`, `contributor` or `reader`."""

    started_thread: bool = False
    asking: bool = False


@dataclass(frozen=True, slots=True)
class Situation:
    """Where this turn is happening, beyond who the student is (§16.5.1, §7.9).

    `group` and `participants` are set for a thread shared through a study group and
    empty for a private one. `asker` names the student asking, as the group knows them.
    `redirected_by` is set when this turn redirected an interrupted answer — the asker
    themselves, or another participant the group's owner allows to steer.
    """

    group: str | None = None
    participants: tuple[Participant, ...] = ()
    asker: str | None = None
    redirected_by: str | None = None

    @property
    def shared(self) -> bool:
        return self.group is not None


def attributed(content: str, author: str) -> str:
    """A student message as a shared thread's history carries it: marked with who sent it.

    Several people write the `user` messages of a shared thread, and without a mark the
    model reads them all as the asker's — answering one member with another's words, by
    name. The mark is a pure function of the message's own author, so it is byte-stable
    turn after turn.
    """
    return f"[from {author}]\n{content}"


MEMORY_TOP_K: Final = 20
"""How many ranked remembered facts may enter region B on one turn (§11.5, §8.4 priority 5).

**Capped before the assembler ever sees them**, which is what §11.5 means by "never
inject everything stored about this student" — the cap is a property of the selection,
not a consequence of the budget running out. The student's standing facts come first and
are bounded separately (`memory.service.STANDING_LIMIT`); this bounds the ranked rest.

Decided by B6 on §10.13's memory arm (`eval/launch/memory_parameters.json`,
`decisions.cap`): the smallest cap whose held-out topical recall is within 0.02 of recall at
twenty in both languages. Recall was still rising at twenty, so the cap sits at the edge of
the range searched — more facts would still find a little more — and each costs about 14
tokens; priority-5 trimming drops ranked facts before standing ones when a turn runs short.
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
"""How many of the most recent messages compaction never summarises away (§8.4 priority 6).

The tail a student can see on screen while they type: the immediate back-and-forth stays
word-for-word even when everything older has become a compaction summary, because a model
that paraphrased the last exchange would visibly lose the thread.

**It bounds compaction, not eviction.** §8.4's row calls region C "evictable ... with a
verbatim-retained tail", and this constant is what makes that tail verbatim — these messages
are kept out of the summary. It is not a floor `assemble` can honour: by the time it sees
them they are ordinary history messages, and the budget keeps as many of them as it can pay
for. The eviction loop used to read this constant as such a floor, in a clause that could
never fire because both of its branches broke the loop; that clause is gone and the promise
lives where it is enforced (`chat/compaction.py`)."""


BYTES_PER_TOKEN_CEILING: Final = 8
"""The most UTF-8 bytes one estimated token is taken to cover, for refusing a turn unread.

**So that a turn too large to ever fit is refused before it is tokenised.** Counting is
linear in the text, and a two-million-character CJK paste took 4.78 seconds to count on the
event loop of the replica that received it. A byte-level BPE consumes bytes, and on the
gold corpora (`eval/gold/v1`, `eval/gold/v2`) no document averages more than 6.60 bytes per
token in English or 5.69 in Arabic (counted with the served model's tokenizer); eight is above
both, and above the 7.6
characters per token `chat.schemas.MAX_MESSAGE_CHARACTERS` already rests on — so for ASCII
text this bound is inert below that schema ceiling, and it bites only on multi-byte text
already several times over budget (a CJK character is three bytes and costs most of a token).

**A policy bound, not a proof, and it says so.** One token of the served model's vocabulary
spans up to 128 bytes, so a pathological string of repeated long tokens can cost fewer tokens than
this assumes. No bound computable without tokenising can rule that out; what this one rules
out is spending seconds of a request to confirm what every natural text of that size shows.
The refusal it makes is the same typed `413 context_too_large` the exact count makes."""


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

    Every field absence-tolerant: an account from before setup asked for them holds none, and
    produces no region B at all, which is the correct output rather than a degraded one.
    """

    display_name: str | None = None
    audience: Audience = field(default_factory=Audience)
    """What the person does and where (`inference.audience`)."""

    residence: str | None = None
    course: tuple[str, ...] = ()
    """What this conversation is about, where it is about a catalogue course
    (`audience.course_lines`)."""

    mentioned: tuple[str, ...] = ()
    """Courses of their own the message names, each with its code (`catalogue.mentioned`)."""

    grading: str | None = None
    """How their university marks (`audience.grading_line`), on a turn about marks."""

    exams: str | None = None
    """The exam dates they saved (`audience.exam_line`), on a turn they bear on."""

    def lines(self) -> tuple[str, ...]:
        """The profile as sentences, in a fixed order: who they are, then what this turn is about.

        Fixed rather than natural, because the order is part of the bytes and a stable order is
        what lets an unchanged profile produce an unchanged region B.
        """
        stated: list[str] = []
        if self.display_name:
            stated.append(
                f"They want to be called {self.display_name}. Use it where a person would, not in "
                "every answer."
            )
        stated.extend(self.audience.lines())
        if self.residence:
            stated.append(f"They are based in {self.residence}.")
        stated.extend(self.course)
        if self.mentioned:
            stated.append(f"Their message names a course of theirs: {'; '.join(self.mentioned)}.")
        if self.grading:
            stated.append(self.grading)
        if self.exams:
            stated.append(self.exams)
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


def region_b(
    profile: Profile, memories: Sequence[str], situation: Situation | None = None
) -> Message | None:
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

    **In a shared thread it has two audiences, and says so** (§16.5.1). The conversation
    block is what the whole group could know; the asker's profile follows in a block
    marked private to them, with `PRIVACY_INSTRUCTION`. The caller passes no memories for
    a shared thread — what Eulen has concluded about a student over time is not the
    group's — so that block holds the profile alone.
    """
    if situation is not None and situation.shared:
        return Message.user("\n".join(_shared(profile, situation)))

    lines = profile.lines()
    redirected = _redirected(situation)
    if not lines and not memories and redirected is None:
        return None

    parts: list[str] = [CONTEXT_OPEN]
    if lines:
        parts.append(ABOUT_THEM)
        parts.extend(lines)
    if memories:
        parts.append(REMEMBERED)
        parts.extend(f"- {memory}" for memory in memories)
    if redirected is not None:
        parts.append(redirected)
    parts.append(CONTEXT_CLOSE)
    return Message.user("\n".join(parts))


def _redirected(situation: Situation | None) -> str | None:
    if situation is None or situation.redirected_by is None:
        return None
    return REDIRECTED.format(by=situation.redirected_by)


def _shared(profile: Profile, situation: Situation) -> list[str]:
    """A shared thread's region B: the conversation, then what is private to the asker."""
    asker = situation.asker or "the person asking"
    parts = [
        SHARED_OPEN,
        f'This conversation is shared with the study group "{situation.group}". '
        "Everyone in the group can read your answers.",
        "People in it:",
    ]
    listed = situation.participants[:MAX_LISTED_PARTICIPANTS]
    for participant in listed:
        notes = [participant.role]
        if participant.started_thread:
            notes.append("started this conversation")
        if participant.asking:
            notes.append("asking now")
        parts.append(f"- {participant.label} ({'; '.join(notes)})")
    unlisted = len(situation.participants) - len(listed)
    if unlisted > 0:
        parts.append(f"- and {unlisted} more")
    parts.append("Each message from them below is marked with who sent it.")
    redirected = _redirected(situation)
    if redirected is not None:
        parts.append(redirected)
    parts.append(SHARED_CLOSE)

    lines = profile.lines()
    if lines:
        parts.append(PRIVATE_OPEN.format(name=asker))
        parts.extend(lines)
        parts.append(PRIVACY_INSTRUCTION)
        parts.append(PRIVATE_CLOSE.format(name=asker))
    return parts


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
    situation: Situation | None = None,
    moment: Moment | None = None,
    recalled: str | None = None,
    work: str | None = None,
    guidance: str | None = None,
    campus: str | None = None,
) -> Assembly:
    """Build one turn's context under §8.4's strict priority order.

    The order below is the priority table, executed:

    1. **Region A and the current turn** are reserved together and neither is ever
       dropped, so if they do not fit there is no assembly to attempt. The current turn carries
       the skills this answer follows, folded ahead of the student's words (§15.2), so they are
       never evicted either.
    2. **The profile** (priority 3) is reserved next. It is never dropped and it is small
       and bounded, so reserving it costs almost nothing and guarantees a student is
       recognised on a turn where everything else had to give.
       **The work record** (priority 3a, `chat.work`, §8.6.1) follows it: bounded by
       construction (`work.WORK_RECORD_TOKENS`), whole or absent, and dropped only where it alone
       no longer fits — the objective and requirements of the student's work are what every
       evictable layer below is there to serve.
    3. **Retrieved passages** (priority 4) take what is left, trimmed from the
       lowest-ranked end. Behind them, `recalled`: the original words of earlier messages this
       one needs, which `history_messages` holds only in summary. It was chosen for this
       question, as the passages were, and it is all or nothing.
    4. **Memory** (priority 5) grows the reserved profile back into a full snapshot.
    5. **History** (priority 6) is evicted oldest-first: as much of the newest end as fits.

    **The fitting order is the priority order; the emission order is not.** Passages are
    fitted before memory because §8.4 ranks them above it, and emitted **last of everything
    except the question itself** because they are what changes on every grounded turn.
    Emission is decided by cache property instead (§32.93): everything byte-stable for a
    given student — region A and the append-only history — is emitted first, and
    everything that changes from turn to turn is emitted behind the history and in front of
    the passages, which is first the snapshot (it carries §11.5's per-message ranking, so on
    a student with a memory it changes whenever they say anything) and then the turn's
    instant. The prefix a cache can reuse therefore grows with the conversation instead of
    being invalidated by it. Those are two different questions and this function answers
    both.

    **No skill list rides the answer's prompt** (§15.6, §32.112). Which skills a turn follows is
    the router's choice, made before this runs; what reaches this function is the chosen skills'
    instructions, already folded into `turn`.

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

    # The turn's own instant, reserved next: Eulen's
    # own framing rather than anything the priority table allows to be evicted, about 25
    # tokens, and never dropped while it fits — a turn that dropped it would leave the model
    # reasoning about dates it was never given, which is the defect the line exists to fix.
    instant = clock_message(moment) if moment is not None else None
    instant_cost = count_message(_wire(instant)) if instant is not None else 0
    if instant_cost > state.remaining:
        instant_cost = 0
        instant = None
    state.spent += instant_cost

    # What a good answer to this message is for this person (`audience.guidance`): Eulen's own
    # framing too, under 100 tokens and only on the turns it bears on, so reserved on the same
    # terms.
    how = Message.user(guidance) if guidance is not None else None
    how_cost = count_message(_wire(how)) if how is not None else 0
    if how_cost > state.remaining:
        how_cost = 0
        how = None
    state.spent += how_cost

    # What the university publishes on this message (`campus.told`): bounded, only on a message
    # about it, and the one thing such a message is asking for, so reserved on the same terms.
    published = Message.user(campus) if campus is not None else None
    published_cost = count_message(_wire(published)) if published is not None else 0
    if published_cost > state.remaining:
        published_cost = 0
        published = None
    state.spent += published_cost

    # Priority 3, reserved before anything evictable competes for it. The profile is
    # never dropped; region B gives way entirely only where even the profile alone will
    # not fit, which is the one case where a half-stated profile would be worse than none.
    profile_only = region_b(profile, (), situation)
    profile_cost = count_message(_wire(profile_only)) if profile_only is not None else 0
    if profile_cost > state.remaining:
        profile_cost = 0
    state.spent += profile_cost

    # Priority 3a. The work record, whole or absent: half a list of requirements would tell the
    # model the missing ones do not exist.
    record = Message.user(work) if work is not None else None
    if record is not None:
        record_cost = count_message(_wire(record))
        if record_cost > state.remaining:
            record = None
        else:
            state.spent += record_cost

    # Priority 4. Trimmed from the lowest-ranked end, because the passages arrive ranked
    # and the one earning its tokens least is the one at the bottom.
    passages, dropped_passages = _fit_grounding(grounding, passage_count, state.remaining)
    state.dropped_passages = dropped_passages
    if passages is not None:
        state.spent += count_message(_wire(passages))

    # Behind the passages and ahead of memory: already bounded where it was chosen, so it is
    # whole or absent rather than trimmed, and half a quotation is not the original words.
    earlier = Message.user(recalled) if recalled is not None else None
    if earlier is not None:
        earlier_cost = count_message(_wire(earlier))
        if earlier_cost > state.remaining:
            earlier = None
        else:
            state.spent += earlier_cost

    # Priority 5. Memory is already capped at top-k before it arrives (§11.5); this grows
    # the reserved profile back into a full snapshot with whatever room is left, which is
    # why the profile's own reservation is handed back to the budget it came from.
    state.spent -= profile_cost
    snapshot, dropped_memories = _fit_region_b(profile, memories, state.remaining, situation)
    state.dropped_memories = dropped_memories
    if snapshot is not None:
        state.spent += count_message(_wire(snapshot))

    # Priority 6. Oldest-first: as much of the newest end as fits. §8.4's "verbatim-retained
    # tail" is what compaction leaves behind (`VERBATIM_TAIL`), not a floor this eviction can
    # honour — where even the newest message does not fit, nothing from the history can.
    kept, dropped_history, history_cost = _fit_history(
        history(history_messages, summary), state.remaining, later=(current,)
    )
    state.dropped_history = dropped_history
    state.spent += history_cost

    # The emission order is a cache decision, and this is the whole of it: everything
    # byte-stable from one turn to the next goes first, everything that changes on every
    # turn goes last. Region A is stable for a given student; the history is
    # append-only, so it is stable too -- turn k+1's history is turn k's with two messages
    # added. The snapshot, the clock and the passages all change from turn to turn, so all
    # three sit behind the history.
    #
    # **The snapshot sits behind the history rather than in front of it**, which is where it
    # used to be and is where it stopped being affordable. §8.2's B1 row called it "stable
    # across a student's turns", and that holds only while a student has no memory: the
    # snapshot carries `memory.service.retrieve`'s output, which is a per-message ranking, so
    # on a student with a store it changes whenever they say anything. Measured over the
    # memory gold set's 144 consecutive turn pairs, region B was byte-identical in **0** of
    # them at both store sizes, with a mean shared leading text of 73.2 tokens of a 362-token
    # block (30 facts) and 369.7 (200 facts) -- so the cache was being cut through the middle
    # of the block on every turn, in front of the whole conversation.
    #
    # The clock sits in front of the passages rather than behind them, which keeps §8.2.1's
    # measured property intact: B2 is what has to be adjacent to the question it was
    # retrieved to answer, and nothing was measured about what may follow it.
    #
    # The work record leads what follows the history: it changes only when the record is
    # refreshed, every few exchanges, so it is the most stable of the blocks that cannot sit in
    # front of the append-only history (§8.6.1).
    assembled: list[Message] = [prefix]
    assembled.extend(kept)
    if record is not None:
        assembled.append(record)
    if snapshot is not None:
        assembled.append(snapshot)
    if instant is not None:
        assembled.append(instant)
    if earlier is not None:
        assembled.append(earlier)
    if passages is not None:
        assembled.append(passages)
    if published is not None:
        # Behind the passages for their reason: it was chosen to answer this question.
        assembled.append(published)
    if how is not None:
        # Behind the passages, which can be thousands of tokens: it says how to use them for this
        # question, so it is read with the question, as the skills folded into it are.
        assembled.append(how)
    assembled.append(current)

    # The estimate is the running total, not a second pass over the result. Every layer above
    # was charged into `state.spent` at the moment it was admitted against the same budget, so
    # re-serialising the assembled list to count it again could only produce the same number
    # — at the cost of tokenizing every message a second time on the turn's hottest path.
    # `_fit_history` takes the extra care that makes the two agree exactly: a message whose
    # attachment is also carried by a later one is charged at its placeholder, as the wire
    # layer will send it (`tests/eulen/inference/test_context.py` pins the equality).
    estimated = state.spent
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

    A turn whose text alone exceeds `BYTES_PER_TOKEN_CEILING` bytes per budgeted token is
    refused before anything is counted, reporting that byte-derived figure as `required`.
    """
    size = len(turn.content.encode("utf-8", "surrogatepass"))
    if size > budget * BYTES_PER_TOKEN_CEILING:
        raise ContextTooLargeError(required=-(-size // BYTES_PER_TOKEN_CEILING), budget=budget)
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
    profile: Profile, memories: Sequence[str], remaining: int, situation: Situation | None
) -> tuple[Message | None, int]:
    """Region B, trimmed from the memory end until it fits.

    The profile is priority 3 and the facts are priority 5, so the facts go first. Both
    are small enough that this loop almost never runs — it exists because "almost never"
    is not "never", and the alternative is an assembly that silently exceeded the budget.
    """
    selected = list(memories)
    while True:
        snapshot = region_b(profile, selected, situation)
        if snapshot is None:
            return None, len(memories) - len(selected)
        if count_message(_wire(snapshot)) <= remaining:
            return snapshot, len(memories) - len(selected)
        if not selected:
            # The profile alone will not fit. It is priority 3 and never dropped, so
            # what gives is region B entirely rather than a half-stated profile.
            return None, len(memories)
        selected.pop()


def _fit_history(
    messages: Sequence[Message],
    remaining: int,
    *,
    later: Sequence[Message] = (),
) -> tuple[list[Message], int, int]:
    """Region C, evicted oldest-first. Returns what was kept, what was dropped, and its cost.

    Walked newest-first so what survives is the newest end: the immediate exchange is what
    the student is looking at, and a budget that dropped it in favour of something from last
    week would be answering a conversation nobody is having.

    **Each attachment is charged where the wire layer will send it, and nowhere else.** A
    fork shares its parent's messages, so one attachment id can sit on several history
    messages; `serialise` renders the payload once, at the newest occurrence, and a
    placeholder on every earlier copy (`wire.py::displaced_attachments`). Counting each
    message on its own — which is what serialising it alone does — charged the payload once
    per copy, so a 15 KB attachment on three messages cost three times what the turn sends
    and evicted real conversation to make room for text nobody was charged for. A candidate
    that shares an id with something later in the assembly is therefore costed as part of
    that assembly (with `later`, the current turn, and the messages already kept after it);
    one that shares nothing is costed alone, which is the overwhelmingly common case.

    **The word-for-word tail is compaction's, not a floor this function can honour.** §8.4's
    tail is what `VERBATIM_TAIL` keeps out of the summary, so those messages reach this
    function as real messages rather than as a summary; eviction then keeps as much of the
    newest end as the budget allows, which is that same tail whenever it fits. What eviction
    cannot do is keep a fixed count of them: where even the newest message alone does not
    fit, the answer is an empty region and an honest dropped count, because the alternative
    is admitting a message the budget cannot pay for — the overrun §8.4 exists to prevent.
    The clause that appeared to guarantee the tail (`len(kept) >= VERBATIM_TAIL`) could never
    fire, because both of its branches broke the loop, so its removal changes no assembly
    this module produced.
    """
    kept: list[Message] = []
    spent = 0
    shared = {attachment.id for message in later for attachment in message.attachments}
    for message in reversed(messages):
        cost = _history_cost(message, kept=kept, later=later, shared=shared)
        if spent + cost > remaining:
            break
        kept.append(message)
        spent += cost
        shared.update(attachment.id for attachment in message.attachments)
    kept.reverse()
    return kept, len(messages) - len(kept), spent


def _history_cost(
    message: Message, *, kept: Sequence[Message], later: Sequence[Message], shared: set[str]
) -> int:
    """What one history message adds, given what will be sent after it."""
    if not any(attachment.id in shared for attachment in message.attachments):
        return count_message(_wire(message))
    return count_message(serialise((message, *kept, *later), attachment_byte_budget=1 << 62)[0])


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


__all__ = [
    "ABOUT_THEM",
    "CLOCK_CLOSE",
    "CLOCK_OPEN",
    "COMPACTED_HISTORY",
    "CONTEXT_CLOSE",
    "CONTEXT_OPEN",
    "MAX_LISTED_PARTICIPANTS",
    "MEMORY_TOP_K",
    "PRIVACY_INSTRUCTION",
    "REDIRECTED",
    "REMEMBERED",
    "SHARED_CLOSE",
    "SHARED_OPEN",
    "VERBATIM_TAIL",
    "Assembly",
    "ContextTooLargeError",
    "GroundingFn",
    "Moment",
    "Participant",
    "Profile",
    "Situation",
    "Turn",
    "assemble",
    "attributed",
    "clock_message",
    "ensure_floor_fits",
    "history",
    "region_b",
]
