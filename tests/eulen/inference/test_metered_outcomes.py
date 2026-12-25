"""Every outcome the provider could have billed for is filed — and only when it happened.

Two defects meet here, and both are about a line whose presence or absence the provider's
invoice will disagree with.

**A platform call's failure was filed nowhere.** `Turn.complete` records the provider's own
usage on an empty answer and an estimate on a timeout; `PlatformWork.complete` recorded
neither. There is no turn and no reservation behind a Group A call, so the line written
here is the only record that the provider made the call at all.

**A call cancelled while it was still queued was filed as if it had run.** `admit` withdraws
a waiting request rather than sending it, so a cancellation before the provider was reached
has no invoice line and nothing to estimate. Filing the request's full bound there charged
Eulen for a call nobody made.

Admission is the boundary: `admit` is what turns waiting into execution, so it is also the only
honest place to decide which of the two a cancellation belongs to. Past it, how the call failed
says whether it can have been billed (`client.may_have_been_billed`), and a student's turn
answers the same way however it makes the call: whole, structured or streamed.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable

import httpx2
import pytest
from pydantic import BaseModel
from redis.exceptions import ConnectionError as BrokerConnectionError

from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import AbsorbedCause, Attribution
from eulen.inference.client import (
    EmptyResponseError,
    InferenceClient,
    InferenceRequest,
    InterruptedResponseError,
    ProviderError,
    ProviderTimeoutError,
)
from eulen.inference.metered import PlatformWork, ProviderPausedError, Turn
from eulen.inference.structured import StructuredOutput, StructuredOutputError
from eulen.inference.wire import Message
from tests.eulen.inference.conftest import (
    ATTACHMENT_BYTE_BUDGET,
    Recorder,
    build_client,
    completion_payload,
    usage_payload,
)
from tests.eulen.inference.test_admission_degradation import _controller, _Scripts, _within
from tests.eulen.inference.test_metered_accounting import _request as _chat_request
from tests.eulen.inference.test_metered_accounting import _turn


def _platform_request() -> InferenceRequest:
    return InferenceRequest(
        messages=(Message.user("summarise this week's study"),),
        purpose=Purpose.TITLE,
        effort="high",
    )


def _work(client: InferenceClient, scripts: _Scripts | None = None) -> PlatformWork:
    return PlatformWork(
        client=client,
        structured=StructuredOutput(client),
        admission=_controller(scripts if scripts is not None else _Scripts()),
        attachment_byte_budget=ATTACHMENT_BYTE_BUDGET,
    )


class _StallingBody(httpx2.AsyncByteStream):
    """A response that is headed but never finished: the call is in flight."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        await asyncio.sleep(30)  # pragma: no cover - cancelled by the test
        yield b""  # pragma: no cover

    async def aclose(self) -> None:
        return None


def _ends_in(*outcomes: httpx2.Response | Exception) -> Callable[[httpx2.Request], httpx2.Response]:
    """The provider's answers in order: each a response, or the transport failure instead."""
    queue = iter(outcomes)

    def answer(_: httpx2.Request) -> httpx2.Response:
        outcome = next(queue)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return answer


def _stalling_client(recorder: Recorder) -> InferenceClient:
    return build_client(
        lambda _: httpx2.Response(
            200, headers={"content-type": "application/json"}, stream=_StallingBody()
        ),
        recorder=recorder,
    )


@pytest.fixture(autouse=True)
def _no_retained_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the abandoned slot for no time at all.

    A dispatched call's slot is normally retained for `abandoned_hold` seconds so the
    provider may finish generating it (§20.2). That is `AdmissionController.retain`'s
    subject and is covered against a real broker; here the background release would outlive
    the test by half an hour for a fact this module does not assert.
    """
    monkeypatch.setattr("eulen.inference.metered.abandoned_hold", lambda *_, **__: 0.0)


# ------------------------------------------------------ platform work (§18.9 Group A) ---


async def test_a_platform_call_is_filed_at_the_providers_own_counts() -> None:
    """The control: the outcome that was already recorded, so the others are measured
    against it."""
    work = _work(build_client(lambda _: httpx2.Response(200, json=completion_payload())))

    completion = await work.complete(_platform_request())

    [call] = work.calls
    assert (call.input_tokens, call.output_tokens) == (
        usage_payload()["prompt_tokens"],
        usage_payload()["completion_tokens"],
    )
    assert call.provider_request_id == completion.provider_request_id
    assert not call.estimated


async def test_a_platform_calls_empty_answer_is_filed_at_what_the_provider_billed() -> None:
    """The provider answered nothing, and billed for it.

    Filed at the reported count rather than at the request's bound: the exact number is in
    hand, and overstating a known quantity would spend the absorbed budget on tokens the
    provider never generated — `Turn.complete`'s rule, applied to the one path that has no
    turn to apply it from.
    """
    work = _work(
        build_client(lambda _: httpx2.Response(200, json=completion_payload(content=None)))
    )

    with pytest.raises(EmptyResponseError):
        await work.complete(_platform_request())

    [call] = work.calls
    assert (call.input_tokens, call.output_tokens) == (
        usage_payload()["prompt_tokens"],
        usage_payload()["completion_tokens"],
    )
    assert not call.estimated


@pytest.mark.parametrize(
    "unseen",
    [
        httpx2.ReadTimeout("the provider did not answer"),
        httpx2.ReadError("the connection dropped"),
        httpx2.Response(200, json=completion_payload(include_usage=False)),
    ],
    ids=["timed out", "connection lost", "usage hidden"],
)
async def test_a_platform_call_nobody_saw_the_end_of_is_filed_as_an_estimate(
    unseen: httpx2.Response | Exception,
) -> None:
    """Nobody saw any output, so the request's own bound is the honest number.

    The call may have been generated and billed in full; leaving it unfiled put a call on
    the provider's invoice with nothing in §25.2's register to reconcile it against.
    """
    client = build_client(_ends_in(unseen))
    work = _work(client)

    with pytest.raises(ProviderError):
        await work.complete(_platform_request())

    [call] = work.calls
    assert call.estimated
    assert call.output_tokens == client.max_output_tokens("high")
    assert call.input_tokens > 0, "the prompt was certainly sent"


async def test_a_platform_call_cancelled_while_queued_is_not_filed() -> None:
    """The defect: a request that never left the queue cannot have been billed.

    `admit` withdraws the waiter on cancellation, so the provider saw no request and its
    invoice will carry no line — filing the request's full bound there charged Eulen for a
    call nobody made.
    """
    scripts = _Scripts(grant=False)
    work = _work(build_client(), scripts)

    call = asyncio.create_task(work.complete(_platform_request()))
    await _within(lambda: "acquire" in scripts.calls)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    assert work.calls == ()


async def test_a_platform_call_cancelled_after_dispatch_is_filed_as_an_estimate() -> None:
    """The other side of the boundary: once admitted, the call may still be running."""
    recorder = Recorder()
    work = _work(_stalling_client(recorder))

    call = asyncio.create_task(work.complete(_platform_request()))
    await _within(lambda: bool(recorder.requests))
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    [filed] = work.calls
    assert filed.estimated
    assert filed.output_tokens > 0


class _Verdict(BaseModel):
    questions: list[str]


def _verdict() -> httpx2.Response:
    return httpx2.Response(200, json=completion_payload(content='{"questions": ["What next?"]}'))


async def test_a_structured_platform_call_is_filed_at_the_providers_own_counts() -> None:
    """`PlatformWork.parse`: the accepted attempt is Eulen's, at what the provider reported."""
    work = _work(build_client(_ends_in(_verdict())))

    result = await work.parse(_platform_request(), _Verdict)

    assert result.value.questions == ["What next?"]
    [call] = work.calls
    assert (call.input_tokens, call.output_tokens) == (
        usage_payload()["prompt_tokens"],
        usage_payload()["completion_tokens"],
    )
    assert not call.estimated


async def test_a_structured_platform_calls_discarded_attempts_are_filed_too() -> None:
    """Both attempts of a call that never validated were billed, and both are Eulen's: there is
    no student and no absorbed budget, so the retry is always made and each is filed."""
    work = _work(
        build_client(
            lambda _: httpx2.Response(
                200,
                json=completion_payload(
                    content='{"questions": "not a list"}', prompt_tokens=90, completion_tokens=12
                ),
            )
        )
    )

    with pytest.raises(StructuredOutputError):
        await work.parse(_platform_request(), _Verdict)

    assert [(call.input_tokens, call.output_tokens) for call in work.calls] == [(90, 12), (90, 12)]


async def test_a_structured_platform_call_files_the_server_error_it_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§32.110: whether a `5xx` is billed is unknown, so its input is on the record."""
    monkeypatch.setattr("eulen.inference.client._retry_delay", lambda *_: 0.0)
    work = _work(build_client(_ends_in(httpx2.Response(503), _verdict()), max_retries=1))

    await work.parse(_platform_request(), _Verdict)

    retried, answered = work.calls
    assert retried.estimated
    assert retried.input_tokens > 0
    assert retried.output_tokens == 0
    assert not answered.estimated


async def test_a_structured_platform_call_that_timed_out_is_filed_as_an_estimate() -> None:
    client = build_client(_ends_in(httpx2.ReadTimeout("the provider did not answer")))
    work = _work(client)

    with pytest.raises(ProviderTimeoutError):
        await work.parse(_platform_request(), _Verdict)

    [call] = work.calls
    assert call.estimated
    assert call.output_tokens == client.max_output_tokens("high")


async def test_a_structured_platform_call_cancelled_while_queued_is_not_filed() -> None:
    scripts = _Scripts(grant=False)
    work = _work(build_client(), scripts)

    call = asyncio.create_task(work.parse(_platform_request(), _Verdict))
    await _within(lambda: "acquire" in scripts.calls)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    assert work.calls == ()


# --------------------------------------------- the same boundary on a student's turn ---


async def _streamed(turn: Turn) -> None:
    async for _ in turn.stream(_chat_request()):
        pass


each_way = pytest.mark.parametrize(
    "call",
    [
        lambda turn: turn.complete(_chat_request()),
        lambda turn: turn.parse(_chat_request(), _Verdict),
        _streamed,
    ],
    ids=["complete", "parse", "stream"],
)
"""The three ways a turn calls the provider, which must agree on what a failure cost."""


@each_way
async def test_no_turn_call_leaves_while_the_providers_account_is_over_its_day(
    call: Callable[[Turn], Awaitable[object]],
) -> None:
    """Asked by the turn itself, so one that was built rather than opened — Deep Research's,
    Council's, a task's — is held to it too."""
    recorder = Recorder()
    turn = _turn(build_client(recorder=recorder), paused=True)

    with pytest.raises(ProviderPausedError):
        await call(turn)

    assert recorder.requests == []
    assert turn.recorded == ()
    assert turn.unresolved == ()


@each_way
async def test_a_turn_call_cancelled_while_queued_costs_nothing(
    call: Callable[[Turn], Awaitable[object]],
) -> None:
    """Nothing is filed, and its clearance against the student's ceiling is given back: left
    open, it stays on the action's record as a cost nobody can see (§32.108)."""
    scripts = _Scripts(grant=False)
    turn = _turn(build_client(), scripts)

    waiting = asyncio.ensure_future(call(turn))
    await _within(lambda: "acquire" in scripts.calls)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    assert turn.recorded == ()
    assert turn.unresolved == ()


@each_way
async def test_a_turn_call_the_broker_could_not_admit_costs_nothing(
    call: Callable[[Turn], Awaitable[object]],
) -> None:
    scripts = _Scripts()
    scripts.broken.add("acquire")
    turn = _turn(build_client(), scripts)

    with pytest.raises(BrokerConnectionError):
        await call(turn)

    assert turn.recorded == ()
    assert turn.unresolved == ()


@pytest.mark.parametrize(
    "unopened",
    [httpx2.ConnectError("refused"), httpx2.ConnectTimeout("no route")],
    ids=["refused", "timed out"],
)
@each_way
async def test_a_turn_call_whose_connection_never_opened_costs_nothing(
    call: Callable[[Turn], Awaitable[object]], unopened: Exception
) -> None:
    turn = _turn(build_client(_ends_in(unopened)))

    with pytest.raises(ProviderError):
        await call(turn)

    assert turn.recorded == ()
    assert turn.unresolved == ()


@pytest.mark.parametrize(
    "unseen",
    [httpx2.ReadError("reset"), httpx2.ReadTimeout("silent"), httpx2.Response(503)],
    ids=["connection lost", "timed out", "server error"],
)
@each_way
async def test_a_turn_call_that_may_have_been_billed_is_filed_as_eulens(
    call: Callable[[Turn], Awaitable[object]], unseen: httpx2.Response | Exception
) -> None:
    turn = _turn(build_client(_ends_in(unseen)))

    with pytest.raises(ProviderError):
        await call(turn)

    [recorded] = turn.recorded
    assert recorded.call.estimated
    assert recorded.call.input_tokens > 0
    assert recorded.attribution is Attribution.PLATFORM
    assert recorded.cause is AbsorbedCause.FAILED_ACTION
    assert turn.unresolved == ()


async def test_a_structured_turn_call_files_the_server_error_it_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("eulen.inference.client._retry_delay", lambda *_: 0.0)
    turn = _turn(build_client(_ends_in(httpx2.Response(503), _verdict()), max_retries=1))

    await turn.parse(_chat_request(), _Verdict)

    retried, answered = turn.recorded
    assert retried.call.estimated
    assert retried.call.output_tokens == 0
    assert retried.attribution is Attribution.PLATFORM
    assert not answered.call.estimated
    assert answered.attribution is Attribution.STUDENT


async def test_a_structured_call_stays_cleared_until_its_retry_has_answered() -> None:
    """One clearance covers both attempts. Closed when the first answer was thrown away, it
    left the retry, still at the provider, counted against nobody's ceiling."""
    out: list[int] = []

    def answer(_: httpx2.Request) -> httpx2.Response:
        out.append(len(turn.unresolved))
        if len(out) == 1:
            return httpx2.Response(200, json=completion_payload(content='{"questions": 1}'))
        return _verdict()

    turn = _turn(build_client(answer))

    await turn.parse(_chat_request(), _Verdict)

    assert out == [1, 1]
    assert turn.unresolved == ()
    discarded, accepted = turn.recorded
    assert discarded.cause is AbsorbedCause.STRUCTURED_RETRY
    assert accepted.attribution is Attribution.STUDENT


async def test_a_structured_answer_the_provider_interrupted_is_filed_once_and_as_eulens() -> None:
    """An outage that was billed: its counts are exact, so nothing is estimated beside them."""
    interrupted = completion_payload(content='{"questions": [', finish_reason="aborted")
    turn = _turn(build_client(_ends_in(httpx2.Response(200, json=interrupted))))

    with pytest.raises(InterruptedResponseError):
        await turn.parse(_chat_request(), _Verdict)

    [recorded] = turn.recorded
    assert not recorded.call.estimated
    assert recorded.attribution is Attribution.PLATFORM
    assert turn.unresolved == ()


async def test_a_turn_call_cancelled_after_dispatch_is_filed_as_eulens() -> None:
    """A dispatched call is ambiguous, so it is filed — and filed as Eulen's cost, because
    the student is charged nothing for a turn that failed (§18.5, §20.5)."""
    recorder = Recorder()
    turn = _turn(_stalling_client(recorder))

    call = asyncio.create_task(turn.complete(_chat_request()))
    await _within(lambda: bool(recorder.requests))
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    [recorded] = turn.recorded
    assert recorded.call.estimated
    assert recorded.attribution is Attribution.PLATFORM
    assert recorded.cause is AbsorbedCause.FAILED_ACTION
    assert turn.unresolved == ()
