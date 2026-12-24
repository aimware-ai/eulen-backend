"""The memory layer's read and write surfaces: panel CRUD, ranked retrieval, and the
precedence check (§11.2–§11.8, §8.5).

**Two deletions with two meanings, and conflating them is the defect** (§4.6, §11.3).
`delete` here is a real `DELETE` — a student pressing that button gets a real delete,
never a soft flag. `supersede` sets `status='superseded'` and is **system-initiated
only**, preserving the audit trail for exactly the question a student might later raise
("why does it think I'm still in my old major"). The two are separate functions rather
than one with a flag, because a flag is how the wrong one gets called.

**A fact applies only in the context it was learned under** (§11.7). Each carries the
university and major it depends on, and `holds` decides from the student's profile *as it
stands when the fact is read* whether it applies now. Nothing is written when the profile
changes — a fact from another context is simply not applied, is still listed in the panel
with what it depends on, and applies again if the student returns to that context. Every
read that feeds the model (`retrieve`, and the extraction judge's `comparison_set`) goes
through that one predicate, so no path can show the model a
fact from a context the student has left.

**Retrieval is a capped top-k selection, never bulk injection** (§11.5). The cap is a
property of the selection, not a consequence of the budget running out — which is what
lets memory compete correctly inside §8.1's one shared window instead of crowding it.

**Ranking is hybrid keyword + vector, weighted by recency and relevance** (§11.5), and
every weight below is delegated engineering: §11.5 states that the cap, the ranking
weights, the embedding model and the per-user ceiling "are all implementation-phase
engineering, explicitly not product decisions", tuned against §10.13's harness rather
than fixed by the architecture. They are named constants here so that tuning them is an
edit to one place with a stated rationale, not a hunt through a query.

**The vector arm degrades rather than gating** (§11.6, §32.44). A row with no embedding
yet — just written, or re-embedding after an edit — still ranks on the keyword and
recency arms. A memory store that is unreachable entirely degrades the turn to "answer
without memory", never fails it, and `retrieve` returning an empty tuple is how that
reaches the assembler.

**Precedence is enforced here, at the point memory is applied** (§8.5, §11.2). The
`category` field is the mechanism and `SAFETY_SENSITIVE` is the load-bearing value: a row
so categorised can never override a guardrail, so it is withheld from the turn rather
than ranked into it. §12.2 of the blueprint settles that the conflict is resolved
silently — no error, no "your memory was overridden" surface.

**Every mutation streams a memory event** (§11.6, §4.5, Phase 12). "Memory events
(created/edited/superseded/deleted) stream to Tinybird as an append-only log; Tinybird is
**never** the live store the panel reads and writes." The log carries the transition, the
category and the actor — never the fact's text, because a student's hard delete (§4.6)
must not leave a copy of what they deleted in an analytics store nobody would think to
purge. It is recorded here rather than at each of the three call sites, because those sites
reach this module through three different runtimes — and recorded, not sent: each event is
a row of `accounts.events.memory_outbox`, written in the transaction that made the change, so it
exists exactly when the change does and no write here waits on the sink.
"""

from __future__ import annotations

import logging
import math
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import case, func, literal, null, select, text, tuple_
from sqlalchemy import delete as sql_delete
from sqlalchemy import update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from eulen.accounts.events import memory_outbox
from eulen.accounts.ledger import lock_account
from eulen.accounts.models import Major, University, User
from eulen.accounts.reference import normalise
from eulen.knowledge import text as text_tools
from eulen.knowledge.corpus import UnstorableEmbeddingError, storable_embedding
from eulen.memory.models import (
    EMBEDDING_DIMENSIONS,
    MemoryAnchor,
    MemoryCategory,
    MemoryStatus,
    StudentContext,
    UserMemory,
)

logger = logging.getLogger(__name__)

ACTOR_STUDENT: Final = "student"
ACTOR_SYSTEM: Final = "system"
"""§4.6's distinction, as the log's own field.

"A **system-initiated** memory supersession sets `status='superseded'` rather than
deleting. That is not an exception to the hard-delete rule — it is a different operation
with a different actor." A log that could not tell the two apart could audit neither.
"""


@dataclass(frozen=True, slots=True)
class _Recorded:
    """One memory's identity, read off the row before it stops existing."""

    user_id: uuid.UUID
    memory_id: uuid.UUID
    category: MemoryCategory

    @staticmethod
    def of(memory: UserMemory) -> _Recorded:
        return _Recorded(user_id=memory.user_id, memory_id=memory.id, category=memory.category)


def _log(session: AsyncSession, memory: UserMemory, *, action: str, actor: str) -> None:
    _log_recorded(session, _Recorded.of(memory), action=action, actor=actor)


def _log_recorded(session: AsyncSession, recorded: _Recorded, *, action: str, actor: str) -> None:
    """Owe the event log one transition, **in the transaction that made it**.

    The sink is append-only and outside the transaction, so an event sent from here would
    stand when the change rolled back, and its HTTP call would run under the student's lock.
    An outbox row is kept or discarded with the change instead, and sent after the commit by
    `analytics.jobs.deliver_memory_events` (`accounts.events.memory_outbox`).
    """
    memory_outbox.record(
        session,
        occurred_at=datetime.now(UTC),
        subject_user_id=recorded.user_id,
        memory_id=recorded.memory_id,
        action=action,
        category=recorded.category.value,
        actor=actor,
    )


def _actor(source_turn_id: uuid.UUID | None) -> str:
    """Who wrote this fact.

    A `source_turn_id` means §11.3's lifecycle judge extracted it from a turn — system-
    initiated. Its absence means the student wrote it in the panel themselves, which is the
    one path `memory/router.py` takes when it files a fact with a null provenance
    (§11.2).
    """
    return ACTOR_SYSTEM if source_turn_id is not None else ACTOR_STUDENT


KEYWORD_WEIGHT: Final = 0.45
VECTOR_WEIGHT: Final = 0.45
RECENCY_WEIGHT: Final = 0.10
"""§11.5's hybrid ranking, as three weights summing to one — decided by B6.

Chosen on §10.13's memory arm under `eval/memory/PREREGISTRATION.md` §5 and confirmed on its
held-out split (`eval/launch/memory_parameters.json`, `decisions.ranking`). Keyword is never
weighted below vector, the founders' reading of §11.2's structured-fact-primary,
vector-secondary store (D2): the plain-language row stays the stronger signal, and a fact
whose vector has not been computed yet — or a turn whose embedding call failed — still ranks
well on what remains. Recency is the smallest term: a fact does not become more true by being
newer, but between two equally relevant facts the one said more recently is the one meant.
"""

RECENCY_HALF_LIFE: Final = timedelta(days=120)
"""How fast the recency term decays — decided with the weights (B6, `decisions.ranking`)."""

STANDING_LIMIT: Final = 6
"""The most standing facts one turn always includes (§11.5, B6 D3).

A standing fact says how the student wants every answer shaped, and relevance cannot find it:
on §10.13's memory arm a ranking-only selection almost never surfaced one once a store had
grown. So up to this many — the most recently updated first — are included on every turn
ahead of the ranked selection. Six is an engineering bound rather than a tuned value: every
student in the memory gold set states four, six leaves room for two more at about 14 tokens
each, and a seventh displaces the oldest rather than growing region B without limit. A
standing fact past the limit still competes in the ranked selection.
"""


@dataclass(frozen=True, slots=True)
class Lexing:
    """The text-search configurations the keyword arm lexes with — the corpus's own (§10.5).

    The keyword arm is the share of a fact's lexemes the student's message carries, lexed by
    Postgres under the configuration for each text's script: stop words dropped and words
    stemmed by the same dictionaries the corpus's lexical arm uses, rather than by a tokenizer
    of this module's own. A deployment that installs a better Arabic dictionary adopts it here
    by the same setting.
    """

    english: str
    arabic: str


PER_USER_CEILING: Final = 200
"""The most active facts one student may hold (§11.5).

Delegated engineering, and a real bound rather than a formality: memory is retained
indefinitely (§4.6) and a store that grew without limit would make ranking slower every
term for the students who use Eulen most. **Enforced in `add`, the one place a fact is
written, under the student's lock** — so it holds for every writer and every interleaving of
them, and the count is everything stored, including facts from a context the student has
left (§11.7).

**What happens at the ceiling depends on who is writing, and the difference is the design**
(§32.77). A student's own entry is *refused* (`MemoryFullError`): they asked for it, the
panel shows them every fact they could delete to make room, and quietly superseding one —
which removes it from the panel — would destroy something they may have wanted in order to
keep something they asked for. Eulen's own inference *makes room* (`make_room`), because
losing a fact it guessed at is the honest failure mode of a store that must stay bounded —
but only from facts the system wrote and the student never touched (`evictable`), and it
declines to learn when there are none.
"""


class MemoryFullError(Exception):
    """A fact could not be stored because the student already holds `PER_USER_CEILING` (§11.5).

    Raised by `add` and by nothing else, before anything is written. Carries the numbers so a
    refusal can say how full the store is rather than only that it is.
    """

    def __init__(self, *, limit: int, stored: int) -> None:
        self.limit = limit
        self.stored = stored
        super().__init__(f"{stored} facts are stored against a ceiling of {limit}.")


def evictable(memory: UserMemory) -> bool:
    """Whether the extraction judge may supersede this fact to make room (§32.77).

    Only a fact the system wrote (`source_turn_id` names the turn) **and** the student never
    corrected or re-tied (`edited_by_student_at` is null). Everything else is the student's:
    their own entries have no source turn, and an inferred fact they took the trouble to
    change has told Eulen it matters. A deliberate conjunction, not a preference order — a
    student-authored fact is not merely last to go, it never goes.
    """
    return memory.source_turn_id is not None and memory.edited_by_student_at is None


@dataclass(frozen=True, slots=True)
class RankedMemory:
    """One fact and why it was selected, so a selection can be explained after the fact."""

    id: uuid.UUID
    content: str
    category: MemoryCategory
    score: float
    standing: bool = False
    """Included because it is standing (`STANDING_LIMIT`), not because it ranked."""

    matched: bool = False
    """Whether the fact shares a word with the message it was selected for — the keyword arm
    scored it above nothing.

    What decides whether an answer names the fact as one it drew on (`MessageResponse.memories`,
    `EULEN_UX_BLUEPRINT.md` §6.6's "referenced inline where relevant"). Every selected fact is in
    the turn's context, standing ones and the top-k alike, so "selected" alone would put most of
    a full store under every answer, which tells the student nothing. A shared word is the one
    relevance signal the student can check against their own question; the vector arm's
    similarity has no threshold that means "about this", so it never makes a fact a reference on
    its own. Conservative by design: a fact that informed an answer without sharing a word is not
    named, and no fact is ever named that the question did not touch."""


_LEXEMES: Final = text(
    "SELECT t.ordinal, tsvector_to_array(to_tsvector(t.configuration::regconfig, t.body)) "
    "FROM unnest(CAST(:configurations AS text[]), CAST(:bodies AS text[])) "
    "WITH ORDINALITY AS t(configuration, body, ordinal)"
)
"""Every text's lexemes in one round trip, each under its own configuration.

Parameterised: the configurations and the texts arrive as bound arrays, and the cast to
`regconfig` happens inside Postgres, so no student text reaches SQL as anything but data."""


async def _lexemes(
    session: AsyncSession, bodies: Sequence[str], lexing: Lexing
) -> list[frozenset[str]]:
    """The lexemes of each body, lexed by the configuration its script selects (§10.5)."""
    configurations = [
        text_tools.configuration(None, english=lexing.english, arabic=lexing.arabic, sample=body)
        for body in bodies
    ]
    found = await session.execute(
        _LEXEMES, {"configurations": configurations, "bodies": list(bodies)}
    )
    by_ordinal = {int(row[0]): frozenset(row[1] or ()) for row in found}
    return [by_ordinal.get(index + 1, frozenset()) for index in range(len(bodies))]


def _keyword_score(fact_terms: frozenset[str], query_terms: frozenset[str]) -> float:
    """The share of the fact's lexemes the message carries.

    Normalised by the *fact*, so a short fact that is wholly relevant outranks a long one that
    shares a word with a long question.
    """
    if not fact_terms:
        return 0.0
    return len(fact_terms & query_terms) / len(fact_terms)


def _similarity(value: float | None) -> float | None:
    """pgvector's cosine similarity, clamped into `[0, 1]`, or `None` where there is none.

    Clamped rather than allowed negative, because the weighted sum treats every arm as a
    contribution: a negative similarity subtracting from a real keyword match would let the
    secondary arm veto the primary one. A zero vector answers NaN, which is no similarity.
    """
    if value is None or math.isnan(value):
        return None
    return max(0.0, min(1.0, value))


def _recency_score(updated_at: datetime, now: datetime) -> float:
    """Exponential decay on `updated_at`, halving every `RECENCY_HALF_LIFE`.

    On `updated_at` rather than `created_at`, so an edited fact is recent again — the
    student just told Eulen it still matters (§11.2) — and only an edit moves it, never a
    vector landing or a supersession (`UserMemory.updated_at`).
    """
    age = max(timedelta(0), now - updated_at)
    return math.pow(0.5, age / RECENCY_HALF_LIFE)


def applicable(memory: UserMemory) -> bool:
    """Whether this fact may be applied to a turn at all (§8.5, §11.2).

    **`safety_sensitive` is withheld**, and the direction is the one §8.5 states rather
    than the one the name might suggest: such a row can never override a guardrail, so it
    does not enter the turn where it could try. §12.2 of the blueprint settles that this
    is silent — Eulen simply does not act on the entry, with no error surfaced and no
    "your memory was overridden" UI, because it should be rare enough by design that
    building one would solve a problem that does not come up.

    Enforced here rather than in the extraction step, because §8.5 requires it
    "deterministically at the point memory is applied, not left to the extraction step's
    judgement" — the extractor is a model call and this is an `if`.
    """
    return memory.category is not MemoryCategory.SAFETY_SENSITIVE


def context_of(user: User) -> StudentContext:
    """Where a student is studying now: the two profile ids their facts are anchored to."""
    return StudentContext(university_id=user.university_id, major_id=user.major_id)


def tie(anchor: MemoryAnchor, context: StudentContext) -> StudentContext:
    """The part of the student's present context a fact of this kind depends on (§11.7).

    An axis the anchor does not name is null — "does not depend on it" — and an axis it names
    is the student's current id on it, which is null if their profile names none. That last
    case is not silently accepted where a student asked for it (`unmet`), and is accepted
    where the extraction judge did: a fact learned while the profile names no university
    cannot be tied to one, and is not tied to a guess.
    """
    return StudentContext(
        university_id=context.university_id if anchor.ties_university else None,
        major_id=context.major_id if anchor.ties_major else None,
    )


def unmet(anchor: MemoryAnchor, context: StudentContext) -> tuple[str, ...]:
    """The axes `anchor` depends on that the student's profile does not name yet."""
    missing: list[str] = []
    if anchor.ties_university and context.university_id is None:
        missing.append("university")
    if anchor.ties_major and context.major_id is None:
        missing.append("major")
    return tuple(missing)


def naming(content: str, names: Mapping[str, uuid.UUID]) -> frozenset[uuid.UUID]:
    """The reference entities a fact's text names, as whole words of its normalised form.

    Normalised by the reference resolver's own `normalise`, so a fact names "جامعة اليرموك"
    however its alef or its teh marbuta was typed, exactly as a profile edit resolves it.
    """
    text = normalise(content)
    return frozenset(entity for name, entity in names.items() if _named(name, text))


def _named(name: str, text: str) -> bool:
    """Whether `text` holds `name` as whole words, alone or behind what Arabic joins to a word.

    "And", "in", "like" and "to" are letters on the front of the next word: "بجامعة اليرموك" names
    the university as "at Yarmouk University" does. "To the" also drops the article's alef, and one
    lam of a word that starts with its own ("للجامعة الأردنية", "للغة العربية").

    **A single word without the article counts only alone.** With a letter in front it is as
    likely another word: "بتاريخ" dates an exam rather than naming history, and "كفن" is a shroud.
    """
    if name.startswith("ال"):
        rest = name[2:].removeprefix("ل")
        written = f"[وف]?(?:[بك]?{name}|لل{rest})"
    elif " " in name:
        rest, written = name, f"[وف]?[بكل]?{name}"
    else:
        rest = written = name
    # Few of the names are in the text at all, and only those need their pattern built.
    return rest in text and re.search(rf"(?<!\S){written}(?!\S)", text) is not None


def bound(
    start: StudentContext,
    content: str,
    context: StudentContext,
    names: Mapping[str, uuid.UUID],
) -> StudentContext:
    """What a fact is tied to once its words are read: `start`, and every axis `start` leaves
    free that the text names as the student's present university or major (§11.7, B6 D11).

    **This is how a stale fact retires.** A fact that says where or what the student studies,
    or anything about that place or programme, is true only while the profile still says so.
    Tied to it, the fact is set aside by `holds` the moment the student moves, and applies
    again if they return — nothing written, no model asked, nothing lost. Left free, it would
    reach answers about a context the student has left, and nothing could notice: the judge
    decides what a message changes, and an unrelated message changes nothing (`B6 D10`, 70
    calls of 72). So the binding is made where the fact is written, not repaired afterwards.

    `start` is what the writer said: the judge's anchor, or what the student stated. A named
    axis only ever adds a tie, never removes one, so the judge's classification is a floor;
    callers do not apply this where a student states a dependency, so theirs is the last word.
    An entity the profile does not hold is not tied to (a fact about another university is
    history, or the student's own record of it), and neither is an axis the profile names
    nothing on: a fact cannot be tied to a guess.
    """
    named_entities = naming(content, names)

    def axis(chosen: uuid.UUID | None, present: uuid.UUID | None) -> uuid.UUID | None:
        if chosen is not None:
            return chosen
        return present if present is not None and present in named_entities else None

    return StudentContext(
        university_id=axis(start.university_id, context.university_id),
        major_id=axis(start.major_id, context.major_id),
    )


async def binding(
    session: AsyncSession, start: StudentContext, content: str, context: StudentContext
) -> StudentContext:
    """`bound`, with the reference tables read from the database: what every write path —
    the judge's, the panel's — ties a fact to."""
    return bound(start, content, context, await reference_names(session))


async def reference_names(session: AsyncSession) -> dict[str, uuid.UUID]:
    """Every name a university or major in the reference tables goes by, normalised (§4.2).

    The canonical English and Arabic names, and the aliases of more than one word: a one-word
    alias such as "JUST" is also an ordinary word, and matching it would name every fact that
    says "I just".
    """
    names: dict[str, uuid.UUID] = {}
    for entity_type in (University, Major):
        found = await session.execute(
            select(
                entity_type.id,
                entity_type.canonical_name_en,
                entity_type.canonical_name_ar,
                entity_type.aliases,
            )
        )
        for entity, english, arabic, aliases in found.all():
            for raw in (english, arabic):
                if raw:
                    names.setdefault(normalise(raw), entity)
            for alias in aliases or ():
                if " " in alias:
                    names.setdefault(alias, entity)
    names.pop("", None)
    return names


def holds(memory: UserMemory, context: StudentContext) -> bool:
    """Whether a fact applies to a student in `context` (§11.7).

    **The single definition of "the context it was learned under".** A null anchor depends
    on nothing and applies everywhere; a set anchor applies only where the student's profile
    names that same entity — so a student with no university on file is not "at" any
    university, and a fact tied to one waits until they name it again. Ids compared, never
    names: see `UserMemory.university_id`.
    """
    if memory.university_id is not None and memory.university_id != context.university_id:
        return False
    return memory.major_id is None or memory.major_id == context.major_id


@dataclass(frozen=True, slots=True)
class Held:
    """One stored fact, and whether it applies to the student now (§11.7)."""

    memory: UserMemory
    applies_now: bool


async def held(session: AsyncSession, user_id: uuid.UUID) -> list[Held]:
    """Every fact a student has stored, each marked with whether it applies to them now.

    The panel's whole read (§11.4): `SELECT ... WHERE user_id = ? AND status = 'active'`,
    rendered as a list. No framework mediates it. **Not filtered by context**, because the
    panel is "what Eulen remembers" (`EULEN_UX_BLUEPRINT.md` §6.6), and a fact that is held
    but not applied is still held — the student must be able to see it, correct it and
    delete it (§4.6). The profile is read in the same statement as the facts, so the mark
    and the facts can never come from two different moments.
    """
    found = await session.execute(
        select(UserMemory, User.university_id, User.major_id)
        .join(User, User.id == UserMemory.user_id)
        .where(UserMemory.user_id == user_id, UserMemory.status == MemoryStatus.ACTIVE)
        .order_by(UserMemory.updated_at.desc())
    )
    return [
        Held(
            memory=memory,
            applies_now=holds(memory, StudentContext(university_id=university, major_id=major)),
        )
        for memory, university, major in found.all()
    ]


async def locked(
    session: AsyncSession, user_id: uuid.UUID, memory_id: uuid.UUID
) -> UserMemory | None:
    """One of a student's facts, read and locked in `session` for the change about to be made.

    **What every change to an existing fact starts from.** A fact read in an earlier session is
    a snapshot: changing it changes nothing in the database, and merging it back writes the
    snapshot's every field over whatever happened since — a supersession undone, a deleted
    row inserted again. The row as it stands now is read here instead, scoped to its owner in
    the query (§32.21), and held `FOR UPDATE` so that the extraction judge and the student's
    own panel cannot interleave on it: the second waits, then sees the first one's change.
    `None` where the student holds no such fact, whatever its status.
    """
    found = await session.execute(
        select(UserMemory)
        .where(UserMemory.id == memory_id, UserMemory.user_id == user_id)
        .with_for_update()
        # The values the lock was granted on, even where this session already holds the row.
        .execution_options(populate_existing=True)
    )
    return found.scalars().first()


async def _in_context(
    session: AsyncSession,
    user_id: uuid.UUID,
    embedding: Sequence[float] | None,
    embedding_model: str | None,
) -> list[tuple[UserMemory, float | None]]:
    """The student's active facts that hold in their present context, each with its cosine
    against `embedding` — computed by pgvector, and only for a vector the same model made."""
    columns: list[Any] = [UserMemory, User.university_id, User.major_id]
    if embedding is not None and embedding_model is not None:
        similarity = literal(1.0) - UserMemory.embedding.cosine_distance(list(embedding))
        columns.append(case((UserMemory.embedding_model == embedding_model, similarity)))
    else:
        columns.append(null())
    found = await session.execute(
        select(*columns)
        .join(User, User.id == UserMemory.user_id)
        .where(UserMemory.user_id == user_id, UserMemory.status == MemoryStatus.ACTIVE)
        .options(defer(UserMemory.embedding))
    )
    rows: list[tuple[UserMemory, float | None]] = []
    withheld = 0
    for memory, university, major, cosine in found.all():
        if holds(memory, StudentContext(university_id=university, major_id=major)):
            rows.append((memory, _similarity(None if cosine is None else float(cosine))))
        else:
            withheld += 1
    if withheld:
        logger.info(
            "Facts from another context withheld",
            extra={"withheld_count": withheld, "stored_count": withheld + len(rows)},
        )
    return rows


async def _scores(
    session: AsyncSession,
    rows: Sequence[tuple[UserMemory, float | None]],
    query: str,
    lexing: Lexing,
    moment: datetime,
) -> list[tuple[float, bool]]:
    """§11.5's hybrid score of each row against `query`: keyword, then recency, then vector —
    each with whether the keyword arm matched at all (`RankedMemory.matched`)."""
    terms = await _lexemes(session, [memory.content for memory, _ in rows] + [query], lexing)
    asked = terms[-1]
    scores: list[tuple[float, bool]] = []
    for (memory, cosine), fact_terms in zip(rows, terms, strict=False):
        keyword = _keyword_score(fact_terms, asked)
        score = KEYWORD_WEIGHT * keyword
        score += RECENCY_WEIGHT * _recency_score(memory.updated_at, moment)
        if cosine is not None:
            score += VECTOR_WEIGHT * cosine
        scores.append((score, keyword > 0))
    return scores


async def retrieve(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    query: str,
    top_k: int,
    lexing: Lexing,
    embedding: Sequence[float] | None = None,
    embedding_model: str | None = None,
    now: datetime | None = None,
) -> tuple[RankedMemory, ...]:
    """The turn's bounded selection: its standing facts, then the ranked top `top_k` (§11.5).

    `embedding` is the *query's* embedding and `embedding_model` the model that made it, or
    `None` where none could be produced. A fact's vector joins the ranking only when the same
    model made it (§32.14): its absence, or a vector from another model, drops that fact to
    the keyword and recency arms — §11.6's degradation applied per fact rather than per turn.

    **Scored in the database.** The cosine is pgvector's, and the keyword arm's lexemes are
    Postgres's own, so no vector leaves the database: a store at the ceiling used to send
    every one of its vectors to this process on every turn to be multiplied in Python, which
    was the slow half of a turn's memory step (B6, `decisions.ceiling`).

    Ties break on `id` so the selection is stable between turns with identical inputs: region
    B's bytes change when this selection changes, and a selection that reshuffled
    equal-scoring facts would invalidate the prefix cache when nothing had changed (§8.2).

    **Facts from another context never enter the selection** (§11.7), so they cannot take a
    place from a fact that applies. They are counted in the log, not in the selection.
    """
    moment = now if now is not None else datetime.now(UTC)
    rows = [
        row
        for row in await _in_context(session, user_id, embedding, embedding_model)
        if applicable(row[0])
    ]
    if not rows:
        return ()
    scores = await _scores(session, rows, query, lexing, moment)
    scored = [
        RankedMemory(
            id=memory.id,
            content=memory.content,
            category=memory.category,
            score=score,
            matched=matched,
        )
        for (memory, _), (score, matched) in zip(rows, scores, strict=True)
    ]
    standing = sorted(
        (memory for memory, _ in rows if memory.standing),
        key=lambda memory: (memory.updated_at, str(memory.id)),
        reverse=True,
    )[:STANDING_LIMIT]
    standing_ids = {memory.id for memory in standing}
    by_id = {entry.id: entry for entry in scored}
    pinned = [replace(by_id[memory.id], standing=True) for memory in standing]
    ranked = sorted(
        (entry for entry in scored if entry.id not in standing_ids),
        key=lambda entry: (-entry.score, str(entry.id)),
    )
    return (*pinned, *ranked[:top_k])


async def comparison_set(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    message: str,
    limit: int,
    lexing: Lexing,
    embedding: Sequence[float] | None = None,
    embedding_model: str | None = None,
    now: datetime | None = None,
) -> list[UserMemory]:
    """The facts the extraction judge compares a message against (§11.3, B6).

    The `limit` facts the production ranking puts closest to the message — what
    `EULEN_MEMORY_ARCHITECTURE.md` §2.3 calls comparing against "existing similar memories".
    Every fact that holds in the student's present context is a candidate, `safety_sensitive` ones
    included: the judge may need to revise one, and it is the turn, not the judge, that a
    guardrail protects (§8.5).

    **No fact from another context is ever shown** (§11.7): shown one, the judge could
    `update` it with what the student now says, rewriting the old context's record with the
    new context's truth and leaving the new fact filed where it will never apply.
    """
    moment = now if now is not None else datetime.now(UTC)
    rows = await _in_context(session, user_id, embedding, embedding_model)
    if not rows:
        return []
    scores = await _scores(session, rows, message, lexing, moment)
    ordered = sorted(
        zip(rows, scores, strict=True), key=lambda pair: (-pair[1][0], str(pair[0][0].id))
    )
    return [memory for (memory, _), _ in ordered[:limit]]


async def review_set(session: AsyncSession, user_id: uuid.UUID) -> list[UserMemory]:
    """The facts the store's review reads (`memory.consolidation`): every active fact that holds
    in the student's present context, oldest said first, without vectors.

    **No fact from another context**, for `comparison_set`'s reason (§11.7): a fact set aside by a
    move is not stale and must not be retired for disagreeing with what is true of the student
    now — it is the record of where they were, and applies again if they go back. Read whole, not
    ranked: what the review looks for is two facts that never met in one comparison set.
    """
    rows = await _in_context(session, user_id, None, None)
    return sorted(
        (memory for memory, _ in rows), key=lambda memory: (memory.updated_at, str(memory.id))
    )


async def mark_reviewed(
    session: AsyncSession,
    user_id: uuid.UUID,
    read: Sequence[tuple[uuid.UUID, str]],
    *,
    at: datetime,
) -> None:
    """Record that a review read these facts, each as `(id, the words it read)` (`reviewed_at`).

    One statement, and only for a fact still active and still worded as it was read: one the
    student or the judge rewrote during the review is unread again (`edit`), and stays so. Moves
    nothing but `reviewed_at` — not `updated_at`, which says when the fact was last *said*.
    """
    if not read:
        return
    await session.execute(
        sql_update(UserMemory)
        .where(
            UserMemory.user_id == user_id,
            UserMemory.status == MemoryStatus.ACTIVE,
            tuple_(UserMemory.id, UserMemory.content).in_(list(read)),
        )
        .values(reviewed_at=at)
        .execution_options(synchronize_session=False)
    )
    await session.flush()


async def add(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    content: str,
    category: MemoryCategory,
    source_turn_id: uuid.UUID | None,
    embedding: Sequence[float] | None = None,
    embedding_model: str | None = None,
    anchored_to: StudentContext | None = None,
    standing: bool = False,
) -> UserMemory:
    """Record one new fact.

    `embedding` is optional because §11.4 makes re-embedding asynchronous: a fact is
    written the moment it is known and ranked on the other two arms until its vector
    catches up. A vector arrives with the model that made it or not at all, because a vector
    nobody can attribute is one retrieval can never use (§32.14).

    `standing` marks a fact that says how the student wants every answer shaped, which every
    turn includes rather than ranks (`STANDING_LIMIT`).

    `anchored_to` is the part of the student's context the fact depends on (`tie`); absent,
    the fact depends on nothing and applies everywhere (§11.7).

    **The one place a fact is written, and therefore the one place the ceiling is enforced**
    (§11.5, §32.77). It takes the student's lock, counts what they hold and raises
    `MemoryFullError` at `PER_USER_CEILING` before anything is inserted. The lock is held to
    the end of the caller's transaction, so two writers cannot both see room for one more:
    the count and the insert are one decision per student. Nothing else constructs a
    `UserMemory` (`tests/eulen/memory/test_ceiling.py` holds that as a property of the
    source), so no route, job or future writer can bypass it by not knowing it exists.
    """
    if (embedding is None) != (embedding_model is None):
        raise ValueError("An embedding is stored with the model that made it, or not at all.")
    if embedding is not None and not storable_embedding(embedding, dimensions=EMBEDDING_DIMENSIONS):
        # Refused before the row is built, for the reason `corpus.add_embedding` refuses: the
        # alternative is pgvector's own error inside this transaction, taking the fact with it
        # (`docs/evaluations/tessera/EVALUATION.md` problem 4). Every production caller's vector
        # comes through `corpus.build_embedder`, which drops an unstorable answer first; this is
        # the last line of defence for one that did not — a harness's evidence, a tool's own call.
        raise UnstorableEmbeddingError(
            f"A memory's embedding must be {EMBEDDING_DIMENSIONS}-dimensional, finite and "
            f"within the column's magnitude range; this one is not."
        )
    await lock_account(session, user_id)
    stored = await session.scalar(
        select(func.count())
        .select_from(UserMemory)
        .where(UserMemory.user_id == user_id, UserMemory.status == MemoryStatus.ACTIVE)
    )
    if (stored or 0) >= PER_USER_CEILING:
        raise MemoryFullError(limit=PER_USER_CEILING, stored=stored or 0)
    anchors = anchored_to if anchored_to is not None else StudentContext()
    memory = UserMemory(
        user_id=user_id,
        content=content,
        category=category,
        source_turn_id=source_turn_id,
        status=MemoryStatus.ACTIVE,
        university_id=anchors.university_id,
        major_id=anchors.major_id,
        embedding=list(embedding) if embedding is not None else None,
        embedding_model=embedding_model,
        standing=standing,
    )
    session.add(memory)
    await session.flush()
    _log(session, memory, action="created", actor=_actor(source_turn_id))
    return memory


async def edit(
    session: AsyncSession,
    memory: UserMemory,
    *,
    content: str | None = None,
    anchored_to: StudentContext | None = None,
    standing: bool | None = None,
    actor: str = ACTOR_STUDENT,
) -> UserMemory:
    """Change a fact's text, the context it depends on, whether it is standing, or any of
    them (§11.4, §11.7, §11.5).

    Changing the text clears the embedding rather than keeping it, because it now describes
    different words. The row stays rankable throughout — on the keyword and recency arms
    until its new vector lands (§11.4) — and clearing is also what lets that vector arrive:
    `memory.reembed` selects what to re-embed by `embedding_model` alone, so a vector
    kept beside the words that replaced its own would be ranked on and be invisible to the
    one pass that could repair it. Changing only the anchors leaves it: the words are the
    same.

    `anchored_to` replaces both anchors together — including with none, which is how a
    fact stops depending on anything — so a caller names the whole dependency rather than
    one axis of it. Absent, the anchors are left as they are.

    `actor` is who made the change, for the event log (§4.6): the student in the panel, or
    the system when the extraction judge revises a fact. Defaulting to the student is the
    panel's case; a judge that forgot to say otherwise would file its revisions as theirs.

    **A student's edit marks the fact theirs** (`edited_by_student_at`): whatever it says and
    wherever it came from, it is no longer something Eulen may give up to make room
    (`evictable`). The judge's own revisions leave the mark alone.

    **Every edit makes the fact recent again** (`UserMemory.updated_at`), whoever made it: the
    one place that clock moves after the fact is written.
    """
    edited_at = datetime.now(UTC)
    if actor == ACTOR_STUDENT:
        memory.edited_by_student_at = edited_at
    memory.updated_at = edited_at
    if content is not None:
        memory.content = content
        memory.embedding = None
        memory.embedding_model = None
        # A review read the words this replaces; the new ones are unread (`reviewed_at`).
        memory.reviewed_at = None
    if standing is not None:
        memory.standing = standing
    if anchored_to is not None:
        memory.university_id = anchored_to.university_id
        memory.major_id = anchored_to.major_id
    await session.flush()
    _log(session, memory, action="edited", actor=actor)
    return memory


async def referenced(
    session: AsyncSession, user_id: uuid.UUID, memory_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, str]:
    """The facts among `memory_ids` that `user_id` still holds, as they read now (§6.6).

    What an answer's inline references are resolved through (`MessageResponse.memories`). An
    answer records the ids it drew on, not their words, so a fact the student has since
    corrected reads as corrected, and one they deleted — a real `DELETE` — or Eulen superseded
    is simply not named any more: the panel is the record, and a reference never shows a fact
    the panel no longer holds. Scoped to `user_id`, so an id that is not the reader's names
    nothing. One query for a whole thread's read.
    """
    if not memory_ids:
        return {}
    found = await session.execute(
        select(UserMemory.id, UserMemory.content).where(
            UserMemory.id.in_(tuple(set(memory_ids))),
            UserMemory.user_id == user_id,
            UserMemory.status == MemoryStatus.ACTIVE,
        )
    )
    return dict(found.tuples().all())


async def delete(session: AsyncSession, memory: UserMemory) -> None:
    """A student's own delete — a real `DELETE`, never a soft flag (§4.6, §11.4)."""
    recorded = _Recorded.of(memory)
    await session.execute(sql_delete(UserMemory).where(UserMemory.id == memory.id))
    await session.flush()
    # Read off the row **before** the delete: the instance is stale afterwards, and a
    # deletion that could not be logged because the thing it deleted is gone would be the
    # one memory event the audit trail most needs.
    _log_recorded(session, recorded, action="deleted", actor=ACTOR_STUDENT)
    logger.info("Memory deleted by its owner", extra={"memory_id": str(memory.id)})


async def supersede(session: AsyncSession, memory: UserMemory) -> UserMemory:
    """A system-initiated staleness resolution (§11.3).

    **Not an exception to the hard-delete rule — a different operation with a different
    actor.** The row stays so the audit trail survives. It means the fact *stopped being
    true*; a fact that is true but belongs to a context the student has left is not
    superseded at all (§11.7) — it is not applied, and applies again if they return.
    """
    memory.status = MemoryStatus.SUPERSEDED
    await session.flush()
    _log(session, memory, action="superseded", actor=ACTOR_SYSTEM)
    return memory


async def apply_embedding(
    session: AsyncSession, memory: UserMemory, embedding: Sequence[float], *, model: str
) -> UserMemory:
    """Attach a freshly computed vector to a row, with the model that made it (§11.4, §32.14).

    Refused before the update for the reason `add` refuses one, and with the same named error:
    a vector the column cannot hold is a failure of whatever produced it, and it must not
    arrive as a pgvector error inside a transaction that then rolls back.
    """
    if not storable_embedding(embedding, dimensions=EMBEDDING_DIMENSIONS):
        raise UnstorableEmbeddingError(
            f"A memory's embedding must be {EMBEDDING_DIMENSIONS}-dimensional, finite and "
            f"within the column's magnitude range; this one is not."
        )
    memory.embedding = list(embedding)
    memory.embedding_model = model
    await session.flush()
    return memory


def needs_embedding(memory: UserMemory, model: str | None) -> bool:
    """Whether a vector should be bought for this fact now (§11.4, §32.14).

    Only for a fact still active — a superseded one is never ranked again, so its vector would
    be paid for and never read — and only where it holds no vector from `model`, the configured
    embedding model: a fact already embedded by it needs nothing, and one with no model
    configured cannot be embedded at all. The one test every embedding path asks before it
    spends, so the judge's outcome, a queued job and a retry cannot disagree about it.
    """
    return (
        model is not None
        and memory.status is MemoryStatus.ACTIVE
        and memory.embedding_model != model
    )


async def make_room(session: AsyncSession, user_id: uuid.UUID) -> UserMemory | None:
    """Supersede one fact if the student already holds `PER_USER_CEILING`, for the extraction
    judge to learn into (§11.5, §32.77). Returns the fact given up, or `None`.

    **Only the judge calls this, and it is the only way a fact is ever given up for room.**
    A student's own entry is refused at the ceiling instead (`add`); nothing here runs for it.

    **Only a fact the system wrote and the student never touched is a candidate**
    (`evictable`). When there is none, it returns `None` with the store still full, and the
    `add` that follows raises `MemoryFullError` — the judge then declines to learn, and
    nothing a student wrote or corrected is given up.

    **Counts everything stored, applied or not.** A fact from another context still occupies
    a row and still costs the ranking pass, so leaving it out of the count would let a
    student who changed major twice hold three times the ceiling. Among candidates it gives
    up one that is not applied before one that is, then the least recently updated (ties on
    id, so the choice is reproducible): the fact that costs least to lose is the one the
    student is not currently benefiting from. Superseded rather than deleted, so the audit
    trail survives (§11.3).

    Takes the student's lock, as `add` does, so the count it reads is the one `add` will act
    on.
    """
    await lock_account(session, user_id)
    entries = await held(session, user_id)
    if len(entries) < PER_USER_CEILING:
        return None
    candidates = sorted(
        (entry for entry in entries if evictable(entry.memory)),
        key=lambda entry: (entry.applies_now, entry.memory.updated_at, str(entry.memory.id)),
    )
    for entry in candidates:
        # Read unlocked above: the student's panel may be changing this very fact, and the
        # account lock does not stop it. Locked and read again before it is given up, so a
        # correction made meanwhile keeps it theirs, and a delete made meanwhile has already
        # made the room — `add` counts again under the same lock and decides.
        victim = await locked(session, user_id, entry.memory.id)
        if victim is None:
            return None
        if victim.status is MemoryStatus.ACTIVE and evictable(victim):
            return await supersede(session, victim)
    return None
