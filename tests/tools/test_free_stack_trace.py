"""Observed provider calls (C4): every outcome is told apart, and none is bypassed.

The providers are the production classes over a recorded transport, so what is exercised is the
real classification of `429`, `406`, `403`, a timeout and a server error — the statuses the tuning
campaign collapsed into one empty list. Time is injected, so a backoff of ninety seconds costs the
test nothing.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest

from eulen.knowledge.external import plans, query
from eulen.knowledge.external.providers import AcademicProvider
from eulen.knowledge.external.providers.arxiv import ArxivProvider
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from tests.eulen.knowledge.external.test_providers import ARXIV_ATOM
from tests.tools.recorded import CROSSREF_ITEM
from tools import clients
from tools import free_stack_trace as trace
from tools.free_stack_trace import (
    NO_RETRY,
    Circuit,
    Outcome,
    Pacer,
    Retry,
    observe,
    skipped,
)

Handler = Callable[[httpx2.Request], httpx2.Response]

EMPTY_FEED = '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>'


class Sleeps:
    """A `sleep` that records what it was asked for and returns at once."""

    def __init__(self) -> None:
        self.seconds: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.seconds.append(seconds)


def install(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> None:
    def build(**options: Any) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(handler), **options)

    monkeypatch.setattr(clients, "web", build)


def plan_and_policy(provider: AcademicProvider) -> tuple[query.QueryPlan, Any]:
    return (
        query.build("photosynthesis in plants", language="en"),
        plans.ProviderPlan(provider.name, "en", 1.0, ("strict",), max_calls=1),
    )


async def ask(
    provider: AcademicProvider,
    *,
    retry: Retry = trace.DEFAULT_RETRY,
    sleeps: Sleeps | None = None,
) -> trace.CallRecord:
    pacer = Pacer({provider.name: False}, sleep=Sleeps())
    question, policy = plan_and_policy(provider)
    return await observe(
        provider,
        question,
        policy=policy,
        language="en",
        limit=5,
        timeout=1.0,
        pacer=pacer,
        retry=retry,
        sleep=sleeps if sleeps is not None else Sleeps(),
    )


def scripted(*responses: Callable[[], httpx2.Response]) -> Handler:
    """A handler that answers its recordings in order, and the last one for ever after."""
    remaining = list(responses)

    def handler(request: httpx2.Request) -> httpx2.Response:
        step = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return step()

    return handler


def feed() -> httpx2.Response:
    return httpx2.Response(200, text=ARXIV_ATOM, headers={"date": "Wed, 30 Sep 2026 00:41:19 GMT"})


def empty() -> httpx2.Response:
    return httpx2.Response(200, text=EMPTY_FEED)


def status(code: int, **headers: str) -> Callable[[], httpx2.Response]:
    return lambda: httpx2.Response(code, text="", headers=headers)


# ------------------------------------------------------------------- the outcomes ---


async def test_an_answer_is_recorded_with_its_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, scripted(feed))
    async with trace.web() as client:
        record = await ask(ArxivProvider(client))

    assert record.outcome is Outcome.ANSWERED
    assert record.measured
    assert len(record.candidates) == 1
    (attempt,) = record.attempts
    (exchange,) = attempt.exchanges
    assert (exchange.host, exchange.path, exchange.status) == (
        "export.arxiv.org",
        "/api/query",
        200,
    )
    assert exchange.server_date == "Wed, 30 Sep 2026 00:41:19 GMT"
    assert exchange.size is not None and exchange.size > 0
    assert attempt.wait_ms >= 0 and attempt.call_ms >= 0
    assert record.call_ms == attempt.call_ms


async def test_a_reply_with_nothing_kept_is_empty_and_still_a_measurement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """arXiv was asked and had nothing: that is what `empty` says, and it counts."""
    install(monkeypatch, scripted(empty))
    async with trace.web() as client:
        record = await ask(ArxivProvider(client))

    assert record.outcome is Outcome.EMPTY
    assert record.measured
    assert record.candidates == ()


async def test_no_credential_bearing_query_string_is_ever_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenAlex and Springer carry their keys in the query string; the record keeps the host, the
    path and the status, and nothing after the `?`."""
    install(monkeypatch, scripted(feed))
    async with trace.web() as client:
        record = await ask(ArxivProvider(client))

    serialised = json.dumps(record.as_dict())
    assert "search_query" not in serialised
    assert "max_results" not in serialised
    assert "?" not in serialised


@pytest.mark.parametrize("code", [429, 406])
async def test_a_slow_down_is_rate_limited_not_empty(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """The tuning campaign recorded arXiv's `429` as an empty list. 406 is the same instruction:
    measured, arXiv answered it for minutes and then answered 200 again."""
    install(monkeypatch, scripted(status(code)))
    async with trace.web() as client:
        record = await ask(ArxivProvider(client), retry=NO_RETRY)

    assert record.outcome is Outcome.RATE_LIMITED
    assert not record.measured
    assert record.attempts[0].status == code
    assert record.attempts[0].failure == "ProviderRateLimitedError"


async def test_a_forbidden_is_a_rejection_and_is_never_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps = Sleeps()
    install(monkeypatch, scripted(status(403)))
    async with trace.web() as client:
        record = await ask(ArxivProvider(client), sleeps=sleeps)

    assert record.outcome is Outcome.REJECTED
    assert len(record.attempts) == 1
    assert sleeps.seconds == []
    assert record.attempts[0].status == 403


async def test_a_server_error_fails_once_and_is_tried_once_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps = Sleeps()
    install(monkeypatch, scripted(status(500), feed))
    async with trace.web() as client:
        record = await ask(ArxivProvider(client), sleeps=sleeps)

    assert record.outcome is Outcome.ANSWERED
    assert [attempt.outcome for attempt in record.attempts] == [Outcome.FAILED, Outcome.ANSWERED]
    assert record.attempts[0].status == 500
    assert sleeps.seconds == [Retry().transient_delay_seconds]


async def test_a_persistent_server_error_ends_failed_after_its_bounded_tries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(monkeypatch, scripted(status(503)))
    async with trace.web() as client:
        record = await ask(ArxivProvider(client))

    assert record.outcome is Outcome.FAILED
    assert len(record.attempts) == Retry().transient_attempts


async def test_a_timeout_is_told_apart_from_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("too slow", request=request)

    install(monkeypatch, handler)
    async with trace.web() as client:
        record = await ask(ArxivProvider(client), retry=NO_RETRY)

    assert record.outcome is Outcome.TIMED_OUT
    assert record.attempts[0].failure == "ReadTimeout"
    assert not record.measured


async def test_a_bug_in_a_provider_is_not_recorded_as_a_vendor_failure() -> None:
    """Only the provider family is a verdict on a vendor. The real providers wrap whatever their
    transport raises into a `ProviderError`, so a defect that escapes one is a defect in code, not
    in a vendor — and it must stop the run, not be filed as a failed cell."""

    class Defective:
        name = "arxiv"

        def available(self) -> bool:
            return True

        async def search(self, *_a: object, **_k: object) -> tuple[object, ...]:
            raise RuntimeError("a defect in the provider")

    with pytest.raises(RuntimeError, match="a defect in the provider"):
        await ask(Defective())  # type: ignore[arg-type]


async def test_whatever_a_transport_raises_reaches_the_record_as_a_provider_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The counterpart: the real provider wraps a transport error, so it is a `failed` cell."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise RuntimeError("the transport gave up")

    install(monkeypatch, handler)
    async with trace.web() as client:
        record = await ask(ArxivProvider(client), retry=NO_RETRY)

    assert record.outcome is Outcome.FAILED
    assert record.attempts[0].failure == "RuntimeError"


# ------------------------------------------------------------- honouring a refusal ---


async def test_a_stated_retry_after_is_obeyed_and_the_retry_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps = Sleeps()
    install(monkeypatch, scripted(status(429, **{"retry-after": "7"}), feed))
    async with trace.web() as client:
        record = await ask(ArxivProvider(client), sleeps=sleeps)

    assert record.outcome is Outcome.ANSWERED
    assert [attempt.outcome for attempt in record.attempts] == [
        Outcome.RATE_LIMITED,
        Outcome.ANSWERED,
    ]
    assert record.attempts[0].retry_after == "7"
    assert sleeps.seconds == [7.0]
    assert record.attempts[0].exchanges[0].retry_after == "7"


async def test_a_refusal_without_a_stated_wait_backs_off_on_the_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps = Sleeps()
    install(monkeypatch, scripted(status(429)))
    async with trace.web() as client:
        record = await ask(ArxivProvider(client), sleeps=sleeps)

    assert record.outcome is Outcome.RATE_LIMITED
    assert len(record.attempts) == Retry().rate_limited_attempts
    assert sleeps.seconds == [10.0, 30.0]


async def test_a_wait_longer_than_the_bound_is_left_alone_not_waited_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The vendor said to come back in ten minutes. That is an instruction to be respected, not
    a delay to be papered over: the cell is recorded as refused and the sweep moves on."""
    sleeps = Sleeps()
    install(monkeypatch, scripted(status(429, **{"retry-after": "600"})))
    async with trace.web() as client:
        record = await ask(ArxivProvider(client), sleeps=sleeps)

    assert record.outcome is Outcome.RATE_LIMITED
    assert len(record.attempts) == 1
    assert sleeps.seconds == []


async def test_a_retry_policy_must_ask_at_least_once() -> None:
    with pytest.raises(ValueError, match="at least once"):
        Retry(rate_limited_attempts=0)


# ---------------------------------------------------------------------- attribution ---


async def test_concurrent_calls_keep_their_own_exchanges(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fan-out asks providers concurrently; each record must hold only its own HTTP."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "export.arxiv.org":
            return httpx2.Response(200, text=ARXIV_ATOM)
        return httpx2.Response(200, json={"message": {"items": [CROSSREF_ITEM]}})

    install(monkeypatch, handler)
    async with trace.web() as client:
        arxiv, crossref = await asyncio.gather(
            ask(ArxivProvider(client)),
            ask(CrossrefProvider(client, contact_email="research@eulen.test")),
        )

    assert {e.host for a in arxiv.attempts for e in a.exchanges} == {"export.arxiv.org"}
    assert {e.host for a in crossref.attempts for e in a.exchanges} == {"api.crossref.org"}


async def test_the_client_keeps_a_callers_own_event_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    async def mine(request: httpx2.Request) -> None:
        seen.append(request.url.host)

    install(monkeypatch, scripted(feed))
    async with trace.web(event_hooks={"request": [mine]}) as client:
        record = await ask(ArxivProvider(client))

    assert seen == ["export.arxiv.org"]
    assert record.attempts[0].exchanges


# ---------------------------------------------------------------------- the record ---


def test_a_record_serialises_to_plain_json() -> None:
    record = trace.CallRecord(
        provider="arxiv",
        outcome=Outcome.RATE_LIMITED,
        attempts=(
            trace.Attempt(
                outcome=Outcome.RATE_LIMITED,
                wait_ms=3,
                call_ms=41,
                status=429,
                retry_after="7",
                failure="ProviderRateLimitedError",
                exchanges=(trace.HttpExchange("export.arxiv.org", "/api/query", 429, 40, "7"),),
            ),
        ),
    )

    payload = json.loads(json.dumps(record.as_dict()))

    assert payload["outcome"] == "rate_limited"
    assert payload["attempts"][0]["exchanges"][0]["retry_after"] == "7"
    assert payload["call_ms"] == 41 and payload["wait_ms"] == 3


def test_a_skipped_provider_has_no_call_time_and_its_reason() -> None:
    record = skipped("arxiv", Outcome.UNMEASURED, "circuit open", at=datetime.now(UTC))

    assert record.call_ms is None and record.wait_ms == 0
    assert record.note == "circuit open"
    assert not record.measured
    with pytest.raises(ValueError, match="no measurement"):
        skipped("arxiv", Outcome.ANSWERED, "cannot be skipped", at=datetime.now(UTC))


# ------------------------------------------------------------------------- pacing ---


async def test_the_pace_is_the_productions_own() -> None:
    pacer = Pacer({"arxiv": False, "pubmed": False, "openalex": False})

    assert pacer.interval("arxiv") == pytest.approx(3.0)
    assert pacer.interval("pubmed") == pytest.approx(1 / 3.0)
    assert Pacer({"pubmed": True}).interval("pubmed") == pytest.approx(0.1)


async def test_a_single_flight_provider_is_serialised_and_others_are_not() -> None:
    pacer = Pacer({"arxiv": False, "openalex": False})

    assert pacer.flight("arxiv") is not None
    assert pacer.flight("openalex") is None


async def test_calls_are_spaced_by_the_interval() -> None:
    clock = [100.0]
    sleeps = Sleeps()
    pacer = Pacer({"arxiv": False}, monotonic=lambda: clock[0], sleep=sleeps)

    await pacer.acquire("arxiv")
    await pacer.acquire("arxiv")
    clock[0] += 1.0
    await pacer.acquire("arxiv")

    # The first call goes at once, the second waits the full interval, the third — a second
    # later, one interval behind the second — waits only what is left of its own.
    assert sleeps.seconds == pytest.approx([3.0, 5.0])


# ------------------------------------------------------------------------- circuit ---


def test_the_circuit_opens_after_consecutive_refusals_and_rests() -> None:
    clock = [0.0]
    circuit = Circuit(open_after=3, cooldown_seconds=600.0, monotonic=lambda: clock[0])

    for _ in range(2):
        circuit.record("arxiv", Outcome.RATE_LIMITED)
    assert circuit.allow("arxiv") and not circuit.is_open("arxiv")

    circuit.record("arxiv", Outcome.RATE_LIMITED)
    assert circuit.is_open("arxiv")
    assert not circuit.allow("arxiv")
    clock[0] = 599.0
    assert not circuit.allow("arxiv")


def test_after_its_rest_exactly_one_probe_is_let_through() -> None:
    clock = [0.0]
    circuit = Circuit(open_after=1, cooldown_seconds=600.0, monotonic=lambda: clock[0])
    circuit.record("arxiv", Outcome.RATE_LIMITED)

    clock[0] = 601.0
    assert circuit.allow("arxiv")
    assert not circuit.allow("arxiv")


def test_a_probe_that_is_refused_reopens_for_a_full_rest() -> None:
    clock = [0.0]
    circuit = Circuit(open_after=1, cooldown_seconds=600.0, monotonic=lambda: clock[0])
    circuit.record("arxiv", Outcome.RATE_LIMITED)
    clock[0] = 601.0
    assert circuit.allow("arxiv")

    circuit.record("arxiv", Outcome.RATE_LIMITED)

    assert not circuit.allow("arxiv")
    clock[0] = 1_200.0
    assert not circuit.allow("arxiv")
    clock[0] = 1_202.0
    assert circuit.allow("arxiv")


def test_a_probe_that_answers_closes_the_circuit() -> None:
    clock = [0.0]
    circuit = Circuit(open_after=1, cooldown_seconds=600.0, monotonic=lambda: clock[0])
    circuit.record("arxiv", Outcome.RATE_LIMITED)
    clock[0] = 601.0
    assert circuit.allow("arxiv")

    circuit.record("arxiv", Outcome.EMPTY)

    assert not circuit.is_open("arxiv")
    assert circuit.allow("arxiv") and circuit.allow("arxiv")


def test_a_measurement_resets_the_streak_and_other_failures_do_not_count() -> None:
    circuit = Circuit(open_after=3)

    circuit.record("arxiv", Outcome.RATE_LIMITED)
    circuit.record("arxiv", Outcome.RATE_LIMITED)
    circuit.record("arxiv", Outcome.ANSWERED)
    circuit.record("arxiv", Outcome.RATE_LIMITED)
    circuit.record("arxiv", Outcome.TIMED_OUT)
    circuit.record("arxiv", Outcome.FAILED)

    assert not circuit.is_open("arxiv")


def test_one_providers_circuit_does_not_close_anothers() -> None:
    circuit = Circuit(open_after=1)
    circuit.record("arxiv", Outcome.RATE_LIMITED)

    assert not circuit.allow("arxiv")
    assert circuit.allow("crossref")


# ------------------------------------------- reading HTTP that other code swallowed ---


def exchange(status: int | None, *, retry_after: str | None = None) -> trace.HttpExchange:
    return trace.HttpExchange("host", "/path", status, 10, retry_after)


@pytest.mark.parametrize(
    ("exchanges", "produced", "exception", "expected"),
    [
        ((exchange(200),), 3, None, Outcome.ANSWERED),
        ((exchange(200),), 0, None, Outcome.EMPTY),
        ((exchange(429),), 0, None, Outcome.RATE_LIMITED),
        ((exchange(406),), 0, None, Outcome.RATE_LIMITED),
        ((exchange(503, retry_after="30"),), 0, None, Outcome.RATE_LIMITED),
        ((exchange(503),), 0, None, Outcome.FAILED),
        ((exchange(403),), 0, None, Outcome.REJECTED),
        ((exchange(401),), 0, None, Outcome.REJECTED),
        ((exchange(404),), 0, None, Outcome.FAILED),
        # PubMed makes two requests; the first refusing decides, whatever the second did.
        ((exchange(200), exchange(429)), 0, None, Outcome.RATE_LIMITED),
        ((exchange(429), exchange(200)), 4, None, Outcome.RATE_LIMITED),
        ((), 0, None, Outcome.UNAVAILABLE),
        ((), 0, "ReadTimeout", Outcome.TIMED_OUT),
        ((), 0, "ConnectError", Outcome.FAILED),
        ((exchange(200),), 0, "ConnectError", Outcome.FAILED),
    ],
)
def test_the_outcome_is_read_from_the_http_when_code_reported_only_a_list(
    exchanges: tuple[trace.HttpExchange, ...],
    produced: int,
    exception: str | None,
    expected: Outcome,
) -> None:
    outcome, _status, _retry_after = trace.outcome_of(
        exchanges, produced=produced, exception=exception
    )

    assert outcome is expected


def test_a_providers_no_match_status_is_an_answer_and_only_that_providers() -> None:
    """Springer answers a query with no hits by a 404. Read as a refusal it would be a missing
    cell for every narrow query; read as an answer it is the empty result it is."""
    no_match = (exchange(404),)

    assert trace.outcome_of(no_match, produced=0, no_match_status=404)[0] is Outcome.EMPTY
    assert trace.outcome_of(no_match, produced=0)[0] is Outcome.FAILED
    assert trace.outcome_of((exchange(500),), produced=0, no_match_status=404)[0] is Outcome.FAILED


def test_the_status_and_retry_after_of_the_deciding_exchange_are_returned() -> None:
    outcome, status, retry_after = trace.outcome_of(
        (exchange(200), exchange(429, retry_after="12")), produced=0
    )

    assert (outcome, status, retry_after) == (Outcome.RATE_LIMITED, 429, "12")


async def test_a_capture_holds_the_exchanges_of_every_task_started_inside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tuning campaign's `before` arm runs six providers as concurrent closures; the capture
    is how their HTTP is read without touching them."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={})

    install(monkeypatch, handler)
    async with trace.web() as client:
        with trace.capture() as captured:
            await asyncio.gather(
                client.get("https://api.openalex.org/works"),
                client.get("https://doaj.org/api/search"),
                client.get("https://export.arxiv.org/api/query"),
            )
        outside = await client.get("https://api.crossref.org/works")

    assert {trace.HOST_PROVIDER[e.host] for e in captured.exchanges} == {
        "openalex",
        "doaj",
        "arxiv",
    }
    assert outside.status_code == 200
    assert len(captured.exchanges) == 3  # the request made after the block is not in it


def test_every_provider_has_a_host_and_only_the_campaigns_providers_do() -> None:
    assert set(trace.HOST_PROVIDER.values()) == {
        "openalex",
        "doaj",
        "crossref",
        "pubmed",
        "arxiv",
        "springer",
        "core",
        "semanticscholar",
    }
