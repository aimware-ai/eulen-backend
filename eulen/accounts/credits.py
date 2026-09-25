"""The metering service: admission, settlement, release, and disclosure (§18).

This is the one entry point every later phase uses to spend a student's credits. It
composes four things that are deliberately separate underneath — the tier matrix
(`entitlements`), the atomic buckets (`buckets`), the ledger (`ledger`), and the
Tinybird cost stream (`analytics.tinybird`) — so that no caller assembles the sequence
itself and gets one of the steps wrong.

**A tier gate and a usage block are different facts, and this module never conflates
them** (§18.8, §26.3). An Idle student asking for Deep Research is *not entitled*; a
Mach student who has spent their window is *blocked until an exact instant*. They have
different error codes, different copy, and different remedies — upgrading versus
waiting or buying overage — and telling a student they are "out of credits" when the
capability was never theirs is the dishonest version of both.

**Disclosure comes before the block, always** (§18.8). Remaining budget in both windows
is queryable at any time and is returned alongside every admission, so a client can
surface a lighter signal once a window is more than roughly three-quarters spent. The
single sharpest complaint found across the entire competitive research was an
undisclosed mid-task cliff; this is the mechanism that makes that impossible rather than
unlikely.

**Order of operations on admission, and why it is that order.** Check the tier gate,
then check-and-deduct atomically, then write the ledger row, then start the work. The
gate first because a refusal that costs no Redis round trip is the cheapest correct
answer. The deduct before the ledger row because the deduct is the thing that must be
atomic and the row is the thing that must be recoverable — a row written first and a
deduct that then failed would be a charge with no spend behind it.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts import errors
from eulen.accounts.buckets import BucketEngine, Capacities, Outcome, PoolState
from eulen.accounts.entitlements import (
    TierEntitlements,
    capacities_for,
    effective_tier,
    entitlements_for,
    permits,
)
from eulen.accounts.ledger import (
    ModelCall,
    Purpose,
    Reservation,
    Settlement,
    TurnDimensions,
    Weights,
    open_reservation,
    release,
    reservation_for,
    settle,
    token_rates_from,
    vendor_rates_from,
)
from eulen.accounts.metering import ACTION_POOL, Action, Pool, Window
from eulen.accounts.subscriptions import Subscription
from eulen.analytics.activity import Activity
from eulen.analytics.tinybird import CostEvent, CostLedgerStream, TokenMeasure, VendorMeasure
from eulen.analytics.vendors import Vendor

logger = logging.getLogger(__name__)


class Refusal(StrEnum):
    """Why an action was not admitted. Never `None`, and never a generic error."""

    NOT_ENTITLED = "not_entitled"
    """The tier does not include this capability at all (§5.3). Waiting does not help;
    upgrading does."""

    WINDOW_EXHAUSTED = "window_exhausted"
    """§18.8's hard block. Waiting helps, and the response says exactly how long for."""

    EXCEEDS_WINDOW = "exceeds_window"
    """The action costs more than one of this tier's windows can ever hold (§18.8).

    Neither of the two above. The tier includes the capability, so it is not a tier gate;
    and waiting never helps, because a window refills only to its capacity and the cost is
    above it, so it is not a usage block with a reset instant either. Reporting it as
    `WINDOW_EXHAUSTED` told a student with full windows that they were out of messages and
    would be back when the window refilled — both untrue. Only purchased credits, where a
    deployment sells them, can pay for such an action (§18.7's overage is drawn whole)."""


@dataclass(frozen=True, slots=True)
class Budget:
    """One pool's remaining budget, as §18.8 requires it disclosed.

    Both windows, always. §18.2 shows **two independent budgets, not one combined bar**,
    and §18.1's dual windows mean each budget is itself two numbers — a student out of
    their 5-hour window but not their 5-day one is in a genuinely different position
    from one who is out of both, and a single "remaining" figure cannot say which.
    """

    pool: Pool
    remaining_5h: Decimal
    remaining_5d: Decimal
    capacity_5h: Decimal
    capacity_5d: Decimal

    @property
    def fraction_remaining(self) -> Decimal:
        """The tighter of the two windows as a fraction of its capacity.

        What a composer renders its lighter signal from once a window is more than
        roughly three-quarters spent (§18.8). Expressed as the *tighter* fraction
        because that is the one that will actually stop the next turn.
        """
        fractions = [
            self.remaining_5h / self.capacity_5h if self.capacity_5h > 0 else Decimal(0),
            self.remaining_5d / self.capacity_5d if self.capacity_5d > 0 else Decimal(0),
        ]
        return min(fractions)


@dataclass(frozen=True, slots=True)
class Usage:
    """Everything §18.8's first obligation asks be queryable at any time."""

    general: Budget
    web_search: Budget
    overage_credits: Decimal

    def budget(self, pool: Pool) -> Budget:
        return self.general if pool is Pool.GENERAL else self.web_search


@dataclass(frozen=True, slots=True)
class Admission:
    """The outcome of asking to spend.

    Carries the budget on **both** the admitted and the refused path, because §18.8's
    disclosure obligation does not pause when a request is refused — a client that has
    just been blocked is exactly the client that needs to render the remaining budget
    and the reset instant.
    """

    reservation: Reservation | None
    refusal: Refusal | None
    usage: Usage
    pool: Pool | None = None
    """Which budget the action drew, on a refusal (§18.2).

    Carried rather than re-derived, because §18.2's two pools have two exhaustion
    messages and picking the wrong one tells a student who is out of web searches that
    they are out of messages. `None` on a tier-gate refusal, where no pool was consulted.
    """

    binding_window: Window | None = None
    """Which window bound, on a `WINDOW_EXHAUSTED` refusal (§18.8)."""

    reset_at: datetime | None = None
    """The exact instant the request would become affordable (§18.8).

    Computable because a token bucket's refill rate is known. `None` on a refusal means
    waiting will never make this affordable — the action costs more than the tier's
    entire window — which is a different sentence for the client to say.
    """

    overage_available: bool = False
    """Whether purchased credits can be bought to continue right now (§18.7).

    Overage is **presented plainly at the moment of the block, never pre-sold or pushed
    proactively** — so this flag is populated only on a refusal, and the client shows the
    option there rather than anywhere earlier.
    """

    @property
    def allowed(self) -> bool:
        return self.reservation is not None


class CreditService:
    """§18's metering, assembled from configuration once per process."""

    def __init__(
        self,
        settings: AppSettings,
        engine: BucketEngine,
        stream: CostLedgerStream,
        *,
        overage_purchasable: bool,
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._stream = stream
        self._overage_purchasable = overage_purchasable
        """Whether §18.7's overage can actually be bought in this deployment.

        Resolved once at wiring time from whether Stripe and an overage price are
        configured, rather than asked of the gateway per refusal: `accounts` owns
        metering and `billing` owns the processor, and a metering module that reached
        into the payment gateway to answer a block would invert that. It is a single
        boolean because it answers a single question -- whether the block may honestly
        offer a way past itself."""
        self._weights = Weights(
            per_action={
                Action.LOW_REASONING_MESSAGE: Decimal(str(settings.credit_weight_low)),
                Action.MEDIUM_REASONING_MESSAGE: Decimal(str(settings.credit_weight_medium)),
                Action.HIGH_REASONING_MESSAGE: Decimal(str(settings.credit_weight_high)),
                Action.COUNCIL_DELIBERATION: Decimal(str(settings.credit_weight_council)),
                Action.ATTACHMENT_PROCESSING: Decimal(str(settings.credit_weight_attachment)),
                Action.DEEP_RESEARCH: Decimal(str(settings.credit_weight_deep_research)),
                Action.WEB_SEARCH_CALL: Decimal(str(settings.credit_weight_web_search)),
                Action.AGENT_TASK: Decimal(str(settings.credit_weight_agent_task)),
            },
            auxiliary=Decimal(str(settings.credit_weight_auxiliary)),
        )
        self._rates = token_rates_from(settings)
        self._vendor_rates = vendor_rates_from(settings)

    @property
    def weights(self) -> Weights:
        """§18.3's weights, so a client can be told what an action will cost before it
        commits to it (§18.8's second obligation)."""
        return self._weights

    def _capacities(self, subscription: Subscription, pool: Pool) -> Capacities:
        return capacities_for(self._settings, effective_tier(subscription), pool)

    async def usage(
        self, session: AsyncSession, subscription: Subscription, now: datetime
    ) -> Usage:
        """Both pools' remaining budget, without spending anything (§18.8)."""
        general = await self._engine.read(
            session,
            subscription.user_id,
            pool=Pool.GENERAL,
            capacities=self._capacities(subscription, Pool.GENERAL),
            now=now,
        )
        web_search = await self._engine.read(
            session,
            subscription.user_id,
            pool=Pool.WEB_SEARCH,
            capacities=self._capacities(subscription, Pool.WEB_SEARCH),
            now=now,
        )
        return Usage(
            general=_budget(general.state),
            web_search=_budget(web_search.state),
            overage_credits=general.overage_remaining,
        )

    async def reserve(
        self,
        session: AsyncSession,
        subscription: Subscription,
        *,
        action: Action,
        now: datetime,
        reservation_id: uuid.UUID | None = None,
    ) -> Admission:
        """Admit or refuse one metered action (§18.5).

        The reservation carries the action's weight **plus `w_aux`** where the action is
        a user turn, so the auxiliary calls the turn is about to cause are covered by
        this same admission check rather than discovered at settle time.
        """
        entitlements: TierEntitlements = entitlements_for(subscription)
        pool = ACTION_POOL[action]

        if not permits(entitlements, action):
            return Admission(
                reservation=None,
                refusal=Refusal.NOT_ENTITLED,
                usage=await self.usage(session, subscription, now),
            )  # No pool: the capability was never this tier's, so nothing was consulted.

        cost = self._weights.credits_for(action)
        capacities = self._capacities(subscription, pool)
        result = await self._engine.spend(
            session,
            subscription.user_id,
            pool=pool,
            cost=cost,
            capacities=capacities,
            now=now,
        )

        if result.outcome is Outcome.BLOCKED:
            usage = await self.usage(session, subscription, now)
            reset_at = result.state.reset_at(cost, capacities, now)
            return Admission(
                reservation=None,
                # No reset instant means no amount of waiting makes this affordable
                # (`PoolState.reset_at`), which is a different fact with a different remedy.
                refusal=Refusal.WINDOW_EXHAUSTED
                if reset_at is not None
                else Refusal.EXCEEDS_WINDOW,
                usage=usage,
                pool=pool,
                binding_window=result.state.binding_window,
                reset_at=reset_at,
                # §18.7: overage is offered **only at the moment of the block**, never
                # pre-sold or pushed proactively. A student whose purchased balance
                # already covered this would have been admitted against it, so what this
                # flag says is "buying more would unblock you" -- which is exactly what
                # the block is entitled to say, and only where it is true.
                overage_available=self._overage_purchasable,
            )

        reservation = await open_reservation(
            session,
            reservation_id=reservation_id if reservation_id is not None else uuid.uuid4(),
            user_id=subscription.user_id,
            action=action,
            reserved_credits=cost,
            from_overage=result.from_overage,
        )
        other = await self._other_budget(session, subscription, pool, now)
        return Admission(
            reservation=reservation,
            refusal=None,
            usage=_usage_from(pool, _budget(result.state), other, result.overage_remaining),
        )

    async def _other_budget(
        self,
        session: AsyncSession,
        subscription: Subscription,
        spent: Pool,
        now: datetime,
    ) -> Budget:
        """The pool this action did not touch, read for the disclosure payload.

        Read rather than inferred: §18.2 shows two independent budgets, and a response
        that reported only the pool it just debited would leave a client unable to render
        the other bar without a second request on every turn.
        """
        other = Pool.WEB_SEARCH if spent is Pool.GENERAL else Pool.GENERAL
        result = await self._engine.read(
            session,
            subscription.user_id,
            pool=other,
            capacities=self._capacities(subscription, other),
            now=now,
        )
        return _budget(result.state)

    async def settle(
        self,
        session: AsyncSession,
        subscription: Subscription,
        *,
        reservation: Reservation,
        calls: tuple[ModelCall, ...],
        at: datetime,
        dimensions: TurnDimensions | None = None,
    ) -> Settlement | None:
        """Reconcile a reservation against real usage, and return the difference (§18.6).

        Three things happen here in one transaction, and the order is deliberate: the
        ledger row is settled, the unused difference is returned to the bucket it came
        from, and the balances are mirrored to Postgres. Mirroring last means the row
        that Redis will be re-seeded from reflects the refund as well as the spend.

        The Tinybird append happens **after** the ledger write and cannot fail it: §25.2
        exists to measure the cost of work, not to gate it, and a student's turn must
        never depend on an analytics endpoint being reachable.
        """
        dims = dimensions if dimensions is not None else TurnDimensions()
        settlement = await settle(
            session,
            reservation=reservation,
            calls=calls,
            rates=self._rates,
            auxiliary=self._weights.auxiliary,
            at=at,
        )
        if settlement is None:
            return None

        capacities = self._capacities(subscription, reservation.pool)
        await self._engine.refund(
            reservation.user_id,
            pool=reservation.pool,
            amount=settlement.returned_credits,
            capacities=capacities,
            to_overage=reservation.from_overage,
        )
        await self._mirror(session, subscription, reservation.pool, at)
        await self._stream.record(
            *(
                CostEvent(
                    occurred_at=at,
                    purpose=call.purpose.value,
                    user_id=str(reservation.user_id),
                    reservation_id=str(reservation.id),
                    action=reservation.action.value,
                    measure=TokenMeasure(
                        input_tokens=call.input_tokens,
                        cached_input_tokens=call.cached_input_tokens,
                        output_tokens=call.output_tokens,
                    ),
                    thread_depth=dims.thread_depth,
                    language=dims.language,
                    passage_count=dims.passage_count,
                    real_cost_usd=self._rates.cost_usd(
                        input_tokens=call.input_tokens,
                        cached_input_tokens=call.cached_input_tokens,
                        output_tokens=call.output_tokens,
                    ),
                )
                for call in calls
            )
        )
        return settlement

    async def release(
        self,
        session: AsyncSession,
        subscription: Subscription,
        *,
        reservation: Reservation,
        performed_credits: Decimal,
        at: datetime,
    ) -> Decimal:
        """Return an unused reservation after a failure or cancellation (§18.5, §20.5).

        The one guarantee this method exists for: **a failed or cancelled operation
        never leaves a student charged** for work that did not happen. §29.2 lists that
        as a test that is not optional, and the release is idempotent so a retried
        failure handler cannot refund twice.
        """
        returned = await release(
            session, reservation=reservation, performed_credits=performed_credits, at=at
        )
        if returned <= 0:
            return Decimal(0)
        await self._engine.refund(
            reservation.user_id,
            pool=reservation.pool,
            amount=returned,
            capacities=self._capacities(subscription, reservation.pool),
            to_overage=reservation.from_overage,
        )
        await self._mirror(session, subscription, reservation.pool, at)
        return returned

    async def close(
        self,
        session: AsyncSession,
        subscription: Subscription,
        *,
        reservation_id: uuid.UUID,
        performed: bool,
        at: datetime,
    ) -> Decimal:
        """Close a reservation held by id, for work that is not token-priced (§18.5).

        For the callers that hold a reservation's id and not the reservation — a job that did
        not open it, or a request whose work could not be handed to one. `performed` closes it
        at its full weight (the work happened), and otherwise returns all of it (the work never
        started). A reservation already closed is left alone, which is what makes this safe to
        call from a retried handler: it returns zero rather than refunding twice.
        """
        reservation = await reservation_for(session, reservation_id)
        if reservation is None:
            return Decimal(0)
        return await self.release(
            session,
            subscription,
            reservation=reservation,
            performed_credits=reservation.credits if performed else Decimal(0),
            at=at,
        )

    async def record_attributed_call(
        self,
        *,
        user_id: uuid.UUID,
        reservation_id: uuid.UUID,
        action: Action,
        purpose: Purpose,
        call: ModelCall,
        at: datetime,
        dimensions: TurnDimensions | None = None,
    ) -> None:
        """Record an auxiliary call that reached the provider after its turn settled.

        **[DECIDED — founder, 2026-08-26]** §11.3 runs the memory judge asynchronously off
        the response path, and §18.3 folds auxiliary calls into the weight of the turn
        that triggered them — but a turn's reservation closes when its answer finishes, so
        a job running afterwards has no open reservation to settle against.

        §25.2 already splits the two sinks along exactly this line: Postgres holds **one
        row per metered action**, Tinybird **one row per model call**. So the call reaches
        the per-call stream carrying its user, its `purpose` and the reservation of the
        turn that caused it, and **no bucket moves** — `w_aux` already charged for it at
        admission (§18.5), and debiting again would charge a student twice for one piece
        of work.

        What this preserves is the measurement §33.1 item 2 depends on: `w_aux` is
        settled from the ledger against real auxiliary calls, and a call that reached no
        sink at all would make the coefficient permanently unfalsifiable.
        """
        dims = dimensions if dimensions is not None else TurnDimensions()
        await self._stream.record(
            CostEvent(
                occurred_at=at,
                purpose=purpose.value,
                user_id=str(user_id),
                reservation_id=str(reservation_id),
                action=action.value,
                measure=TokenMeasure(
                    input_tokens=call.input_tokens,
                    cached_input_tokens=call.cached_input_tokens,
                    output_tokens=call.output_tokens,
                ),
                thread_depth=dims.thread_depth,
                language=dims.language,
                passage_count=dims.passage_count,
                real_cost_usd=self._rates.cost_usd(
                    input_tokens=call.input_tokens,
                    cached_input_tokens=call.cached_input_tokens,
                    output_tokens=call.output_tokens,
                ),
            )
        )

    async def record_platform_call(
        self,
        *,
        purpose: Purpose,
        call: ModelCall,
        at: datetime,
        activity: Activity = Activity.PRODUCT,
    ) -> None:
        """Record a model call with no triggering turn (§18.9, §32.72).

        §18.9's register is the complete list of these: a weekly recap generation, a
        readiness probe against the inference endpoint, a citation-enforcement
        regeneration, a structured-output retry. Each is real cost Aimware absorbs, and
        each is `purpose`-tagged so it can be summed independently — which is what turns
        that register from an inventory into a number.

        It reaches the Tinybird stream and **no bucket**: there is no student to charge,
        and inventing one would be the opposite of the founder attribution rule.

        **`activity` is §32.72's second recording path, and it belongs here rather than on
        the two student-attributed methods** (§18.9 Group D). This is the one method in
        metering that already records a call with no student, which is exactly the shape a
        Group D activity has — so an activity that runs *inside* the application, as
        §10.13's Tier 2 does, reaches the stream through the platform-call path it already
        matches instead of through a parallel one. It defaults to `product` because that
        is what every request-path platform call is, and `CostEvent` refuses the
        combination that would be wrong: a student-attributed row carrying a development
        activity cannot be constructed at all.
        """
        await self._stream.record(
            CostEvent(
                occurred_at=at,
                purpose=purpose.value,
                activity=activity,
                user_id=None,
                reservation_id=None,
                action=None,
                measure=TokenMeasure(
                    input_tokens=call.input_tokens,
                    cached_input_tokens=call.cached_input_tokens,
                    output_tokens=call.output_tokens,
                ),
                real_cost_usd=self._rates.cost_usd(
                    input_tokens=call.input_tokens,
                    cached_input_tokens=call.cached_input_tokens,
                    output_tokens=call.output_tokens,
                ),
            )
        )

    async def record_vendor_call(
        self,
        *,
        vendor: Vendor,
        units: int,
        purpose: Purpose,
        at: datetime,
        activity: Activity = Activity.PRODUCT,
        reported_cost_usd: Decimal | None = None,
        user_id: uuid.UUID | None = None,
        reservation_id: uuid.UUID | None = None,
        action: Action | None = None,
    ) -> None:
        """Record a call to a vendor that bills in something other than tokens (§18.9).

        **§0.3 says nothing reaches a provider except through this service, and until now
        that was only true of the providers that speak tokens.** A page read by Azure
        Document Intelligence, a Firecrawl request, a Brave or Tavily search and an
        OpenAlex query are all real invoices, and none of them produced a ledger row: the
        register answered "what did this cost" with a zero that meant "never recorded".
        §18.9 Group C calls book-library OCR the largest single line on that register, so
        the gap was widest exactly where the number mattered most.

        **What this changes is the measurement, never the charge.** §18.2 and §18.3 already
        decide what a student pays for a web-search call — a fixed weight against a separate
        quota, settled at that weight because there are no tokens to reconcile against — and
        this method moves no bucket and opens no reservation. It carries `user_id`,
        `reservation_id` and `action` where a turn caused the call, which is what makes
        §18.9's attribution rule *visible* without repricing anything, and leaves all three
        null for a platform-borne or development call.

        **Only a call the vendor actually billed for.** A call Eulen paced itself out of,
        or one that failed before reaching the vendor, cost nothing and is not recorded —
        recording it would invent spend. A call that reached the vendor and then failed
        downstream *was* billed and is recorded, which is the same rule the grading harness
        follows for a reply that arrived and would not parse. Each retry that reached the
        vendor is its own row, because each one is its own invoice line.

        **An unpriced vendor is recorded with its units and no cost.** `VendorRates`
        returns `None` where this deployment has not been told what the vendor charges, and
        that `None` travels all the way to the aggregate as `unpriced_vendor_units` — so
        the register reads "1,240 requests, not priced" rather than "$0.00". A vendor
        genuinely free at its tier is configured at `0.0` and reports a measured zero.

        **`reported_cost_usd` wins over the configured rate, for the same reason a `usage`
        block wins over a token estimate.** Some vendors return what the call cost in the
        response — Exa's `costDollars.total` is one — and that figure is the invoice, where
        a configured rate is this deployment's belief about the invoice. Taking the vendor's
        own number keeps §12's standard ("reported, not estimated") true for the half of the
        ledger that is not tokens, and it prices a vendor nobody configured a rate for.
        """
        if units <= 0:
            # Nothing was consumed, so there is no invoice line. Recording a zero-unit row
            # would inflate the call count with calls that were never billed, which is the
            # one measure in `VendorTotals` that has no other correction.
            return
        await self._stream.record(
            CostEvent(
                occurred_at=at,
                purpose=purpose.value,
                activity=activity,
                measure=VendorMeasure(vendor=vendor, units=units),
                user_id=None if user_id is None else str(user_id),
                reservation_id=None if reservation_id is None else str(reservation_id),
                action=None if action is None else action.value,
                real_cost_usd=(
                    reported_cost_usd
                    if reported_cost_usd is not None
                    else self._vendor_rates.cost_usd(vendor, units)
                ),
            )
        )

    async def _mirror(
        self, session: AsyncSession, subscription: Subscription, pool: Pool, at: datetime
    ) -> None:
        """Write the pool's current balances back to Postgres (§18.4, §4.4)."""
        result = await self._engine.read(
            session,
            subscription.user_id,
            pool=pool,
            capacities=self._capacities(subscription, pool),
            now=at,
        )
        await self._engine.mirror(
            session,
            subscription.user_id,
            pool=pool,
            state=result.state,
            overage=result.overage_remaining,
            capacities=self._capacities(subscription, pool),
            now=at,
        )


def refusal_error(admission: Admission) -> errors.ApiError:
    """Turn a refusal into the typed, honest response §18.8 and §26.3 require.

    One function, so the two refusals cannot drift into looking alike at a call site.
    **A tier gate and a usage block are different facts with different remedies** — one
    is fixed by upgrading, the other by waiting or buying overage — and the whole reason
    `Refusal` has two members is that a client has to be able to offer the right next
    step.

    The window block carries everything §18.8 asks it to: the pool that ran out, the
    window that bound, the exact reset instant, whether overage can be bought, and both
    remaining balances. None of it is prose — the client renders the instant in the
    device's timezone and shows overage only where it exists.
    """
    if admission.refusal is Refusal.NOT_ENTITLED:
        return errors.not_entitled()

    pool = admission.pool if admission.pool is not None else Pool.GENERAL
    budget = admission.usage.budget(pool)
    window = admission.binding_window if admission.binding_window is not None else Window.FIVE_HOURS
    if admission.refusal is Refusal.EXCEEDS_WINDOW:
        return errors.exceeds_window(
            pool=pool.value,
            binding_window=window.value,
            overage_available=admission.overage_available,
            remaining_5h=str(budget.remaining_5h),
            remaining_5d=str(budget.remaining_5d),
        )
    return errors.window_exhausted(
        pool=pool.value,
        binding_window=window.value,
        reset_at=admission.reset_at,
        overage_available=admission.overage_available,
        remaining_5h=str(budget.remaining_5h),
        remaining_5d=str(budget.remaining_5d),
    )


def _budget(state: PoolState) -> Budget:
    return Budget(
        pool=state.pool,
        remaining_5h=state.remaining[Window.FIVE_HOURS],
        remaining_5d=state.remaining[Window.FIVE_DAYS],
        capacity_5h=state.capacity[Window.FIVE_HOURS],
        capacity_5d=state.capacity[Window.FIVE_DAYS],
    )


def _usage_from(spent: Pool, spent_budget: Budget, other_budget: Budget, overage: Decimal) -> Usage:
    if spent is Pool.GENERAL:
        return Usage(general=spent_budget, web_search=other_budget, overage_credits=overage)
    return Usage(general=other_budget, web_search=spent_budget, overage_credits=overage)
