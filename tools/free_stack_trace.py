"""Observed provider calls: what each one did, how long it took, and whether it can be trusted.

The tuning campaign asked a provider and recorded a list. A provider that refused, one that timed
out and one that had nothing to say all produced the same empty list, so "arXiv contributes nothing"
and "arXiv was never asked" were indistinguishable in the evidence — and an arm's latency was one
number for six providers. This module is the layer that removes both.

**Every call ends in exactly one `Outcome`**, and only two of them are a *measurement*:

| outcome | meaning | a measurement? |
|---|---|---|
| `answered` | the provider replied and Eulen kept at least one work | yes |
| `empty` | the provider replied and Eulen kept nothing | yes — asked, and had nothing |
| `rate_limited` | HTTP `429`, `406`, or a `5xx` carrying `Retry-After` | **no** |
| `rejected` | HTTP `401` or `403` | **no** |
| `timed_out`, `failed` | no usable reply | **no** |
| `unavailable` | the deployment cannot call it (no credential) | **no** |
| `unmeasured` | this harness chose not to ask (its circuit was open) | **no** |

A cell that is not a measurement is *missing*, never *zero*. The analysis restricts a provider's
contribution to the queries where it was actually asked, and says how many those were.

**Refusals are honoured, not bypassed.** A `Retry-After` is obeyed up to a bound; a vendor that asks
for longer is left alone and the cell is recorded as it was. There is no proxy rotation, no
`User-Agent` variation and no request the provider's own production code would not make — a number
obtained by defeating a vendor's limiter is a measurement of the workaround, and would be the wrong
thing to cite in a decision about what the vendor does in production.

**Time is split the way `AcademicSource` splits it** (`wait_ms` before the call, `call_ms` inside
it), plus the HTTP exchanges underneath, recorded by an `httpx2` event hook attributed to the call
through a `ContextVar`. Only the host, the path and the status are kept — never the query string,
which is where a credential travels.

The clock, the sleep and the pacing rates are injected, so every path here is tested without a
network and without waiting.
"""

from __future__ import annotations

import asyncio
import contextvars
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

import httpx2

from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.pacing import POLICIES
from eulen.knowledge.external.plans import ProviderPlan
from eulen.knowledge.external.providers import (
    RATE_LIMIT_STATUSES,
    AcademicProvider,
    ProviderError,
    ProviderRateLimitedError,
    ProviderRejectedError,
)
from eulen.knowledge.external.query import QueryPlan
from eulen.knowledge.external.throttle import retry_after_delay
from tools import clients


class Outcome(StrEnum):
    """How one provider call ended. See the module docstring's table."""

    ANSWERED = "answered"
    EMPTY = "empty"
    RATE_LIMITED = "rate_limited"
    REJECTED = "rejected"
    TIMED_OUT = "timed_out"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"
    UNMEASURED = "unmeasured"


MEASURED: Final[frozenset[Outcome]] = frozenset({Outcome.ANSWERED, Outcome.EMPTY})
"""The outcomes that say what the provider returns. Everything else is a missing cell."""

PATH_LIMIT: Final = 200
"""How much of a request path is kept. DOAJ carries the search terms in the path."""


@dataclass(frozen=True, slots=True)
class HttpExchange:
    """One HTTP request/response pair under a provider call.

    No query string and no header other than three read for their meaning: the query string is
    where OpenAlex's and Springer's credentials travel, and `Retry-After` and `Date` are what a
    diagnosis of a refusal needs.
    """

    host: str
    path: str
    status: int | None
    elapsed_ms: int
    retry_after: str | None = None
    server_date: str | None = None
    size: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "path": self.path,
            "status": self.status,
            "elapsed_ms": self.elapsed_ms,
            "retry_after": self.retry_after,
            "server_date": self.server_date,
            "size": self.size,
        }


@dataclass(frozen=True, slots=True)
class Attempt:
    """One try at a provider: its outcome, where its time went, and the exchanges beneath it."""

    outcome: Outcome
    wait_ms: int
    call_ms: int
    status: int | None = None
    retry_after: str | None = None
    failure: str | None = None
    """The exception class that ended the attempt, never its message (§21.1)."""

    exchanges: tuple[HttpExchange, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "wait_ms": self.wait_ms,
            "call_ms": self.call_ms,
            "status": self.status,
            "retry_after": self.retry_after,
            "failure": self.failure,
            "exchanges": [exchange.as_dict() for exchange in self.exchanges],
        }


@dataclass(frozen=True, slots=True)
class CallRecord:
    """A provider asked once for one query, however many attempts that took."""

    provider: str
    outcome: Outcome
    attempts: tuple[Attempt, ...]
    candidates: tuple[ExternalCandidate, ...] = ()
    started_at: datetime | None = None
    note: str | None = None

    @property
    def measured(self) -> bool:
        return self.outcome in MEASURED

    @property
    def wait_ms(self) -> int:
        """Pacer wait summed over attempts — Eulen's own pacing, not the vendor."""
        return sum(attempt.wait_ms for attempt in self.attempts)

    @property
    def call_ms(self) -> int | None:
        """The vendor's answer time on the attempt that decided the outcome, or `None` if it was
        never asked. The last attempt, not the sum: a retry after a `429` is a second question,
        and the time it took to be refused the first time says nothing about how long the vendor
        takes to answer."""
        return self.attempts[-1].call_ms if self.attempts else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "outcome": self.outcome.value,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "wait_ms": self.wait_ms,
            "call_ms": self.call_ms,
            "note": self.note,
            "attempts": [attempt.as_dict() for attempt in self.attempts],
        }


@dataclass(frozen=True, slots=True)
class Retry:
    """How long a refusal is worth waiting out.

    `rate_limited_attempts` bounds tries after `429`/`406`; `transient_attempts` bounds tries after
    a timeout or a plain failure. A `Retry-After` longer than `max_wait_seconds` is not waited for:
    the cell is recorded as refused and the circuit decides what happens next.
    """

    rate_limited_attempts: int = 3
    transient_attempts: int = 2
    max_wait_seconds: float = 120.0
    backoff_seconds: tuple[float, ...] = (10.0, 30.0, 90.0)
    transient_delay_seconds: float = 5.0

    def __post_init__(self) -> None:
        if min(self.rate_limited_attempts, self.transient_attempts) < 1:
            raise ValueError("a provider is asked at least once")


DEFAULT_RETRY: Final = Retry()
"""Three tries after a refusal, two after a transient failure, and never more than two minutes of
waiting on any one `Retry-After`."""

NO_RETRY: Final = Retry(rate_limited_attempts=1, transient_attempts=1)
"""One try and no waiting: the gate asks whether a provider answers *now*."""


class Pacer:
    """Per-provider pacing at the rate the deployment paces the same provider.

    Rates come from `pacing.POLICIES` — the production table — rather than from figures written
    into the harness, so a measurement is taken at the pace the product runs at. A `single_flight`
    provider (arXiv) is additionally serialised, because its terms ask for one connection at a
    time and spacing call *starts* does not by itself guarantee that.
    """

    def __init__(
        self,
        providers: Mapping[str, bool],
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._monotonic = monotonic
        self._sleep = sleep
        self._interval: dict[str, float] = {}
        self._next: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._flight: dict[str, asyncio.Semaphore | None] = {}
        for name, authenticated in providers.items():
            policy = POLICIES[name]
            rate = (
                policy.keyed_rate_per_second
                if authenticated and policy.keyed_rate_per_second is not None
                else policy.rate_per_second
            )
            self._interval[name] = 1.0 / rate
            self._next[name] = 0.0
            self._locks[name] = asyncio.Lock()
            self._flight[name] = asyncio.Semaphore(1) if policy.single_flight else None

    def interval(self, provider: str) -> float:
        """Seconds between call starts for `provider`."""
        return self._interval[provider]

    async def acquire(self, provider: str) -> None:
        """Wait until `provider` may be called."""
        async with self._locks[provider]:
            now = self._monotonic()
            wait = max(0.0, self._next[provider] - now)
            self._next[provider] = max(now, self._next[provider]) + self._interval[provider]
        if wait:
            await self._sleep(wait)

    def flight(self, provider: str) -> asyncio.Semaphore | None:
        """The single-connection guard for a provider that requires one, else `None`."""
        return self._flight[provider]


class Circuit:
    """Stops asking a provider that keeps refusing, and lets it back in after a rest.

    Opens after `open_after` consecutive calls that ended `rate_limited` even after their retries.
    While open, `allow` refuses, so a sweep records the provider's cells as `unmeasured` instead of
    spending its time — and the vendor's patience — on requests that will be refused. After
    `cooldown_seconds` exactly one probe is let through; a measurement closes the circuit and a
    refusal re-opens it for another full rest.
    """

    def __init__(
        self,
        *,
        open_after: int = 3,
        cooldown_seconds: float = 600.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._open_after = open_after
        self._cooldown = cooldown_seconds
        self._monotonic = monotonic
        self._streak: dict[str, int] = {}
        self._opened: dict[str, float] = {}
        self._probing: set[str] = set()

    def allow(self, provider: str) -> bool:
        opened = self._opened.get(provider)
        if opened is None:
            return True
        if self._monotonic() - opened < self._cooldown or provider in self._probing:
            return False
        self._probing.add(provider)
        return True

    def record(self, provider: str, outcome: Outcome) -> None:
        self._probing.discard(provider)
        if outcome in MEASURED:
            self._streak[provider] = 0
            self._opened.pop(provider, None)
            return
        if outcome is not Outcome.RATE_LIMITED:
            return
        self._streak[provider] = self._streak.get(provider, 0) + 1
        if self._streak[provider] >= self._open_after or provider in self._opened:
            self._opened[provider] = self._monotonic()

    def is_open(self, provider: str) -> bool:
        return provider in self._opened


@dataclass(slots=True)
class Trace:
    """The exchanges of the attempt currently running in this task."""

    exchanges: list[HttpExchange] = field(default_factory=list)


_CURRENT: Final[contextvars.ContextVar[Trace | None]] = contextvars.ContextVar(
    "free_stack_trace", default=None
)
_STARTED: Final = "free_stack_trace_started"


async def _on_request(request: httpx2.Request) -> None:
    request.extensions[_STARTED] = time.monotonic()


async def _on_response(response: httpx2.Response) -> None:
    """Record one exchange against the attempt that made it, if there is one.

    The body is read here so the elapsed time covers it: a provider whose headers arrive at once
    and whose body takes four seconds is a slow provider.
    """
    trace = _CURRENT.get()
    if trace is None:
        return
    await response.aread()
    started = response.request.extensions.get(_STARTED)
    elapsed = int((time.monotonic() - started) * 1000) if isinstance(started, float) else 0
    trace.exchanges.append(
        HttpExchange(
            host=response.request.url.host,
            path=response.request.url.path[:PATH_LIMIT],
            status=response.status_code,
            elapsed_ms=max(0, elapsed),
            retry_after=response.headers.get("retry-after"),
            server_date=response.headers.get("date"),
            size=len(response.content),
        )
    )


def web(**options: Any) -> httpx2.AsyncClient:
    """`tools.clients.web` with exchange recording switched on.

    Resolved through the `clients` module at call time, so a test that answers the harness's
    network from recordings (`tests/tools/recorded.py`) answers this client too.
    """
    hooks: dict[str, list[Callable[..., Awaitable[None]]]] = {
        name: list(functions)
        for name, functions in (options.pop("event_hooks", None) or {}).items()
    }
    hooks.setdefault("request", []).append(_on_request)
    hooks.setdefault("response", []).append(_on_response)
    return clients.web(event_hooks=hooks, **options)


HOST_PROVIDER: Final[Mapping[str, str]] = {
    "api.openalex.org": "openalex",
    "doaj.org": "doaj",
    "api.crossref.org": "crossref",
    "eutils.ncbi.nlm.nih.gov": "pubmed",
    "export.arxiv.org": "arxiv",
    "api.springernature.com": "springer",
    "api.core.ac.uk": "core",
    "api.semanticscholar.org": "semanticscholar",
}
"""Which provider a host belongs to — how a shared capture is divided among concurrent providers."""

_TIMEOUT_CLASSES: Final = frozenset(
    {
        "ReadTimeout",
        "ConnectTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "TimeoutException",
        "TimeoutError",
    }
)


@contextmanager
def capture() -> Iterator[Trace]:
    """Record every HTTP exchange made under this block, whichever task makes it.

    For code this module does not wrap — the tuning campaign's `before` arm, whose provider calls
    are closures that swallow a non-200 into an empty list. Tasks spawned inside the block inherit
    the same trace, so the exchanges of six concurrent providers land in one list and
    `HOST_PROVIDER` divides them afterwards.
    """
    trace = Trace()
    token = _CURRENT.set(trace)
    try:
        yield trace
    finally:
        _CURRENT.reset(token)


def outcome_of(
    exchanges: Sequence[HttpExchange],
    *,
    produced: int,
    exception: str | None = None,
    no_match_status: int | None = None,
) -> tuple[Outcome, int | None, str | None]:
    """`(outcome, status, retry-after)` for a provider whose calls were made by code that only
    reported a list — read from the HTTP it made rather than from what that code returned.

    The first refusing exchange decides: a provider that took two requests and had the second
    refused was refused. `Retry-After` on a `5xx` is a request to slow down, exactly as
    `providers.raise_for_status` reads it. With no exchange at all the provider made no request —
    `unavailable`, because nothing was learned about it.

    `no_match_status` is the status a provider answers a query with no hits by (Springer's `404`):
    an exchange with it is an answer — the collection was searched — and is not read as a refusal.
    """
    last = exchanges[-1] if exchanges else None
    for exchange in exchanges:
        if exchange.status is None or exchange.status < 400:
            continue
        if exchange.status == no_match_status:
            continue
        if exchange.status in RATE_LIMIT_STATUSES or (
            exchange.status >= 500 and exchange.retry_after
        ):
            return Outcome.RATE_LIMITED, exchange.status, exchange.retry_after
        if exchange.status in (401, 403):
            return Outcome.REJECTED, exchange.status, None
        return Outcome.FAILED, exchange.status, None
    status = last.status if last else None
    if exception is not None:
        return (
            Outcome.TIMED_OUT if exception in _TIMEOUT_CLASSES else Outcome.FAILED,
            status,
            None,
        )
    if not exchanges:
        return Outcome.UNAVAILABLE, None, None
    return (Outcome.ANSWERED if produced else Outcome.EMPTY), status, None


def _classify(error: BaseException) -> tuple[Outcome, int | None, str | None, str]:
    """`(outcome, http status, retry-after, exception class)` for a provider's failure."""
    if isinstance(error, ProviderRateLimitedError):
        return Outcome.RATE_LIMITED, error.status, error.retry_after, type(error).__name__
    if isinstance(error, ProviderRejectedError):
        return Outcome.REJECTED, error.status, None, type(error).__name__
    cause = error.__cause__
    if isinstance(error, TimeoutError | httpx2.TimeoutException) or isinstance(
        cause, TimeoutError | httpx2.TimeoutException
    ):
        return Outcome.TIMED_OUT, None, None, type(cause or error).__name__
    return Outcome.FAILED, None, None, type(cause or error).__name__


async def _attempt(
    provider: AcademicProvider,
    plan: QueryPlan,
    *,
    policy: ProviderPlan,
    language: str,
    limit: int,
    timeout: float,
    pacer: Pacer,
) -> tuple[Attempt, tuple[ExternalCandidate, ...]]:
    """One paced, traced call. Never raises a provider's failure — it is the result."""
    waited = time.monotonic()
    guard = pacer.flight(provider.name)
    if guard is not None:
        await guard.acquire()
    try:
        await pacer.acquire(provider.name)
        wait_ms = int((time.monotonic() - waited) * 1000)
        trace = Trace()
        token = _CURRENT.set(trace)
        called = time.monotonic()
        try:
            candidates = await provider.search(
                plan, policy=policy, language=language, limit=limit, timeout=timeout
            )
        except (ProviderError, TimeoutError, httpx2.HTTPError) as error:
            outcome, status, retry_after, failure = _classify(error)
            return (
                Attempt(
                    outcome=outcome,
                    wait_ms=wait_ms,
                    call_ms=int((time.monotonic() - called) * 1000),
                    status=status if status is not None else _last_status(trace),
                    retry_after=retry_after,
                    failure=failure,
                    exchanges=tuple(trace.exchanges),
                ),
                (),
            )
        finally:
            _CURRENT.reset(token)
        return (
            Attempt(
                outcome=Outcome.ANSWERED if candidates else Outcome.EMPTY,
                wait_ms=wait_ms,
                call_ms=int((time.monotonic() - called) * 1000),
                status=_last_status(trace),
                exchanges=tuple(trace.exchanges),
            ),
            candidates,
        )
    finally:
        if guard is not None:
            guard.release()


def _last_status(trace: Trace) -> int | None:
    return trace.exchanges[-1].status if trace.exchanges else None


async def observe(
    provider: AcademicProvider,
    plan: QueryPlan,
    *,
    policy: ProviderPlan,
    language: str,
    limit: int,
    timeout: float,
    pacer: Pacer,
    retry: Retry = DEFAULT_RETRY,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> CallRecord:
    """Ask `provider` once for `plan`, retrying what is worth retrying, and record everything.

    `rate_limited` is retried after the vendor's own `Retry-After` when it gave one (bounded by
    `retry.max_wait_seconds`), else after the configured backoff; a `Retry-After` longer than the
    bound ends the attempts, because waiting it out would stall the sweep for a vendor that has
    said it wants longer. `timed_out` and `failed` get one more try after a short pause. `rejected`
    is never retried: a credential or an identity that was refused is refused again.
    """
    started_at = now()
    attempts: list[Attempt] = []
    while True:
        attempt, candidates = await _attempt(
            provider,
            plan,
            policy=policy,
            language=language,
            limit=limit,
            timeout=timeout,
            pacer=pacer,
        )
        attempts.append(attempt)
        delay = _delay_before_retry(attempt, tried=len(attempts), retry=retry)
        if delay is None:
            return CallRecord(
                provider=provider.name,
                outcome=attempt.outcome,
                attempts=tuple(attempts),
                candidates=candidates,
                started_at=started_at,
            )
        await sleep(delay)


def _delay_before_retry(attempt: Attempt, *, tried: int, retry: Retry) -> float | None:
    """Seconds to wait before another try, or `None` to stop."""
    if attempt.outcome is Outcome.RATE_LIMITED:
        if tried >= retry.rate_limited_attempts:
            return None
        stated = retry_after_delay(attempt.retry_after)
        if stated is not None:
            seconds = stated.total_seconds()
            return seconds if seconds <= retry.max_wait_seconds else None
        schedule = retry.backoff_seconds
        return min(schedule[min(tried - 1, len(schedule) - 1)], retry.max_wait_seconds)
    if attempt.outcome in (Outcome.TIMED_OUT, Outcome.FAILED):
        return retry.transient_delay_seconds if tried < retry.transient_attempts else None
    return None


def skipped(provider: str, outcome: Outcome, note: str, *, at: datetime) -> CallRecord:
    """A provider that was not asked, and why — a missing cell with its reason attached."""
    if outcome in MEASURED:
        raise ValueError("a provider that was not asked has no measurement")
    return CallRecord(provider=provider, outcome=outcome, attempts=(), started_at=at, note=note)


__all__ = [
    "DEFAULT_RETRY",
    "HOST_PROVIDER",
    "MEASURED",
    "NO_RETRY",
    "Attempt",
    "CallRecord",
    "Circuit",
    "HttpExchange",
    "Outcome",
    "Pacer",
    "Retry",
    "Trace",
    "capture",
    "observe",
    "outcome_of",
    "skipped",
    "web",
]
