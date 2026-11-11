"""The cross-encoder rerank stage, behind one protocol (§10.5, §18.9, §32.44).

**A deliberate "better results at fewer tokens" move** (§10.5). The rerank removes passages
that would otherwise consume context budget without earning it — it is one of the few stages
in this backend that makes an answer both better and cheaper, which is why §10.5 places it
after every cheap signal rather than instead of one.

**Charged to the action that caused it** (§18.9, §32.83). Where the
deployment reranks on the model gateway, each provider receipt is charged once with the
reranking purpose: to the student's turn or run through the caller's `charge`, or to Eulen
through the deployment's `record` when no action asked (an evaluation, a sweep). The local CPU
path is billed by nobody and charges nobody. Unknown usage is reported as unverified, never as
free.

**The model is configuration, and its absence is a state rather than a failure** (§32.44).
`:func:`build`` returns a real implementation either way: a configured `retrieval_reranker_model`
with the model gateway configured produces the hosted route below, a model without a gateway
produces the local in-process cross-encoder, and a completely unset stage produces
`NoReranker`. The hybrid arms and the silo boost still rank in every one of those cases, so an
unconfigured reranker degrades ordering rather than removing grounding — the same
"configuration is not availability" honesty the provider client, the embedding model and every
retrieval source already follow.

**Two transports, because the hosting model is a deployment choice (§30.3).**

- `HostedReranker` reaches the model gateway's `POST /rerank` route over HTTP. It is the
  production path: a multilingual cross-encoder on the request host's own CPU measured ~2.4 s
  per candidate (`eval/launch/free_stack_rerank.json`), against an eight-second descent, so the
  stage is served where inference is cheap and warm. The endpoint is a variable, never a
  vendored client.
- `CrossEncoderReranker` runs the model in-process through the `rerankers` library for a
  deployment that has a transformer runtime on the host and hardware that can finish inside the
  budget. It is the escape hatch, not the default.

**Every failure path returns the input order.** §10.5 places this stage last precisely because
everything before it has already ranked: a reranker that raised, timed out, or answered a
malformed body would turn a quality improvement into an outage on the busiest path in the
product, for a stage that improves ordering rather than providing a capability. The stage
therefore bounds its own call and degrades rather than letting the rung's deadline turn into an
`error` — and it never *shrinks* the candidate set (the caller's own `top_k` is what filters),
so a library or route that dropped candidates cannot silently make the selection smaller.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final, Protocol, runtime_checkable

import httpx2

from eulen.accounts.credits import CallClearance
from eulen.accounts.ledger import ComputePurpose, ModelCall
from eulen.inference.client import GATEWAY_DATA_POLICY, CredentialReference
from eulen.inference.tokens import count_text
from eulen.knowledge.passages import Passage
from eulen.knowledge.sources import elapsed_ms

Charge = Callable[[ModelCall], Awaitable[None]]
"""Where one billed rerank receipt is charged: the requesting action's ledger, normally
`eulen.knowledge.charging.charge_call` bound to the request."""


SERVER_ERROR: Final = 500
"""The first status a provider may still have billed for (§32.110)."""


@runtime_checkable
class ClearingCharge(Protocol):
    """A `Charge` that also clears each request against the student's ceiling first (§32.108)."""

    async def __call__(self, call: ModelCall) -> None: ...

    async def clear(
        self, *, model: str, estimated_input_tokens: int, at: datetime
    ) -> CallClearance: ...

    async def conclude(self, clearance: CallClearance, *, billed: bool) -> None: ...


logger = logging.getLogger(__name__)


class _Ceiling:
    """The answer of a rerank that the student's ceiling would not let leave."""


CEILING: Final = _Ceiling()

RETRYABLE_STATUSES: Final = frozenset({429, 500, 502, 503, 504})
"""Transient rerank statuses worth a retry — `VisualEmbeddingClient`'s own set, because it is
the same provider account and the same failure modes."""

BACKOFF_BASE_SECONDS: Final = 0.5
"""Exponential backoff base: attempt *n* waits `0.5 * 2**n`. Small, because the whole call is
under this module's hard timeout and a retry that outlasts the budget has become a stall."""

DEADLINE_MARGIN_SECONDS: Final = 0.25
"""What a caller's deadline keeps back from its rerank: the work after it — cutting to `top_k`,
building the rung's outcome — and the cancellation of a call that ran to its bound."""

ORDERED_OUTCOMES: Final = frozenset({"reordered", "single"})
"""The stage outcomes that leave the passages in the reranker's order: a call that reordered
them, and a single candidate, whose one order needs no call. Every other outcome kept the
produced order."""

MINIMUM_RERANK_SECONDS: Final = 0.25
"""The least time worth spending on a rerank call. Less than this and the stage keeps the
produced order without asking: the measured median for a book-library-sized shortlist is 0.38 s
(`eval/launch/rerank_latency.json`), so a call given less would time out having been paid for."""


def bounded(ceiling: float, deadline: float | None) -> float:
    """How long one rerank may take: its own ceiling, or what is left before the caller's
    `deadline` (a `time.monotonic()` instant) less `DEADLINE_MARGIN_SECONDS`, whichever is
    shorter.

    **Why a deadline and not only a ceiling.** The stage runs inside a rung that has its own
    deadline, and a rerank that outlives it turns the rung into an `error` — every passage lost,
    not only their order. A fixed ceiling short enough to be safe in the worst case cut the
    ordinary one: measured on production-shaped payloads, forty documents take 1.3 s at the
    median and up to 4.8 s, and a three-second ceiling kept the unreranked order on 21 of 106
    English turns in the 2026-10-20 gold generation. Bounded by what the caller has left, the
    stage uses the time the descent already allows and never extends it.
    """
    if deadline is None:
        return ceiling
    return min(ceiling, deadline - time.monotonic() - DEADLINE_MARGIN_SECONDS)


class Reranker(Protocol):
    """What the ranking pipeline asks for at §10.5's fourth stage.

    Narrow on purpose: a reranker is asked to *reorder* candidates for a query, and
    everything about how it does that is its own concern. That is what lets the absent
    case be an ordinary implementation rather than a branch in the caller.
    """

    async def rerank(
        self,
        query: str,
        passages: Sequence[Passage],
        *,
        charge: Charge | None = None,
        deadline: float | None = None,
    ) -> tuple[Passage, ...]:
        """`passages`, reordered most relevant first.

        `charge` receives each billed receipt of this call, so the cost lands on the action
        that asked; an implementation that bills nothing ignores it. `deadline` is the
        `time.monotonic()` instant the caller must have its answer by (`bounded`); `None` leaves
        the implementation's own ceiling as the only bound.
        """
        ...


@dataclass(frozen=True, slots=True)
class NoReranker:
    """The stage, when no cross-encoder is configured (§32.44).

    Returns the candidates untouched rather than raising or returning nothing. §10.5's
    pipeline is five stages and this is one of them: the four in front of it — lexical,
    vector, silo boost, credibility — have already produced a real ordering, and a stage
    that refused would discard four stages' work over a model that is not installed.
    """

    async def rerank(
        self,
        query: str,
        passages: Sequence[Passage],
        *,
        charge: Charge | None = None,
        deadline: float | None = None,
    ) -> tuple[Passage, ...]:
        return tuple(passages)


def _log(
    *,
    backend: str,
    model: str,
    candidates: int,
    latency_ms: int,
    outcome: str,
    input_tokens: int | None = None,
) -> None:
    """One structured line per rerank, for §25.3's latency and cost mirrors.

    Structured rather than prose, and carrying no query and no passage text: §25.1 redacts at
    the logging boundary, and a rerank log that quoted a student's coursework would be the one
    place their material left the database. `outcome` distinguishes a real reorder from each
    way the stage degraded — the quantity an operator needs to tell "the reranker is off" from
    "the reranker is silently failing every turn".
    """
    logger.info(
        "Rerank stage complete",
        extra={
            "reranker_backend": backend,
            "reranker_model": model,
            "reranker_candidates": candidates,
            "reranker_latency_ms": latency_ms,
            "reranker_outcome": outcome,
            "reranker_input_tokens": input_tokens,
        },
    )


@dataclass(slots=True)
class HostedReranker:
    """§10.5's rerank stage, served by the model gateway's rerank route (§10.5, §18.9).

    The production transport. One instance per process, holding the shared `httpx2.AsyncClient`
    every other rung's HTTP traffic uses where one is supplied — the same seam
    `VisualEmbeddingClient` accepts one through, for the same reason: §29.3's recorded-fixture
    testing needs a transport it can intercept, and a deployment builds and owns its own
    connection pool otherwise.

    **The request contract is the gateway's** (https://openrouter.ai/docs — Rerank):
    `POST {base_url}/rerank` with `{"model", "query", "documents": [text, ...], "top_n"}`,
    answered by `{"results": [{"index", "relevance_score"}, ...], "usage": {"total_tokens",
    "search_units"}}`. `top_n` is the whole candidate set, so every candidate comes back scored;
    the client maps each back **by index** rather than by text (two chunks of one page can share
    a sentence).
    """

    base_url: str
    model: str
    credential: CredentialReference
    timeout_seconds: float
    max_retries: int
    http_client: httpx2.AsyncClient | None = None
    record: Callable[[ModelCall], Awaitable[None]] | None = None
    allowed: Callable[[], Awaitable[str | None]] | None = None
    """Whether the stage may spend right now: `None` to go ahead, or the reason it may not.

    The reason becomes the recorded outcome (`degraded:<reason>`), so a route with no price
    and an account the fuse has closed are told apart in the log rather than both reading as
    an account problem.
    """
    hedge_seconds: float | None = None
    """How long a request may go unanswered before a duplicate is sent (`_post`); `None`
    sends none."""
    _owns_client: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.http_client is None:
            self.http_client = httpx2.AsyncClient(timeout=self.timeout_seconds)
            self._owns_client = True

    async def rerank(
        self,
        query: str,
        passages: Sequence[Passage],
        *,
        charge: Charge | None = None,
        deadline: float | None = None,
    ) -> tuple[Passage, ...]:
        """Reorder `passages` for `query`, or leave them as they are.

        Every failure path returns the input order. The call is bounded by this object's own
        timeout, or by what is left before the caller's `deadline` where that is shorter
        (`bounded`), so a slow route costs the ordering rather than the rung's whole deadline.
        Each billed receipt goes to `charge` when the caller has an action to charge, and to
        the deployment's own `record` otherwise; never to both.
        """
        if not passages:
            return ()
        started = time.monotonic()
        if len(passages) == 1:
            # One candidate has one order. A call could only replace its score, and nothing
            # orders passages by score across rungs (`sources.Consultation.passages` keeps
            # rung order), so it would buy time spent and nothing else. That was a fifth of
            # the book library's reranks in the 2026-10-22 gold replay.
            self._record(1, started, "single")
            return tuple(passages)
        try:
            refusal = await self.allowed() if self.allowed is not None else None
            if refusal is not None:
                self._record(len(passages), started, f"degraded:{refusal}")
                return tuple(passages)
            budget = bounded(self.timeout_seconds, deadline)
            if budget < MINIMUM_RERANK_SECONDS:
                self._record(len(passages), started, "degraded:no_time")
                return tuple(passages)
            async with asyncio.timeout(budget):
                scores = await self._score(query, passages, charge, timeout=budget)
        except TimeoutError:
            logger.warning(
                "Hosted rerank timed out; keeping the produced order",
                extra={"reranker_model": self.model},
            )
            self._record(len(passages), started, "degraded:timeout")
            return tuple(passages)
        except Exception:
            logger.warning(
                "Hosted rerank failed; keeping the produced order",
                exc_info=True,
                extra={"reranker_model": self.model},
            )
            self._record(len(passages), started, "degraded:error")
            return tuple(passages)

        if scores is None:
            self._record(len(passages), started, "degraded:contract")
            return tuple(passages)
        if isinstance(scores, _Ceiling):
            self._record(len(passages), started, "degraded:ceiling")
            return tuple(passages)
        ordered, input_tokens = scores
        self._record(len(passages), started, "reordered", input_tokens=input_tokens)
        return ordered

    def _record(
        self, candidates: int, started: float, outcome: str, *, input_tokens: int | None = None
    ) -> None:
        _log(
            backend="hosted",
            model=self.model,
            candidates=candidates,
            latency_ms=elapsed_ms(started, time.monotonic()),
            outcome=outcome,
            input_tokens=input_tokens,
        )

    async def _score(
        self, query: str, passages: Sequence[Passage], charge: Charge | None, *, timeout: float
    ) -> tuple[tuple[Passage, ...], int | None] | _Ceiling | None:
        """The scores, mapped back onto `passages`, or `None` where the body is unusable, or
        `CEILING` where the call would not fit the student's ceiling and was never made.

        `None` rather than an exception for a well-formed-HTTP-but-wrong-body response, so the
        caller records it as a contract failure rather than a transport one.
        """
        key = self.credential.resolve()
        route = f"{self.base_url.rstrip('/')}/rerank"
        body: dict[str, Any] = {
            "model": self.model,
            "query": query,
            "documents": [passage.text for passage in passages],
            "top_n": len(passages),
            "provider": dict(GATEWAY_DATA_POLICY),
        }
        assert self.http_client is not None  # narrowed by __post_init__
        # `record` is set only where this route bills per token; an unbilled route charges
        # nobody, whoever asked.
        recorder = None if self.record is None else (charge or self.record)

        clearing = charge if isinstance(charge, ClearingCharge) and self.record else None
        # A hedged attempt can be billed twice, so that is what each one is cleared for.
        sends = 2 if self.hedge_seconds is not None and self.hedge_seconds < timeout else 1
        estimate = sends * (count_text(query) + sum(count_text(p.text) for p in passages))

        last_status: int | None = None
        for attempt in range(1, self.max_retries + 2):
            if attempt > 1 and self.allowed is not None and await self.allowed() is not None:
                return None
            occurred_at = datetime.now(UTC)
            clearance = (
                None
                if clearing is None
                else await clearing.clear(
                    model=self.model, estimated_input_tokens=estimate, at=occurred_at
                )
            )
            if clearance is not None and not clearance.allowed:
                return CEILING
            try:
                response, also_completed = await self._post(
                    route, {"Authorization": f"Bearer {key}"}, body, timeout
                )
            except BaseException as error:
                # It may have been answered and billed with nobody left to read the receipt.
                if clearing is not None and clearance is not None:
                    await asyncio.shield(clearing.conclude(clearance, billed=True))
                if isinstance(error, httpx2.TimeoutException):
                    raise TimeoutError from error
                if isinstance(error, httpx2.HTTPError):
                    raise RuntimeError(f"The hosted rerank call failed: {error}") from error
                raise

            # Every response that completed was billed, the one used and any duplicate that
            # finished beside it, so each receipt is charged.
            receipts = [
                await self._charge(completed, recorder, occurred_at)
                for completed in (response, *also_completed)
            ]
            if clearing is not None and clearance is not None:
                await clearing.conclude(
                    clearance,
                    # A refusal ran nothing. A `5xx` may still be billed for the prompt (the
                    # gateway says so), and an answer that hid its bill may have been: both stay
                    # on the record at this attempt's bound (§32.110).
                    billed=response.status_code >= SERVER_ERROR
                    or (response.status_code == 200 and not all(receipts)),
                )

            if response.status_code == 200:
                return _ordered(response.json(), passages)
            last_status = response.status_code
            if response.status_code not in RETRYABLE_STATUSES or attempt == self.max_retries + 1:
                break
            await asyncio.sleep(BACKOFF_BASE_SECONDS * (2**attempt))

        # Unreachable in configuration and kept as the loop's only exit: `max_retries` is
        # non-negative, so the last attempt always breaks or returns above. It exists because
        # mypy cannot see that from the type, and it names the status an operator would need.
        raise RuntimeError(  # pragma: no cover — the loop always breaks on its last attempt
            f"The hosted rerank route answered {last_status} after {self.max_retries + 1} attempts."
        )

    async def _post(
        self, route: str, headers: Mapping[str, str], body: Mapping[str, Any], timeout: float
    ) -> tuple[httpx2.Response, tuple[httpx2.Response, ...]]:
        """One rerank request, hedged: the response used, and any other that also completed.

        **Why hedge.** A rerank's latency is the provider's, not its payload's. In the
        2026-10-22 replay of all 211 gold turns, two-document book-library reranks ran from
        0.4 s to the 5 s ceiling. A slow first rerank also leaves the academic rung less of its
        deadline, so its own rerank timed out. The same small rerank measured 0.31 s at the
        median on a warm connection and 0.71 s on a new one. The tail is a spike in one
        request, not a property of the call.

        So when the first request has not answered after `hedge_seconds`, a duplicate is sent,
        and whichever answers first is used. Simulated over the replay's latencies, hedging at
        1.5 s cut five-second outcomes from 3.7% to 0.3% of library reranks, and from 8.7% to
        0.7% of academic ones. A duplicate goes out on about a fifth of calls. The order a
        rerank returns is unchanged, so quality is untouched.

        **Every completed response is returned**, so its receipt is charged. A request
        cancelled in flight returns none, exactly as a timed-out call never has.
        """
        assert self.http_client is not None  # narrowed by __post_init__
        client = self.http_client

        def send() -> asyncio.Future[httpx2.Response]:
            return asyncio.ensure_future(
                client.post(route, headers=dict(headers), json=dict(body), timeout=timeout)
            )

        first = send()
        if self.hedge_seconds is None or self.hedge_seconds >= timeout:
            return await first, ()
        sent = [first]
        try:
            done, _ = await asyncio.wait(sent, timeout=self.hedge_seconds)
            if done:
                return first.result(), ()
            logger.info(
                "Hosted rerank hedged: no answer after the hedge delay",
                extra={"reranker_model": self.model, "reranker_hedge_seconds": self.hedge_seconds},
            )
            sent.append(send())
            pending: set[asyncio.Future[httpx2.Response]] = set(sent)
            failure: BaseException | None = None
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                answered = [task for task in sent if task in done and task.exception() is None]
                if answered:
                    return answered[0].result(), tuple(task.result() for task in answered[1:])
                failure = failure or next(task.exception() for task in done if task.exception())
            assert failure is not None  # every request ended, and none answered
            raise failure
        finally:
            for task in sent:
                if not task.done():
                    task.cancel()

    async def _charge(
        self,
        response: httpx2.Response,
        recorder: Callable[[ModelCall], Awaitable[None]] | None,
        occurred_at: datetime,
    ) -> bool:
        """Charge one response's billed receipt to `recorder`, if this route bills. Returns
        whether its bill was known.

        Shielded once started: a receipt the provider returned is a cost Eulen incurred, and a
        cancellation arriving mid-write must not leave it unrecorded.
        """
        if recorder is None:
            return True
        try:
            receipt = response.json()
        except ValueError:
            receipt = None
        tokens = _billed_tokens(receipt)
        if type(tokens) is int and tokens >= 0:
            recording = asyncio.ensure_future(
                recorder(
                    ModelCall(
                        purpose=ComputePurpose.RERANKING,
                        model_requested=self.model,
                        occurred_at=occurred_at,
                        input_tokens=tokens,
                    )
                )
            )
            try:
                await asyncio.shield(recording)
            except asyncio.CancelledError:
                await recording
                raise
            return True
        logger.warning(
            "Hosted rerank cost unverified: provider usage unavailable",
            extra={"reranker_model": self.model, "reranker_status": response.status_code},
        )
        return False

    async def aclose(self) -> None:
        """Release the connection pool this client opened for itself, if any.

        Never closes a shared client it did not open — the same rule `VisualEmbeddingClient`
        follows, because closing a pool a caller still owns would break every other user of it.
        """
        if self._owns_client and self.http_client is not None:
            await self.http_client.aclose()


def _billed_tokens(payload: Any) -> int | None:
    """The input tokens a rerank response says were billed (`usage.total_tokens`), or `None`
    where it does not say."""
    usage = payload.get("usage") if isinstance(payload, dict) else None
    tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
    return tokens if type(tokens) is int and tokens >= 0 else None


def _ordered(
    payload: Any, passages: Sequence[Passage]
) -> tuple[tuple[Passage, ...], int | None] | None:
    """A rerank response body, mapped onto `passages`, or `None` where it is unusable.

    The gateway's shape: an indexed `{"results": [{"index": i, "relevance_score": s}, ...]}`.
    Anything else — a missing list, a count that does not match the candidate set, an
    out-of-range or repeated index — is `None`, which the caller turns into a degradation
    rather than a guess.
    """
    if not isinstance(payload, dict):
        return None
    tokens = _billed_tokens(payload)
    results = payload.get("results")
    if not isinstance(results, list):
        return None
    if len(results) != len(passages):
        logger.info(
            "Hosted rerank returned a different number of results; keeping the produced order"
        )
        return None
    indexed: list[tuple[int, float]] = []
    seen: set[int] = set()
    for entry in results:
        if not isinstance(entry, dict):
            return None
        rank = entry.get("index")
        if type(rank) is not int or not 0 <= rank < len(passages) or rank in seen:
            return None
        seen.add(rank)
        indexed.append((rank, _number(entry.get("relevance_score"))))

    ordered: list[Passage] = []
    for index, score in sorted(indexed, key=lambda entry: -entry[1]):
        ordered.append(replace(passages[index], score=score))
    return tuple(ordered), tokens


def _number(value: object) -> float:
    """A score, with anything non-numeric read as zero — the same treatment
    `candidate_ranking._relevance` gives a `nan`, so a route that answered with one cannot make
    the order depend on an unfalsifiable comparison."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    number = float(value)
    return number if number == number and number not in (float("inf"), float("-inf")) else 0.0


class CrossEncoderReranker:
    """§10.5's rerank stage, through `rerankers`, in-process.

    One instance per process, holding the loaded model. The library is addressed through
    its own facade rather than a specific backend so the model identifier stays
    configuration (§30.3) — a change from one cross-encoder to another is a variable, not
    a dependency swap.

    **The escape hatch rather than the default.** This path needs a transformer runtime on
    the request host and, on CPU, the ~2.4 s per candidate the module docstring records; a
    deployment is better served by the hosted route on the model gateway.
    It exists because "a model without an endpoint" is a real configuration, not a mistake.
    """

    def __init__(
        self,
        model: str,
        *,
        model_type: str | None = None,
        timeout_seconds: float = 5.0,
    ) -> None:
        self._model = model
        self._model_type = model_type
        self._timeout = timeout_seconds
        self._ranker: Any | None = None
        self._unavailable = False

    def _load(self) -> Any | None:
        """The loaded cross-encoder, or `None` where it cannot be had.

        **A model that will not load disables the stage permanently rather than being
        retried per turn.** A missing backend extra or an unreachable weights host does not
        become reachable between two turns of one process, and retrying would put a failed
        download in front of every grounded question for the life of the deployment. The
        failure is logged once; ordering degrades to what the four stages in front of it
        produced.
        """
        if self._ranker is not None or self._unavailable:
            return self._ranker
        try:
            from rerankers import Reranker as RerankerFactory

            self._ranker = (
                RerankerFactory(self._model, model_type=self._model_type)
                if self._model_type
                else RerankerFactory(self._model)
            )
        except Exception:
            self._unavailable = True
            logger.warning(
                "Cross-encoder could not be loaded; ranking without the rerank stage",
                exc_info=True,
                extra={"reranker_model": self._model},
            )
        return self._ranker

    async def rerank(
        self,
        query: str,
        passages: Sequence[Passage],
        *,
        charge: Charge | None = None,
        deadline: float | None = None,
    ) -> tuple[Passage, ...]:
        """Reorder `passages` for `query`, or leave them as they are. In-process inference has
        no provider receipt, so `charge` is never called.

        Every failure path returns the input order — including the deadline below, which
        exists so a CPU-bound pass that cannot finish inside the budget degrades the ordering
        instead of consuming the rung's whole allowance and reporting retrieval as an `error`.
        The bound is this object's own timeout or what the caller has left, whichever is shorter
        (`bounded`).
        """
        if not passages:
            return ()
        ranker = self._load()
        if ranker is None:
            return tuple(passages)
        started = time.monotonic()
        budget = bounded(self._timeout, deadline)
        if budget < MINIMUM_RERANK_SECONDS:
            self._record(len(passages), started, "degraded:no_time")
            return tuple(passages)
        try:
            ordered = await asyncio.wait_for(
                asyncio.to_thread(self._rank, ranker, query, passages),
                timeout=budget,
            )
        except TimeoutError:
            logger.warning(
                "Cross-encoder rerank exceeded its budget; keeping the hybrid order",
                extra={"reranker_model": self._model},
            )
            self._record(len(passages), started, "degraded:timeout")
            return tuple(passages)
        except Exception:
            logger.warning("Cross-encoder rerank failed; keeping the hybrid order", exc_info=True)
            self._record(len(passages), started, "degraded:error")
            return tuple(passages)
        if ordered is None:
            self._record(len(passages), started, "degraded:contract")
            return tuple(passages)
        self._record(len(passages), started, "reordered")
        return ordered

    def _record(self, candidates: int, started: float, outcome: str) -> None:
        _log(
            backend="local",
            model=self._model,
            candidates=candidates,
            latency_ms=elapsed_ms(started, time.monotonic()),
            outcome=outcome,
        )

    def _rank(
        self, ranker: Any, query: str, passages: Sequence[Passage]
    ) -> tuple[Passage, ...] | None:
        """The synchronous library call, run in a worker thread.

        `doc_ids` are indices into `passages` rather than chunk ids, because the library
        returns its own result objects and the only thing this code needs back from them is
        *which* candidate each one was. Reading an index is exact; matching on text would
        collide whenever two chunks of one page share a sentence.

        Returns `None` where the library changed the candidate count: a reranker that
        dropped candidates would silently shrink the selection, and §10.5 asks it to
        *reorder* top ~50 into top k rather than to filter. The caller's own `top_k` is what
        filters.
        """
        results = ranker.rank(
            query=query,
            docs=[passage.text for passage in passages],
            doc_ids=list(range(len(passages))),
        )
        ordered: list[Passage] = []
        for result in results.results:
            index = int(result.doc_id)
            score = getattr(result, "score", None)
            passage = passages[index]
            ordered.append(passage if score is None else replace(passage, score=float(score)))
        if len(ordered) != len(passages):
            logger.info(
                "Cross-encoder returned a different number of candidates; keeping the hybrid order"
            )
            return None
        return tuple(ordered)


def build(
    *,
    model: str | None,
    model_type: str | None = None,
    base_url: str | None = None,
    credential: CredentialReference | None = None,
    timeout_seconds: float = 5.0,
    max_retries: int = 2,
    http_client: httpx2.AsyncClient | None = None,
    record: Callable[[ModelCall], Awaitable[None]] | None = None,
    allowed: Callable[[], Awaitable[str | None]] | None = None,
    hedge_seconds: float | None = None,
) -> Reranker:
    """The rerank stage this deployment has (§32.44).

    Returns a real implementation either way, rather than `None`: the caller's pipeline
    has five stages and a `None` would make one of them an `if` at the call site, which is
    how a stage gets skipped somewhere and not somewhere else.

    Selection is by configuration, in the order that keeps a hosted deployment from silently
    falling back to CPU inference:

    1. `base_url` **and** `model` **and** `credential` → the hosted route on the gateway.
    2. `model` alone → the local in-process cross-encoder through `rerankers`.
    3. neither → `NoReranker`, the honest absent state.
    """
    if base_url is not None and model is not None:
        if credential is None:
            raise ValueError(
                "A hosted reranker needs a credential reference; build it from the settings "
                "surface rather than holding a key (§9.3, §21.1)."
            )
        return HostedReranker(
            base_url=base_url,
            model=model,
            credential=credential,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            http_client=http_client,
            record=record,
            allowed=allowed,
            hedge_seconds=hedge_seconds,
        )
    if model is not None:
        return CrossEncoderReranker(model, model_type=model_type, timeout_seconds=timeout_seconds)
    return NoReranker()


__all__ = [
    "BACKOFF_BASE_SECONDS",
    "CEILING",
    "DEADLINE_MARGIN_SECONDS",
    "MINIMUM_RERANK_SECONDS",
    "ORDERED_OUTCOMES",
    "RETRYABLE_STATUSES",
    "Charge",
    "ClearingCharge",
    "CrossEncoderReranker",
    "HostedReranker",
    "NoReranker",
    "Reranker",
    "bounded",
    "build",
]
