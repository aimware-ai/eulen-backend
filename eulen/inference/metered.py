"""The metered path: reserve, admit, call, settle — or release (§18.5, §18.6, §9.4,
§20).

**Nothing calls the provider except through here**, which is the whole point of the
module. §0.3 of the implementation plan makes metering precede inference so that no model
call is ever made on an unmetered path, and a composition every caller assembles by hand
is a composition somebody eventually assembles with a step missing. The steps, in order:

1. **Reserve before any expensive work** (§18.5). The tier gate and the token buckets
   answer first, and a refusal is the typed, honest response §18.8 requires rather than a
   generic error.
2. **Pass through admission** (§20.2). Every request, auxiliary calls included. A request
   that has to wait emits §20.3's `queued` event and no number.
3. **Call the provider**, recording each call's `purpose` and token counts.
4. **Settle against real `usage`** (§18.6), or **release** (§18.5, §20.5).

**Every auxiliary call is attributed to the turn that triggered it** (§9.4 rule 2, §18.6,
§18.9). A `Turn` accumulates every call made under one reservation — the generation, the
router, the memory-lifecycle judge, compaction, the title — and settles them as one
metered action. That is what makes `w_aux` a measurement rather than an assumption
(§32.68), and it is why `complete` and `stream` take a `purpose` on the request rather
than opening a second reservation.

**A failed or cancelled turn never leaves a student charged** (§18.5, §20.5, §29.2). The
release is in a `finally`-shaped path around the whole turn, so it covers a provider
failure, a validation error, a cancelled client and an exception nobody predicted alike.
§29.2 lists that as a test that is not optional.

**No database transaction is open across a provider call.** Reserve and settle each take
their own short session; the model call happens between them with no connection held. A
turn that held a Postgres transaction for the length of a High-reasoning generation would
take a connection out of the pool for the duration of every turn, which is how a
connection pool becomes the concurrency limit instead of §20.2's semaphore.

**Platform-borne calls never touch a bucket** (§18.9). A structured-output retry whose
output was discarded reaches the Tinybird stream with its `purpose` and no student — the
founder attribution rule works in both directions, and inventing a student to charge for
Eulen's own retry would break it as surely as classifying a student's memory work as
platform cost.

**Some calls a turn makes deliberately are platform cost too**, which is what
`Attribution` expresses. §18.9's Group B lists the citation-enforcement corrective
regeneration (§10.12) among the work "a student caused that must not be charged to them":
it occurs on the request path and it does not *fulfil* the request — it corrects Eulen's
own error. Such a call still passes §20.2's admission, because every inference request
does, and still reaches §25.2's per-call stream, because that is what makes the register
summable; what it does not do is enter the settlement the student's reservation is
measured against.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel

from eulen.accounts.credits import CreditService, refusal_error
from eulen.accounts.entitlements import QueuePriority, entitlements_for
from eulen.accounts.ledger import ModelCall, Purpose, Reservation, TurnDimensions
from eulen.accounts.metering import ACTION_POOL, Action
from eulen.accounts.subscriptions import Subscription
from eulen.data.engine import Database
from eulen.inference.admission import AdmissionController, QueuedCallback
from eulen.inference.client import (
    Completion,
    InferenceClient,
    InferenceRequest,
    ProviderError,
    StreamEvent,
    Usage,
    UsageReported,
)
from eulen.inference.structured import StructuredOutput, StructuredResult

logger = logging.getLogger(__name__)


class Attribution(StrEnum):
    """Who a call inside a turn is charged to (§18.9).

    Two members and no default at the type level — every call site names one, because the
    question "is this the student's or ours" has no answer that is safe to guess. The
    *parameter* defaults to `STUDENT`, which is the founder attribution rule's own default:
    work serving a user's request belongs to that user's buckets unless it is one of
    Group B's named exceptions.
    """

    STUDENT = "student"
    """Work that fulfils the request. Settles against the turn's reservation (§18.6)."""

    PLATFORM = "platform"
    """Work the student caused that must not be charged to them (§18.9 Group B).

    Reaches Tinybird with its `purpose` and no student, and moves no bucket. The named
    cases are the citation-enforcement regeneration (§10.12), structured-output retries
    (§9.6), and the tokens a failed generation still spent (§20.5).
    """


class Turn:
    """One reservation's model calls, settled together (§18.6, §9.4).

    Not constructed directly — `MeteredInference.turn` opens one against an admitted
    reservation, and closing that block is what settles or releases it. A `Turn` that
    could be built on its own would be a reservation nobody is obliged to close.
    """

    def __init__(
        self,
        *,
        client: InferenceClient,
        structured: StructuredOutput,
        admission: AdmissionController,
        subscription: Subscription,
        reservation: Reservation,
    ) -> None:
        self._client = client
        self._structured = structured
        self._admission = admission
        self._subscription = subscription
        self._reservation = reservation
        self._calls: list[ModelCall] = []
        self._platform: list[tuple[Purpose, ModelCall]] = []
        self.dimensions = TurnDimensions()
        """How this turn's cost rows are labelled in §25.2's stream (§25.3).

        Plain and mutable, unlike everything else on this object, because the caller does
        not know all of it when the turn opens: a turn's depth and language are known at
        `prepare`, but its passage count is only known once retrieval has run *inside* the
        reservation. Defaulted to an empty set of dimensions so a caller that sets nothing
        records nulls rather than failing -- an unlabelled row is a gap in an analysis, a
        refused one is a lost turn.
        """

    @property
    def reservation(self) -> Reservation:
        """The held reservation every call under this turn is attributed to (§18.6)."""
        return self._reservation

    @property
    def calls(self) -> tuple[ModelCall, ...]:
        """Every call made under this reservation, in the order they were made.

        What settlement sums. A turn that made a router call, a generation and a title
        produces three entries here, one `credit_ledger` row, and three Tinybird rows —
        which is exactly §25.2's "per student" versus "per purpose" split.
        """
        return tuple(self._calls)

    @property
    def platform_calls(self) -> tuple[tuple[Purpose, ModelCall], ...]:
        """Calls this turn caused that the student is not charged for (§18.9 Group B)."""
        return tuple(self._platform)

    @property
    def performed(self) -> bool:
        """Whether any work has been recorded against the student yet (§18.5)."""
        return bool(self._calls)

    def record_interrupted(
        self, purpose: Purpose, *, input_tokens: int, output_tokens: int
    ) -> None:
        """File the work a stream performed before a student stopped or steered it (§18.5).

        **A stream cut short never reports its own usage** — the provider's `usage` block
        is the last chunk, and closing the connection early is what an interruption is. The
        work was nonetheless performed: the prompt was read and every token the student saw
        was generated. §18.5 releases a cancelled reservation *minus work actually
        performed*, so the caller supplies that work as measured locally — the assembler's
        own estimate of the prompt (§8.7, which rounds up) and the tokens actually
        received — and settlement then treats it exactly as a reported call, including
        §18.6's cap at the action's weight, so an estimate can never charge beyond it.

        Filed as uncached input: which part of the prompt the provider read from its cache
        is only ever known from the usage block this stream never sent.
        """
        self._calls.append(
            ModelCall(purpose=purpose, input_tokens=input_tokens, output_tokens=output_tokens)
        )

    async def complete(
        self,
        request: InferenceRequest,
        *,
        on_queued: QueuedCallback | None = None,
        attribution: Attribution = Attribution.STUDENT,
    ) -> Completion:
        """One non-streamed call, admitted, recorded and attributed (§18.6, §18.9).

        `attribution` defaults to the founder rule's own default — work serving a request
        belongs to the student — and is set to `PLATFORM` only for §18.9 Group B's named
        cases. The parameter exists rather than a second method because everything else
        about the call is identical: same admission, same breaker, same stream. Only the
        ledger it lands in differs.
        """
        priority = entitlements_for(self._subscription).queue_priority
        async with self._admission.admit(priority, on_queued=on_queued):
            try:
                completion = await self._client.complete(request)
            except ProviderError:
                await self._admission.record_failure()
                raise
            await self._admission.record_success()
        self._record(request.purpose, completion.usage, attribution)
        return completion

    async def stream(
        self,
        request: InferenceRequest,
        *,
        on_queued: QueuedCallback | None = None,
        attribution: Attribution = Attribution.STUDENT,
    ) -> AsyncIterator[StreamEvent]:
        """One streamed call, admitted and recorded as its usage arrives.

        The lease is held for the whole stream, which is what makes §20.2's semaphore a
        bound on *concurrent generations* rather than on concurrent request starts. A
        consumer that abandons the iterator releases it through the generator's own
        unwinding, so a disconnected client returns its slot rather than holding it until
        the lease lapses.
        """
        priority = entitlements_for(self._subscription).queue_priority
        async with self._admission.admit(priority, on_queued=on_queued):
            try:
                async for event in self._client.stream(request):
                    if isinstance(event, UsageReported):
                        self._record(request.purpose, event.usage, attribution)
                    yield event
            except ProviderError:
                await self._admission.record_failure()
                raise
            await self._admission.record_success()

    async def parse[T: BaseModel](
        self,
        request: InferenceRequest,
        response_model: type[T],
        *,
        on_queued: QueuedCallback | None = None,
    ) -> StructuredResult[T]:
        """One structured call (§9.6), with its discarded attempts kept off the student.

        The accepted call is attributed to this turn; anything thrown away on the way to
        it is held as platform cost and streamed to Tinybird when the turn settles
        (§18.9 Group B).
        """
        priority = entitlements_for(self._subscription).queue_priority
        async with self._admission.admit(priority, on_queued=on_queued):
            try:
                result = await self._structured.parse(request, response_model)
            except ProviderError:
                await self._admission.record_failure()
                raise
            await self._admission.record_success()

        self._record(request.purpose, result.usage)
        for discarded in result.discarded:
            self._platform.append((request.purpose, discarded.as_model_call(request.purpose)))
        return result

    def _record(
        self, purpose: Purpose, usage: Usage, attribution: Attribution = Attribution.STUDENT
    ) -> None:
        """File one call's tokens against the student or against the platform (§18.9).

        The two lists are not two views of one thing: `calls` is what settlement sums
        against the reservation, and `platform_calls` is what reaches Tinybird with no
        student attached. A call in the wrong list is either a student charged for Eulen's
        error or a cost the register cannot see.
        """
        call = usage.as_model_call(purpose)
        if attribution is Attribution.PLATFORM:
            self._platform.append((purpose, call))
            return
        self._calls.append(call)


class PlatformWork:
    """Model calls with no triggering turn, recorded against no student (§18.9 Group A).

    Deliberately smaller than `Turn`: no `parse`, no `stream`, and no `Attribution`. A
    Group A call has one attribution and it is not a choice, so offering the parameter
    would offer a way to get it wrong; and the two calls §18.9 names — a recap's phrasing
    and a readiness probe — are both single, short, non-streamed completions.
    """

    def __init__(self, *, client: InferenceClient, admission: AdmissionController) -> None:
        self._client = client
        self._admission = admission
        self._calls: list[tuple[Purpose, ModelCall]] = []

    @property
    def calls(self) -> tuple[tuple[Purpose, ModelCall], ...]:
        """Every call made, for the platform-cost stream. Never settled against a bucket."""
        return tuple(self._calls)

    async def complete(self, request: InferenceRequest) -> Completion:
        """One admitted, recorded platform call."""
        async with self._admission.admit(QueuePriority.STANDARD):
            try:
                completion = await self._client.complete(request)
            except ProviderError:
                await self._admission.record_failure()
                raise
            await self._admission.record_success()
        self._calls.append((request.purpose, completion.usage.as_model_call(request.purpose)))
        return completion


class MeteredInference:
    """§18's metering and §20's admission, composed around the provider client.

    One instance per process, built beside the other runtime collaborators. It owns no
    per-request state; a `Turn` does, and a `Turn` lives exactly as long as the block
    that opened it.
    """

    def __init__(
        self,
        *,
        database: Database,
        metering: CreditService,
        admission: AdmissionController,
        client: InferenceClient,
        structured: StructuredOutput,
    ) -> None:
        self._database = database
        self._credits = metering
        self._admission = admission
        self._client = client
        self._structured = structured

    @property
    def client(self) -> InferenceClient:
        """The provider client, for readiness registration and capability checks."""
        return self._client

    @property
    def credits(self) -> CreditService:
        """§18's metering, for a caller assembling a second metered path over the same
        buckets — the only one today is the suite, pointing this layer at a recorded
        provider without rebuilding the service that holds a student's balance."""
        return self._credits

    @property
    def admission(self) -> AdmissionController:
        """§20.2's admission layer, shared for the same reason: the provider bound belongs
        to the provider, so a second path over the same deployment contends in the same
        semaphore rather than doubling it."""
        return self._admission

    @property
    def structured(self) -> StructuredOutput:
        """§9.6's structured-output stack, for a caller that opens its own `Turn` rather
        than one of `turn`/`attributed`'s reservation-managed blocks — Deep Research's
        own run (Phase 10), which settles against work actually performed on
        cancellation rather than the all-or-nothing shape those two provide (§12.3)."""
        return self._structured

    @asynccontextmanager
    async def turn(
        self,
        subscription: Subscription,
        *,
        action: Action,
        at: datetime | None = None,
    ) -> AsyncIterator[Turn]:
        """Reserve, run, and settle one metered action (§18.5, §18.6).

        Refuses before the block is entered — an unentitled or blocked student never
        reaches a provider call, and the refusal they get is the specific one §18.8
        requires rather than a generic failure.

        On any exception, including cancellation, the reservation is released and the
        student is charged for nothing. On a clean exit it settles against the real
        `usage` of every call made inside, and §18.6's asymmetry applies: an overrun is
        absorbed rather than charged back.
        """
        moment = at if at is not None else datetime.now(UTC)
        async with self._database.session() as session:
            admission = await self._credits.reserve(
                session, subscription, action=action, now=moment
            )
        if admission.reservation is None:
            raise refusal_error(admission)
        async with self.adopt(subscription, admission.reservation) as turn:
            yield turn

    @asynccontextmanager
    async def adopt(
        self, subscription: Subscription, reservation: Reservation
    ) -> AsyncIterator[Turn]:
        """Run and settle work against a reservation taken earlier (§18.5, §7.9).

        The reservation and the work are not always in one place. A chat turn is reserved
        in the request that starts it — so a student whose window cannot hold it is told
        so, typed, before anything is written — and run on the interactive worker, which
        reads the reservation back and adopts it here. `turn` is this plus the reservation,
        so both paths settle and release through the one block.

        On any exception, including cancellation, the reservation is released and the
        student is charged for nothing. On a clean exit it settles against every call made
        inside — which, for a turn the student stopped or steered, includes the
        interrupted stream's performed work (`Turn.record_interrupted`); a turn stopped
        before any work was done has no call to settle and is released instead.
        """
        turn = Turn(
            client=self._client,
            structured=self._structured,
            admission=self._admission,
            subscription=subscription,
            reservation=reservation,
        )
        try:
            yield turn
        except BaseException:
            # `BaseException` rather than `Exception`, deliberately: a cancelled turn — a
            # worker shutting down mid-generation — is exactly the case §18.5 means by "a
            # cancelled or failed generation releases its reservation".
            await self._release(subscription, turn)
            raise
        if turn.performed:
            await self._settle(subscription, turn)
        else:
            await self._release(subscription, turn)

    @asynccontextmanager
    async def attributed(
        self,
        subscription: Subscription,
        *,
        user_id: uuid.UUID,
        reservation_id: uuid.UUID,
        action: Action,
        dimensions: TurnDimensions | None = None,
    ) -> AsyncIterator[Turn]:
        """Run auxiliary calls that belong to a turn which has already settled.

        **[DECIDED — founder, 2026-08-26]** §11.3 runs the memory judge asynchronously off
        the response path and §18.3 folds auxiliary work into the triggering turn's
        weight — but that turn's reservation closed when its answer finished. So these
        calls take **no new reservation and move no bucket**: `w_aux` charged for them at
        admission, and debiting again would charge a student twice for one piece of work.
        What they do take is §20.2's admission, because *every* inference request passes
        through it, and §25.2's per-call stream, carrying the user and the reservation of
        the turn that caused them.

        The Postgres ledger row is untouched: §25.2 makes it one row per metered *action*,
        and this is not a new action. Tinybird is one row per model *call*, and this is
        one of those.
        """
        turn = Turn(
            client=self._client,
            structured=self._structured,
            admission=self._admission,
            subscription=subscription,
            reservation=Reservation(
                id=reservation_id,
                user_id=user_id,
                action=action,
                pool=ACTION_POOL[action],
                credits=Decimal(0),
                from_overage=False,
            ),
        )
        if dimensions is not None:
            turn.dimensions = dimensions
        try:
            yield turn
        finally:
            recorded_at = datetime.now(UTC)
            for call in turn.calls:
                await self._credits.record_attributed_call(
                    user_id=user_id,
                    reservation_id=reservation_id,
                    action=action,
                    purpose=call.purpose,
                    call=call,
                    at=recorded_at,
                    dimensions=turn.dimensions,
                )
            for purpose, call in turn.platform_calls:
                await self._credits.record_platform_call(purpose=purpose, call=call, at=recorded_at)

    @asynccontextmanager
    async def platform(self) -> AsyncIterator[PlatformWork]:
        """Run a model call that no student turn triggered (§18.9 Group A).

        **The one shape §18.9 Group A has and the other groups do not: no reservation, no
        subscription, no bucket, and no student to attribute to.** The weekly recap's
        phrasing call (§17.3) is the concrete case — "that call has no triggering turn, so
        it is platform cost" — and a readiness probe that touches the inference endpoint
        (§25.5) is the other.

        It cannot reuse `turn` or `attributed`, and the reason is structural rather than
        stylistic: both take a `Subscription` and a `Reservation`, and a Group A call has
        neither. Passing a synthesised one would be inventing a student, which is exactly
        what the founder attribution rule forbids in the other direction.

        **Admitted at the Standard class** (§20.2). A platform call must never displace a
        student's turn in the queue: the recap is generated on a schedule and nobody is
        waiting on it, while every request in front of it has somebody who is.
        """
        work = PlatformWork(client=self._client, admission=self._admission)
        try:
            yield work
        finally:
            recorded_at = datetime.now(UTC)
            for purpose, call in work.calls:
                await self._credits.record_platform_call(purpose=purpose, call=call, at=recorded_at)

    async def _settle(self, subscription: Subscription, turn: Turn) -> None:
        settled_at = datetime.now(UTC)
        async with self._database.session() as session:
            await self._credits.settle(
                session,
                subscription,
                reservation=turn.reservation,
                calls=turn.calls,
                at=settled_at,
                dimensions=turn.dimensions,
            )
        for purpose, call in turn.platform_calls:
            await self._credits.record_platform_call(purpose=purpose, call=call, at=settled_at)

    async def _release(self, subscription: Subscription, turn: Turn) -> None:
        """Return the reservation, minus work actually performed (§18.5).

        "Minus work actually performed" is `Decimal(0)` for a chat turn that failed:
        settlement is what converts real tokens into credits, and a turn that did not
        finish has no settled figure to keep back. A partially-completed Deep Research
        run is the case §12.3 settles against work performed, and Phase 10 passes that
        figure when it has one.
        """
        released_at = datetime.now(UTC)
        async with self._database.session() as session:
            await self._credits.release(
                session,
                subscription,
                reservation=turn.reservation,
                performed_credits=Decimal(0),
                at=released_at,
            )
        for purpose, call in turn.platform_calls:
            await self._credits.record_platform_call(purpose=purpose, call=call, at=released_at)
        logger.info(
            "Turn released after a failure; nothing was charged",
            extra={"reservation_id": str(turn.reservation.id)},
        )
