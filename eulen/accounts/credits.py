"""The metering service: admission, charging, release, and disclosure (§18).

This is the one entry point every later phase uses to spend a student's credits. It
composes the tier matrix (`entitlements`), the atomic buckets (`buckets`), the ledger
(`ledger`), the price catalog (`eulen.accounts.pricing`) and the Tinybird cost stream
(`accounts.events.tinybird`), so that no caller assembles the sequence itself and gets one of the
steps wrong.

**A student is charged exactly what their action cost** (founder, 2026-09-27). Every model
call, vendor call and second of audio an action causes becomes a ledger line priced at the
catalogued rate in force when it happened, for the model that actually served it; the
action is charged the sum, at $0.001 a credit. There are no weights. A hold is taken before
the work and refunded down to the charge; an action that cost more than it held is debited
the difference, because the cost was the student's.

**A tier gate and a usage block are different facts, and this module never conflates
them** (§18.8, §26.3). An Idle student asking for Deep Research is *not entitled*; a Plus
student who has spent their window is *blocked until an exact instant*; a student with
three actions already running is asked to let one finish. Each has its own error code, its
own copy and its own remedy.

**Disclosure comes before the block, always** (§18.8). Remaining budget in both windows is
queryable at any time and is returned alongside every admission.

**Order of operations on admission, and why it is that order.** Check the tier gate, then
lock the student's admissions and count what is in flight, then commit the ledger row and
its movement, then check-and-deduct atomically, then start the work. The gate first because
a refusal that costs no Redis round trip is the cheapest correct answer; the row before the
deduct because credits must never be gone with nothing naming them (`reserve`).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from functools import partial
from typing import Final

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from config.production import ProductionSettings
from eulen.accounts import errors, ledger
from eulen.accounts.buckets import (
    BucketEngine,
    Capacities,
    PoolState,
    overage_purchases_blocked,
)
from eulen.accounts.cost_ceiling import (
    CEILING_PERIOD,
    absorbed_budget_credits,
    ceiling_breakdown,
    maximum_seat_discount,
    require_within_ceiling,
)
from eulen.accounts.entitlements import (
    TierEntitlements,
    capacities_for,
    effective_tier,
    entitlements_for,
    permits,
)
from eulen.accounts.events.activity import Activity
from eulen.accounts.events.tinybird import (
    AudioMeasure,
    CostEvent,
    CostLedgerStream,
    Measure,
    TokenMeasure,
    VendorMeasure,
)
from eulen.accounts.fuse import SpendFuse
from eulen.accounts.ledger import (
    CallPurpose,
    ComputePurpose,
    Line,
    ModelCall,
    Purpose,
    Reservation,
    Settlement,
    TurnDimensions,
)
from eulen.accounts.metering import (
    ACTION_POOL,
    AbsorbedCause,
    Action,
    Attribution,
    CallExposure,
    CreditLedgerEntry,
    LedgerStatus,
    LineKind,
    MovementKind,
    MovementState,
    Pool,
    Window,
)
from eulen.accounts.movements import Movements
from eulen.accounts.pricing.bounds import input_bound
from eulen.accounts.pricing.catalog import ModelPrice, PriceCatalog, UnpricedError, default_catalog
from eulen.accounts.pricing.holds import HoldPolicy, calibration_for, divergences
from eulen.accounts.pricing.meter import Meter
from eulen.accounts.pricing.readiness import meter_for, require_priced
from eulen.accounts.pricing.units import CREDIT_USD, charge_credits
from eulen.accounts.pricing.vendors import Vendor
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.data.engine import Database, queue_after_commit
from eulen.data.locks import lock_admission

logger = logging.getLogger(__name__)

ABSORBED_WINDOW: timedelta = timedelta(days=5)
"""The trailing window the absorbed budget is measured over — the general pool's 5-day
window, so the budget and the capacity it is a fraction of refresh at the same pace."""


_EVER: Final = datetime(2000, 1, 1, tzinfo=UTC)
"""Before any account existed: Idle's dollar cap is whole-life."""

CEILING_RESOLUTION: Final = timedelta(microseconds=1)
"""How long after its last instant inside the period a cost stops counting. A cost is counted
while it is no more than the period old (`occurred_at >= since`), and the ledger keeps time to
the microsecond, so it leaves one microsecond after it turns exactly that old (§18.8)."""


@dataclass(frozen=True, slots=True)
class FreeAllowance:
    """Idle's one free session, as a student is shown it (§32.110)."""

    session_used: bool
    """A chat turn was answered, or stopped once its work had begun: every later action that
    costs anything meets the paywall."""


class Refusal(StrEnum):
    """Why an action was not admitted. Never `None`, and never a generic error."""

    NOT_ENTITLED = "not_entitled"
    """The tier does not include this capability at all (§5.3). Waiting does not help;
    upgrading does."""

    WINDOW_EXHAUSTED = "window_exhausted"
    """§18.8's hard block. Waiting helps, and the response says exactly how long for."""

    EXCEEDS_WINDOW = "exceeds_window"
    """The action holds more than one of this tier's windows can ever hold (§18.8).

    Neither of the two above: the tier includes the capability, and waiting never helps,
    because a window refills only to its capacity. Only purchased credits, where a
    deployment sells them, can pay for such an action (§18.7's overage is drawn whole)."""

    COST_CEILING = "cost_ceiling"
    """The student's real cost over the trailing 31 days has reached their plan's ceiling
    (§32.107). Waiting helps, and purchased credits still pay."""

    FREE_ALLOWANCE_EXHAUSTED = "free_allowance_exhausted"
    """Idle's one free session is used, or its dollar cap reached (§32.110). Only upgrading
    helps."""

    TOO_MANY_ACTIONS = "too_many_actions"
    """As many are already running for this student as may run at once (§18.5): uploads against
    `metering_max_concurrent_uploads`, everything else against `metering_max_concurrent_actions`.

    The second keeps an overrun — an action that cost more than it held — from being multiplied
    across a flood of parallel actions. Waiting for one to finish helps."""


_OVERAGE_PAYS_PAST: Final = frozenset({Refusal.COST_CEILING, Refusal.FREE_ALLOWANCE_EXHAUSTED})
"""The cost gate's refusals that purchased credits pay past: the gates hold what Eulen pays for,
and what the student bought is outside them (§32.107). A turn waiting on Idle's running one is
not among them: money does not let one free session start twice."""


@dataclass(frozen=True, slots=True)
class CallClearance:
    """Whether a provider call may leave, and the exposure that stands for it (§32.108)."""

    allowed: bool
    exposure: uuid.UUID | None = None
    """`None` where the call needs none: nothing about it can reach this student's ceiling."""


@dataclass(frozen=True, slots=True)
class Budget:
    """One pool's remaining budget, as §18.8 requires it disclosed.

    Both windows, always. §18.2 shows **two independent budgets, not one combined bar**, and
    §18.1's dual windows mean each budget is itself two numbers.
    """

    pool: Pool
    remaining_5h: Decimal
    remaining_5d: Decimal
    capacity_5h: Decimal
    capacity_5d: Decimal

    @property
    def fraction_remaining(self) -> Decimal:
        """The tighter of the two windows as a fraction of its capacity, never below zero.

        A window an overrun took below zero reads as empty rather than as a negative
        fraction: what a composer renders from this is how much is left to spend, and
        nothing is.
        """
        fractions = [
            self.remaining_5h / self.capacity_5h if self.capacity_5h > 0 else Decimal(0),
            self.remaining_5d / self.capacity_5d if self.capacity_5d > 0 else Decimal(0),
        ]
        return max(Decimal(0), min(fractions))

    def near(self, threshold: Decimal) -> bool:
        """Whether the tighter window has fallen to `threshold` of its capacity while something
        is still left in it (§18.8, `usage_near_fraction_remaining`).

        A pool with nothing left is not near: it is exhausted, which is its own state — the
        next action is refused with the window that bound and its reset instant
        (`Refusal.WINDOW_EXHAUSTED`) — and reporting both at once would give a client two
        signals for one fact. A window with no capacity reads the same way, as
        `fraction_remaining` already reads it.
        """
        return Decimal(0) < self.fraction_remaining <= threshold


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
    disclosure obligation does not pause when a request is refused.
    """

    reservation: Reservation | None
    refusal: Refusal | None
    usage: Usage
    pool: Pool | None = None
    """Which budget the action drew, on a refusal (§18.2). `None` on a tier gate."""

    binding_window: Window | None = None
    """Which window bound, on a `WINDOW_EXHAUSTED` refusal (§18.8)."""

    reset_at: datetime | None = None
    """The exact instant the request would become affordable (§18.8). `None` on a window
    refusal means waiting will never make it affordable; on a cost-ceiling refusal, that the
    room is held by the student's own running work, which frees it when it ends."""

    overage_available: bool = False
    """Whether purchased credits can be bought to continue right now (§18.7) — populated
    only on a window or cost-ceiling refusal, where the block may honestly offer a way past
    itself."""

    held_credits: Decimal | None = None
    """What the action would have held, on a refusal — what the student needs."""

    @property
    def waits_for_reset(self) -> bool:
        """Whether the action can start by itself at `reset_at`: a full window, and nothing else."""
        return self.refusal is Refusal.WINDOW_EXHAUSTED and self.reset_at is not None


@dataclass(frozen=True, slots=True)
class Recorded:
    """One model call an action made, with who pays for it (§18.9).

    An estimated compute call is an attempt nobody answered, so it is Eulen's whoever files it
    (§32.110). A chat call's estimate can be a stream the student stopped, so there the caller
    says who pays.
    """

    call: ModelCall
    attribution: Attribution = Attribution.STUDENT
    cause: AbsorbedCause | None = None

    def __post_init__(self) -> None:
        unanswered = self.call.estimated and isinstance(self.call.purpose, ComputePurpose)
        if unanswered and self.attribution is Attribution.STUDENT:
            object.__setattr__(self, "attribution", Attribution.PLATFORM)
            object.__setattr__(self, "cause", AbsorbedCause.FAILED_ACTION)


@dataclass(frozen=True, slots=True)
class VendorUse:
    """One vendor call an action made."""

    vendor: Vendor
    units: int
    purpose: Purpose
    occurred_at: datetime
    step_key: str
    estimated: bool = False
    """A call that may have been billed but reported nothing, filed at its upper bound
    (§32.110). `tools.reconcile_invoice` tells these apart from billed units."""

    lost: bool = False
    """A call that was billed and whose answer nothing kept, so that it has to be made again."""


HOLD_SETTLE_MARGIN: Final = timedelta(minutes=5)
"""How long before its hold's lease an action must have stopped working.

Enough to close the action honestly — release the hold, record what it cost, tell the
student — before `release_stranded` would treat the hold as a dead process's."""


def admitted_work_ceiling(settings: AppSettings) -> timedelta:
    """The longest any metered action may run, measured from the hold it took.

    `metering_concurrency_lease_seconds` is documented as "above the longest action this
    product runs", and `release_stranded` acts on that: a hold older than it is released as a
    dead process's. An action still working at that age would have its hold taken out from
    under it, so every action stops `HOLD_SETTLE_MARGIN` before it — honestly, as a provider
    failure (§20.5) — and the job timeouts that bound waiting work are this same figure
    (`eulen/worker.py`), so the three can never disagree.
    """
    return timedelta(seconds=settings.metering_concurrency_lease_seconds) - HOLD_SETTLE_MARGIN


@dataclass(frozen=True, slots=True)
class AudioUse:
    """Seconds of audio an action had transcribed (§7.6)."""

    model: str
    seconds: int
    occurred_at: datetime
    step_key: str
    estimated: bool = False
    """Seconds an attempt may have been billed for without reporting them (§32.110)."""


class CreditService:
    """§18's metering, assembled from configuration once per process."""

    def __init__(
        self,
        settings: AppSettings,
        engine: BucketEngine,
        stream: CostLedgerStream,
        *,
        database: Database,
        overage_purchasable: bool,
        catalog: PriceCatalog | None = None,
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._stream = stream
        self._database = database
        # Every signed balance change this service makes is recorded as a movement and
        # landed after the authorising transaction commits (`eulen.accounts.movements`),
        # never applied inline. That is the whole reason an economic effect survives a
        # rollback, a retry and a crash exactly once.
        self._movements = Movements(database, engine, settings)
        self._overage_purchasable = overage_purchasable
        """Whether §18.7's overage can actually be bought in this deployment — resolved once
        at wiring time, because `accounts` owns metering and `billing` owns the processor."""
        resolved = catalog if catalog is not None else default_catalog()
        # The one fail-closed check: a process that meters refuses to exist beside a model
        # it cannot price (`eulen.accounts.pricing.readiness`).
        require_priced(settings, resolved, datetime.now(UTC))
        self._meter = meter_for(settings, resolved)
        self._holds = HoldPolicy(settings)
        if isinstance(settings, ProductionSettings) and settings.inference_model is not None:
            require_within_ceiling(settings, self.model_price(datetime.now(UTC)))
        if settings.inference_model is not None:
            served = self._meter.key(settings.inference_model)
            calibration = calibration_for(served)
            # Not a refusal — §18.5 decides that an uncalibrated model is held at its hard
            # bounds — but the one place it can be seen: such a hold never overruns, so
            # §25.3's overrun rate stays silent while students are held tens of times over.
            if calibration is None:
                logger.warning(
                    "The served model has no hold calibration, so every turn holds its calls' "
                    "hard bounds, far more than a measured turn costs (§18.5). Measure it with "
                    "`tools.economics_calibration` and commit the record it derives.",
                    extra={
                        "provider": served.provider,
                        "model": served.model,
                        "service_tier": served.service_tier,
                    },
                )
            elif differences := divergences(calibration, settings):
                # This deployment is not the one the holds were measured on. Still served —
                # §18.5 lets a model whose configuration moved on be held from the record it
                # has — but said out loud, because the record cannot describe a turn this
                # process does not send and nothing downstream could tell.
                logger.error(
                    "This deployment's configuration is not the one the hold calibration was "
                    "measured under, so its holds predict a turn this process does not send. "
                    "Re-measure with `tools.economics_calibration` or compare the difference "
                    "against what was intended.",
                    extra={
                        "provider": served.provider,
                        "model": served.model,
                        "service_tier": served.service_tier,
                        "measured_on": calibration.measured_on,
                        "differences": list(differences),
                    },
                )
        self._fuse = SpendFuse(
            engine.connection,
            {account: Decimal(str(usd)) for account, usd in settings.spend_ceilings_usd.items()},
            accounts=frozenset(vendor.value for vendor in Vendor)
            | {settings.inference_provider, settings.model_gateway_provider},
        )

    @property
    def meter(self) -> Meter:
        """The deployment's pricing, for a caller that must bound a call before making it."""
        return self._meter

    @property
    def stream(self) -> CostLedgerStream:
        """§25.2's analytical copy of the ledger, for its nightly reconciliation."""
        return self._stream

    @property
    def movements(self) -> Movements:
        """The metering outbox, for a caller that records an effect without charging work.

        The billing layer's grants and clawbacks are economic effects this service never
        sees the work for, and they have to reach the same ledger the same way — in the
        authorising transaction, landed once afterwards (`eulen.accounts.movements`)."""
        return self._movements

    @property
    def fuse(self) -> SpendFuse:
        """The company-wide daily ceiling per billing account (§18.9)."""
        return self._fuse

    def spend_account(self, vendor: Vendor) -> str:
        """The billing account a vendor call is counted under."""
        return vendor.value

    def model_account(self, model: str) -> str:
        """The billing account a call to `model` is counted under: the provider that bills
        it — the chat model's own lab, or the gateway for every other model
        (`eulen.accounts.pricing.routes`)."""
        return self._meter.provider_for(model)

    @property
    def settings(self) -> AppSettings:
        return self._settings

    def seconds_left(self, reservation: Reservation, now: datetime) -> float:
        """How long the action holding `reservation` may still work (`admitted_work_ceiling`).

        Measured from when the hold was taken, not from when a worker picked the action up,
        because time spent waiting for a worker ages the hold too. Never negative.
        """
        taken = reservation.created_at or now
        deadline = taken + admitted_work_ceiling(self._settings)
        return max((deadline - now).total_seconds(), 0.0)

    # ------------------------------------------------------------------ prices ---

    def model_price(self, at: datetime) -> ModelPrice:
        """The configured inference model's catalogued price at `at`."""
        model = self._settings.inference_model
        if model is None:
            raise UnpricedError("No inference model is configured, so no turn can be priced.")
        return self._meter.model_price(model, at)

    def turn_hold(self, level: str, at: datetime) -> Decimal:
        """What a chat turn at reasoning `level` holds before it starts (§18.5)."""
        return self._holds.turn(self.model_price(at), level)

    def predicted_output(self, purpose: str, level: str, *, cap: int, at: datetime) -> int:
        """The output a call of `purpose` at `level` is predicted to write (§32.108)."""
        return self._holds.predicted_output(self.model_price(at), purpose, level, cap=cap)

    def predicted_input(self, purpose: str, level: str, at: datetime) -> int | None:
        """The prompt a call of `purpose` is predicted to send, or `None` if unmeasured."""
        return self._holds.predicted_input(self.model_price(at), purpose, level)

    def predicted_session(self, action: str, level: str, at: datetime) -> Decimal | None:
        """What a whole session of `action` is predicted to cost in dollars, if one was measured."""
        return self._holds.predicted_session(self.model_price(at), action, level)

    def seat_discount_limit(self, tier: Tier, at: datetime) -> Decimal | None:
        """The largest institutional discount `tier` can be sold at inside the ceiling.

        `None` where no chat model is priced at `at` — none is configured, or the catalogue has
        no entry in force for it. The ceiling is sized from that price, so there is then no
        limit anyone can know, and a caller must refuse rather than sell a seat as if there
        were none (§32.107).
        """
        try:
            price = self.model_price(at)
        except UnpricedError:
            return None
        return maximum_seat_discount(self._settings, tier, price)

    def typical_turn(self, level: str, at: datetime) -> Decimal | None:
        """What a turn at reasoning `level` usually costs, for §18.8's disclosure."""
        return self._holds.typical_turn(self.model_price(at), level)

    def vendor_credits(self, vendor: Vendor, units: int, at: datetime) -> Decimal:
        """What `units` of `vendor` cost in credits at `at` — known exactly beforehand."""
        return self._meter.price_vendor(vendor, units, at).credits

    def prices_vendor(self, vendor: Vendor, at: datetime) -> bool:
        """Whether `vendor` can be charged for at all — its capability is absent if not."""
        return self._meter.prices_vendor(vendor, at)

    def _capacities(self, subscription: Subscription, pool: Pool) -> Capacities:
        return capacities_for(self._settings, effective_tier(subscription), pool)

    # -------------------------------------------------------------- disclosure ---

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

    async def message_refusal(
        self, session: AsyncSession, subscription: Subscription, *, level: str, now: datetime
    ) -> Admission | None:
        """Why a chat message sent now would be refused, or `None` where it would start.

        `reserve`'s own checks for a message at `level`, in its order and spending nothing, so a
        student can be told before they write (§18.8). Another action already running is not a
        reason here: it ends by itself, usually before the next message is written.
        """
        if self._settings.inference_model is None:
            return None
        hold = self.turn_hold(level, now)
        refused = await self._refused_by_cost(
            session, subscription, Action.REASONING_MESSAGE, hold, now
        )
        if refused is Refusal.TOO_MANY_ACTIONS:
            return None
        capacities = self._capacities(subscription, Pool.GENERAL)
        read = await self._engine.read(
            session, subscription.user_id, pool=Pool.GENERAL, capacities=capacities, now=now
        )
        if read.overage_remaining >= hold:
            return None
        if refused is not None:
            return await self._cost_refusal(
                session, subscription, refused, pool=Pool.GENERAL, hold=hold, now=now
            )
        if all(read.state.remaining[window] >= hold for window in Window):
            return None
        return await self._window_refusal(
            session,
            subscription,
            read.state,
            capacities,
            pool=Pool.GENERAL,
            hold=hold,
            now=now,
        )

    # --------------------------------------------------------------- admission ---

    async def reserve(
        self,
        subscription: Subscription,
        *,
        action: Action,
        now: datetime,
        hold: Decimal | None = None,
        reasoning_level: str | None = None,
        room: Decimal = Decimal(0),
    ) -> Admission:
        """Admit or refuse one metered action, holding `hold` credits (§18.5).

        A chat message holds its `reasoning_level`'s measured 97th-percentile turn, with the most
        skill text its answer could be given, when `hold` is not given
        (`eulen.accounts.pricing.holds`), the configured default level's where none is stated;
        every other action states its hold, because only
        the caller knows the work it is about to bound — a web search's exact vendor price,
        Council's nine calls, Deep Research's first step and its report.

        **Two phases, and the reservation is committed before the bucket is asked.** The
        debit cannot be taken inside the caller's transaction: a rollback would leave the
        credits gone with nothing naming them, and a retry would debit a second time — the
        phantom this shape exists to end. Nor can it wait until after the caller commits,
        because the answer is a refusal the caller has to honour *before* the work begins.
        So the row and its movement commit on their own, the hold is landed, and the answer
        is read back from what the landing wrote: `applied` is an admission, `refused` is a
        block, and nothing is held while the answer is unknown
        (`eulen.accounts.movements`). An admission that ends without its answer, on a failure
        or a cancellation, is closed as it ends: nobody knows its id, so nobody else would.

        **What the ceiling asks here is only whether this hold fits** (§32.108). A hold is a
        prediction; the worst a call can cost is checked as each call leaves (`open_call`),
        against that call's real prompt, which does not exist yet. An action worth nothing
        unless a later call is made says with `room` what its calls can need by then, and the
        ceiling must have the larger of the two: a run that could not write its report is
        refused before it spends anything.

        **That is why this takes no session, and why it takes `lock_admission` rather than
        the student's row.** The callers — Council, Deep Research — already hold that row in
        their own transaction while they call this, so a reservation waiting for it would
        wait for a commit that is waiting for the reservation. The admission lock is keyed
        on the student and on nothing anyone else holds (`eulen.data.locks`). Its transactions
        take their connections apart from the caller's for the same reason (`Database.apart`).
        """
        entitlements: TierEntitlements = entitlements_for(subscription)
        pool = ACTION_POOL[action]

        if not permits(entitlements, action):
            async with self._database.apart() as session:
                usage = await self.usage(session, subscription, now)
            return Admission(reservation=None, refusal=Refusal.NOT_ENTITLED, usage=usage)

        if hold is None:
            if action is not Action.REASONING_MESSAGE:
                raise ValueError(f"{action.value} states its hold; only a message has a default.")
            if reasoning_level is None:
                reasoning_level = self._settings.inference_default_reasoning_level
            hold = self.turn_hold(reasoning_level, now)
        if hold <= 0:
            raise ValueError("A hold is positive: an action that costs nothing is not metered.")

        reservation = uuid.uuid4()
        try:
            return await self._admit(
                subscription,
                reservation,
                action=action,
                pool=pool,
                hold=hold,
                room=room,
                now=now,
            )
        except BaseException:
            # Shielded, so a second cancellation cannot interrupt the closing.
            await asyncio.shield(self.abandon(subscription, reservation, now))
            raise

    async def abandon(
        self, subscription: Subscription, reservation_id: uuid.UUID, now: datetime
    ) -> None:
        """Close an admission whose caller never had its answer, or could not store what it was
        for. Never raises: what stopped the caller is what it has to report.

        Where the hold has not landed only the ledger row is closed. Its credits may already be
        taken, so its movement stays owed, and landing it gives them back (`Movements`).
        """
        try:
            async with self._database.apart() as session:
                entry = await ledger.entry_for(session, reservation_id, lock=True)
                if entry is None:
                    return
                if entry.status is LedgerStatus.PENDING:
                    await ledger.void_reservation(session, reservation_id)
                else:
                    await self.release(
                        session, subscription, reservation=ledger.reservation_of(entry), at=now
                    )
        except Exception:
            logger.exception(
                "An admission nobody has the answer to could not be closed; the sweep will",
                extra={"reservation_id": str(reservation_id)},
            )

    async def _admit(
        self,
        subscription: Subscription,
        reservation: uuid.UUID,
        *,
        action: Action,
        pool: Pool,
        hold: Decimal,
        room: Decimal,
        now: datetime,
    ) -> Admission:
        """Both phases of `reserve`, once what is asked for is known."""
        op_id = f"hold:{reservation}"
        capacities = self._capacities(subscription, pool)
        lease = now - timedelta(seconds=self._settings.metering_concurrency_lease_seconds)
        uploads = action is Action.ATTACHMENT_PROCESSING
        limit = (
            self._settings.metering_max_concurrent_uploads
            if uploads
            else self._settings.metering_max_concurrent_actions
        )

        async with self._database.apart() as session:
            await lock_admission(session, subscription.user_id)
            running = await ledger.in_flight(
                session, subscription.user_id, uploads=uploads, since=lease
            )
            if running >= limit:
                return Admission(
                    reservation=None,
                    refusal=Refusal.TOO_MANY_ACTIONS,
                    usage=await self.usage(session, subscription, now),
                    pool=pool,
                )
            # Under the admission lock, so two admissions cannot both see the same room.
            from_overage: bool | None = None
            refused = await self._refused_by_cost(
                session, subscription, action, hold, now, room=room
            )
            if refused is not None:
                if (
                    refused not in _OVERAGE_PAYS_PAST
                    or (await self.usage(session, subscription, now)).overage_credits < hold
                ):
                    return await self._cost_refusal(
                        session,
                        subscription,
                        refused,
                        pool=pool,
                        hold=hold,
                        room=room,
                        now=now,
                    )
                # What the student bought is theirs to spend, and pays for itself. The hold
                # draws purchased credits alone: the windows are what the gate ruled out.
                from_overage = True
            # The first phase: what the action asks to hold, written before anything is
            # taken. Nothing may book against it until the landing below agrees.
            await ledger.open_reservation(
                session,
                reservation_id=reservation,
                user_id=subscription.user_id,
                action=action,
                held_credits=hold,
            )
            await self._movements.queue(
                session,
                op_id=op_id,
                kind=MovementKind.HOLD,
                reservation_id=reservation,
                user_id=subscription.user_id,
                pool=pool,
                amount=-hold,
                # §18.7's check order picks the ledger at the instant of the debit, so the
                # movement records none and the landing writes the answer onto both rows —
                # unless the cost gate has already ruled the windows out, when it names
                # purchased credits and the landing draws nothing else (`Movements`).
                from_overage=from_overage,
                at=now,
                capacities=capacities,
                reference=action.value,
                apply_after_commit=False,
            )

        landing = await self._movements.land(op_id)
        admitted = landing.state is MovementState.APPLIED
        async with self._database.apart() as session:
            if landing.spend is not None:
                state, remaining = landing.spend.state, landing.spend.overage_remaining
            else:
                # The sweeper landed this hold between its commit and this call. The figures
                # are the bucket's now — a moment after the debit, and the only truthful
                # reading of it — while the answer itself is on the row below.
                read = await self._engine.read(
                    session, subscription.user_id, pool=pool, capacities=capacities, now=now
                )
                state, remaining = read.state, read.overage_remaining
            if admitted:
                entry = await ledger.entry_for(session, reservation)
                if entry is None:
                    raise LookupError(f"Reservation {reservation} has no ledger row.")
                return Admission(
                    reservation=ledger.reservation_of(entry),
                    refusal=None,
                    usage=_usage_from(
                        pool,
                        _budget(state),
                        await self._other_budget(session, subscription, pool, now),
                        remaining,
                    ),
                )
            if refused is not None:
                # Purchased credits were all that could pay, and by the landing they no longer
                # could — another action spent them first. The windows never came into it, so
                # the cost gate's refusal is still the true one, not a window's.
                return await self._cost_refusal(
                    session,
                    subscription,
                    refused,
                    pool=pool,
                    hold=hold,
                    room=room,
                    now=now,
                )
            return await self._window_refusal(
                session, subscription, state, capacities, pool=pool, hold=hold, now=now
            )

    async def _window_refusal(
        self,
        session: AsyncSession,
        subscription: Subscription,
        state: PoolState,
        capacities: Capacities,
        *,
        pool: Pool,
        hold: Decimal,
        now: datetime,
    ) -> Admission:
        """The answer to an action `pool`'s windows cannot hold now (§18.8)."""
        reset_at = state.reset_at(hold, capacities)
        return Admission(
            reservation=None,
            refusal=Refusal.WINDOW_EXHAUSTED if reset_at is not None else Refusal.EXCEEDS_WINDOW,
            usage=await self.usage(session, subscription, now),
            pool=pool,
            binding_window=state.binding_window,
            reset_at=reset_at,
            overage_available=await self._overage_offered(session, subscription.user_id),
            held_credits=hold,
        )

    async def _cost_refusal(
        self,
        session: AsyncSession,
        subscription: Subscription,
        refusal: Refusal,
        *,
        pool: Pool,
        hold: Decimal,
        now: datetime,
        room: Decimal = Decimal(0),
    ) -> Admission:
        """The answer to an action the cost gate refused (`_refused_by_cost`).

        Only the 31-day ceiling lifts by itself, so only it says when, and only it offers
        purchased credits: they still pay past it (§32.107), where Idle's paywall is answered
        by a plan, and a turn waiting on Idle's running one by that turn ending.
        """
        ceiling = refusal is Refusal.COST_CEILING
        return Admission(
            reservation=None,
            refusal=refusal,
            usage=await self.usage(session, subscription, now),
            pool=pool,
            reset_at=await self._ceiling_lifts_at(session, subscription, max(hold, room), now)
            if ceiling
            else None,
            overage_available=ceiling
            and await self._overage_offered(session, subscription.user_id),
            held_credits=hold,
        )

    async def _overage_offered(self, session: AsyncSession, user_id: uuid.UUID) -> bool:
        """§18.7: overage is offered only at the moment of a block, and only to an account
        that may still buy it."""
        return self._overage_purchasable and not await overage_purchases_blocked(session, user_id)

    async def top_up(
        self,
        subscription: Subscription,
        *,
        reservation: Reservation,
        amount: Decimal,
        step: str,
        now: datetime,
    ) -> Reservation | None:
        """Hold `amount` more for a stepped action's next step, or `None` if the source the
        action drew cannot afford it or the action has closed (§18.5).

        From the same source only — windows for a window-funded action, purchased credits
        for an overage-funded one — so a refund always returns to one ledger. A refused
        top-up is not an error: Deep Research ends its research there and writes its report
        from what it has (`eulen.agent.deep_research`).

        **`step` names the step, and it is what makes a retried step free.** The movement is
        `top:{reservation}:{step}`, so a step that runs again — a retried job, a resumed run
        — reaches the movement it already recorded and extends the hold once, rather than
        holding a second time for work the action was already funded for. It is recorded
        first and landed immediately after, for the reason `reserve` gives: the debit must
        not exist without something durable naming it.

        **A step that was refused is asked again.** A refusal held nothing, and the source
        it asked from refills on a clock, so the step's next run deserves a fresh answer
        rather than a permanent one — a temporary window would otherwise turn one refusal
        into a lasting degradation of the action (`Movements.reopen`).
        """
        if amount <= 0:
            return reservation
        op_id = f"top:{reservation.id}:{step}"
        capacities = self._capacities(subscription, reservation.pool)
        async with self._database.apart() as session:
            if await ledger.reservation_for(session, reservation.id) is None:
                return None
            # A step that ran before is counted in what is running, so a retry close to the
            # ceiling can be refused: the action then ends the way any refused step does.
            await lock_admission(session, reservation.user_id)
            if (
                not reservation.from_overage
                and self._ceiling_applies()
                and await self._beyond_ceiling(session, subscription, amount, now)
            ):
                return None
            # Counted against the ceiling from this commit, before it lands (`open_costs`).
            await self._movements.queue(
                session,
                op_id=op_id,
                kind=MovementKind.TOP_UP,
                reservation_id=reservation.id,
                user_id=reservation.user_id,
                pool=reservation.pool,
                amount=-amount,
                # Pinned to the ledger the action already draws, so the settlement returns
                # everything to one source (§18.7).
                from_overage=reservation.from_overage,
                at=now,
                capacities=capacities,
                reference=step,
                apply_after_commit=False,
            )
        landing = await self._movements.land(op_id)
        if landing.state is MovementState.REFUSED:
            # Reset first, then ask again: another process that got there first leaves the
            # movement applied, and the second landing below then simply reports that.
            await self._movements.reopen(op_id, at=now)
            landing = await self._movements.land(op_id)
        if landing.state is MovementState.REFUSED:
            return None
        async with self._database.apart() as session:
            return await ledger.reservation_for(session, reservation.id)

    # ------------------------------------------------------------- the 31-day ceiling ---

    def _ceiling_applies(self) -> bool:
        """Whether a student's spending has a ceiling to hold: always, on a served model."""
        return self._settings.inference_model is not None

    def _ceiling_credits(self, subscription: Subscription, now: datetime) -> Decimal:
        """What this student may cost over `_ceiling_start`, in credits (§32.107, §32.108).

        A paying student's is what the plan's ceiling leaves for usage. Idle earns nothing, so its
        ceiling is its dollar cap: what `idle_lifetime_input_tokens` and
        `idle_lifetime_output_tokens` cost together, $0.75 (§32.110). One gate holds both.
        """
        tier = effective_tier(subscription)
        price = self.model_price(now)
        if tier is Tier.IDLE:
            return charge_credits(
                price.cost_usd(
                    input_tokens=self._settings.idle_lifetime_input_tokens,
                    output_tokens=self._settings.idle_lifetime_output_tokens,
                )
            )
        return ceiling_breakdown(self._settings, tier, price).usage_cap_credits

    def _ceiling_start(self, subscription: Subscription, now: datetime) -> datetime:
        """Where the period a student's ceiling is measured over begins: 31 days ago, or for
        Idle, whose one free session is once per account, the beginning."""
        return _EVER if effective_tier(subscription) is Tier.IDLE else now - CEILING_PERIOD

    async def open_call(
        self,
        subscription: Subscription,
        *,
        reservation_id: uuid.UUID,
        bound: Decimal,
        absorbed: bool,
        now: datetime,
        leaving: Decimal = Decimal(0),
        exposure: uuid.UUID | None = None,
    ) -> CallClearance:
        """Clear one provider call against the student's 31-day ceiling before it leaves.

        **Per call, because only a call has a worst case.** Admission happens before a prompt
        exists, so a check there has to assume the largest prompt and the longest answer of
        the most expensive level. Here the prompt is real and the bound is that call's own
        (`request_bound`), and it is the same bound for the call the student is waiting on and
        for one Eulen pays for: a failed or corrective call is real money either way.
        `leaving` is what the call its action cannot end without can cost (`Turn.enable_steps`):
        this one leaves only where that one could still follow.

        Under the admission lock, written in the same transaction as the check: what is in
        flight is visible to the next call the moment this one is cleared, so concurrent
        calls cannot both see the same room (§32.108). Closed by whoever records how this call
        ended, or by the sweep where its process died (`release_stranded`). `exposure` names it
        beforehand, for a caller that has to close it even where this never answers.
        """
        if not self._ceiling_applies():
            return CallClearance(allowed=True)
        async with self._database.session() as session:
            await lock_admission(session, subscription.user_id)
            entry = await ledger.entry_for(session, reservation_id)
            if entry is not None and entry.from_overage and not absorbed:
                return CallClearance(allowed=True)
            costs = await ledger.open_costs(session, subscription.user_id)
            current = costs.pop(reservation_id, ledger.OpenCost())
            with_this = replace(current, exposed=current.exposed + bound + leaving)
            total = (
                await ledger.cost_since(
                    session, subscription.user_id, since=self._ceiling_start(subscription, now)
                )
                + sum((cost.committed for cost in costs.values()), Decimal(0))
                + with_this.committed
            )
            if total > self._ceiling_credits(subscription, now):
                return CallClearance(allowed=False)
            return CallClearance(
                allowed=True,
                exposure=await ledger.open_exposure(
                    session,
                    identifier=exposure or uuid.uuid4(),
                    user_id=subscription.user_id,
                    reservation_id=reservation_id,
                    credits_bound=bound,
                ),
            )

    async def open_vendor_call(
        self,
        *,
        user_id: uuid.UUID,
        reservation_id: uuid.UUID,
        vendor: Vendor,
        units: int,
        now: datetime,
    ) -> CallClearance:
        """Clear one billed vendor call that a rung makes inside an action (§32.108).

        For code that holds only the action's id, as `record_use` is. A vendor's price is exact
        and known beforehand, so the bound is the price.
        """
        async with self._database.session() as session:
            subscription = await resolve_subscription(session, user_id)
        return await self.open_call(
            subscription,
            reservation_id=reservation_id,
            bound=self.vendor_credits(vendor, units, now),
            absorbed=False,
            now=now,
        )

    async def open_compute_call(
        self,
        *,
        user_id: uuid.UUID,
        reservation_id: uuid.UUID,
        model: str,
        estimated_input_tokens: int,
        now: datetime,
    ) -> CallClearance:
        """Clear one embedding or rerank a student's action makes (§32.108).

        These are priced per input token, so their worst case is the estimate at its tolerance.
        Small as each is, none leaves unchecked: the same ceiling holds on every billed call,
        and none leaves while the account it bills is over its day's (§18.9).
        """
        if await self._fuse.closed(self.model_account(model), now):
            return CallClearance(allowed=False)
        async with self._database.session() as session:
            subscription = await resolve_subscription(session, user_id)
        usd = self._meter.model_price(model, now).cost_usd(
            input_tokens=input_bound(estimated_input_tokens)
        )
        return await self.open_call(
            subscription,
            reservation_id=reservation_id,
            bound=usd / CREDIT_USD,
            absorbed=False,
            now=now,
        )

    async def conclude_call(
        self, *, reservation_id: uuid.UUID, exposure: uuid.UUID, billed: bool
    ) -> None:
        """Close a cleared call that reported no charge (§32.108).

        `billed` says the vendor may have charged for it all the same, so what it could have cost
        stays on the action's record, as for a model call nobody saw the end of. Otherwise it is
        known to have cost nothing: it never left, or the vendor refused it.
        """
        async with self._database.session() as session:
            entry = await ledger.entry_for(session, reservation_id, lock=True)
            if entry is not None:
                await self._conclude_exposures(
                    session, entry, () if billed else (exposure,), (exposure,) if billed else ()
                )

    async def _beyond_ceiling(
        self, session: AsyncSession, subscription: Subscription, more: Decimal, now: datetime
    ) -> bool:
        """Whether `more` would take this student past their ceiling (§32.107).

        What they really cost, plus what everything unfinished is committed to, plus `more`.
        """
        spent = await ledger.cost_since(
            session, subscription.user_id, since=self._ceiling_start(subscription, now)
        )
        costs = await ledger.open_costs(session, subscription.user_id)
        committed = sum((cost.committed for cost in costs.values()), Decimal(0))
        return spent + committed + more > self._ceiling_credits(subscription, now)

    async def _refused_by_cost(
        self,
        session: AsyncSession,
        subscription: Subscription,
        action: Action,
        hold: Decimal,
        now: datetime,
        *,
        room: Decimal = Decimal(0),
    ) -> Refusal | None:
        """The ceiling a paying student has reached, or the free session Idle has used."""
        if self._settings.inference_model is None:
            return None  # Nothing a student does can reach a model here.
        tier = effective_tier(subscription)
        if tier is Tier.IDLE:
            refused = await self._outside_free_session(session, subscription, action, now)
            if refused is not None:
                return refused
        capacities = self._capacities(subscription, ACTION_POOL[action])
        if hold > min(capacities.five_hour, capacities.five_day):
            return None  # No window can hold it, which is the refusal the student needs.
        if not await self._beyond_ceiling(session, subscription, max(hold, room), now):
            return None
        return Refusal.FREE_ALLOWANCE_EXHAUSTED if tier is Tier.IDLE else Refusal.COST_CEILING

    async def _outside_free_session(
        self, session: AsyncSession, subscription: Subscription, action: Action, now: datetime
    ) -> Refusal | None:
        """Why Idle's one free session cannot admit `action`, if it cannot (§32.110).

        The session is one chat turn, with the files it reads and the searches its answer
        makes (founder, 2026-11-11). It is used once a turn is answered, or stopped once its
        work has begun; a turn that failed on Eulen's or the provider's side leaves it unused.
        Until then a second turn cannot start beside a running one, and waiting for that one
        is the remedy: if it fails, the session is still unused.
        """
        lease = now - timedelta(seconds=self._settings.metering_concurrency_lease_seconds)
        turns = await ledger.chat_turns(session, subscription.user_id, since=lease)
        if turns.finished:
            return Refusal.FREE_ALLOWANCE_EXHAUSTED
        if action is Action.REASONING_MESSAGE and turns.running:
            return Refusal.TOO_MANY_ACTIONS
        return None

    async def _ceiling_lifts_at(
        self, session: AsyncSession, subscription: Subscription, hold: Decimal, now: datetime
    ) -> datetime | None:
        """The first instant `hold` fits under the ceiling again, if nothing else changes (§18.8).

        The sum the gate refused — real cost over the period, everything still committed, this
        action's hold — with each dated cost leaving the period once it is more than the period
        old, oldest first, until the rest fits. Not merely when the oldest cost leaves: that
        frees room, and may not free enough.

        `None` when every dated cost leaving would still not be enough: what remains is the
        student's own unfinished work, which frees its room when it ends, at an instant nobody
        can know in advance. If another process freed the room in the meantime, it is now.

        A paying student's ceiling alone, the one that rolls; Idle's never lifts (§32.110).
        """
        costs = await ledger.ceiling_costs(
            session, subscription.user_id, since=now - CEILING_PERIOD
        )
        open_costs = await ledger.open_costs(session, subscription.user_id)
        committed = sum((cost.committed for cost in open_costs.values()), Decimal(0))
        excess = costs.total + committed + hold - self._ceiling_credits(subscription, now)
        if excess <= 0:
            return now
        for instant, cost in costs.dated:
            excess -= cost
            if excess <= 0:
                return instant + CEILING_PERIOD + CEILING_RESOLUTION
        return None

    async def free_allowance(
        self, session: AsyncSession, subscription: Subscription, now: datetime
    ) -> FreeAllowance | None:
        """Whether Idle's one free session is used, or `None` on a paid plan (§32.110)."""
        if effective_tier(subscription) is not Tier.IDLE or self._settings.inference_model is None:
            return None
        lease = now - timedelta(seconds=self._settings.metering_concurrency_lease_seconds)
        turns = await ledger.chat_turns(session, subscription.user_id, since=lease)
        return FreeAllowance(session_used=turns.finished)

    async def _other_budget(
        self, session: AsyncSession, subscription: Subscription, spent: Pool, now: datetime
    ) -> Budget:
        other = Pool.WEB_SEARCH if spent is Pool.GENERAL else Pool.GENERAL
        result = await self._engine.read(
            session,
            subscription.user_id,
            pool=other,
            capacities=self._capacities(subscription, other),
            now=now,
        )
        return _budget(result.state)

    # ----------------------------------------------------------------- pricing ---

    def price_calls(
        self, reservation: Reservation, calls: Sequence[Recorded], *, post_turn: bool = False
    ) -> list[Line]:
        """Price model calls into ledger lines, each at the instant it started.

        `post_turn` marks the lines as work the turn caused after answering, which its
        retention pays for (§11.3). It is set by `charge_post_turn` and nowhere else: the
        same embedding purpose is charged inside a turn where it belongs to the turn, and
        after one where the retention pays, so only the caller knows which this is."""
        lines: list[Line] = []
        for recorded in calls:
            call = recorded.call
            priced = self._meter.price_call(
                model_requested=call.model_requested,
                model_served=call.model_served,
                at=call.occurred_at,
                input_tokens=call.input_tokens,
                cached_input_tokens=call.cached_input_tokens,
                output_tokens=call.output_tokens,
            )
            lines.append(
                Line(
                    reservation_id=reservation.id,
                    user_id=reservation.user_id,
                    step_key=call.step_key,
                    kind=LineKind.MODEL_CALL,
                    attribution=recorded.attribution,
                    cause=recorded.cause,
                    purpose=call.purpose.value,
                    price_version=priced.price_version,
                    usd=priced.usd,
                    credits=priced.credits,
                    occurred_at=call.occurred_at,
                    provider=self._meter.provider_for(call.model_requested),
                    model_requested=call.model_requested,
                    model_served=priced.model_served,
                    service_tier=self._settings.inference_service_tier,
                    reasoning_level=call.reasoning_level,
                    served_model_priced=priced.served_model_priced,
                    input_tokens=call.input_tokens,
                    cached_input_tokens=call.cached_input_tokens,
                    output_tokens=call.output_tokens,
                    estimated=call.estimated,
                    post_turn=post_turn,
                    provider_request_id=call.provider_request_id,
                )
            )
        return lines

    def price_vendor(self, reservation: Reservation, uses: Sequence[VendorUse]) -> list[Line]:
        lines: list[Line] = []
        for use in uses:
            # What a call may have cost, and what a lost answer did, are Eulen's: counted against
            # the ceiling, never charged to the student (§32.110).
            absorbed = use.estimated or use.lost
            priced = self._meter.price_vendor(use.vendor, use.units, use.occurred_at)
            lines.append(
                Line(
                    reservation_id=reservation.id,
                    user_id=reservation.user_id,
                    step_key=use.step_key,
                    kind=LineKind.VENDOR_CALL,
                    attribution=Attribution.PLATFORM if absorbed else Attribution.STUDENT,
                    cause=AbsorbedCause.FAILED_ACTION if absorbed else None,
                    purpose=use.purpose.value,
                    price_version=priced.price_version,
                    usd=priced.usd,
                    credits=priced.credits,
                    occurred_at=use.occurred_at,
                    vendor=use.vendor.value,
                    units=use.units,
                    estimated=use.estimated,
                )
            )
        return lines

    def price_audio(self, reservation: Reservation, uses: Sequence[AudioUse]) -> list[Line]:
        lines: list[Line] = []
        for use in uses:
            price = self._meter.model_price(use.model, use.occurred_at)
            usd = price.cost_usd_for_audio(use.seconds)
            lines.append(
                Line(
                    reservation_id=reservation.id,
                    user_id=reservation.user_id,
                    step_key=use.step_key,
                    kind=LineKind.TRANSCRIPTION,
                    attribution=Attribution.PLATFORM if use.estimated else Attribution.STUDENT,
                    cause=AbsorbedCause.FAILED_ACTION if use.estimated else None,
                    purpose=Purpose.CHAT.value,
                    price_version=price.version,
                    usd=usd,
                    credits=charge_credits(usd),
                    occurred_at=use.occurred_at,
                    provider=self._meter.provider_for(use.model),
                    model_requested=use.model,
                    model_served=use.model,
                    service_tier=self._settings.inference_service_tier,
                    audio_seconds=use.seconds,
                    estimated=use.estimated,
                )
            )
        return lines

    # -------------------------------------------------------------- settlement ---

    async def settle(
        self,
        session: AsyncSession,
        subscription: Subscription,
        *,
        reservation: Reservation,
        calls: Sequence[Recorded] = (),
        vendor: Sequence[VendorUse] = (),
        at: datetime,
        dimensions: TurnDimensions | None = None,
        retain_level: str | None = None,
        resolved: Collection[uuid.UUID] = (),
        unresolved: Collection[uuid.UUID] = (),
    ) -> Settlement | None:
        """Charge an action exactly what it cost (§18.6), in one transaction.

        The lines are written, the action's row is settled from their sum, the bucket moves
        by the difference between what was held and what is now spoken for — back when the
        action cost less, out when it cost more — and the balances are mirrored. `retain_level`,
        given for a chat turn, keeps back its post-turn retention at the level it was sent at
        (§11.3).

        `resolved` and `unresolved` are the cleared calls (`open_call`) that have reported and
        those that never did, whose bound stays on the action's record. A call named in neither
        may still be in flight, or have died with an earlier attempt: it is counted until it
        reports, or until the sweep records it (`ledger.expire_exposures`).

        The Tinybird append is registered on the caller's after-commit seam, so it happens
        once the ledger row is in and never while the transaction that wrote it is still
        open: §25.2 exists to measure the cost of work, not to gate it.

        An action no longer open — released by the stranded-hold sweep, or settled by a
        delivery of this call that came first — takes the lines as late work
        (`_write_late`) and returns `None`.
        """
        lines = [
            *self.price_calls(reservation, calls),
            *self.price_vendor(reservation, vendor),
        ]
        entry = await ledger.entry_for(session, reservation.id, lock=True)
        if entry is None:
            raise LookupError(f"No action {reservation.id} to settle.")
        if entry.status is not LedgerStatus.RESERVED:
            late = await self._write_late(session, entry, lines, at, resolved, unresolved)
            self._queue_lines(session, late, reservation.action, dimensions)
            return None
        written = await ledger.write_lines(session, lines)
        retained = (
            self._holds.retention(self.model_price(at), retain_level)
            if retain_level is not None
            else Decimal(0)
        )
        settlement = await ledger.settle(
            session,
            reservation=reservation,
            retained_credits=retained,
            at=at,
        )
        if settlement is None:
            return None
        await self._conclude_exposures(session, entry, resolved, unresolved)
        movement = settlement.returned_credits - settlement.debited_credits
        await self._move(
            session,
            subscription,
            reservation.pool,
            movement,
            reservation.from_overage,
            at,
            op_id=f"settle:{reservation.id}",
        )
        self._queue_lines(
            session,
            [line for line in lines if line.step_key in written],
            reservation.action,
            dimensions,
        )
        return settlement

    async def release(
        self,
        session: AsyncSession,
        subscription: Subscription,
        *,
        reservation: Reservation,
        calls: Sequence[Recorded] = (),
        vendor: Sequence[VendorUse] = (),
        at: datetime,
        dimensions: TurnDimensions | None = None,
        unaccounted: bool = False,
        resolved: Collection[uuid.UUID] = (),
        unresolved: Collection[uuid.UUID] = (),
    ) -> Decimal:
        """Return the whole hold of an action that failed on Eulen's or the provider's side,
        or never started, and record what it had cost as Eulen's (§18.5, §20.5, §18.9).

        `calls` and `vendor` are the work the action had already done; the student's become
        `FAILED_ACTION` platform lines and those already Eulen's keep their own cause, so the
        failure's cost is in the register rather than lost from it. Idempotent: a release
        delivered twice refunds once. `resolved` and `unresolved` are as for `settle`.

        `unaccounted` says the work **never reported** — a hold swept from a process that died
        mid-action, where a call may have been billed with nothing left to price it from. The
        ledger then records the hold as the bound on what it could have cost, rather than letting
        the row assert a cost of zero (`ledger.release`).
        """
        lines = [
            _absorbed(line)
            for line in [
                *self.price_calls(reservation, calls),
                *self.price_vendor(reservation, vendor),
            ]
        ]
        entry = await ledger.entry_for(session, reservation.id, lock=True)
        if entry is None:
            raise LookupError(f"No action {reservation.id} to release.")
        if entry.status is not LedgerStatus.RESERVED:
            late = await self._write_late(session, entry, lines, at, resolved, unresolved)
            self._queue_lines(session, late, reservation.action, dimensions)
            return Decimal(0)
        written = await ledger.write_lines(session, lines)
        returned = await ledger.release(
            session, reservation=reservation, at=at, unaccounted=unaccounted
        )
        await self._conclude_exposures(session, entry, resolved, unresolved)
        # Queued whatever `returned` is. The release's name is the idempotency guard, and a
        # hold that was swept with nothing in it still has a mirror that spends have moved
        # away from the truth (§4.4) — a movement that changes nothing is what writes it
        # back.
        await self._move(
            session,
            subscription,
            reservation.pool,
            returned,
            reservation.from_overage,
            at,
            op_id=f"release:{reservation.id}",
        )
        self._queue_lines(
            session,
            [line for line in lines if line.step_key in written],
            reservation.action,
            dimensions,
        )
        return returned

    async def release_by_id(
        self,
        session: AsyncSession,
        subscription: Subscription,
        *,
        reservation_id: uuid.UUID,
        at: datetime,
    ) -> Decimal:
        """Release a hold by id, for a caller that holds only the id — a job that did not
        take it, or a request whose work could not be handed to one. Nothing had run, so
        nothing is recorded; an action already closed is left alone."""
        reservation = await ledger.reservation_for(session, reservation_id)
        if reservation is None:
            return Decimal(0)
        return await self.release(session, subscription, reservation=reservation, at=at)

    # --------------------------------------------- work landing after the action ---

    async def charge_post_turn(
        self,
        *,
        reservation_id: uuid.UUID,
        calls: Sequence[Recorded],
        at: datetime,
        dimensions: TurnDimensions | None = None,
        resolved: Collection[uuid.UUID] = (),
        unresolved: Collection[uuid.UUID] = (),
    ) -> None:
        """Charge a turn's post-turn work — the memory judge, the title, the memory
        embedding — against its retention (§11.3, §18.6).

        Student lines are charged exactly and drawn from the retention first; what it cannot
        cover is debited at once, because the work was the student's whenever it lands.
        Platform lines (a discarded structured attempt) are recorded as Eulen's. The turn's
        own row decides the action and the source it is charged to.

        **Every line is marked post-turn** (`Line.post_turn`), whatever its purpose. The
        memory judge and the title are recognisable by purpose; the memory embedding is not,
        because an upload's chunks are embedded under the same one. This is the only place
        that knows a call was made after its turn answered, so it is where the record of what
        a retention pays for comes from (§11.3, `LedgerLine.post_turn`).

        `resolved` and `unresolved` are this work's own calls cleared against the ceiling
        (`open_call`): the first have reported and are now on the ledger, the second never did,
        so what they could have cost stays on the turn's record.
        """
        if not calls and not resolved and not unresolved:
            return
        async with self._database.session() as session:
            entry = await ledger.entry_for(session, reservation_id, lock=True)
            if entry is None:
                raise LookupError(f"No turn {reservation_id} to charge post-turn work to.")
            lines = self.price_calls(ledger.reservation_of(entry), calls, post_turn=True)
            written = await self._write_late(session, entry, lines, at, resolved, unresolved)
        await self._stream_lines(written, entry.action, dimensions)

    @staticmethod
    async def _conclude_exposures(
        session: AsyncSession,
        entry: CreditLedgerEntry,
        resolved: Collection[uuid.UUID],
        unresolved: Collection[uuid.UUID],
    ) -> bool:
        """Close the calls that ended, moving what each unreported one could have cost onto the
        action's record. Returns whether a reported one still stood (`ledger.close_exposures`)."""
        if unresolved:
            taken = await session.scalars(
                delete(CallExposure)
                .where(CallExposure.id.in_(unresolved))
                .returning(CallExposure.credits)
            )
            lost = sum((Decimal(amount) for amount in taken), Decimal(0))
            if lost:
                entry.unaccounted_credits = (entry.unaccounted_credits or Decimal(0)) + lost
        return await ledger.close_exposures(session, resolved)

    async def _write_late(
        self,
        session: AsyncSession,
        entry: CreditLedgerEntry,
        lines: Sequence[Line],
        at: datetime,
        resolved: Collection[uuid.UUID] = (),
        unresolved: Collection[uuid.UUID] = (),
    ) -> list[Line]:
        """Write lines against an action in whatever state it is in, and charge them by it.

        The caller holds the action's row locked (`ledger.entry_for(lock=True)`). An open
        action takes them for its settlement to sum. A settled one is charged for its
        student lines now — against a turn's retention first, the rest debited at once,
        because the work was the student's whenever it landed. A released one failed on
        Eulen's side, so its student lines become Eulen's. Returns the lines that were new,
        for the stream; a line delivered twice is written and charged once. `resolved` and
        `unresolved` are the calls this work concludes, as for `settle`.
        """
        stood = await self._conclude_exposures(session, entry, resolved, unresolved)
        if entry.status is LedgerStatus.RELEASED:
            lines = [_absorbed(line) for line in lines]
        written = await ledger.write_lines(session, lines)
        fresh = [line for line in lines if line.step_key in written]
        if entry.status is LedgerStatus.RELEASED and entry.unaccounted_credits and not stood:
            # Work that reports in after its action was swept is in the bound the sweep recorded
            # (`release`'s `unaccounted`). What it cost comes out of that, so it is not counted
            # twice; the rest stays, because another call may still have been billed. Work whose
            # own clearance still stood was never in it.
            known = sum((line.credits for line in fresh), Decimal(0))
            entry.unaccounted_credits = max(Decimal(0), entry.unaccounted_credits - known) or None
            await session.flush()
        if entry.status is not LedgerStatus.SETTLED:
            return fresh
        student = sum(
            (line.credits for line in fresh if line.attribution is Attribution.STUDENT),
            Decimal(0),
        )
        if student <= 0:
            return fresh
        charge = await ledger.charge_retention(
            session, reservation_id=entry.reservation_id, amount=student
        )
        if charge is None:
            return fresh
        subscription = await resolve_subscription(session, entry.user_id)
        await self._move(
            session,
            subscription,
            charge.pool,
            -charge.debited_credits,
            charge.from_overage,
            at,
            op_id=f"late:{entry.reservation_id}:{steps_digest(fresh)}",
        )
        return fresh

    async def release_stranded(self, now: datetime) -> int:
        """Release every hold a dead process left open past the concurrency lease (§18.5).

        Nothing this product runs outlives the lease, so such a hold will never be closed by
        the work that opened it — and a hold nobody closes is credits a student can never
        spend again. Released in full, whatever it had recorded becoming Eulen's; work that
        reports in afterwards lands as Eulen's too (`_write_late`). Idempotent.
        """
        cutoff = now - timedelta(seconds=self._settings.metering_concurrency_lease_seconds)
        async with self._database.session() as session:
            due = await ledger.stranded(session, reserved_before=cutoff)
        released = 0
        for reservation_id in due:
            async with self._database.session() as session:
                entry = await ledger.entry_for(session, reservation_id, lock=True)
                if entry is None or entry.status is not LedgerStatus.RESERVED:
                    continue
                subscription = await resolve_subscription(session, entry.user_id)
                logger.warning(
                    "Releasing a hold its work never closed",
                    extra={
                        "reservation_id": str(reservation_id),
                        "credit_action": entry.action.value,
                        "held_credits": str(entry.held_credits),
                    },
                )
                # **`unaccounted=True`, because nobody knows what this action spent.** The work
                # died with its process, so its calls were never in a position to be recorded,
                # and the provider may still have billed for one — the same ambiguity a
                # timed-out call has, one process further away. The release records the hold as
                # an upper bound rather than asserting a cost of zero
                # (`CreditLedgerEntry.unaccounted_credits`); the student is refunded either way.
                await self.release(
                    session,
                    subscription,
                    reservation=ledger.reservation_of(entry),
                    at=now,
                    unaccounted=True,
                )
                logger.warning(
                    "Unaccounted spend carried on a swept hold",
                    extra={
                        "reservation_id": str(reservation_id),
                        "credit_action": entry.action.value,
                        "unaccounted_credits": str(entry.unaccounted_credits),
                    },
                )
                released += 1
        # A call a dead process left running against a turn that had already settled has no
        # hold for the loop above to find. Its bound is kept on the turn's record instead.
        async with self._database.session() as session:
            await ledger.expire_exposures(session, opened_before=cutoff)
        return released

    async def close_retentions(self, now: datetime) -> int:
        """Return what post-turn work did not use, for every retention that has aged out
        (`auxiliary_retention_seconds`). The scheduled sweep; idempotent."""
        cutoff = now - timedelta(seconds=self._settings.auxiliary_retention_seconds)
        async with self._database.session() as session:
            due = await ledger.retentions_due(session, settled_before=cutoff)
        closed = 0
        for reservation_id in due:
            async with self._database.session() as session:
                entry = await ledger.entry_for(session, reservation_id, lock=True)
                if entry is None:  # pragma: no cover — found by the query above
                    continue
                subscription = await resolve_subscription(session, entry.user_id)
                remainder = await ledger.close_retention(
                    session, reservation_id=reservation_id, at=now
                )
                if remainder is None:
                    continue
                await self._move(
                    session,
                    subscription,
                    remainder.pool,
                    remainder.charged_credits,
                    remainder.from_overage,
                    now,
                    op_id=f"close:{reservation_id}",
                )
                closed += 1
        return closed

    async def record_use(
        self,
        *,
        reservation_id: uuid.UUID,
        vendor: VendorUse | None = None,
        call: ModelCall | None = None,
        resolved: Collection[uuid.UUID] = (),
    ) -> None:
        """Charge one call made on an action's behalf by code that holds only its id.

        A retrieval rung — an OpenAlex search, a web search, a book-library page query —
        runs inside a student's turn or Deep Research run but holds only the action's id, so
        it reports what it spent here, written at once so the settlement cannot miss it. How
        it is charged follows the action's state: an open action is charged for it when it
        settles; a settled one is charged now, against a turn's retention first; a released
        one failed on Eulen's side, so the call is Eulen's (§18.9). `resolved` is the clearance
        this call was given (`open_vendor_call`), closed with the cost that replaces it.
        """
        if (vendor is None) == (call is None):
            raise ValueError("Record one use: a vendor call or a model call.")
        await self._record(
            reservation_id,
            calls=() if call is None else (Recorded(call=call),),
            vendor=() if vendor is None else (vendor,),
            resolved=resolved,
        )

    async def record_calls(
        self,
        reservation_id: uuid.UUID,
        calls: Sequence[Recorded],
        *,
        resolved: Collection[uuid.UUID] = (),
    ) -> None:
        """Write the cost of model calls an action has made, as they complete.

        **Write-ahead, for an action whose process can be interrupted.** Deep Research and
        Council run for minutes on a worker that can be stopped at any call; if their cost lived
        only in the process, an interruption would lose it from the ledger while the provider
        still billed it. Each line is keyed by its call's `step_key`, so a call recorded twice —
        here and again by the settlement that closes the action — is one line. How a line is
        charged follows the action's state exactly as `record_use`'s do.

        `resolved` names the calls now on the ledger, closed in the same transaction that wrote
        them (§32.108), so the two records never disagree about a cost that exists.
        """
        if calls or resolved:
            await self._record(reservation_id, calls=calls, resolved=resolved)

    async def record_work(
        self,
        reservation_id: uuid.UUID,
        *,
        calls: Sequence[Recorded] = (),
        vendor: Sequence[VendorUse] = (),
        audio: Sequence[AudioUse] = (),
        at: datetime,
    ) -> None:
        """Write what one attempt at an action bought, the moment it bought it.

        **Write-ahead, as `record_calls` is, for an action a later attempt may run again.** A
        purchase is named by its `step_key`, and one that meets its own name was bought again
        because the earlier attempt's result was lost. The student needed it once and is charged
        for it once; the second is Eulen's, at what it cost. So this is called once for each
        purchase, never again for one already written.
        """
        await self._record(
            reservation_id, calls=calls, vendor=vendor, audio=audio, at=at, bought_again=True
        )

    async def _record(
        self,
        reservation_id: uuid.UUID,
        *,
        calls: Sequence[Recorded] = (),
        vendor: Sequence[VendorUse] = (),
        audio: Sequence[AudioUse] = (),
        resolved: Collection[uuid.UUID] = (),
        at: datetime | None = None,
        bought_again: bool = False,
    ) -> None:
        """Write work against an action's row, charged by its state, and stream what was new.

        A line whose name is already on the action is the same work delivered twice and changes
        nothing, unless `bought_again` says that it is a purchase of its own (`record_work`).
        """
        written: list[Line] = []
        async with self._database.session() as session:
            entry = await ledger.entry_for(session, reservation_id, lock=True)
            if entry is None:
                raise LookupError(f"No action {reservation_id} to charge work to.")
            reservation = ledger.reservation_of(entry)
            lines = [
                *self.price_calls(reservation, calls),
                *self.price_vendor(reservation, vendor),
                *self.price_audio(reservation, audio),
            ]
            if not lines:
                await ledger.close_exposures(session, resolved)
            else:
                at = at or lines[0].occurred_at
                written = await self._write_late(session, entry, lines, at, resolved)
                if bought_again:
                    new = {line.step_key for line in written}
                    again = [
                        replace(_absorbed(line), step_key=uuid.uuid4().hex)
                        for line in lines
                        if line.step_key not in new
                    ]
                    written += await self._write_late(session, entry, again, at)
        await self._stream_lines(written, entry.action, None)

    async def student_spend(self, session: AsyncSession, reservation_id: uuid.UUID) -> Decimal:
        """What an open action's student lines have cost so far (`ledger.student_credits`)."""
        return await ledger.student_credits(session, reservation_id)

    # ------------------------------------------------------------ absorbed work ---

    async def absorbed_remaining(
        self, session: AsyncSession, subscription: Subscription, now: datetime
    ) -> Decimal:
        """How much more company-side failure Eulen will absorb for this student in the
        trailing 5 days (§18.9, `absorbed_budget_fraction`)."""
        budget = absorbed_budget_credits(self._settings, effective_tier(subscription))
        spent = await ledger.absorbed_since(
            session, subscription.user_id, since=now - ABSORBED_WINDOW
        )
        return budget - spent

    # --------------------------------------------------------- platform streams ---

    async def record_platform_call(
        self,
        *,
        purpose: CallPurpose,
        call: ModelCall,
        at: datetime,
        activity: Activity = Activity.PRODUCT,
    ) -> None:
        """Record platform-borne model or compute work (§18.9 Groups A/C, §32.72).

        A weekly recap's phrasing, a book-library embedding, an evaluation run: real cost
        Aimware bears, priced exactly like a student's call and streamed with no student, so
        §18.9's register sums it. It never touches a bucket or a ledger row, because there is
        nobody to charge.
        """
        priced = self._meter.price_call(
            model_requested=call.model_requested,
            model_served=call.model_served,
            at=call.occurred_at,
            input_tokens=call.input_tokens,
            cached_input_tokens=call.cached_input_tokens,
            output_tokens=call.output_tokens,
        )
        await self._publish(
            CostEvent(
                occurred_at=at,
                purpose=purpose.value,
                activity=activity,
                measure=TokenMeasure(
                    input_tokens=call.input_tokens,
                    cached_input_tokens=call.cached_input_tokens,
                    output_tokens=call.output_tokens,
                ),
                real_cost_usd=priced.usd,
                reasoning_level=call.reasoning_level,
                provider=self._meter.provider_for(call.model_requested),
                model=priced.model_served,
                price_version=priced.price_version,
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
    ) -> None:
        """Record a vendor call no student caused (§18.9 Groups C, D, F).

        A textbook's OCR pages, an evaluation run's searches: streamed with no student. The
        catalogued rate prices it where one exists; `reported_cost_usd` — a vendor's own
        figure for the call, Exa's `costDollars.total` — wins over it, because the vendor's
        own number is the invoice. A vendor with neither is recorded with its units and no
        cost, so the register reads "unpriced" rather than "$0.00".
        """
        if units <= 0:
            return
        cost: Decimal | None = reported_cost_usd
        version: str | None = None
        if cost is None:
            try:
                priced = self._meter.price_vendor(vendor, units, at)
            except UnpricedError:
                priced = None
            if priced is not None:
                cost, version = priced.usd, priced.price_version
        await self._publish(
            CostEvent(
                occurred_at=at,
                purpose=purpose.value,
                activity=activity,
                measure=VendorMeasure(vendor=vendor, units=units),
                real_cost_usd=cost,
                price_version=version,
            )
        )

    # ---------------------------------------------------------------- internals ---

    async def _move(
        self,
        session: AsyncSession,
        subscription: Subscription,
        pool: Pool,
        amount: Decimal,
        from_overage: bool,
        at: datetime,
        *,
        op_id: str,
    ) -> None:
        """Record a signed movement on the action's source; land it after this commit.

        `op_id` is the operation's business-stable name — `settle:{reservation}`,
        `release:{reservation}`, `close:{reservation}`, `late:{reservation}:{steps}` — and
        is what makes the effect replay-safe: a redelivery reaches the same row and
        no-ops. Never a fresh id.

        `subscription`'s capacities travel with the row. The action was admitted against
        them, so its return has to be applied against them: read anew after a plan change,
        a return would be clamped to a smaller bucket and the action would end up costing
        more than it did.

        **Zero is a real amount, and it is queued like any other.** A hold released with
        nothing in it, or a retention closed at zero, still moves the mirror back to what
        the live balances actually say (§4.4) — spends between two effects are never
        mirrored inline, so the durable row is otherwise left higher than the truth, which
        is the one direction a cold-key seed must never take.
        """
        await self._movements.queue(
            session,
            op_id=op_id,
            user_id=subscription.user_id,
            pool=pool,
            amount=amount,
            from_overage=from_overage,
            at=at,
            capacities=self._capacities(subscription, pool),
        )

    def _queue_lines(
        self,
        session: AsyncSession,
        lines: Sequence[Line],
        action: Action,
        dimensions: TurnDimensions | None,
    ) -> None:
        """Stream these lines once the caller's transaction commits (§25.2).

        **Not before it, and that is the whole point.** `settle` and `release` run inside
        the caller's session — the agent's checkpoint, a Deep Research run's close — and
        an append awaited here would put a `INGEST_TIMEOUT`-long POST inside a transaction
        that is still holding the ledger row, the reservation and every bucket row it
        touched. It would also make the append a *cause* of the ledger's failure, which
        §25.2 says it can never be: the stream measures the cost of work, it does not
        gate it. Registering on the after-commit seam is the same route
        `eulen.accounts.movements` takes for the mirror write, and the one
        `charge_post_turn` already takes simply by streaming outside its own block.

        Nothing is registered when there is nothing to stream, and a rollback registers
        nothing at all — the events are removed together with the lines that justify them.
        """
        if not lines:
            return
        queue_after_commit(session, partial(self._stream_lines, lines, action, dimensions))

    async def _stream_lines(
        self, lines: Sequence[Line], action: Action, dimensions: TurnDimensions | None
    ) -> None:
        dims = dimensions if dimensions is not None else TurnDimensions()
        events = [
            CostEvent(
                occurred_at=line.occurred_at,
                purpose=line.purpose,
                measure=_measure(line),
                real_cost_usd=line.usd,
                user_id=str(line.user_id),
                reservation_id=str(line.reservation_id),
                action=action.value,
                thread_depth=dims.thread_depth,
                language=dims.language,
                passage_count=dims.passage_count,
                turn_reasoning_level=dims.reasoning_level,
                reasoning_level=line.reasoning_level,
                provider=line.provider,
                model=line.model_served,
                price_version=line.price_version,
                attribution=line.attribution.value,
                cause=None if line.cause is None else line.cause.value,
                estimated=line.estimated,
                post_turn=line.post_turn,
            )
            for line in lines
        ]
        if events:
            await self._publish(*events)

    async def _publish(self, *events: CostEvent) -> None:
        """Count every priced event against its account's spend fuse, then stream it.

        The one place every line the ledger writes and every call nobody caused passes
        through, which is why the fuse is fed here and nowhere else (`eulen.accounts.fuse`).
        """
        for event in events:
            if event.real_cost_usd is None:
                continue
            # A vendor call counts against its vendor; a model call against the provider
            # that billed it, which every model event names (`price_calls`, `price_audio`,
            # `record_platform_call`).
            if isinstance(event.measure, VendorMeasure):
                account = self.spend_account(event.measure.vendor)
            elif event.provider is not None:
                account = event.provider
            else:  # pragma: no cover — every model event is built with its provider
                raise ValueError("A priced model event names the provider that billed it.")
            await self._fuse.spend(account, event.real_cost_usd, event.occurred_at)
        await self._stream.record(*events)


def steps_digest(lines: Sequence[Line]) -> str:
    """A stable short name for one delivery of late work, from its lines' step keys.

    Late work has no caller-supplied operation name the way a purchase or a refund does —
    what identifies it is *which calls* it was. Those already have identities: a ledger
    line is unique on (`reservation_id`, `step_key`) and a redelivery of the same work
    carries the same keys, so hashing the sorted set of the new ones names the fact rather
    than the attempt. The same work replayed derives the same name and reaches the same
    movement; work that genuinely is new derives a different one and is charged on its own.
    """
    joined = "\n".join(sorted(line.step_key for line in lines))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:12]


def _absorbed(line: Line) -> Line:
    """`line` as Eulen's cost (§18.9); one that already is keeps its own cause."""
    if line.attribution is Attribution.PLATFORM:
        return line
    return replace(line, attribution=Attribution.PLATFORM, cause=AbsorbedCause.FAILED_ACTION)


def _measure(line: Line) -> Measure:
    """The stream's measure for one ledger line — the shape its kind bills in."""
    match line.kind:
        case LineKind.VENDOR_CALL:
            if line.vendor is None or line.units is None:  # pragma: no cover — built together
                raise ValueError("A vendor line names its vendor and units.")
            return VendorMeasure(vendor=Vendor(line.vendor), units=line.units)
        case LineKind.TRANSCRIPTION:
            return AudioMeasure(seconds=line.audio_seconds or 0)
        case LineKind.MODEL_CALL:
            return TokenMeasure(
                input_tokens=line.input_tokens or 0,
                cached_input_tokens=line.cached_input_tokens or 0,
                output_tokens=line.output_tokens or 0,
            )


def refusal_error(admission: Admission) -> errors.ApiError:
    """Turn a refusal into the typed, honest response §18.8 and §26.3 require.

    One function, so the refusals cannot drift into looking alike at a call site. **A tier
    gate, a usage block and a concurrency limit are different facts with different
    remedies** — upgrading, waiting or buying overage, and letting a running action finish —
    and a client has to be able to offer the right next step.
    """
    if admission.refusal is Refusal.NOT_ENTITLED:
        return errors.not_entitled()
    if admission.refusal is Refusal.TOO_MANY_ACTIONS:
        return errors.too_many_actions()
    needed = None if admission.held_credits is None else str(admission.held_credits)
    if admission.refusal is Refusal.COST_CEILING:
        return errors.cost_ceiling_reached(
            reset_at=admission.reset_at,
            overage_available=admission.overage_available,
            needed_credits=needed,
        )
    if admission.refusal is Refusal.FREE_ALLOWANCE_EXHAUSTED:
        return errors.free_allowance_exhausted()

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
            needed_credits=needed,
        )
    return errors.window_exhausted(
        pool=pool.value,
        binding_window=window.value,
        reset_at=admission.reset_at,
        overage_available=admission.overage_available,
        remaining_5h=str(budget.remaining_5h),
        remaining_5d=str(budget.remaining_5d),
        needed_credits=needed,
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


__all__ = [
    "Admission",
    "AudioUse",
    "Budget",
    "CallClearance",
    "CreditService",
    "Recorded",
    "Refusal",
    "Usage",
    "VendorUse",
    "refusal_error",
]
