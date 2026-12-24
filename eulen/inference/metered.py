"""The metered path: hold, admit, call, charge — or release (§18.5, §18.6, §9.4, §20).

**Nothing calls the provider except through here**, which is the whole point of the
module. §0.3 of the implementation plan makes metering precede inference so that no model
call is ever made on an unmetered path, and a composition every caller assembles by hand
is a composition somebody eventually assembles with a step missing. The steps, in order:

1. **Hold before any expensive work** (§18.5). The tier gate, the concurrency limit and the
   token buckets answer first, and a refusal is the typed, honest response §18.8 requires.
2. **Pass through admission** (§20.2). Every request, auxiliary calls included. A request
   that has to wait emits §20.3's `queued` event and no number.
3. **Call the provider**, every call carrying its hard output bound (`max_tokens`) and
   recording its purpose, its tokens, the model that served it and the instant it started.
4. **Charge exactly** (§18.6) — what every call cost at the catalogued price — or
   **release** (§18.5, §20.5).

**Every call a turn causes is charged to it, at what it cost** (§9.4 rule 2, §18.6). A
`Turn` accumulates the answer, the router, compaction, and the embedding of the student's
query; the memory judge and the title run after the answer and are charged to the same
turn against its retention (`attributed`). There is no flat coefficient standing in for any
of them: a long conversation's router call costs what it costs.

**A failed turn never leaves a student charged** (§18.5, §20.5, §29.2). The release is in a
`finally`-shaped path around the whole turn, so it covers a provider failure, a validation
error, a cancelled worker and an exception nobody predicted alike — and the calls the turn
had already made are recorded as Eulen's cost (`FAILED_ACTION`), so a failure's price is in
the register rather than lost from it. A turn the *student* stopped is different: it is
charged for the work it did, because stopping was their choice (§18.5).

**Eulen pays for its own failures, within a bound** (§18.9). A call that corrects Eulen's
error — the citation-enforcing regeneration, a structured-output retry whose first answer
did not validate — is recorded as `PLATFORM`, and is only made while the student's absorbed
budget (`absorbed_budget_fraction`) can cover what it is predicted to cost. Once it cannot, the
call is skipped and the product degrades honestly instead (§10.12's uncited answer).

**Every call is cleared against the student's 31-day ceiling before it leaves** (§32.108), at
the most it can cost, whoever is going to pay for it (`Turn._clear`). A hold is a prediction
and can be wrong; this is the bound that cannot be, and it is checked call by call. The daily
ceiling on the provider's account (`eulen.accounts.fuse`) is asked in the same place, so no way
of opening a turn leaves it out.

**No database transaction is open across a provider call.** Hold and charge each take
their own short session; the model call happens between them with no connection held.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Final

from pydantic import BaseModel

from eulen.accounts.credits import CreditService, Recorded, refusal_error
from eulen.accounts.entitlements import QueuePriority, effective_tier, entitlements_for
from eulen.accounts.ledger import CallPurpose, ModelCall, Purpose, Reservation, TurnDimensions
from eulen.accounts.metering import ACTION_POOL, AbsorbedCause, Action, Attribution
from eulen.accounts.pricing.bounds import call_bound_usd, input_bound, output_bound
from eulen.accounts.pricing.units import charge_credits
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.data.engine import Database
from eulen.inference.admission import AdmissionController, Lease, QueuedCallback
from eulen.inference.client import (
    Completion,
    ContentDelta,
    CostCeilingReachedError,
    EmptyResponseError,
    FreeAllowanceSpentError,
    HoldExhaustedError,
    InferenceClient,
    InferenceError,
    InferenceRequest,
    ProviderBusyError,
    ProviderError,
    ProviderServerError,
    ProviderTimeoutError,
    ReasoningDelta,
    StreamEvent,
    Usage,
    UsageReported,
    attempt_failed,
    may_have_been_billed,
    provider_user_id,
)
from eulen.inference.reasoning import ReasoningLevels
from eulen.inference.structured import StructuredOutput, StructuredOutputError, StructuredResult
from eulen.inference.tokens import count_prompt, count_text
from eulen.inference.wire import serialise

logger = logging.getLogger(__name__)


ABANDONED_DECODE_FLOOR: Final = 10.0
"""Tokens a second below which a provider is assumed never to generate: the 5th percentile of
the 234 streamed requests in `eval/launch/load_test_256k/` (10.3). Sets how long an abandoned
call's slot is kept (`abandoned_hold`)."""


def abandoned_hold(client: InferenceClient, request: InferenceRequest, lease: Lease) -> float:
    """How much longer a call abandoned in flight could still be generating, in seconds.

    Its output cap at `ABANDONED_DECODE_FLOOR`, less the time it has already run. Conservative
    by construction: it assumes the provider kept generating after the connection closed and
    kept counting the call against its limit, which is the case that would put Eulen past it.
    """
    bound = client.output_bound(request) / ABANDONED_DECODE_FLOOR
    elapsed = (datetime.now(UTC) - lease.admitted_at).total_seconds() if lease.admitted_at else 0.0
    return float(max(bound - elapsed, 0.0))


@asynccontextmanager
async def reported(
    admission: AdmissionController,
    client: InferenceClient,
    lease: Lease,
    request: InferenceRequest,
) -> AsyncIterator[None]:
    """Report one non-streamed call's outcome to §20.5's breaker, and keep the slot of a call
    abandoned while the provider may still be generating it.

    - A `429` (`ProviderBusyError`) is the provider's backpressure, not an outage: it fails the
      call and moves nothing.
    - A timeout, or a cancellation (a Stop), abandons a request the provider may still be
      running: its slot is kept for `abandoned_hold` (`AdmissionController.retain`).
    - A structured answer that did not validate came back from a working provider: a success.
    """
    try:
        yield
    except ProviderBusyError:
        raise
    except ProviderTimeoutError:
        admission.retain(lease, abandoned_hold(client, request, lease))
        await admission.record_failure(lease)
        raise
    except ProviderError:
        await admission.record_failure(lease)
        raise
    except StructuredOutputError:
        await admission.record_success(lease)
        raise
    except asyncio.CancelledError:
        admission.retain(lease, abandoned_hold(client, request, lease))
        raise
    await admission.record_success(lease)


def _abandoned_call(
    client: InferenceClient,
    request: InferenceRequest,
    *,
    started: datetime,
    attachment_byte_budget: int,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
) -> ModelCall:
    """The line for a call abandoned while the provider may still have been generating it (§20.5,
    §25.2, §18.9).

    **One builder for both paths that can reach this outcome**, `Turn.record_abandoned` and
    `PlatformWork.complete`, because the same unknown deserves the same estimate: a student's
    timed-out call and a recap's timed-out call are the same fact about the provider's invoice,
    and two copies of the arithmetic would be two chances to disagree about it.

    Defaulting to the request's own bound, which is the honest number for a call whose output
    nobody saw — the prompt's estimate plus the full output cap, the figure the hold was sized
    from. A caller that *did* see part of the answer passes what it saw instead
    (`Turn.stream`), because overstating a known quantity would spend the affected budget on
    tokens the provider never generated.

    Flagged `estimated`, in the direction the budget is sized for: a call the provider did abort
    leaves Eulen's recorded absorbed cost slightly over rather than under, and `estimated` is
    what lets `tools.reconcile_invoice` separate an estimate from a report.
    """
    return ModelCall(
        purpose=request.purpose,
        model_requested=client.model,
        occurred_at=started,
        input_tokens=(
            input_tokens
            if input_tokens is not None
            else input_bound(_prompt_tokens(request, attachment_byte_budget=attachment_byte_budget))
        ),
        output_tokens=(
            output_tokens if output_tokens is not None else client.output_bound(request)
        ),
        estimated=True,
        reasoning_level=request.effort,
    )


@contextmanager
def _filing_retried_server_errors(file: Callable[[], None]) -> Iterator[None]:
    """Put every attempt of this call that a `5xx` ends and that is sent again on the ledger."""
    token = attempt_failed.set(file)
    try:
        yield
    finally:
        attempt_failed.reset(token)


class AbsorbedBudgetExhaustedError(InferenceError):
    """A call Eulen would pay for was not made: the student's absorbed budget cannot cover
    its bound (§18.9).

    An `InferenceError`, deliberately, because every such call is already optional and every
    caller already degrades on one: a regeneration that is not made leaves §10.12's uncited
    answer, a retry that is not made leaves a structured call without a value.
    """


class ProviderPausedError(ProviderError):
    """The inference provider's account has reached its daily spend ceiling (§18.9,
    `eulen.accounts.fuse`), so no call to it is made until the UTC day turns.

    A `ProviderError` so every caller that already fails honestly on a provider outage —
    a retryable state, the hold released, the student charged nothing — does so here too.
    Raised before admission, so it never counts toward §20.5's circuit breaker: the
    provider is healthy; Eulen has chosen not to call it.
    """

    def __init__(self) -> None:
        super().__init__(
            "The inference provider's account has reached its daily spend ceiling; no call "
            "is made until the UTC day turns."
        )


async def _require_open_account(metering: CreditService, client: InferenceClient) -> None:
    """Refuse work while the chat model's account is over its daily spend ceiling."""
    if await metering.fuse.closed(metering.model_account(client.model), datetime.now(UTC)):
        raise ProviderPausedError


def _prompt_tokens(request: InferenceRequest, *, attachment_byte_budget: int) -> int:
    """What `request`'s prompt costs, in the estimate the budget uses (§8.7).

    Messages *and* the tool declarations, because both are in the prompt: a request that
    offers tools sends a JSON Schema for each of them, and the provider counts those tokens
    on every turn that offers them. Estimating from `messages` alone understated every
    tool-bearing call by the size of its array (`eulen/inference/tokens.py::count_tools`).

    One function rather than the same expression at the hold and at the abandon path, so what
    a call is held for and what it is recorded as cannot disagree about the prompt's size.
    """
    return count_prompt(
        serialise(request.messages, attachment_byte_budget=attachment_byte_budget),
        request.tool_payloads(),
        effort=request.effort,
    )


def _estimated_input_tokens(request: InferenceRequest, metering: CreditService) -> int:
    """`_prompt_tokens` against the configured attachment budget — the hold's own figure."""
    return _prompt_tokens(
        request,
        attachment_byte_budget=metering.settings.inference_attachment_byte_budget,
    )


def call_bound(
    metering: CreditService, *, input_tokens: int, max_output_tokens: int, at: datetime
) -> Decimal:
    """The most a call can cost, in credits: its prompt's estimate inflated by the measured
    tolerance, plus its output cap inflated by the same kind of measurement
    (`eulen.accounts.pricing.bounds`). What the 31-day ceiling is checked against."""
    usd = call_bound_usd(
        metering.model_price(at),
        estimated_input_tokens=input_tokens,
        max_output_tokens=output_bound(max_output_tokens),
    )
    return charge_credits(usd)


def request_bound(
    metering: CreditService, client: InferenceClient, request: InferenceRequest, at: datetime
) -> Decimal:
    """`call_bound` for a call whose prompt already exists."""
    return call_bound(
        metering,
        input_tokens=_estimated_input_tokens(request, metering),
        max_output_tokens=client.output_bound(request),
        at=at,
    )


def predicted_cost(
    metering: CreditService,
    client: InferenceClient,
    *,
    input_tokens: int,
    purpose: Purpose,
    effort: str,
    at: datetime,
    max_output_tokens: int | None = None,
) -> Decimal:
    """What a call is predicted to cost, in credits: its prompt uncached and the held
    quantile (`HOLD_QUANTILE`) of what calls like it have written, never above what it may
    write (§32.108).

    **A hold is a prediction and a bound is a limit, and this is the prediction.** What an
    action holds decides only whether it may start, and is refunded down to what it cost;
    using a call's limit for that made an action's admission depend on an output of a size
    no call has ever produced.
    """
    cap = client.max_output_tokens(effort)
    if max_output_tokens is not None:
        cap = min(cap, max_output_tokens)
    usd = metering.model_price(at).cost_usd(
        input_tokens=input_tokens,
        output_tokens=metering.predicted_output(purpose.value, effort, cap=cap, at=at),
    )
    return charge_credits(usd)


def request_prediction(
    metering: CreditService, client: InferenceClient, request: InferenceRequest, at: datetime
) -> Decimal:
    """`predicted_cost` for a call whose prompt already exists."""
    return predicted_cost(
        metering,
        client,
        input_tokens=_estimated_input_tokens(request, metering),
        purpose=request.purpose,
        effort=request.effort,
        at=at,
        max_output_tokens=request.max_output_tokens,
    )


@dataclass(frozen=True, slots=True)
class _Exposure:
    """A call cleared against the ceiling that has not yet reported (§32.108)."""

    identifier: uuid.UUID
    bound: Decimal
    request: InferenceRequest | None = None
    """The call it clears, where this object makes it. Calls of one purpose can be in flight
    together and report in any order, so a report closes the exposure of its own request."""


class Turn:
    """One held action's calls, charged together (§18.6, §9.4).

    `MeteredInference.turn` and `adopt` open one around a block, and closing the block is what
    charges or releases it. Deep Research, Council and agent tasks build one over a hold they
    close themselves.
    """

    def __init__(
        self,
        *,
        client: InferenceClient,
        structured: StructuredOutput,
        admission: AdmissionController,
        metering: CreditService,
        database: Database,
        subscription: Subscription,
        reservation: Reservation,
    ) -> None:
        self._client = client
        self._structured = structured
        self._admission = admission
        self._credits = metering
        self._database = database
        self._subscription = subscription
        self._end_user = provider_user_id(subscription.user_id)
        self._reservation = reservation
        self._recorded: list[Recorded] = []
        self._usage_reported: set[Purpose] = set()
        """Purposes whose streamed call has already filed the provider's own usage.

        A stream's `usage` block is its last chunk, and the pump behind `_racing_batches`
        reads ahead of the turn, so it can pull `UsageReported` while the turn is being
        stopped. That call is then filed at the provider's own count, and
        `record_interrupted` must not file an estimate for the same tokens on top. Cleared
        as each stream of that purpose begins, so what it answers is whether *this* stream
        reported — not whether an earlier one did."""
        self._stepped = False
        self._protected = Decimal(0)
        self._leaving = Decimal(0)
        self._steps = 0
        self._step_scope = uuid.uuid4().hex
        """With `_steps`, the identity of the next stepped call's hold.

        A step's top-up is `top:{reservation}:call:{scope}:{n}`, named by position because a
        call's own `step_key` is minted from the provider's answer and the hold is taken before
        the call is made. **The scope is this object's own**, because a resumed action counts
        its steps from one again: named by position alone, its n-th step met the movement the
        n-th step of the attempt before it had landed, and extended nothing for work nobody had
        held for. What that attempt did hold is in the reservation a resumed action reads back,
        and what it spent is `carried` (`enable_write_ahead`), so nothing is held twice."""
        self._holding = asyncio.Lock()
        self._in_flight: dict[str, Decimal] = {}
        """What each stepped call now running was held at, by step.

        An action may run steps side by side (Deep Research's tasks). A call in flight has cost
        nothing yet, so without this two calls would each be told that the same credits were
        free. Read and extended under `_holding`: a top-up is awaited, and two taken at once
        would be sized from one balance."""
        self._writing = asyncio.Lock()
        """One ledger write at a time, so a call recorded while a write is under way is left for
        the next one rather than counted as written by it."""
        self._write_ahead = False
        self._persisted = 0
        self._carried = Decimal(0)
        self._unresolved: dict[CallPurpose, list[_Exposure]] = {}
        """The calls that have left and not reported, by purpose, oldest first (§32.108)."""
        self._resolved: list[uuid.UUID] = []
        """Exposures whose calls have reported; closed by the next write of their cost."""
        self.dimensions = TurnDimensions()
        """How this turn's cost rows are labelled in §25.2's stream (§25.3). Mutable,
        because a turn's passage count is only known once retrieval has run inside it."""

        self.admitted_at: datetime | None = None
        """When §20.2 last admitted a call of this turn to the provider, or `None` (§25.3).

        Mutable, and overwritten by each call, because the figure the turn records is the
        *generation*'s wait rather than the router's — a classification admitted in
        milliseconds would otherwise be the queue reading for a turn that waited a minute for
        its answer. `None` until something is admitted, which is the honest value for a turn
        that failed before it reached the provider at all."""

    # ------------------------------------------------------------------ state ---

    @property
    def reservation(self) -> Reservation:
        """The hold every call under this turn is charged against (§18.6)."""
        return self._reservation

    @property
    def recorded(self) -> tuple[Recorded, ...]:
        """Every call made under this hold, with who pays for it, in order."""
        return tuple(self._recorded)

    @property
    def calls(self) -> tuple[ModelCall, ...]:
        """The student's calls — what the charge sums."""
        return tuple(r.call for r in self._recorded if r.attribution is Attribution.STUDENT)

    @property
    def levels(self) -> ReasoningLevels:
        """The reasoning levels this turn's calls may be sent at (`InferenceClient.levels`)."""
        return self._client.levels

    @property
    def performed(self) -> bool:
        """Whether any of the student's work has been recorded yet (§18.5)."""
        return any(r.attribution is Attribution.STUDENT for r in self._recorded)

    def spent_credits(self) -> Decimal:
        """What the student's calls so far have cost, at catalogued prices — those this
        object made, and those an earlier one made under the same hold (`enable_write_ahead`)."""
        student = [r for r in self._recorded if r.attribution is Attribution.STUDENT]
        return self._carried + sum(
            (line.credits for line in self._credits.price_calls(self._reservation, student)),
            Decimal(0),
        )

    @property
    def unresolved(self) -> tuple[uuid.UUID, ...]:
        """The calls that left and never reported: the cost nobody can see (§32.108)."""
        return tuple(
            exposure.identifier for waiting in self._unresolved.values() for exposure in waiting
        )

    @property
    def resolved(self) -> tuple[uuid.UUID, ...]:
        """The cleared calls that have reported, not yet closed."""
        return tuple(self._resolved)

    def absorb_after(self, count: int) -> None:
        """Eulen pays for every call after the first `count`: what they were made for reached
        nobody, though the action itself goes on (§18.9)."""
        self._recorded[count:] = [
            made
            if made.attribution is Attribution.PLATFORM
            else Recorded(
                call=made.call,
                attribution=Attribution.PLATFORM,
                cause=AbsorbedCause.FAILED_ACTION,
            )
            for made in self._recorded[count:]
        ]

    def enable_write_ahead(self, *, carried: Decimal = Decimal(0)) -> None:
        """Write each call to the ledger the moment it completes, rather than at the end.

        For an action that can be interrupted and resumed (Deep Research, Council): the cost of
        a call is then in the ledger whatever happens to the process afterwards, and the
        settlement or release that closes the action sums lines that are already there.
        `carried` is what the action had spent before this object existed — what a resumed run
        read back from the ledger — so its step holds are sized against the whole hold, not
        only the part this process has seen.
        """
        self._write_ahead = True
        self._carried = carried
        self._persisted = len(self._recorded)

    async def persist(self) -> None:
        """Write the calls recorded since the last write (a no-op without write-ahead)."""
        if not self._write_ahead:
            return
        async with self._writing:
            upto = len(self._recorded)
            pending = self._recorded[self._persisted : upto]
            resolved = tuple(self._resolved)
            await self._credits.record_calls(self._reservation.id, pending, resolved=resolved)
            self._persisted = upto
            del self._resolved[: len(resolved)]

    # -------------------------------------------------------------- recording ---

    def _record(
        self,
        request: InferenceRequest,
        usage: Usage,
        *,
        started: datetime,
        provider_request_id: str | None,
        absorbed: AbsorbedCause | None,
        retried: bool = False,
    ) -> None:
        """File an answered call at the provider's own count, and close its clearance —
        unless it is `retried`, because the retry leaves under the same one."""
        call = usage.as_model_call(
            request.purpose,
            model_requested=self._client.model,
            occurred_at=started,
            provider_request_id=provider_request_id,
            reasoning_level=request.effort,
        )
        self._recorded.append(
            Recorded(
                call=call,
                attribution=Attribution.PLATFORM if absorbed is not None else Attribution.STUDENT,
                cause=absorbed,
            )
        )
        if not retried:
            self._resolve(request.purpose, call, request=request)

    def _resolve(
        self,
        purpose: CallPurpose,
        call: ModelCall | None = None,
        *,
        request: InferenceRequest | None = None,
    ) -> None:
        """Mark `request`'s call as having reported — or, for a call this object did not make,
        the oldest unreported one of `purpose`.

        `call` is what it reported. A provider that charged more than the bound the call was
        cleared against has broken the one assumption the ceiling rests on (§32.108), so it is
        logged at error: the cost is on the ledger, and the next check sees it.
        """
        waiting = self._unresolved.get(purpose, [])
        at = next(
            (n for n, e in enumerate(waiting) if request is None or e.request is request), None
        )
        if at is None:
            return
        exposure = waiting.pop(at)
        self._resolved.append(exposure.identifier)
        if call is None:
            return
        [line] = self._credits.price_calls(self._reservation, [Recorded(call=call)])
        if line.credits > exposure.bound:
            logger.error(
                "A provider call cost more than the bound it was cleared against",
                extra={
                    "reservation_id": str(self._reservation.id),
                    "model_purpose": purpose.value,
                    "bound_credits": str(exposure.bound),
                    "charged_credits": str(line.credits),
                },
            )

    def record_interrupted(
        self,
        purpose: Purpose,
        *,
        input_tokens: int,
        output_tokens: int,
        started: datetime,
        reasoning_level: str,
    ) -> None:
        """File the work a stream performed before a student stopped or steered it (§18.5).

        **A stream cut short never reports its own usage** — the provider's `usage` block is
        the last chunk, and closing the connection early is what an interruption is. The
        work was nonetheless performed, and stopping was the student's choice, so it is
        charged: the prompt at the assembler's own estimate (§8.7, which rounds up) and the
        tokens actually received, flagged as estimated. Filed as uncached input — which part
        the provider read from its cache is only ever known from the block it never sent.

        **Unless the stream did report it, which is the race this guard exists for.** The
        provider stream is driven by a pump that reads ahead of the turn (§7.9), and `usage`
        is the last chunk the provider sends — so a stream the student stopped can already
        have filed the provider's own count by the time the turn hears about the stop. That
        count is exact and this estimate is not, and filing both charged the same tokens
        twice: a stopped turn whose pump had reached the end of the stream was billed for a
        completed call plus an estimate of it.
        """
        if purpose in self._usage_reported:
            return
        self._recorded.append(
            Recorded(
                call=ModelCall(
                    purpose=purpose,
                    model_requested=self._client.model,
                    occurred_at=started,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    estimated=True,
                    reasoning_level=reasoning_level,
                )
            )
        )
        self._resolve(purpose)

    def record_abandoned(
        self,
        request: InferenceRequest,
        *,
        started: datetime,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> None:
        """File a call abandoned while the provider may still have been generating it (§20.5,
        §25.2, §18.9).

        **The one outcome this backend can neither observe nor rule out.** A non-streamed request
        that timed out, or one cancelled as its process went away, may have been generated and
        billed in full — `abandoned_hold` already assumes exactly that, which is why the
        request's admission slot is kept rather than handed on to the next caller. What was
        missing was the same assumption on the *cost* side: the provider's invoice could name a
        call this backend held no ledger line for, and a ledger meant to be the complete record
        of what was spent cannot have a hole shaped like the one case it cannot see.

        **Defaulting to the request's own bound, which is the honest number for a call whose
        output nobody saw** — the prompt's estimate plus the full output cap, the figure the hold
        was sized from. A caller that *did* see part of the answer passes what it saw instead
        (`Turn.stream`), because overstating a known quantity would spend the student's absorbed
        budget on tokens the provider never generated.

        Attributed to Eulen with `FAILED_ACTION` and flagged `estimated`, in the direction the
        budget is sized for: a call the provider did abort leaves Eulen's recorded absorbed cost
        slightly over rather than under, and `estimated` is what lets `tools.reconcile_invoice`
        separate an estimate from a report.

        **Synchronous, so it is safe inside a cancellation handler** — an `CancelledError` may be
        arriving because the process is going away, and an `await` there is the one thing that
        cannot be counted on. The line reaches the ledger when `adopt` closes the hold, which it
        attempts on every `BaseException`; where the kill is hard enough that even that attempt
        cannot finish, the hold is stranded and the sweep releases it. The student is refunded
        either way, and the estimate is what a hard stop can lose.
        """
        self._file_unseen(
            request, started=started, input_tokens=input_tokens, output_tokens=output_tokens
        )
        self._resolve(request.purpose, request=request)

    def _file_unseen(
        self,
        request: InferenceRequest,
        *,
        started: datetime,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> None:
        self._recorded.append(
            Recorded(
                call=_abandoned_call(
                    self._client,
                    request,
                    started=started,
                    attachment_byte_budget=(
                        self._credits.settings.inference_attachment_byte_budget
                    ),
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                ),
                attribution=Attribution.PLATFORM,
                cause=AbsorbedCause.FAILED_ACTION,
            )
        )

    def _file_server_error(
        self, request: InferenceRequest, started: datetime
    ) -> Callable[[], None]:
        """What a `5xx` can have cost: its input, as Eulen's, never the student's (§32.109).

        **Whether a `5xx` is billed at all cannot be established from anything but the invoice.**
        The provider says it bills the usage it returns, and a `5xx` returns none; the account's
        balance agreed with the successful calls to within its cent of resolution across a run
        with three of them. What neither rules out is a charge for the prompt, so that is filed,
        flagged `estimated`: the ceiling then holds whichever way the invoice falls, and
        `tools.reconcile_invoice` can tell the estimate from a report. No output is filed, because
        none was returned; filing the output cap would let an outage spend a student's ceiling.
        """
        return lambda: self._file_unseen(request, started=started, output_tokens=0)

    @property
    def _gateway_attempts(self) -> int:
        """The most times a model-gateway call this turn clears may be sent (§32.110)."""
        return self._credits.settings.inference_max_retries + 1

    def record_call(self, call: ModelCall) -> None:
        """Charge a call this turn caused but did not make through this object — the
        student's query embedding, made before the turn's hold was open (§10.5) — like any
        other call, and close the clearance it was given (`clear_compute`)."""
        self._recorded.append(Recorded(call=call))
        self._resolve(call.purpose)

    async def clear_compute(
        self, purpose: CallPurpose, *, model: str, estimated_input_tokens: int, at: datetime
    ) -> bool:
        """Clear an embedding this turn is about to make, at the most it can cost (§32.108).

        A call that reports closes this through `record_call`. One that never does stays on the
        action's record at this bound, as for any call nobody saw the end of. Cleared for every
        attempt it may be sent, because each one a `5xx` ends is recorded too (§32.110).
        """
        clearance = await self._credits.open_compute_call(
            user_id=self._reservation.user_id,
            reservation_id=self._reservation.id,
            model=model,
            estimated_input_tokens=estimated_input_tokens * self._gateway_attempts,
            now=at,
        )
        if clearance.allowed and clearance.exposure is not None:
            self._unresolved.setdefault(purpose, []).append(
                _Exposure(identifier=clearance.exposure, bound=Decimal(0))
            )
        return clearance.allowed

    # ------------------------------------------------------------ the bounds ---

    def _predicted(self, request: InferenceRequest, at: datetime) -> Decimal:
        """What `request` is predicted to cost, in credits (§32.108)."""
        return request_prediction(self._credits, self._client, request, at)

    async def _clear(
        self, request: InferenceRequest, at: datetime, *, absorbed: bool, attempts: int = 1
    ) -> None:
        """Clear `request` against the account's daily ceiling (§18.9), and against the
        student's 31-day one at the most it can cost."""
        await _require_open_account(self._credits, self._client)
        bound = request_bound(self._credits, self._client, request, at) * attempts
        exposure = uuid.uuid4()
        try:
            clearance = await self._credits.open_call(
                self._subscription,
                reservation_id=self._reservation.id,
                bound=bound,
                leaving=self._leaving,
                absorbed=absorbed,
                now=at,
                exposure=exposure,
            )
        except BaseException:
            # Stopped as the clearance was written, perhaps after. The call never left.
            self._resolved.append(exposure)
            raise
        if not clearance.allowed:
            if effective_tier(self._subscription) is Tier.IDLE:
                raise FreeAllowanceSpentError(
                    "This call's worst case does not fit what is left of the free allowance."
                )
            raise CostCeilingReachedError(
                "This call's worst case does not fit the student's 31-day cost ceiling."
            )
        if clearance.exposure is not None:
            self._unresolved.setdefault(request.purpose, []).append(
                _Exposure(identifier=clearance.exposure, bound=bound, request=request)
            )

    def enable_steps(self, *, protected: Decimal, leaving: Decimal = Decimal(0)) -> None:
        """Hold what each call is predicted to cost before it is made, keeping `protected`
        credits aside for a final step — Deep Research's report — that must be affordable
        whatever the steps before it cost (§12.3, §18.5). `leaving` is the room kept for it
        under the 31-day ceiling: the most it can cost (§32.108)."""
        self._stepped = True
        self._protected = protected
        self._leaving = leaving

    def release_protection(self) -> None:
        """Let the final step draw on what was kept aside for it."""
        self._protected = self._leaving = Decimal(0)

    @asynccontextmanager
    async def _hold_step(self, request: InferenceRequest, at: datetime) -> AsyncIterator[None]:
        """Hold one call's prediction before it is made, and count it as spoken for until the
        call has been recorded or has failed."""
        if not self._stepped:
            yield
            return
        self._steps += 1
        step = f"call:{self._step_scope}:{self._steps}"
        async with self._held(self._predicted(request, at), at, step=step):
            yield

    @asynccontextmanager
    async def hold_call(self, call: ModelCall) -> AsyncIterator[None]:
        """Hold a conservatively bounded auxiliary call while it is made.

        The actual receipt is recorded separately, inside the block, with `record_call`; this
        estimate never enters the ledger. Stepped actions retain their final-step protection.
        Held for every attempt the call may be sent, because each one a `5xx` ends is recorded
        too (§32.110).
        """
        if not self._stepped:
            yield
            return
        bound = self._gateway_attempts * sum(
            (
                line.credits
                for line in self._credits.price_calls(self._reservation, [Recorded(call)])
            ),
            Decimal(0),
        )
        async with self._held(bound, call.occurred_at, step=call.step_key):
            yield

    @asynccontextmanager
    async def _held(self, bound: Decimal, at: datetime, *, step: str) -> AsyncIterator[None]:
        async with self._holding:
            await self._hold_bound(bound, at, step=step)
            self._in_flight[step] = bound
        try:
            yield
        finally:
            del self._in_flight[step]

    async def _hold_bound(self, bound: Decimal, at: datetime, *, step: str) -> None:
        available = (
            self._reservation.credits
            - self._protected
            - self.spent_credits()
            - sum(self._in_flight.values(), Decimal(0))
        )
        if available >= bound:
            return
        extended = await self._credits.top_up(
            self._subscription,
            reservation=self._reservation,
            amount=bound - available,
            # The step's own cost line is keyed by this, so the hold that funds it is exactly
            # as replayable as the line it will be settled against (`LedgerLine.step_key`).
            step=step,
            now=at,
        )
        if extended is None:
            raise HoldExhaustedError(
                "The next step of this action could not be held from the source it draws."
            )
        self._reservation = extended

    async def _may_absorb(self, request: InferenceRequest, at: datetime) -> bool:
        """Whether the student's absorbed budget covers what `request` is predicted to cost
        (§18.9, §32.108). The cost itself is bounded by the ceiling each call is cleared
        against; this budget decides how much correction a student's account is offered."""
        async with self._database.session() as session:
            remaining = await self._credits.absorbed_remaining(session, self._subscription, at)
        return remaining >= self._predicted(request, at)

    # ------------------------------------------------------------------ calls ---

    def _attributed(self, request: InferenceRequest) -> InferenceRequest:
        """`request` as sent: named for this turn's student (`InferenceRequest.end_user`)."""
        return replace(request, end_user=self._end_user)

    async def complete(
        self,
        request: InferenceRequest,
        *,
        on_queued: QueuedCallback | None = None,
        absorbed: AbsorbedCause | None = None,
    ) -> Completion:
        """One non-streamed call, admitted, bounded and recorded (§18.6, §18.9).

        `absorbed` names why Eulen pays for this call instead of the student — only for
        §18.9 Group B's closed list. Such a call is made only while the student's absorbed
        budget can cover it; otherwise `AbsorbedBudgetExhaustedError`.
        """
        started = datetime.now(UTC)
        if absorbed is not None and not await self._may_absorb(request, started):
            raise AbsorbedBudgetExhaustedError(
                "The absorbed budget cannot cover this call; it was not made."
            )
        if absorbed is not None:
            completion = await self._attempt(
                request, started=started, on_queued=on_queued, absorbed=absorbed
            )
        else:
            async with self._hold_step(request, started):
                completion = await self._attempt(
                    request, started=started, on_queued=on_queued, absorbed=None
                )
        await self.persist()
        return completion

    async def _attempt(
        self,
        request: InferenceRequest,
        *,
        started: datetime,
        on_queued: QueuedCallback | None,
        absorbed: AbsorbedCause | None,
    ) -> Completion:
        """`complete`'s call to the provider: cleared, admitted, and recorded however it ends."""
        await self._clear(request, started, absorbed=absorbed is not None)
        async with self._admitted(request, on_queued) as lease:
            self.admitted_at = lease.admitted_at
            try:
                async with reported(self._admission, self._client, lease, request):
                    with _filing_retried_server_errors(self._file_server_error(request, started)):
                        completion = await self._client.complete(self._attributed(request))
            except EmptyResponseError as empty:
                # **The one failure with counts to file, and that is the whole difference from
                # the ones below.** The provider answered, billed, and reported its usage;
                # `record_abandoned` would write the request's estimate plus the full output cap
                # — thousands of tokens this call never generated — against Eulen's absorbed
                # budget. The student is charged nothing either way: the caller fails the turn
                # and `release` re-attributes every line here to platform.
                self._record(
                    request,
                    empty.usage,
                    started=started,
                    provider_request_id=empty.provider_request_id,
                    absorbed=AbsorbedCause.FAILED_ACTION,
                )
                raise
            except (InferenceError, asyncio.CancelledError) as failure:
                self._settle_unseen(request, failure, started=started)
                raise
            self._record(
                request,
                completion.usage,
                started=started,
                provider_request_id=completion.provider_request_id,
                absorbed=absorbed,
            )
        return completion

    @asynccontextmanager
    async def _admitted(
        self, request: InferenceRequest, on_queued: QueuedCallback | None
    ) -> AsyncIterator[Lease]:
        """§20.2's admission for a call the ceiling has cleared.

        **One that is never admitted never left**: it was stopped while it waited, or the broker
        failed. It ran nothing, so its clearance is given back (§32.110).
        """
        priority = entitlements_for(self._subscription).queue_priority
        admitted = False
        try:
            async with self._admission.admit(priority, on_queued=on_queued) as lease:
                admitted = True
                yield lease
        finally:
            if not admitted:
                self._resolve(request.purpose, request=request)

    def _settle_unseen(
        self,
        request: InferenceRequest,
        failure: BaseException,
        *,
        started: datetime,
        output_tokens: int | None = None,
    ) -> None:
        """Settle an admitted call that ended in `failure` with no usage reported (§32.110).

        One that may have been billed is filed at the most it can have cost, and one that ran
        nothing gives its clearance back. `output_tokens` is what a stream was seen to write; a
        `5xx` returned nothing, so no output is filed for it (`_file_server_error`).
        """
        if not may_have_been_billed(failure):
            self._resolve(request.purpose, request=request)
            return
        if output_tokens is None and isinstance(failure, ProviderServerError):
            output_tokens = 0
        self.record_abandoned(request, started=started, output_tokens=output_tokens)

    async def stream(
        self,
        request: InferenceRequest,
        *,
        on_queued: QueuedCallback | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """One streamed call, admitted and recorded as its usage arrives.

        The lease is held for the whole stream, which is what makes §20.2's semaphore a
        bound on *concurrent generations* rather than on concurrent request starts.

        **The breaker hears the outcome at the first event**, not at the end: the provider
        answering is what it asks about, and a half-open breaker admits exactly one probe —
        waiting for a whole answer held capacity at one slot for minutes. A stream ended by a
        Stop closes its connection, which ends it on the provider's side, so it keeps no slot.
        """
        started = datetime.now(UTC)
        async with self._hold_step(request, started):
            await self._clear(request, started, absorbed=False)
            # A stream's own report is what `record_interrupted` asks about, so the answer starts
            # as "not yet" for this stream rather than carrying a previous one's.
            self._usage_reported.discard(request.purpose)
            async with self._admitted(request, on_queued) as lease:
                self.admitted_at = lease.admitted_at
                answered = False
                seen = ""
                # Set rather than scoped with a token: this is a generator, and a stream that is
                # stopped can be closed from another task, where a token could not be spent.
                attempt_failed.set(self._file_server_error(request, started))
                try:
                    async for event in self._client.stream(self._attributed(request)):
                        if not answered:
                            answered = True
                            await self._admission.record_success(lease)
                        if isinstance(event, UsageReported):
                            self._record(
                                request,
                                event.usage,
                                started=started,
                                provider_request_id=None,
                                absorbed=None,
                            )
                            self._usage_reported.add(request.purpose)
                        elif isinstance(event, ContentDelta | ReasoningDelta):
                            seen += event.text
                        yield event
                except EmptyResponseError as empty:
                    # Filed at what the provider reported, for `complete`'s reason, and raised
                    # before any event was yielded so nothing else files the same call. The
                    # breaker hears about it: a route that has begun returning nothing has
                    # stopped being usable, the same judgement `WireContractViolationError`
                    # gets.
                    await self._admission.record_failure(lease)
                    self._record(
                        request,
                        empty.usage,
                        started=started,
                        provider_request_id=empty.provider_request_id,
                        absorbed=AbsorbedCause.FAILED_ACTION,
                    )
                    raise
                except ProviderBusyError:
                    self._resolve(request.purpose, request=request)
                    raise
                except ProviderError as failure:
                    await self._admission.record_failure(lease)
                    # **A stream that broke part-way is not the same unknown as a timeout, and the
                    # estimate says so.** The prompt was certainly sent and the tokens that arrived
                    # were certainly generated, so those are what is filed — the request's own input
                    # estimate and the output this generator actually yielded — rather than the full
                    # output cap. The student is charged nothing for it either way (the caller fails
                    # the turn and the hold is released); what this buys is that Eulen's own cost of
                    # a broken stream is on the ledger instead of only in the provider's invoice.
                    #
                    # Unless the stream had already reported its usage: that block is the last one
                    # the provider sends, so a break after it is a call already filed at the exact
                    # count, and this estimate would be a second line for the same tokens.
                    if request.purpose not in self._usage_reported:
                        self._settle_unseen(
                            request, failure, started=started, output_tokens=count_text(seen)
                        )
                    raise
                except InferenceError:
                    self._resolve(request.purpose, request=request)
                    raise
                finally:
                    attempt_failed.set(None)

    async def parse[T: BaseModel](
        self,
        request: InferenceRequest,
        response_model: type[T],
        *,
        on_queued: QueuedCallback | None = None,
    ) -> StructuredResult[T]:
        """One structured call (§9.6), with a discarded attempt recorded as Eulen's.

        The retry after an answer that did not validate is Eulen's cost, so it is allowed
        only while the student's absorbed budget covers it. Whatever happens, every attempt
        the provider billed is recorded — the accepted one as the student's, a discarded one
        as `STRUCTURED_RETRY`, and one abandoned by a timeout or a shutdown as an *estimate*
        under `FAILED_ACTION`, because that is the attempt whose cost is unknowable and
        unrecorded cost is what an invoice cannot be reconciled against.

        **A discarded attempt is recorded when it is discarded, not when the call ends.**
        The retry that follows it goes to the provider, and a provider failure there escapes
        as itself — correctly, because that is what the caller degrades on — taking any
        exception-carried usage with it. The callback below is what keeps §18.9 Group B's
        cost on the ledger on that path.
        """
        started = datetime.now(UTC)
        async with self._hold_step(request, started):
            result = await self._attempt_parse(
                request, response_model, started=started, on_queued=on_queued
            )
        await self.persist()
        return result

    async def _attempt_parse[T: BaseModel](
        self,
        request: InferenceRequest,
        response_model: type[T],
        *,
        started: datetime,
        on_queued: QueuedCallback | None,
    ) -> StructuredResult[T]:
        """`parse`'s call to the provider: cleared, admitted, and recorded however it ends."""
        allow_retry = await self._may_absorb(request, started)
        await self._clear(request, started, absorbed=False, attempts=2 if allow_retry else 1)

        def record_discarded(usage: Usage) -> None:
            self._record(
                request,
                usage,
                started=started,
                provider_request_id=None,
                absorbed=AbsorbedCause.STRUCTURED_RETRY,
                retried=True,
            )

        async with self._admitted(request, on_queued) as lease:
            try:
                async with reported(self._admission, self._client, lease, request):
                    with _filing_retried_server_errors(self._file_server_error(request, started)):
                        result = await self._structured.parse(
                            self._attributed(request),
                            response_model,
                            allow_retry=allow_retry,
                            on_discarded=record_discarded,
                        )
            except (InferenceError, asyncio.CancelledError) as failure:
                # `complete`'s answer for the attempt that failed. Every discarded one is already
                # filed, by `record_discarded`.
                self._settle_unseen(request, failure, started=started)
                raise
            self._record(
                request, result.usage, started=started, provider_request_id=None, absorbed=None
            )
        return result


class AdmissionDeadlineError(TimeoutError):
    """A platform call's caller-given deadline passed before it was admitted (`admit_by`).

    Nothing was sent and nothing is billed. A `TimeoutError`, so a caller that does not care
    why still sees a timeout; its own type so one that does can tell it from a timeout inside
    the provider call.
    """


class PlatformWork:
    """Model calls Eulen pays for, recorded against no one (§18.9 Group A).

    Deliberately smaller than `Turn`: no `stream`, no attribution, no absorbed budget. A Group A
    call has one payer and it is not a choice — a recap's phrasing, a readiness probe, the
    follow-up questions beneath an answer (§7.11, founder decision 2026-12-14).
    """

    def __init__(
        self,
        *,
        client: InferenceClient,
        structured: StructuredOutput,
        admission: AdmissionController,
        attachment_byte_budget: int,
        on_behalf_of: uuid.UUID | None = None,
    ) -> None:
        self._client = client
        self._structured = structured
        self._admission = admission
        self._attachment_byte_budget = attachment_byte_budget
        self._end_user = None if on_behalf_of is None else provider_user_id(on_behalf_of)
        self._calls: list[ModelCall] = []

    def _attributed(self, request: InferenceRequest) -> InferenceRequest:
        """`request` as sent: named for the student whose content it carries, where there is one
        (`InferenceRequest.end_user`), though the platform pays for it."""
        return replace(request, end_user=self._end_user)

    @property
    def calls(self) -> tuple[ModelCall, ...]:
        """Every call made, for the platform-cost stream. Never charged to a bucket."""
        return tuple(self._calls)

    async def complete(
        self, request: InferenceRequest, *, admit_by: float | None = None
    ) -> Completion:
        """One admitted, recorded platform call.

        **Every outcome the provider could have billed for is filed**, exactly as
        `Turn.complete` files its own. There is no turn and no reservation behind a Group A
        call, so the line written here is the only record that the provider made the call:
        leaving the empty-response and abandoned outcomes unfiled meant a recap that failed
        and a probe that timed out appeared on the provider's invoice with nothing in
        §25.2's register to reconcile them against.

        `admit_by` is a deadline on the event loop's clock for **being admitted**, and only
        for that: admission waits without one (§20.1), and a caller with a budget of its own —
        the weekly recap's page — must be able to stop waiting. Reaching it raises
        `AdmissionDeadlineError` before any provider call starts, with the queue place given
        back, and nothing is filed because nothing was dispatched. An admitted call is never
        cut off by it, so every call that ran is billed and recorded.
        """
        started = datetime.now(UTC)
        dispatched = False
        try:
            async with AsyncExitStack() as stack:
                waiting = asyncio.timeout_at(admit_by)
                try:
                    async with waiting:
                        lease = await stack.enter_async_context(
                            self._admission.admit(QueuePriority.STANDARD)
                        )
                except TimeoutError as error:
                    if waiting.expired():
                        raise AdmissionDeadlineError from error
                    raise
                await stack.enter_async_context(
                    reported(self._admission, self._client, lease, request)
                )
                dispatched = True
                with _filing_retried_server_errors(
                    lambda: self._abandoned(request, started=started, output_tokens=0)
                ):
                    completion = await self._client.complete(self._attributed(request))
        except EmptyResponseError as empty:
            # The provider answered, billed, and reported its usage. Filed at that count
            # rather than at an estimate of the full output cap, for `Turn.complete`'s reason.
            self._result(
                request,
                empty.usage,
                started=started,
                provider_request_id=empty.provider_request_id,
            )
            raise
        except ProviderServerError:
            self._abandoned(request, started=started, output_tokens=0)
            raise
        except (InferenceError, asyncio.CancelledError) as failure:
            # A call cancelled while still queued never reached the provider, so there is
            # nothing to estimate; a dispatched one may still be generating and still be
            # billed, so it is filed at the request's own bound.
            if dispatched and may_have_been_billed(failure):
                self._abandoned(request, started=started)
            raise
        self._result(
            request,
            completion.usage,
            started=started,
            provider_request_id=completion.provider_request_id,
        )
        return completion

    async def parse[T: BaseModel](
        self, request: InferenceRequest, response_model: type[T]
    ) -> StructuredResult[T]:
        """One admitted, recorded structured platform call (§9.6).

        `Turn.parse`'s filing without its student: the accepted attempt and every discarded one
        are filed at their reported counts — a discarded attempt **when it is discarded**, so a
        retry that then fails keeps it — and a call abandoned by a timeout, a cancellation or a
        lost connection is filed at the request's own bound. §9.6's retry is always allowed:
        there is no absorbed budget to protect, because every attempt is already Eulen's.

        A call cancelled while still queued never reached the provider and is not filed.
        """
        started = datetime.now(UTC)
        dispatched = False

        def record_discarded(usage: Usage) -> None:
            self._result(request, usage, started=started, provider_request_id=None)

        try:
            async with (
                self._admission.admit(QueuePriority.STANDARD) as lease,
                reported(self._admission, self._client, lease, request),
            ):
                dispatched = True
                with _filing_retried_server_errors(
                    lambda: self._abandoned(request, started=started, output_tokens=0)
                ):
                    result = await self._structured.parse(
                        self._attributed(request),
                        response_model,
                        allow_retry=True,
                        on_discarded=record_discarded,
                    )
        except ProviderServerError:
            self._abandoned(request, started=started, output_tokens=0)
            raise
        except (InferenceError, asyncio.CancelledError) as failure:
            if dispatched and may_have_been_billed(failure):
                self._abandoned(request, started=started)
            raise
        self._result(request, result.usage, started=started, provider_request_id=None)
        return result

    def _result(
        self,
        request: InferenceRequest,
        usage: Usage,
        *,
        started: datetime,
        provider_request_id: str | None,
    ) -> None:
        """File a call the provider answered at its own reported counts."""
        self._calls.append(
            usage.as_model_call(
                request.purpose,
                model_requested=self._client.model,
                occurred_at=started,
                provider_request_id=provider_request_id,
                reasoning_level=request.effort,
            )
        )

    def _abandoned(
        self, request: InferenceRequest, *, started: datetime, output_tokens: int | None = None
    ) -> None:
        """File a call abandoned while the provider may still have been generating it."""
        self._calls.append(
            _abandoned_call(
                self._client,
                request,
                started=started,
                attachment_byte_budget=self._attachment_byte_budget,
                output_tokens=output_tokens,
            )
        )


class MeteredInference:
    """§18's metering and §20's admission, composed around the provider client.

    One instance per process. It owns no per-request state; a `Turn` does, and a `Turn`
    lives exactly as long as the block that opened it.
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
        buckets."""
        return self._credits

    @property
    def admission(self) -> AdmissionController:
        """§20.2's admission layer, shared so a second path contends in the same semaphore."""
        return self._admission

    @property
    def structured(self) -> StructuredOutput:
        return self._structured

    def open(self, subscription: Subscription, reservation: Reservation) -> Turn:
        """A `Turn` over a hold its caller closes."""
        return Turn(
            client=self._client,
            structured=self._structured,
            admission=self._admission,
            metering=self._credits,
            database=self._database,
            subscription=subscription,
            reservation=reservation,
        )

    @asynccontextmanager
    async def turn(
        self,
        subscription: Subscription,
        *,
        action: Action,
        reasoning_level: str | None = None,
        at: datetime | None = None,
    ) -> AsyncIterator[Turn]:
        """Hold, run, and charge one chat turn at `reasoning_level` (§18.5, §18.6).

        Refuses before the block is entered — an unentitled, blocked or over-concurrent
        student never reaches a provider call, and the refusal they get is the specific one
        §18.8 requires rather than a generic failure.
        """
        moment = at if at is not None else datetime.now(UTC)
        admission = await self._credits.reserve(
            subscription, action=action, now=moment, reasoning_level=reasoning_level
        )
        if admission.reservation is None:
            raise refusal_error(admission)
        async with self.adopt(subscription, admission.reservation) as turn:
            yield turn

    @asynccontextmanager
    async def adopt(
        self, subscription: Subscription, reservation: Reservation
    ) -> AsyncIterator[Turn]:
        """Run and charge work against a hold taken earlier (§18.5, §7.9).

        A chat turn is held in the request that starts it and run on the interactive worker,
        which reads the hold back and adopts it here. On any exception, including
        cancellation, the hold is returned whole and the calls already made are recorded as
        Eulen's (§20.5). On a clean exit the turn is charged exactly — and a chat turn keeps
        back its post-turn retention (§11.3) — or, where no work was done, released.
        """
        turn = self.open(subscription, reservation)
        try:
            await _require_open_account(self._credits, self._client)
            yield turn
        except BaseException:
            # `BaseException` rather than `Exception`, deliberately: a cancelled turn — a
            # worker shutting down mid-generation — is exactly the case §18.5 means by "a
            # cancelled or failed generation releases its reservation".
            await self._release(subscription, turn)
            raise
        if turn.performed:
            await self._settle(
                subscription,
                turn,
                retain_level=(
                    self._retention_level(turn)
                    if reservation.action is Action.REASONING_MESSAGE
                    else None
                ),
            )
        else:
            await self._release(subscription, turn)

    @asynccontextmanager
    async def attributed(
        self,
        subscription: Subscription,
        *,
        user_id: uuid.UUID,
        reservation_id: uuid.UUID,
        dimensions: TurnDimensions | None = None,
    ) -> AsyncIterator[Turn]:
        """Run post-turn work that belongs to a turn which has already settled (§11.3).

        The memory judge, the title and the memory's embedding run after the answer. They
        take no new hold: they are charged to the turn that caused them, exactly, against
        the retention that turn kept back — and past it, if it ran out (§18.6). They take
        §20.2's admission, because every inference request does.
        """
        turn = Turn(
            client=self._client,
            structured=self._structured,
            admission=self._admission,
            metering=self._credits,
            database=self._database,
            subscription=subscription,
            # A shell: post-turn work takes no hold of its own and is charged against the
            # turn's retention (`CreditService.charge_post_turn`), which reads the turn's own
            # row for its action and source. Only the ids reach a ledger line from here.
            reservation=Reservation(
                id=reservation_id,
                user_id=user_id,
                action=Action.REASONING_MESSAGE,
                pool=ACTION_POOL[Action.REASONING_MESSAGE],
                credits=Decimal(0),
                from_overage=False,
            ),
        )
        if dimensions is not None:
            turn.dimensions = dimensions
        await _require_open_account(self._credits, self._client)
        try:
            yield turn
        finally:
            await self._credits.charge_post_turn(
                reservation_id=reservation_id,
                calls=turn.recorded,
                at=datetime.now(UTC),
                dimensions=turn.dimensions,
                resolved=turn.resolved,
                unresolved=turn.unresolved,
            )

    @asynccontextmanager
    async def platform(
        self, *, on_behalf_of: uuid.UUID | None = None
    ) -> AsyncIterator[PlatformWork]:
        """Run a model call that no student turn triggered (§18.9 Group A).

        No reservation, no subscription, no bucket, and no student to charge. Admitted at the
        Standard class: a platform call must never displace a student's turn. `on_behalf_of`
        names the student whose content the call carries — a recap of their week, the follow-up
        questions beneath their answer — so the provider isolates it as theirs.
        """
        await _require_open_account(self._credits, self._client)
        work = PlatformWork(
            client=self._client,
            structured=self._structured,
            admission=self._admission,
            attachment_byte_budget=self._credits.settings.inference_attachment_byte_budget,
            on_behalf_of=on_behalf_of,
        )
        try:
            yield work
        finally:
            recorded_at = datetime.now(UTC)
            for call in work.calls:
                await self._credits.record_platform_call(
                    purpose=call.purpose, call=call, at=recorded_at
                )

    def _retention_level(self, turn: Turn) -> str:
        """The level a chat turn's retention is held at: the level its answer was sent at, which
        the work record's refresh runs at too (§8.6.1). A turn that recorded no answer, or sent
        it at an effort that is not one of the served levels (an evaluation's pinned arm), is
        held at the most intensive level, the one whose retention covers every other."""
        levels = self._client.levels.levels
        for recorded in turn.recorded:
            call = recorded.call
            if call.purpose is Purpose.CHAT and call.reasoning_level in levels:
                return call.reasoning_level
        return levels[-1]

    async def _settle(
        self, subscription: Subscription, turn: Turn, *, retain_level: str | None
    ) -> None:
        settled_at = datetime.now(UTC)
        async with self._database.session() as session:
            await self._credits.settle(
                session,
                subscription,
                reservation=turn.reservation,
                calls=turn.recorded,
                at=settled_at,
                dimensions=turn.dimensions,
                retain_level=retain_level,
                resolved=turn.resolved,
                unresolved=turn.unresolved,
            )

    async def _release(self, subscription: Subscription, turn: Turn) -> None:
        """Return the hold, and record what the failed turn had already cost as Eulen's."""
        released_at = datetime.now(UTC)
        async with self._database.session() as session:
            await self._credits.release(
                session,
                subscription,
                reservation=turn.reservation,
                calls=turn.recorded,
                at=released_at,
                dimensions=turn.dimensions,
                resolved=turn.resolved,
                unresolved=turn.unresolved,
            )
        logger.info(
            "Turn released after a failure; nothing was charged",
            extra={"reservation_id": str(turn.reservation.id)},
        )


__all__ = [
    "AbsorbedBudgetExhaustedError",
    "AdmissionDeadlineError",
    "CostCeilingReachedError",
    "HoldExhaustedError",
    "MeteredInference",
    "PlatformWork",
    "ProviderPausedError",
    "Turn",
    "call_bound",
    "predicted_cost",
    "request_bound",
    "request_prediction",
]
