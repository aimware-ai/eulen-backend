"""Reserve-then-settle, and the cost ledger that will prove whether the credit model is
real (§18.5, §18.6, §18.9, §25.2).

**Credits are reserved before any expensive work begins, not debited after** (§18.5).
That is what makes the per-user worst case in any window a closed-form number —
`credits_allowed(window) × cost_per_credit` — rather than a probabilistic estimate, and
there is no adversarial path around it short of a bug in the mechanism itself. A
reservation carries the action's weight **plus `w_aux`**, so the auxiliary calls a turn
is about to cause are covered by the same admission check rather than discovered at
settle time.

**Settlement has one deliberate asymmetry** (§18.6). A settled cost *below* the
reservation returns the difference. A settled cost *above* it is **absorbed, never
charged retroactively** — a student is admitted on the reservation, and discovering
afterwards that a turn cost more corrects the coefficient for the next turn instead of
reaching back into their balance. The measured figure is still recorded in full, because
the gap between estimated and settled is the monitored metric that tells you `w_aux` or
a weight has stopped describing reality (§25.3).

**A failed or cancelled operation never leaves a student charged** (§18.5, §20.5). The
release path returns the reservation minus work actually performed, and §29.2 lists that
as a test that is not optional.

**The founder attribution rule of §18.9 is implemented here.** Work serving a user's
request — *memory included* — is attributed to that user's buckets and never classified
as platform cost. Concretely: every auxiliary call carries the triggering turn's
`reservation_id` and settles against that turn, which is what makes `w_aux` measurable
rather than merely assumed. A model call with **no** triggering turn is platform cost;
it reaches the Tinybird stream with its `purpose` and no student, and never touches a
bucket.

**The ledger's two sinks are not redundant** (§25.2). Postgres holds one row per metered
action, transactional and per student. Tinybird holds one row per billed call, aggregate
and per `purpose` — which is what makes §18.9's register summable item by item. They are
reconciled nightly, and the reconciliation compares the user-attributed subset, because
platform-borne calls exist only in the second.

**Not every billed call is a model call, and this module prices both** (§18.9 Groups C and
F). `TokenRates` turns a `usage` block into dollars; `VendorRates` turns a count of a
vendor's own billing unit — a page read by Azure Document Intelligence, a Firecrawl or
Brave request — into dollars the same way. They are separate types because their measures
have nothing in common, and they live in the same module because a cost priced by two
pieces of arithmetic eventually disagrees with itself.

**Vendor spend reaches the stream and never the buckets, and that is not an oversight.**
§18.2 and §18.3 already decide what a student pays for a web-search call: a fixed weight
against a separate quota, settled at that weight because there are no tokens to reconcile.
Recording what the vendor charged Aimware changes nothing about what the student is
charged — it makes §18.9's register true. Pricing and measurement are separate questions
here, exactly as they are for an absorbed overrun (§18.6).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts.metering import (
    ACTION_POOL,
    COST_SCALE,
    CREDIT_SCALE,
    USER_TURN_ACTIONS,
    Action,
    CreditLedgerEntry,
    LedgerStatus,
    Pool,
)
from eulen.analytics.vendors import Vendor

logger = logging.getLogger(__name__)

BASELINE_INPUT_TOKENS: Final = 2609
BASELINE_CACHED_INPUT_TOKENS: Final = 433
BASELINE_OUTPUT_TOKENS: Final = 3199
"""The token shape of the Low-reasoning message one credit is pegged to (§18.3).

**Measured, 2026-09-22.** It was `ASSUMED 800 input tokens + 700 output tokens` --
`EULEN_UNIT_ECONOMICS.md` §1.2's own words, because no Eulen traffic existed when that
was written. The shape above is the mean of a Low-reasoning chat call over **216 turns**
through the production path, in both languages, across 18 university-level multi-turn
scenarios (`eval/economics/`, `eval/thinking/`). It costs $0.000739, against the assumed
shape's $0.000174: the credit was pegged **4.25x too low**, which is why every weight and
every capacity moved with it.

**The cached component is new and is not decoration.** The route prices cached input at a
quarter of the uncached rate (§33.1 item 4), a real turn carries a warm prefix, and a
baseline that pretended otherwise would overstate the unit by about 5%.

It appears here rather than in configuration because it is not a tunable coefficient: it is
the *definition* of the unit, and changing it silently would reprice every historical ledger
row against a different credit. Recalibrating it is a deliberate act that re-derives every
weight in §18.3 alongside it -- which is what `tools/economics_calibration.py` does, and
what `tests/eulen/accounts/test_ledger.py` asserts has actually been done.
"""


_CREDIT_QUANTUM: Final = Decimal(1).scaleb(-CREDIT_SCALE)
_COST_QUANTUM: Final = Decimal(1).scaleb(-COST_SCALE)
"""Rounding quanta matching the ledger columns' scales.

Quantising before the write rather than letting the database truncate: a value that
rounds on its way into a column is a value the application never saw, and the ledger's
whole purpose is that its numbers can be reasoned about after the fact.
"""


class Purpose(StrEnum):
    """§9.4's closed enum. Every model call declares one.

    Declared here in full rather than growing phase by phase, because §25.2's ledger is
    only useful if internal traffic is separable from student traffic *from the first
    row* — a purpose added later leaves every earlier row unclassifiable. Phase 5 onward
    supplies them at the call site; this phase records whichever it is given.
    """

    CHAT = "chat"
    ROUTER = "router"
    DEEP_RESEARCH_PLAN = "deep_research_plan"
    DEEP_RESEARCH_SYNTHESIS = "deep_research_synthesis"
    COUNCIL_TAKE = "council_take"
    COUNCIL_REVIEW = "council_review"
    COUNCIL_SYNTHESIS = "council_synthesis"
    MEMORY_LIFECYCLE = "memory_lifecycle"
    COMPACTION = "compaction"
    TITLE = "title"
    AGENT_TASK = "agent_task"
    SKILL_SUGGESTION = "skill_suggestion"


AUXILIARY_PURPOSES: Final[frozenset[Purpose]] = frozenset(
    {
        Purpose.ROUTER,
        Purpose.MEMORY_LIFECYCLE,
        Purpose.COMPACTION,
        Purpose.TITLE,
        Purpose.SKILL_SUGGESTION,
    }
)
"""The five calls `w_aux` exists to cover (§18.3, §32.57).

§32.57 names them exactly: `router`, `memory_lifecycle`, `compaction`, `title` and
`skill_suggestion` were this document's original platform-cost list, and the founder
decision of 2026-08-21 moved them onto the triggering turn as the additive `w_aux` term
rather than changing what they are. They are still the same five, so the set that defines
the coefficient is the set that measures it (§33.1 item 2).

Declared here rather than in the calibration tool, because a coefficient measured over a
different set of purposes than the one it charges for is a number that looks like a
measurement and is not.
"""


@dataclass(frozen=True, slots=True)
class Weights:
    """§18.3's action weights and the auxiliary coefficient, resolved from configuration.

    A value object rather than direct settings reads, so the one place that decides what
    an action costs is `credits_for` below — and so a test can exercise a different
    `w_aux` without reconstructing the application's settings.
    """

    per_action: dict[Action, Decimal]
    auxiliary: Decimal
    """`w_aux` (§18.3). **Additive, never a multiplier**, because the auxiliary work does
    not scale with reasoning tier: the router runs on the internal rung whether the turn is
    Low or High. A multiplier would overcharge High-reasoning turns for work that costs
    the same on every turn."""

    def credits_for(self, action: Action) -> Decimal:
        """What `action` costs, including `w_aux` where the action is a user turn.

        The auxiliary weight is added for the actions in `USER_TURN_ACTIONS` and no
        others (§18.3: "every user-initiated turn additionally debits an auxiliary
        weight"). Attachment processing and a web-search call are work a turn contains
        rather than turns themselves, so a message that uploads a file pays the
        auxiliary overhead once, for the one router call it caused.
        """
        base = self.per_action[action]
        if action in USER_TURN_ACTIONS:
            return (base + self.auxiliary).quantize(_CREDIT_QUANTUM)
        return base.quantize(_CREDIT_QUANTUM)


@dataclass(frozen=True, slots=True)
class TokenRates:
    """Provider token pricing, for turning a `usage` block into real dollars (§25.2)."""

    input_per_million: Decimal
    output_per_million: Decimal
    cached_input_per_million: Decimal | None
    """Absent means cached input is billed at the ordinary input rate.

    §33.1 item 4 settled that DeepInfra does price cached input separately, and the
    configured rate carries it. Falling back to the full input rate when it is unset
    assumes no discount, which can overstate a cost but can never understate one — the
    correct direction for a figure the margin math depends on.
    """

    def cost_usd(
        self, *, input_tokens: int, cached_input_tokens: int, output_tokens: int
    ) -> Decimal:
        """Real dollar cost of one model call's `usage` block.

        `input_tokens` is the uncached remainder: providers report cached input
        separately, and adding the two would bill the cached portion twice.
        """
        cached_rate = (
            self.cached_input_per_million
            if self.cached_input_per_million is not None
            else self.input_per_million
        )
        million = Decimal(1_000_000)
        total = (
            Decimal(input_tokens) / million * self.input_per_million
            + Decimal(cached_input_tokens) / million * cached_rate
            + Decimal(output_tokens) / million * self.output_per_million
        )
        return total.quantize(_COST_QUANTUM)


@dataclass(frozen=True, slots=True)
class VendorRates:
    """Per-unit pricing for the vendors that do not bill in tokens (§18.9 Groups C, F).

    **`TokenRates`'s counterpart, and deliberately its sibling rather than its extension.**
    The two answer the same question — what did this call really cost — from measures that
    have nothing in common, and a single class taking either would be a class with two
    mutually exclusive halves. What they do share is where they live: one module decides
    what a thing costs, so a figure in the register and a figure in a run report cannot be
    priced by two different pieces of arithmetic.

    **Per *thousand* units, because that is the denominator every one of these vendors
    publishes in** — Azure's `prebuilt-layout` at $10 per 1,000 pages, OpenAlex search at
    $1 per 1,000 calls. Converting a published price into a per-unit fraction before storing
    it would put a rounding decision between the vendor's own number and the ledger's, for
    no gain.
    """

    per_thousand_units: Mapping[Vendor, Decimal | None]
    """What a thousand of each vendor's billing units cost, or `None` where nobody said.

    **`None` and `Decimal(0)` are different facts and this mapping keeps them apart.**
    `None` is "this deployment has not been told what this vendor charges", and the honest
    response is to record the units and decline to price them. `Decimal(0)` is "this really
    is free at this tier" — Azure's F0 allows 500 pages a month and bills nothing, and
    `eval/ocr/README.md` reports a measured zero against it that is *not* the production
    figure. Folding the first into the second is how a register comes to report unmeasured
    spend as free spend, which is the defect this whole mechanism exists to remove.
    """

    def cost_usd(self, vendor: Vendor, units: int) -> Decimal | None:
        """What `units` of `vendor`'s billing unit cost, or `None` where it is unpriced.

        Quantised to the ledger column's scale for the reason the token path quantises: a
        value that rounds on its way into a column is a value the application never saw.
        """
        rate = self.per_thousand_units.get(vendor)
        if rate is None:
            return None
        return (Decimal(units) / Decimal(1000) * rate).quantize(_COST_QUANTUM)

    def prices(self, vendor: Vendor) -> bool:
        """Whether this deployment knows what `vendor` charges."""
        return self.per_thousand_units.get(vendor) is not None


def token_rates_from(settings: AppSettings) -> TokenRates:
    """Provider token pricing, from the one configuration surface (§25.2).

    Here rather than at each call site because there were two copies of this arithmetic —
    `CreditService`'s and the offline recorder's — and "product and development cost are one
    `GROUP BY` apart" is only true while both price a `usage` block identically. A second
    copy is not a duplication risk in the abstract; it is the specific way this particular
    invariant breaks.
    """
    return TokenRates(
        input_per_million=Decimal(str(settings.inference_input_price_per_million)),
        output_per_million=Decimal(str(settings.inference_output_price_per_million)),
        cached_input_per_million=(
            None
            if settings.inference_cached_input_price_per_million is None
            else Decimal(str(settings.inference_cached_input_price_per_million))
        ),
    )


def vendor_rates_from(settings: AppSettings) -> VendorRates:
    """Per-unit vendor pricing, from the same surface (§18.9 Groups C, F).

    Exhaustive over `Vendor` by construction: every member is named, so a seventh vendor
    added without a configuration field fails to type-check here rather than silently
    pricing at `None` and reporting its spend as unpriced forever. That failure mode is the
    quiet one — unpriced units *are* reported, so nobody would be alerted by a zero — which
    is why the check belongs at the one place the mapping is built.
    """

    def rate(value: float | None) -> Decimal | None:
        return None if value is None else Decimal(str(value))

    return VendorRates(
        per_thousand_units={
            Vendor.AZURE_DOCUMENT_INTELLIGENCE: rate(
                settings.vendor_price_azure_document_intelligence_per_1k_pages
            ),
            Vendor.OPENALEX: rate(settings.vendor_price_openalex_per_1k_requests),
            Vendor.FIRECRAWL: rate(settings.vendor_price_firecrawl_per_1k_requests),
            Vendor.BRAVE: rate(settings.vendor_price_brave_per_1k_requests),
            Vendor.TAVILY: rate(settings.vendor_price_tavily_per_1k_requests),
            Vendor.EXA: rate(settings.vendor_price_exa_per_1k_requests),
        }
    )


def baseline_cost(rates: TokenRates) -> Decimal:
    """What one credit costs in real dollars, at these prices (§18.3).

    The credit is *defined* as the cost of one Low-reasoning message, so this is the
    divisor that turns measured dollars into settled credits — and the same divisor
    §33.1 item 2's `w_aux` calibration needs to express measured auxiliary spend as a
    coefficient rather than as an amount.

    Public because it is read from two places and the arithmetic must be the same in
    both: a calibration that divided by a slightly different baseline than the settle
    path would produce a coefficient that never reconciles against the ledger it was
    derived from.
    """
    return rates.cost_usd(
        input_tokens=BASELINE_INPUT_TOKENS,
        cached_input_tokens=BASELINE_CACHED_INPUT_TOKENS,
        output_tokens=BASELINE_OUTPUT_TOKENS,
    )


@dataclass(frozen=True, slots=True)
class ModelCall:
    """One model call's contribution to a settlement (§9.3's `usage` block, §25.2).

    A turn produces several of these — the generation itself plus the router, the memory
    lifecycle judge, compaction, the title — and every one carries the triggering turn's
    `reservation_id` (§18.6). They sum into one `credit_ledger` row and reach Tinybird
    individually, which is exactly §25.2's "per student" versus "per purpose" split.
    """

    purpose: Purpose
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True, slots=True)
class TurnDimensions:
    """What a turn's cost rows are analysed *by* (§25.2, §25.3).

    **Three dimensions the cost stream could not answer, and one it could.** A `CostEvent`
    already carries the action -- which names the dial, since §18.3 prices the three
    positions as three separate actions -- and `cached_input_tokens`, which is the cache
    behaviour itself. What it had no way to express was how deep into a conversation the
    turn sat, which language it was in, and whether it grounded. Those are per-*turn*
    facts, shared by every call the turn makes, so they belong here rather than on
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
    """How many retrieved passages reached region B, or `0` for an ungrounded turn.

    The count rather than a boolean: it is the same cardinality to store and it explains
    the cache behaviour beside it, because region B's size is what decides how much of the
    prefix a grounded turn invalidates (§8.2).
    """


@dataclass(frozen=True, slots=True)
class Reservation:
    """A held reservation, returned before any expensive work begins (§18.5)."""

    id: uuid.UUID
    user_id: uuid.UUID
    action: Action
    pool: Pool
    credits: Decimal
    from_overage: bool
    """Whether purchased credits paid for this, which is what a release has to know: a
    refund must return credits to the ledger they came from, and an overage credit
    returned to a rolling window would be a purchase silently converted into an
    allowance."""


@dataclass(frozen=True, slots=True)
class Settlement:
    """What a settled action actually cost."""

    reservation_id: uuid.UUID
    settled_credits: Decimal
    """What the calls settled here measurably cost — the figure the recalibration reads.
    Not what the student paid: that is `charged_credits`."""

    real_cost_usd: Decimal
    charged_credits: Decimal
    """What the student paid for this action: the reservation less `returned_credits`."""

    returned_credits: Decimal
    """The difference returned to the bucket. Zero when the settlement met or exceeded
    the reservation — §18.6 absorbs an overrun rather than charging it back."""

    absorbed_credits: Decimal
    """How much the measured cost exceeded what was charged, absorbed rather than charged.
    Recorded because a persistently non-zero value is the signal that `w_aux` or a weight
    has stopped describing reality (§25.3)."""


async def open_reservation(
    session: AsyncSession,
    *,
    reservation_id: uuid.UUID,
    user_id: uuid.UUID,
    action: Action,
    reserved_credits: Decimal,
    from_overage: bool,
) -> Reservation:
    """Record the held reservation. Does not commit; the caller owns the transaction.

    The row is written **after** the bucket has been debited and before the work starts,
    so a process that dies mid-turn leaves a `reserved` row naming exactly what is owed
    back rather than a debited bucket with no record of why.
    """
    pool = ACTION_POOL[action]
    session.add(
        CreditLedgerEntry(
            user_id=user_id,
            reservation_id=reservation_id,
            action=action,
            pool=pool,
            status=LedgerStatus.RESERVED,
            estimated_credits=reserved_credits.quantize(_CREDIT_QUANTUM),
            from_overage=from_overage,
        )
    )
    await session.flush()
    return Reservation(
        id=reservation_id,
        user_id=user_id,
        action=action,
        pool=pool,
        credits=reserved_credits,
        from_overage=from_overage,
    )


async def reservation_for(session: AsyncSession, reservation_id: uuid.UUID) -> Reservation | None:
    """Read an open reservation back, for a job that did not open it (§18.5, §24.1).

    **Needed because the work and the admission are not always in the same process.** A turn
    reserves and settles inside one request; an attachment reserves in a request and is
    ingested minutes later on the long-running queue, and every action in §24.1's long-running
    class after it does the same. The job holds an id, and this is what turns that id back
    into the object `settle` and `release` take.

    Returns `None` for a reservation that is already closed or never existed. Both mean the
    same thing to a caller — there is nothing to settle — and neither is an error: §24.3
    assumes at-least-once execution, so a retried job meeting a closed reservation is the
    ordinary case rather than a fault.
    """
    entry = await _entry(session, reservation_id)
    if entry is None or entry.status is not LedgerStatus.RESERVED:
        return None
    return Reservation(
        id=entry.reservation_id,
        user_id=entry.user_id,
        action=entry.action,
        pool=entry.pool,
        credits=entry.estimated_credits,
        # Stored rather than re-derived: a refund must return credits to the ledger they came
        # from, and nothing outside the row records which that was.
        from_overage=entry.from_overage,
    )


async def _entry(session: AsyncSession, reservation_id: uuid.UUID) -> CreditLedgerEntry | None:
    found = await session.execute(
        select(CreditLedgerEntry).where(CreditLedgerEntry.reservation_id == reservation_id)
    )
    return found.scalars().first()


async def settle(
    session: AsyncSession,
    *,
    reservation: Reservation,
    calls: tuple[ModelCall, ...],
    rates: TokenRates,
    auxiliary: Decimal,
    at: datetime,
) -> Settlement | None:
    """Reconcile a reservation against what the work really cost (§18.6).

    `calls` is every model call the action caused before it settled — the generation and
    the in-turn auxiliary calls, each carrying this reservation's id (§18.6). Their token
    counts sum onto the one ledger row, and their per-`purpose` detail is what the
    Tinybird stream carries separately.

    **Settled credits are derived from real dollars, not re-estimated from weights.**
    The credit is defined as the cost of one Low-reasoning message (§18.3), so dividing
    the measured dollar cost by that baseline is what makes `settled_credits` a
    measurement rather than a second guess. That division is the whole reason the ledger
    can later say whether the weights were right.

    **A user turn is charged its own work plus the flat `w_aux` — `auxiliary` here.**
    §18.3 has every user turn *debit* `w_aux` for the auxiliary calls it causes, and most
    of those run after this point: the memory judge and the title are post-turn jobs that
    move no bucket because `w_aux` already paid for them (founder, 2026-08-26). Returning
    the allowance with the rest of an unused estimate would leave that work paid for by
    nobody and make `w_aux` inert at any value. So the generation is settled against
    reality — `min(weight, measured non-auxiliary cost)`, an underrun returned and an
    overrun absorbed (§18.6) — and the allowance is kept. The in-turn auxiliary calls (the
    router, compaction) are inside it, not charged a second time at cost. An action that
    is not a user turn carries no allowance and is settled on everything it measured.

    Returns `None` when the reservation is not open — a settlement delivered twice, or
    delivered after a release. Idempotent rather than an error, because §24.3 assumes
    at-least-once execution for the jobs that will call this.
    """
    entry = await _entry(session, reservation.id)
    if entry is None or entry.status is not LedgerStatus.RESERVED:
        logger.info(
            "Settlement ignored for a reservation that is not open",
            extra={"reservation_id": str(reservation.id)},
        )
        return None

    input_tokens = sum(call.input_tokens for call in calls)
    cached_tokens = sum(call.cached_input_tokens for call in calls)
    output_tokens = sum(call.output_tokens for call in calls)
    real_cost = rates.cost_usd(
        input_tokens=input_tokens,
        cached_input_tokens=cached_tokens,
        output_tokens=output_tokens,
    )

    baseline = baseline_cost(rates)
    settled = (
        (real_cost / baseline).quantize(_CREDIT_QUANTUM) if baseline > 0 else reservation.credits
    )

    if reservation.action in USER_TURN_ACTIONS:
        # Never more than was reserved, so a coefficient raised between reservation and
        # settlement cannot charge a student beyond the admission they were given.
        allowance = min(auxiliary, reservation.credits)
        own_work = [call for call in calls if call.purpose not in AUXILIARY_PURPOSES]
        own_cost = rates.cost_usd(
            input_tokens=sum(call.input_tokens for call in own_work),
            cached_input_tokens=sum(call.cached_input_tokens for call in own_work),
            output_tokens=sum(call.output_tokens for call in own_work),
        )
        measured = (
            (own_cost / baseline).quantize(_CREDIT_QUANTUM)
            if baseline > 0
            else reservation.credits - allowance
        )
    else:
        allowance = Decimal(0)
        measured = settled

    # §18.6's asymmetry: an overrun on the weight is absorbed, never charged back.
    charged = min(reservation.credits - allowance, measured) + allowance
    returned = reservation.credits - charged
    absorbed = max(Decimal(0), settled - charged)

    entry.status = LedgerStatus.SETTLED
    entry.settled_credits = settled
    entry.real_cost_usd = real_cost
    entry.usage_input_tokens = input_tokens
    entry.usage_cached_input_tokens = cached_tokens
    entry.usage_output_tokens = output_tokens
    entry.settled_at = at
    await session.flush()

    if absorbed > 0:
        logger.info(
            "Settled cost exceeded what was charged and was absorbed",
            extra={
                "reservation_id": str(reservation.id),
                "absorbed_credits": str(absorbed),
                "credit_action": reservation.action.value,
            },
        )

    return Settlement(
        reservation_id=reservation.id,
        settled_credits=settled,
        real_cost_usd=real_cost,
        charged_credits=charged,
        returned_credits=returned,
        absorbed_credits=absorbed,
    )


async def release(
    session: AsyncSession,
    *,
    reservation: Reservation,
    performed_credits: Decimal,
    at: datetime,
) -> Decimal:
    """Return an unused reservation after a failure or a cancellation (§18.5, §20.5).

    "A cancelled or failed generation releases its reservation minus work actually
    performed" — so `performed_credits` is what really happened before the failure, and
    the remainder goes back. A cancelled Deep Research run that had already spent a
    third of its budget returns the other two thirds; a provider failure before the
    first token returns everything.

    Returns the amount to hand back to the bucket, and `Decimal(0)` when the reservation
    is not open — a release delivered twice must not refund twice, which matters more
    here than anywhere else in the metering path.
    """
    entry = await _entry(session, reservation.id)
    if entry is None or entry.status is not LedgerStatus.RESERVED:
        logger.info(
            "Release ignored for a reservation that is not open",
            extra={"reservation_id": str(reservation.id)},
        )
        return Decimal(0)

    performed = max(Decimal(0), min(performed_credits, reservation.credits))
    entry.status = LedgerStatus.RELEASED
    entry.settled_credits = performed.quantize(_CREDIT_QUANTUM)
    entry.settled_at = at
    await session.flush()

    returned = reservation.credits - performed
    logger.info(
        "Reservation released",
        extra={
            "reservation_id": str(reservation.id),
            "returned_credits": str(returned),
            "credit_action": reservation.action.value,
        },
    )
    return returned
