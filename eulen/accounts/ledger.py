"""Hold, then charge exactly: the cost ledger's persistence (§18.5, §18.6, §18.9, §25.2).

**Credits are held before any expensive work begins, not debited after** (§18.5). A hold is
a prediction of what the action will cost (`eulen.accounts.pricing.holds`) and is always refunded
down to the charge.

**The charge is exact.** Every cost an action causes is written here as a `LedgerLine` —
priced by the catalog entry in force when it happened, by the model that actually served it
— and the action is charged the sum of its student lines. Not a weight, not an estimate:
what the work cost, at $0.001 a credit (`eulen.accounts.pricing.units`). An action that cost less
than it held has the difference returned; one that cost more is debited the difference,
because a student bears the cost of their own action without exception (founder,
2026-09-27). How far that can take a balance is bounded by every call's output cap and by
`metering_max_concurrent_actions`.

**Eulen pays for its own failures, and only those** (§18.9). A line is `PLATFORM` when it
corrects Eulen's error, belongs to an action that failed on Eulen's or the provider's side, or
paid for work an interrupted run had to do again; each names its `AbsorbedCause`, and
`absorbed_since` is what bounds their sum per student (`absorbed_budget_fraction`). Nothing is
absorbed by default: a line is a student's unless a caller names a cause.

**A failed or cancelled operation never leaves a student charged for work that did not
serve them** (§18.5, §20.5). A release returns the whole hold; the calls the action had
already made are written as platform lines, so the cost is recorded rather than lost.

**This module prices nothing.** `CreditService` prices each line through the deployment's
`Meter` and hands the priced lines here; this module persists them, sums them and moves the
action's row through its states — idempotently, because §24.3 assumes at-least-once jobs.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final

from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from eulen.accounts.metering import (
    ACTION_POOL,
    CREDIT_SCALE,
    AbsorbedCause,
    Action,
    Attribution,
    BalanceMovement,
    CallExposure,
    CreditLedgerEntry,
    LedgerLine,
    LedgerStatus,
    LineKind,
    MovementKind,
    MovementState,
    Pool,
)
from eulen.accounts.models import User
from eulen.accounts.pricing.units import CREDIT_USD

logger = logging.getLogger(__name__)

_CREDIT_QUANTUM: Final = Decimal(1).scaleb(-CREDIT_SCALE)


class Purpose(StrEnum):
    """§9.4's generation purposes; ledger-only compute is separate below.

    Declared here in full rather than growing phase by phase, because §25.2's ledger is
    only useful if internal traffic is separable from student traffic *from the first
    row* — a purpose added later leaves every earlier row unclassifiable. Phase 5 onward
    supplies them at the call site; this phase records whichever it is given. The set is
    closed: a member is added only under §9.4's admission rule, as `DEEP_RESEARCH_ROUND`
    was (§32.84).
    """

    CHAT = "chat"
    ROUTER = "router"
    DEEP_RESEARCH_PLAN = "deep_research_plan"
    DEEP_RESEARCH_ROUND = "deep_research_round"
    """One batch of researching under the tool-calling loop (§12.3) — distinct from the
    planning call that sketched the angles, so §25.2's ledger separates what a run *planned*
    from what it *researched*. Admitted 2026-10-17 (§32.84); a round recorded before then
    carries `deep_research_plan`."""
    DEEP_RESEARCH_SYNTHESIS = "deep_research_synthesis"
    COUNCIL_TAKE = "council_take"
    COUNCIL_REVIEW = "council_review"
    COUNCIL_SYNTHESIS = "council_synthesis"
    MEMORY_LIFECYCLE = "memory_lifecycle"
    COMPACTION = "compaction"
    TITLE = "title"
    AGENT_TASK = "agent_task"
    SKILL_SELECTION = "skill_selection"
    """Choosing which of Eulen's skills a piece of work calls for, on a call of its own
    (`services.skills.select`) — Council, Writer drafting, flashcards and agent-task runs. A chat
    turn and a Deep Research plan choose on the call they already make, so their choice is
    recorded under `router` and `deep_research_plan`. Renamed from `skill_suggestion` with the
    founder's skills redesign of 2026-11-12 (§32.112), which removed the agent-created skills that
    name described; no row had ever carried it."""
    WORK_RECORD = "work_record"
    """Keeping a conversation's work record (`chat.work`): the evaluator that reads the newest
    messages and records what they change about the work's objective, requirements, stages,
    decisions and what was set aside (§8.6.1). Admitted 2026-12-13 under §9.4's rule (§32.123):
    `compaction` summarises a conversation into prose inside the turn, while this judges what an
    answer delivered against the student's requirements after it, so recording it as either
    `compaction` or `memory_lifecycle` would leave §25.2's ledger unable to separate it. Post-turn
    work, at the turn's own level, as compaction is."""
    FOLLOW_UPS = "follow_ups"
    """Writing the next questions a student might ask beneath a finished answer
    (`chat.follow_ups`, §7.10). Admitted 2026-12-14 under §9.4's rule (§32.124): no member names
    a call that proposes the student's next message, and recording it as `title` — the nearest
    shape — would leave §25.2's cost register unable to say what follow-ups cost Eulen. **Platform
    cost** (§18.9 Group A, founder decision 2026-12-14): never charged to the student, so it is in
    neither `AUXILIARY_PURPOSES` nor `POST_TURN_PURPOSES`, which classify work a turn pays for;
    sent at the internal level by its call site rather than by `UNREASONED_PURPOSES`, whose three
    members §9.5 names."""


class ComputePurpose(StrEnum):
    """Ledger-only compute; these calls never create a generation row (§18.9).

    Separate from PostgreSQL's generation purposes. Existing embedding cost
    records retain their wire value; no native enum or stored row is changed.
    """

    EMBEDDING = "embedding"
    """A text or page embedding: a student's query, an upload's chunks, a remembered fact,
    a textbook's pages. Added 2026-09-27, when embeddings began to be charged; no earlier row
    recorded one, so none is left unclassifiable by it."""
    RERANKING = "reranking"
    """Hosted cross-encoder compute, borne by Eulen (§18.9 Group C)."""


type CallPurpose = Purpose | ComputePurpose


AUXILIARY_PURPOSES: Final[frozenset[Purpose]] = frozenset(
    {
        Purpose.ROUTER,
        Purpose.MEMORY_LIFECYCLE,
        Purpose.COMPACTION,
        Purpose.TITLE,
        Purpose.SKILL_SELECTION,
        Purpose.WORK_RECORD,
    }
)
"""The work a turn causes but did not ask for (§32.57): routing, remembering, compacting,
titling, selecting a skill and keeping the work record.

A classification for reporting — `tools.ledger`'s depth report splits a turn's cost into its
answer and this — and nothing more. Since 2026-09-27 every one of these is charged to the turn
that caused it at exactly what it cost, like the answer is; there is no flat coefficient left
for the set to define."""

POST_TURN_PURPOSES: Final[frozenset[Purpose]] = frozenset(
    {Purpose.MEMORY_LIFECYCLE, Purpose.TITLE, Purpose.WORK_RECORD}
)
"""The purposes that occur only as post-turn work (§11.3), which the turn's retention pays
for.

**A purpose is not the classification, and this set is not it.** The memory embedding is
post-turn work too, and it carries `Purpose.EMBEDDING` — the same purpose an upload's chunks
carry, charged inside the turn. So what marks post-turn work is `Line.post_turn`, set by the
one path that charges it (`credits.charge_post_turn`). This set survives to read evidence
measured before that flag existed, and to say which purposes could never be anything but
post-turn; it must not be used to decide what a new cost is."""


@dataclass(frozen=True, slots=True)
class ModelCall:
    """One model call as the provider reported it (§9.3's `usage` block, §25.2).

    `input_tokens` is the uncached remainder: providers report cached input inside the
    prompt total, and `inference.client.usage_from` splits it out, so the two cannot bill a
    cached token twice.
    """

    purpose: CallPurpose
    model_requested: str
    occurred_at: datetime
    """When the call started — the instant its price is looked up at."""

    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    model_served: str | None = None
    """The model the provider reports having run. `None` where it did not say, in which
    case the call is priced as the model requested."""

    provider_request_id: str | None = None
    estimated: bool = False
    """True where these counts are an estimate: a stream stopped before the provider's `usage`
    block arrived (§18.5), or an attempt nobody answered, at the most it could have cost
    (§32.110)."""

    reasoning_level: str | None = None
    """The reasoning level the call was sent at (`accounts.reasoning`), or `None` for a call
    that takes none — an embedding, a rerank."""

    step_key: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass(frozen=True, slots=True)
class TurnDimensions:
    """What a turn's cost rows are analysed *by* (§25.2, §25.3).

    **Four dimensions the cost stream could not answer, and one it could.** A `CostEvent`
    already carries `cached_input_tokens`, which is the cache behaviour itself. What it had no
    way to express was how deep into a conversation the turn sat, which language it was in,
    whether it grounded, and the reasoning level its answer was sent at — the action no longer
    names a level, because one action covers every level the served model offers. Those are
    per-*turn* facts, shared by every call the turn makes, so they belong here rather than on
    `ModelCall`.

    **Why depth is recorded as an ordinal and not a thread id.** The question this exists
    to answer is "what does a turn cost at depth k", and the distribution of conversation
    depth falls straight out of the counts: the number of turns recorded at depth >= k
    *is* the number of conversations that reached depth k. A thread identifier would
    answer the same question and additionally let anyone reassemble one student's
    conversation from the analytics store, which is a privacy cost with no analytical
    return (§21, §32.21).

    Optional throughout, because a call with no turn behind it has no depth to report --
    §18.9 Group A platform work is the case, and an absent dimension is the honest shape
    for it rather than a zero that would sort alongside real first turns.
    """

    thread_depth: int | None = None
    """This turn's 1-based position in its thread. `1` is a thread's first turn."""

    language: str | None = None
    """`users.preferred_language` as its wire value, so §22.1.1's measured cost difference
    between the two languages is a query rather than a re-run of the calibration."""

    passage_count: int | None = None
    """How many retrieved passages reached region B, or `0` for an ungrounded turn."""

    reasoning_level: str | None = None
    """The reasoning level the turn's answer was sent at (`accounts.reasoning`), so what a
    turn costs at each level the served model offers is a query rather than a re-run of the
    calibration."""


@dataclass(frozen=True, slots=True)
class Reservation:
    """A held action, returned before any expensive work begins (§18.5)."""

    id: uuid.UUID
    user_id: uuid.UUID
    action: Action
    pool: Pool
    credits: Decimal
    """What is held — including every top-up a stepped action has taken."""

    from_overage: bool
    """Whether purchased credits paid for this, which is what a refund has to know: it
    must return credits to the ledger they came from, and an overage credit returned to a
    rolling window would be a purchase silently converted into an allowance."""

    created_at: datetime | None = None
    """When the hold was taken. `None` only on a reservation built before it was stored."""


@dataclass(frozen=True, slots=True)
class Line:
    """One priced cost, ready to be written (`LedgerLine`)."""

    reservation_id: uuid.UUID
    user_id: uuid.UUID
    step_key: str
    kind: LineKind
    attribution: Attribution
    cause: AbsorbedCause | None
    purpose: str
    price_version: str
    usd: Decimal
    credits: Decimal
    occurred_at: datetime
    provider: str | None = None
    model_requested: str | None = None
    model_served: str | None = None
    service_tier: str | None = None
    reasoning_level: str | None = None
    served_model_priced: bool = True
    vendor: str | None = None
    units: int | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    audio_seconds: int | None = None
    estimated: bool = False
    post_turn: bool = False
    """True where this cost is work the turn caused after answering — charged to its
    retention (§11.3, `credits.charge_post_turn`) rather than to the turn itself.

    **A purpose cannot say this.** The memory judge and the title are post-turn work of
    their own purposes, but the memory embedding is not: a remembered fact is embedded with
    `Purpose.EMBEDDING`, which an upload's chunks share, and only the path that charged it
    knows which of the two it was. So the fact is recorded where it is decided."""

    provider_request_id: str | None = None

    def __post_init__(self) -> None:
        if (self.attribution is Attribution.PLATFORM) != (self.cause is not None):
            raise ValueError("A platform line names its cause, and only a platform line does.")

    def row(self) -> dict[str, object]:
        return {
            "id": uuid.uuid4(),
            "reservation_id": self.reservation_id,
            "user_id": self.user_id,
            "step_key": self.step_key,
            "kind": self.kind,
            "attribution": self.attribution,
            "cause": self.cause,
            "purpose": self.purpose,
            "price_version": self.price_version,
            "usd": self.usd,
            "credits": self.credits,
            "occurred_at": self.occurred_at,
            "provider": self.provider,
            "model_requested": self.model_requested,
            "model_served": self.model_served,
            "service_tier": self.service_tier,
            "reasoning_level": self.reasoning_level,
            "served_model_priced": self.served_model_priced,
            "vendor": self.vendor,
            "units": self.units,
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "output_tokens": self.output_tokens,
            "audio_seconds": self.audio_seconds,
            "estimated": self.estimated,
            "post_turn": self.post_turn,
            "provider_request_id": self.provider_request_id,
        }


@dataclass(frozen=True, slots=True)
class Settlement:
    """What a settled action was charged, and how its hold moved."""

    reservation_id: uuid.UUID
    charged_credits: Decimal
    """The exact sum of the action's student lines."""

    real_cost_usd: Decimal
    absorbed_usd: Decimal
    retained_credits: Decimal
    """Kept back for post-turn work (§11.3); zero for every other action."""

    returned_credits: Decimal
    """Returned to the source the hold came from: `held - charged - retained`, where positive."""

    debited_credits: Decimal
    """Debited from that source after the fact: `charged + retained - held`, where positive."""

    overrun_credits: Decimal
    """How far the charge alone exceeded the hold — the monitored figure (§25.3)."""


def reservation_of(entry: CreditLedgerEntry) -> Reservation:
    """An action's row as the hold it stands for, in whatever state it is in."""
    return Reservation(
        id=entry.reservation_id,
        user_id=entry.user_id,
        action=entry.action,
        pool=entry.pool,
        credits=entry.held_credits,
        from_overage=entry.from_overage,
        created_at=entry.created_at,
    )


async def open_reservation(
    session: AsyncSession,
    *,
    reservation_id: uuid.UUID,
    user_id: uuid.UUID,
    action: Action,
    held_credits: Decimal,
) -> Reservation:
    """Record what the action *will* hold, as its first phase. Does not commit.

    Written **before** the bucket is debited, and only then, because the two stores cannot
    be written atomically: the row has to be durable first, or a process that dies between
    them leaves credits gone with no record of why, and the debit has to come after the
    commit, or a transaction that rolls back leaves them gone anyway. The row is `pending`
    until the hold's movement lands it (`eulen.accounts.movements`), and nothing may book
    against it until then — see `LedgerStatus.PENDING`.

    `held_credits` is what the action is asking for. A hold that is refused keeps no part of
    it: `void_reservation` is what a refused admission leaves.
    """
    entry = CreditLedgerEntry(
        user_id=user_id,
        reservation_id=reservation_id,
        action=action,
        pool=ACTION_POOL[action],
        status=LedgerStatus.PENDING,
        credit_usd=CREDIT_USD,
        held_credits=held_credits.quantize(_CREDIT_QUANTUM),
        # Not yet decided: §18.7's check order picks the ledger at the debit, and the apply
        # writes its answer here in the same write that makes the row `reserved`. A `pending`
        # row is never read for it — nothing may book against one.
        from_overage=False,
    )
    session.add(entry)
    await session.flush()
    return reservation_of(entry)


async def admit(session: AsyncSession, reservation_id: uuid.UUID, *, from_overage: bool) -> None:
    """Turn a `pending` row into the hold it asked for, from the ledger that paid (§18.7).

    The second phase of an admission, called by the movement that landed the debit — in the
    same transaction, and after the debit, so a row that says `reserved` is one whose credits
    are already gone from the live balances.
    """
    entry = await _pending(session, reservation_id)
    entry.status = LedgerStatus.RESERVED
    entry.from_overage = from_overage
    await session.flush()


async def void_reservation(session: AsyncSession, reservation_id: uuid.UUID) -> None:
    """Close a `pending` row holding nothing: the bucket refused its hold, or its admission
    ended before its caller had the answer.

    Not a release: the row never held anything to return. What an unanswered admission's
    movement may have taken, its landing gives back (`eulen.accounts.movements`). The row stays
    — an admission that was asked for is a fact about the action, and deleting it would leave
    the ask unrecorded and the row's id reusable.
    """
    entry = await _pending(session, reservation_id)
    entry.status = LedgerStatus.RELEASED
    entry.held_credits = Decimal(0)
    await session.flush()


async def _pending(session: AsyncSession, reservation_id: uuid.UUID) -> CreditLedgerEntry:
    """An admission's row, locked, and still in its first phase.

    Locked like every other write that depends on an action's state: the landing of its hold
    and the closing of an unanswered admission must not both find it pending.
    """
    entry = await entry_for(session, reservation_id, lock=True)
    if entry is None or entry.status is not LedgerStatus.PENDING:
        raise LookupError(f"Reservation {reservation_id} is not awaiting its hold.")
    return entry


async def entry_for(
    session: AsyncSession, reservation_id: uuid.UUID, *, lock: bool = False
) -> CreditLedgerEntry | None:
    """The action's row in any state, or `None` where it never existed.

    `lock` takes the row for the rest of the transaction. Every write that depends on the
    action's state — a line, a settlement, a release — takes it first, so a line cannot land
    between a settlement's sum and its status change and go uncharged.
    """
    statement = select(CreditLedgerEntry).where(CreditLedgerEntry.reservation_id == reservation_id)
    if lock:
        statement = statement.with_for_update()
    found = await session.execute(statement)
    return found.scalars().first()


async def reservation_for(session: AsyncSession, reservation_id: uuid.UUID) -> Reservation | None:
    """An open hold read back, for a job that did not take it (§18.5, §24.1).

    Returns `None` for an action that is already closed or never existed. Both mean the same
    thing to a caller — there is nothing to charge — and neither is an error: §24.3 assumes
    at-least-once execution, so a retried job meeting a closed action is the ordinary case.
    """
    entry = await entry_for(session, reservation_id)
    if entry is None or entry.status is not LedgerStatus.RESERVED:
        return None
    return reservation_of(entry)


async def extend_hold(
    session: AsyncSession, reservation_id: uuid.UUID, amount: Decimal
) -> Reservation:
    """Add a top-up the bucket has just granted to the action's hold, and return it (§18.5).

    Called by the movement that landed the top-up's debit, in the same transaction and after
    it — so the hold never covers credits that were not taken, which is the direction that
    would refund a stepped action more than it was charged. Idempotency is the movement's:
    its `op_id` names the step, so the extend runs exactly once however often the movement
    is replayed.
    """
    if amount <= 0:
        raise ValueError("A top-up holds a positive amount.")
    entry = await entry_for(session, reservation_id, lock=True)
    if entry is None or entry.status is not LedgerStatus.RESERVED:
        raise LookupError(f"Reservation {reservation_id} is not open to extend.")
    entry.held_credits = (entry.held_credits + amount).quantize(_CREDIT_QUANTUM)
    await session.flush()
    return reservation_of(entry)


async def write_lines(session: AsyncSession, lines: Sequence[Line]) -> frozenset[str]:
    """Persist priced lines, each at most once. Returns the step keys that were new."""
    if not lines:
        return frozenset()
    statement = (
        insert(LedgerLine)
        .values([line.row() for line in lines])
        .on_conflict_do_nothing(index_elements=["reservation_id", "step_key"])
        .returning(LedgerLine.step_key)
    )
    written = frozenset((await session.execute(statement)).scalars().all())
    await session.flush()
    return written


@dataclass(frozen=True, slots=True)
class _Totals:
    credits: Decimal
    usd: Decimal
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int


async def _totals(
    session: AsyncSession, reservation_id: uuid.UUID, attribution: Attribution
) -> _Totals:
    row = (
        await session.execute(
            select(
                func.coalesce(func.sum(LedgerLine.credits), 0),
                func.coalesce(func.sum(LedgerLine.usd), 0),
                func.coalesce(func.sum(LedgerLine.input_tokens), 0),
                func.coalesce(func.sum(LedgerLine.cached_input_tokens), 0),
                func.coalesce(func.sum(LedgerLine.output_tokens), 0),
            ).where(
                LedgerLine.reservation_id == reservation_id,
                LedgerLine.attribution == attribution,
            )
        )
    ).one()
    return _Totals(
        credits=Decimal(row[0]),
        usd=Decimal(row[1]),
        input_tokens=int(row[2]),
        cached_input_tokens=int(row[3]),
        output_tokens=int(row[4]),
    )


async def student_credits(session: AsyncSession, reservation_id: uuid.UUID) -> Decimal:
    """What the action's student lines have cost so far, in credits.

    How a stepped action that is resumed after an interruption learns what it has already
    spent: the lines were written as each call completed (`CreditService.record_calls`), so the
    ledger — not the process that died — is the record of it."""
    return (await _totals(session, reservation_id, Attribution.STUDENT)).credits


async def settle(
    session: AsyncSession,
    *,
    reservation: Reservation,
    retained_credits: Decimal,
    at: datetime,
) -> Settlement | None:
    """Charge an action exactly what its student lines cost (§18.6).

    `retained_credits` is what a chat turn keeps back for its post-turn work (§11.3), taken
    out of the hold like the charge is; every other action passes zero. The bucket movement
    is the difference between what was held and what is now spoken for, in either
    direction, and is returned for the caller to apply.

    Returns `None` when the action is not open — a settlement delivered twice, or after a
    release. Idempotent rather than an error, because §24.3 assumes at-least-once execution.
    """
    entry = await entry_for(session, reservation.id, lock=True)
    if entry is None or entry.status is not LedgerStatus.RESERVED:
        logger.info(
            "Settlement ignored for an action that is not open",
            extra={"reservation_id": str(reservation.id)},
        )
        return None
    if retained_credits < 0:
        raise ValueError("A retention is never negative.")

    student = await _totals(session, reservation.id, Attribution.STUDENT)
    platform = await _totals(session, reservation.id, Attribution.PLATFORM)
    charged = student.credits.quantize(_CREDIT_QUANTUM)
    held = entry.held_credits
    committed = charged + retained_credits
    returned = max(Decimal(0), held - committed)
    debited = max(Decimal(0), committed - held)
    overrun = max(Decimal(0), charged - held)

    entry.status = LedgerStatus.SETTLED
    entry.charged_credits = charged
    entry.overrun_credits = overrun
    entry.real_cost_usd = student.usd
    entry.absorbed_usd = platform.usd
    entry.usage_input_tokens = student.input_tokens
    entry.usage_cached_input_tokens = student.cached_input_tokens
    entry.usage_output_tokens = student.output_tokens
    entry.settled_at = at
    if retained_credits > 0:
        entry.retained_credits = retained_credits
        entry.retention_charged_credits = Decimal(0)
    else:
        entry.retention_closed_at = at
    await session.flush()

    if overrun > 0:
        logger.info(
            "An action cost more than it held; the difference was charged",
            extra={
                "reservation_id": str(reservation.id),
                "overrun_credits": str(overrun),
                "credit_action": reservation.action.value,
            },
        )
    return Settlement(
        reservation_id=reservation.id,
        charged_credits=charged,
        real_cost_usd=student.usd,
        absorbed_usd=platform.usd,
        retained_credits=retained_credits,
        returned_credits=returned,
        debited_credits=debited,
        overrun_credits=overrun,
    )


async def absorb_lines(
    session: AsyncSession, reservation_id: uuid.UUID, *which: ColumnElement[bool]
) -> None:
    """Make an action's student lines Eulen's cost: all of them, or those `which` names.

    **The one way a line's payer changes.** `release` does it for an action that came to
    nothing, and the claim that resumes an interrupted run for the work it has to do again: a
    student pays for work once.
    """
    await session.execute(
        update(LedgerLine)
        .where(
            LedgerLine.reservation_id == reservation_id,
            LedgerLine.attribution == Attribution.STUDENT,
            *which,
        )
        .values(attribution=Attribution.PLATFORM, cause=AbsorbedCause.FAILED_ACTION)
    )


async def release(
    session: AsyncSession,
    *,
    reservation: Reservation,
    at: datetime,
    unaccounted: bool = False,
) -> Decimal:
    """Return the whole hold of an action that did not complete for a reason not the
    student's (§18.5, §20.5), and record what Eulen absorbed for it.

    Whatever calls it had already made are written as platform lines by the caller before
    this runs, and any line a retrieval rung wrote while the action was open is re-attributed
    here (`absorb_lines`), because it is the moment the failure becomes known. So
    `absorbed_usd` is the real cost of the failure rather than nothing, and a released action
    never carries a student line. Returns the credits to hand back, and `Decimal(0)` when the
    action is not open — a release delivered twice must not refund twice.

    `unaccounted` marks a release closing work that **never reported** — a hold swept from a
    process that died mid-action (`CreditService.release_stranded`). Such an action may have
    been billed by the provider for a call nobody saw, and the lines cannot say so: without
    this, the row's `absorbed_usd = 0` is a claim where nothing was measured, and the invoice
    can name a call the ledger has no record of. So the *bound* is recorded instead — the hold,
    which `open_reservation` wrote before any work started, less whatever the action did manage
    to record — in `unaccounted_credits`, which is deliberately a column of its own so
    `absorbed_usd` stays what it says it is (§24.3.1, `CreditLedgerEntry.unaccounted_credits`).
    """
    entry = await entry_for(session, reservation.id, lock=True)
    if entry is None or entry.status is not LedgerStatus.RESERVED:
        logger.info(
            "Release ignored for an action that is not open",
            extra={"reservation_id": str(reservation.id)},
        )
        return Decimal(0)
    await absorb_lines(session, reservation.id)
    platform = await _totals(session, reservation.id, Attribution.PLATFORM)
    entry.status = LedgerStatus.RELEASED
    entry.charged_credits = Decimal(0)
    entry.overrun_credits = Decimal(0)
    entry.real_cost_usd = Decimal(0)
    entry.absorbed_usd = platform.usd
    if unaccounted:
        # A swept hold may have had a call in flight bigger than anything it held: a hold is a
        # prediction, and what a call can cost is its exposure. An earlier call that may have
        # been billed is on the row already.
        entry.unaccounted_credits = max(
            entry.held_credits - platform.credits.quantize(_CREDIT_QUANTUM),
            (entry.unaccounted_credits or Decimal(0))
            + await take_exposures(session, reservation.id),
        )
    entry.settled_at = at
    entry.retention_closed_at = at
    await session.flush()
    logger.info(
        "Hold released; nothing was charged",
        extra={
            "reservation_id": str(reservation.id),
            "returned_credits": str(entry.held_credits),
            "credit_action": reservation.action.value,
        },
    )
    return entry.held_credits


@dataclass(frozen=True, slots=True)
class RetentionCharge:
    """What charging post-turn work against a retention moved."""

    charged_credits: Decimal
    debited_credits: Decimal
    """What the retention could not cover, debited from its source at once (§18.6)."""

    from_overage: bool
    pool: Pool


async def charge_retention(
    session: AsyncSession,
    *,
    reservation_id: uuid.UUID,
    amount: Decimal,
) -> RetentionCharge | None:
    """Charge post-turn work against its turn's retention (§11.3, §18.6).

    Locks the row, so two post-turn jobs finishing together cannot both spend the same
    remainder. The part the retention cannot cover — including all of it once the retention
    has closed — is returned as a debit for the caller to apply: the work was the student's,
    and it is charged whenever it lands. Returns `None` only where the turn never settled,
    which leaves nothing to attribute the work to.
    """
    entry = (
        (
            await session.execute(
                select(CreditLedgerEntry)
                .where(CreditLedgerEntry.reservation_id == reservation_id)
                .with_for_update()
            )
        )
        .scalars()
        .first()
    )
    if entry is None or entry.status is not LedgerStatus.SETTLED:
        return None
    retained = entry.retained_credits or Decimal(0)
    used = entry.retention_charged_credits or Decimal(0)
    open_remainder = (
        max(Decimal(0), retained - used) if entry.retention_closed_at is None else Decimal(0)
    )
    covered = min(open_remainder, amount)
    entry.retention_charged_credits = used + amount
    entry.charged_credits = (entry.charged_credits or Decimal(0)) + amount
    await session.flush()
    return RetentionCharge(
        charged_credits=amount,
        debited_credits=amount - covered,
        from_overage=entry.from_overage,
        pool=entry.pool,
    )


async def close_retention(
    session: AsyncSession, *, reservation_id: uuid.UUID, at: datetime
) -> RetentionCharge | None:
    """Close a turn's retention and return what its post-turn work did not use.

    Idempotent: a retention already closed returns `None`. The returned value's
    `charged_credits` is the remainder to refund.
    """
    entry = (
        (
            await session.execute(
                select(CreditLedgerEntry)
                .where(CreditLedgerEntry.reservation_id == reservation_id)
                .with_for_update()
            )
        )
        .scalars()
        .first()
    )
    if (
        entry is None
        or entry.status is not LedgerStatus.SETTLED
        or entry.retention_closed_at is not None
    ):
        return None
    remainder = max(
        Decimal(0),
        (entry.retained_credits or Decimal(0)) - (entry.retention_charged_credits or Decimal(0)),
    )
    entry.retention_closed_at = at
    await session.flush()
    return RetentionCharge(
        charged_credits=remainder,
        debited_credits=Decimal(0),
        from_overage=entry.from_overage,
        pool=entry.pool,
    )


async def retentions_due(session: AsyncSession, *, settled_before: datetime) -> list[uuid.UUID]:
    """The turns whose retention has outlived `auxiliary_retention_seconds`."""
    found = await session.execute(
        select(CreditLedgerEntry.reservation_id).where(
            CreditLedgerEntry.status == LedgerStatus.SETTLED,
            CreditLedgerEntry.retention_closed_at.is_(None),
            CreditLedgerEntry.settled_at < settled_before,
        )
    )
    return list(found.scalars().all())


async def stranded(session: AsyncSession, *, reserved_before: datetime) -> list[uuid.UUID]:
    """Holds still open past the concurrency lease — left by a process that died (§18.5).

    Nothing this product runs lives that long (`metering_concurrency_lease_seconds`), so an
    action still held then will never be closed by the work that opened it.
    """
    found = await session.execute(
        select(CreditLedgerEntry.reservation_id).where(
            CreditLedgerEntry.status == LedgerStatus.RESERVED,
            CreditLedgerEntry.created_at < reserved_before,
        )
    )
    return list(found.scalars().all())


async def in_flight(
    session: AsyncSession, user_id: uuid.UUID, *, uploads: bool, since: datetime
) -> int:
    """How many of this student's uploads, or of their other actions, are still held, counting
    only those taken after `since` — a hold left behind by a dead process stops counting at its
    lease (§18.5).

    A `pending` row counts: its admission has already passed this check and is about to
    hold, so excluding it would let two admissions in flight both see room for one more.
    """
    count = await session.scalar(
        select(func.count())
        .select_from(CreditLedgerEntry)
        .where(
            CreditLedgerEntry.user_id == user_id,
            CreditLedgerEntry.action == Action.ATTACHMENT_PROCESSING
            if uploads
            else CreditLedgerEntry.action != Action.ATTACHMENT_PROCESSING,
            CreditLedgerEntry.status.in_((LedgerStatus.PENDING, LedgerStatus.RESERVED)),
            CreditLedgerEntry.created_at >= since,
        )
    )
    return int(count or 0)


async def cost_since(session: AsyncSession, user_id: uuid.UUID, *, since: datetime) -> Decimal:
    """Credits' worth of real cost this student caused since `since`, whoever bore it (§32.107).

    Student and Eulen lines alike, because a failed call Eulen absorbed was paid for all the
    same. What the student's own purchased credits paid for is left out — and only that: an
    Eulen line on a purchased-credit action is still Eulen's money.

    Two costs have no line and count all the same: `unaccounted_credits`, the bound on calls
    nobody saw the end of, and an overrun on a purchased-credit action, which a balance that
    was already too small cannot have paid for.

    `ceiling_costs` reads the same costs apart by when each leaves the period. Both are built
    from `_counted_line`, `_counted_action` and `_unlined_cost`, so the total a student is
    refused on and the instant they are told it lifts can never count different things.
    """
    lines = await session.scalar(
        select(func.coalesce(func.sum(LedgerLine.credits), 0))
        .join(
            CreditLedgerEntry,
            CreditLedgerEntry.reservation_id == LedgerLine.reservation_id,
        )
        .where(_counted_line(user_id, since))
    )
    unlined = await session.scalar(
        select(func.coalesce(func.sum(_unlined_cost()), 0)).where(_counted_action(user_id, since))
    )
    return Decimal(lines or 0) + Decimal(unlined or 0)


@dataclass(frozen=True, slots=True)
class CeilingCosts:
    """`cost_since`'s total, apart by when each part leaves the ceiling's period (§18.8)."""

    dated: tuple[tuple[datetime, Decimal], ...]
    """`(instant, credits)`, oldest first. What was counted from an instant stays in the period
    while it is no more than the period old: a line from when it happened, a settled action's
    unlined cost from when it settled."""

    unsettled: Decimal
    """The unlined cost of actions still open. It has no instant until its action settles, so
    no amount of waiting moves it out of the period before then."""

    @property
    def total(self) -> Decimal:
        """The same figure `cost_since` returns for the same `since`."""
        return sum((cost for _, cost in self.dated), self.unsettled)


async def ceiling_costs(
    session: AsyncSession, user_id: uuid.UUID, *, since: datetime
) -> CeilingCosts:
    """What `cost_since` counts, with the instant each part entered the period (§18.8).

    For the one question a total cannot answer: when a refused request fits again. Read only on
    a refusal, so a row per instant is affordable here where `cost_since`'s hot path sums.
    """
    lines = await session.execute(
        select(LedgerLine.occurred_at, func.sum(LedgerLine.credits))
        .join(
            CreditLedgerEntry,
            CreditLedgerEntry.reservation_id == LedgerLine.reservation_id,
        )
        .where(_counted_line(user_id, since))
        .group_by(LedgerLine.occurred_at)
    )
    settled = await session.execute(
        select(CreditLedgerEntry.settled_at, func.sum(_unlined_cost()))
        .where(_counted_action(user_id, since), CreditLedgerEntry.settled_at.is_not(None))
        .group_by(CreditLedgerEntry.settled_at)
    )
    unsettled = await session.scalar(
        select(func.coalesce(func.sum(_unlined_cost()), 0)).where(
            _counted_action(user_id, since), CreditLedgerEntry.settled_at.is_(None)
        )
    )
    by_instant: dict[datetime, Decimal] = {}
    for instant, cost in (*lines.tuples(), *settled.tuples()):
        if instant is None:  # pragma: no cover — both columns are filtered to a value
            raise ValueError("A dated ceiling cost has no instant.")
        by_instant[instant] = by_instant.get(instant, Decimal(0)) + Decimal(cost)
    return CeilingCosts(dated=tuple(sorted(by_instant.items())), unsettled=Decimal(unsettled or 0))


def _counted_line(user_id: uuid.UUID, since: datetime) -> ColumnElement[bool]:
    """A ledger line the ceiling counts: this student's, inside the period, and not paid for by
    their purchased credits. Needs `CreditLedgerEntry` joined on the line's reservation."""
    return and_(LedgerLine.user_id == user_id, LedgerLine.occurred_at >= since, _borne_by_eulen())


def _counted_action(user_id: uuid.UUID, since: datetime) -> ColumnElement[bool]:
    """An action whose unlined cost the ceiling counts: settled inside the period, or still open,
    since an open action can already carry an unknown — a vendor call that never answered."""
    return and_(
        CreditLedgerEntry.user_id == user_id,
        or_(CreditLedgerEntry.settled_at >= since, CreditLedgerEntry.settled_at.is_(None)),
    )


def _unlined_cost() -> ColumnElement[Decimal]:
    """The cost on an action's row that no line carries: what its unanswered calls could have
    cost, and an overrun on a purchased-credit action."""
    return func.coalesce(CreditLedgerEntry.unaccounted_credits, 0) + case(
        (
            CreditLedgerEntry.from_overage.is_(True),
            func.coalesce(CreditLedgerEntry.overrun_credits, 0),
        ),
        else_=0,
    )


def _borne_by_eulen() -> ColumnElement[bool]:
    """A ledger line the student's purchased credits did not pay for."""
    return or_(
        CreditLedgerEntry.from_overage.is_not(True),
        LedgerLine.attribution == Attribution.PLATFORM,
    )


@dataclass(frozen=True, slots=True)
class OpenCost:
    """What one unfinished action can still cost (§32.108)."""

    held: Decimal = Decimal(0)
    recorded: Decimal = Decimal(0)
    exposed: Decimal = Decimal(0)
    from_overage: bool = False

    @property
    def committed(self) -> Decimal:
        """The larger of what it still holds and what its calls in flight can cost.

        **The larger, not the sum**, because a hold pays for the action's calls: adding the two
        would count the same call twice. An action that holds at its bound (an upload's pages)
        is covered by its hold, and one that holds a prediction (a turn) by its calls in
        flight. What purchased credits hold is the student's own money, so it counts for
        nothing; a call Eulen pays for on such an action still counts, as an exposure.
        """
        unspent = Decimal(0) if self.from_overage else max(Decimal(0), self.held - self.recorded)
        return max(unspent, self.exposed)


async def open_costs(session: AsyncSession, user_id: uuid.UUID) -> dict[uuid.UUID, OpenCost]:
    """Every action of this student's that can still cost something, by reservation.

    An action already settled appears only while a call of its own is in flight — a turn's
    memory judge — and a dead process's rows count until the sweep closes them: unaccounted
    money is not less owed for being unwatched, so nothing here filters by age.
    """
    # A top-up joins the hold as it lands. Until then it is counted here, so that a second
    # admission cannot spend the same room.
    landing = (
        select(func.coalesce(func.sum(-BalanceMovement.amount), 0))
        .where(
            BalanceMovement.reservation_id == CreditLedgerEntry.reservation_id,
            BalanceMovement.kind == MovementKind.TOP_UP,
            BalanceMovement.state == MovementState.PENDING,
        )
        .correlate(CreditLedgerEntry)
        .scalar_subquery()
    )
    rows = (
        await session.execute(
            select(
                CreditLedgerEntry.reservation_id,
                CreditLedgerEntry.held_credits + landing,
                CreditLedgerEntry.from_overage,
            ).where(
                CreditLedgerEntry.user_id == user_id,
                CreditLedgerEntry.status.in_((LedgerStatus.PENDING, LedgerStatus.RESERVED)),
            )
        )
    ).all()
    exposed = {
        reservation: Decimal(total)
        for reservation, total in await session.execute(
            select(CallExposure.reservation_id, func.sum(CallExposure.credits))
            .where(CallExposure.user_id == user_id)
            .group_by(CallExposure.reservation_id)
        )
    }
    recorded: dict[uuid.UUID, Decimal] = {}
    if rows:
        recorded = {
            reservation: Decimal(total)
            for reservation, total in await session.execute(
                select(LedgerLine.reservation_id, func.sum(LedgerLine.credits))
                .where(LedgerLine.reservation_id.in_([row[0] for row in rows]))
                .group_by(LedgerLine.reservation_id)
            )
        }
    costs = {
        reservation: OpenCost(
            held=held,
            recorded=recorded.get(reservation, Decimal(0)),
            exposed=exposed.get(reservation, Decimal(0)),
            from_overage=from_overage,
        )
        for reservation, held, from_overage in rows
    }
    for reservation, total in exposed.items():
        costs.setdefault(reservation, OpenCost(exposed=total))
    return costs


async def open_exposure(
    session: AsyncSession,
    *,
    identifier: uuid.UUID,
    user_id: uuid.UUID,
    reservation_id: uuid.UUID,
    credits_bound: Decimal,
) -> uuid.UUID:
    """Record what a call about to leave can cost at most. Does not commit (§32.108)."""
    exposure = CallExposure(
        id=identifier,
        user_id=user_id,
        reservation_id=reservation_id,
        credits=credits_bound.quantize(_CREDIT_QUANTUM),
    )
    session.add(exposure)
    await session.flush()
    return identifier


async def close_exposures(session: AsyncSession, identifiers: Collection[uuid.UUID]) -> bool:
    """Forget calls whose real cost is on the ledger, or that are known to have cost nothing.

    Returns whether any of them still stood. One that did not is part of its action's
    `unaccounted_credits` already: the sweep moved it there.
    """
    if not identifiers:
        return False
    closed = await session.scalars(
        delete(CallExposure).where(CallExposure.id.in_(identifiers)).returning(CallExposure.id)
    )
    return bool(closed.all())


async def take_exposures(session: AsyncSession, reservation_id: uuid.UUID) -> Decimal:
    """Remove what a swept action still had in flight, and say what it can have cost at most."""
    taken = await session.scalars(
        delete(CallExposure)
        .where(CallExposure.reservation_id == reservation_id)
        .returning(CallExposure.credits)
    )
    return sum((Decimal(amount) for amount in taken), Decimal(0))


async def expire_exposures(session: AsyncSession, *, opened_before: datetime) -> int:
    """Turn exposures a dead process left on closed actions into recorded unknowns (§32.108).

    A call can outlive its action's close: post-turn work, whose turn has settled, and a call an
    earlier attempt left when it died, which whoever closes the action knows nothing of. No hold
    leads the stranded-hold sweep to it. What it could have cost moves to the action's
    `unaccounted_credits`, and only on a closed action: an open one is still somebody's, and is
    the sweep's to close.
    """
    rows = (
        await session.execute(
            select(CallExposure.id, CallExposure.reservation_id, CallExposure.credits)
            .join(
                CreditLedgerEntry,
                CreditLedgerEntry.reservation_id == CallExposure.reservation_id,
            )
            .where(
                CallExposure.created_at < opened_before,
                CreditLedgerEntry.status.not_in((LedgerStatus.PENDING, LedgerStatus.RESERVED)),
            )
            .with_for_update(of=CallExposure, skip_locked=True)
        )
    ).all()
    for identifier, reservation_id, amount in rows:
        entry = await entry_for(session, reservation_id, lock=True)
        if entry is not None:
            entry.unaccounted_credits = (entry.unaccounted_credits or Decimal(0)) + amount
        await session.execute(delete(CallExposure).where(CallExposure.id == identifier))
    await session.flush()
    return len(rows)


@dataclass(frozen=True, slots=True)
class ChatTurns:
    """An account's chat turns, as Idle's one free session reads them (§32.110)."""

    finished: bool
    """A turn was answered, or stopped once its work had begun, and charged: the session is
    used. A turn that failed on Eulen's or the provider's side, or was stopped before any
    work, was released whole (§18.5) and is not one."""

    running: bool
    """A turn is held and has not finished, so a second one cannot start beside it."""


async def chat_turns(session: AsyncSession, user_id: uuid.UUID, *, since: datetime) -> ChatTurns:
    """Whether this account has ever finished a chat turn, and whether one is running now.

    A turn counts as running only if it was taken after `since`: a hold left behind by a dead
    process stops counting at its lease, as it does for `in_flight`.
    """
    statuses = set(
        (
            await session.execute(
                select(CreditLedgerEntry.status)
                .where(
                    CreditLedgerEntry.user_id == user_id,
                    CreditLedgerEntry.action == Action.REASONING_MESSAGE,
                    or_(
                        CreditLedgerEntry.status == LedgerStatus.SETTLED,
                        and_(
                            CreditLedgerEntry.status.in_(
                                (LedgerStatus.PENDING, LedgerStatus.RESERVED)
                            ),
                            CreditLedgerEntry.created_at >= since,
                        ),
                    ),
                )
                .distinct()
            )
        ).scalars()
    )
    return ChatTurns(
        finished=LedgerStatus.SETTLED in statuses,
        running=bool(statuses - {LedgerStatus.SETTLED}),
    )


async def absorbed_since(session: AsyncSession, user_id: uuid.UUID, *, since: datetime) -> Decimal:
    """The credits Eulen has absorbed on this student's behalf since `since` (§18.9)."""
    total = await session.scalar(
        select(func.coalesce(func.sum(LedgerLine.credits), 0)).where(
            LedgerLine.user_id == user_id,
            LedgerLine.attribution == Attribution.PLATFORM,
            LedgerLine.occurred_at >= since,
        )
    )
    return Decimal(total or 0)


async def lock_account(session: AsyncSession, user_id: uuid.UUID) -> bool:
    """Serialise this student's count-then-insert writes for the rest of the transaction, and
    answer whether the account is still open.

    The memory ceiling, and the two stepped actions' idempotency lookups, are each a count or
    a lookup followed by an insert, and two of them interleaved would both see room for one
    more. Locking the student's own row makes each pair atomic per student without a database
    function (§32.67) and without contending across students.

    **A deletion takes the same lock**, and gives up the account's groups and connections. A
    write that would take one after it, or claim a seat, is refused on this answer.

    **`FOR NO KEY UPDATE`, not `FOR UPDATE`.** The lock exists to exclude other writers of the
    same decision, and none of them changes the student's key. The stronger form would also
    exclude the foreign-key check that an insert of this student's *child* rows takes, and the
    admission path now inserts `credit_ledger` from a transaction of its own while its caller
    holds this lock — under `FOR UPDATE` that transaction would wait for a commit that is
    waiting for it, which is a deadlock, not a delay. Holding it here still keeps two callers
    out of each other's way, because a second one asks for the same mode.

    **Not an admission lock.** Admissions serialise on `eulen.data.locks.lock_admission` —
    keyed on the student and on no row — because `CreditService.reserve` takes it inside a
    transaction of its own and cannot wait on anything its caller holds.
    """
    still_open = await session.scalar(
        select(User.deleted_at.is_(None)).where(User.id == user_id).with_for_update(key_share=True)
    )
    return bool(still_open)


__all__ = [
    "AUXILIARY_PURPOSES",
    "POST_TURN_PURPOSES",
    "CallPurpose",
    "ChatTurns",
    "ComputePurpose",
    "Line",
    "ModelCall",
    "OpenCost",
    "Purpose",
    "Reservation",
    "RetentionCharge",
    "Settlement",
    "TurnDimensions",
    "absorb_lines",
    "absorbed_since",
    "admit",
    "charge_retention",
    "chat_turns",
    "close_exposures",
    "close_retention",
    "entry_for",
    "expire_exposures",
    "extend_hold",
    "in_flight",
    "lock_account",
    "open_costs",
    "open_exposure",
    "open_reservation",
    "release",
    "reservation_for",
    "reservation_of",
    "retentions_due",
    "settle",
    "stranded",
    "take_exposures",
    "void_reservation",
    "write_lines",
]
