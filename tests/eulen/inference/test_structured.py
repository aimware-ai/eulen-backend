"""§9.6's structured-output stack, and the retry that does not touch the prefix (§32.10,
§32.32).

The case that matters most here is not that the fallback works — it is *where* the
fallback puts the schema. `instructor`'s own JSON mode inlines it by inserting or
extending a **system** message, which places divergence in front of the shared content and
invalidates the provider's prefix cache for the whole conversation. §32.32 calls that the
single largest identified input-token lever in the product, so the assertion that the
system prompt is untouched is doing more work than the one that the model validates.
"""

from __future__ import annotations

import json

import httpx
import pytest
from pydantic import BaseModel

from eulen.accounts.ledger import Purpose
from eulen.inference.client import InferenceError, InferenceRequest
from eulen.inference.structured import (
    SCHEMA_INSTRUCTION,
    StructuredOutput,
    StructuredOutputError,
)
from eulen.inference.wire import Message
from tests.eulen.inference.conftest import Recorder, build_client, completion_payload

SYSTEM_PROMPT = "You are Eulen. This is the stable prefix that must never move."


class GroundingDecision(BaseModel):
    """A response model shaped like the router §10.2 will actually need."""

    needs_grounding: bool
    is_course_specific: bool


def router_request() -> InferenceRequest:
    return InferenceRequest(
        messages=(Message.system(SYSTEM_PROMPT), Message.user("what is mitosis?")),
        purpose=Purpose.ROUTER,
        effort="low",
    )


def _json_schema_rejection(request: httpx.Request) -> httpx.Response:
    """The documented failure §32.10 requires be handled rather than assumed away.

    Some OpenAI-compatible routes reject `response_format={"type":"json_schema"}` outright
    at request time. Nothing is generated, so nothing is spent.
    """
    body = json.loads(request.content)
    if body.get("response_format", {}).get("type") == "json_schema":
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "response_format json_schema is not supported",
                    "type": "invalid_request_error",
                }
            },
        )
    return httpx.Response(
        200,
        json=completion_payload(content='{"needs_grounding": true, "is_course_specific": false}'),
    )


async def test_the_primary_path_uses_native_json_schema_and_touches_no_message() -> None:
    """The mode that cannot go wrong where the route supports it (§9.6)."""
    recorder = Recorder()
    client = build_client(
        lambda _: httpx.Response(
            200,
            json=completion_payload(
                content='{"needs_grounding": false, "is_course_specific": true}'
            ),
        ),
        recorder=recorder,
    )

    result = await StructuredOutput(client).parse(router_request(), GroundingDecision)

    body = recorder.body()
    assert body["response_format"]["type"] == "json_schema"
    assert [entry["content"] for entry in body["messages"]] == [
        SYSTEM_PROMPT,
        "what is mitosis?",
    ]
    assert result.value.is_course_specific is True
    assert result.fallback_used is False


async def test_a_rejected_mode_falls_back_even_when_no_retry_could_be_afforded() -> None:
    """DeepSeek refuses `json_schema` on every call (CI run 42514923903). The refusal bills
    nothing, so the JSON-object call after it is the call itself: without this, a student whose
    absorbed budget was spent lost the router and the memory judge on every turn."""
    answers = iter(
        [
            httpx.Response(
                400,
                json={"error": {"message": "This response_format type is unavailable now"}},
            ),
            httpx.Response(
                200,
                json=completion_payload(
                    content='{"needs_grounding": true, "is_course_specific": false}'
                ),
            ),
        ]
    )
    client = build_client(lambda _: next(answers))

    result = await StructuredOutput(client).parse(
        router_request(), GroundingDecision, allow_retry=False
    )

    assert result.fallback_used is True


async def test_a_route_that_rejects_json_schema_falls_back_to_json_object() -> None:
    """§32.10's documented failure mode, reproduced and handled."""
    recorder = Recorder()
    client = build_client(_json_schema_rejection, recorder=recorder)

    result = await StructuredOutput(client).parse(router_request(), GroundingDecision)

    assert result.fallback_used is True
    assert result.value.needs_grounding is True
    assert recorder.body(0)["response_format"]["type"] == "json_schema"
    assert recorder.body(-1)["response_format"] == {"type": "json_object"}


async def test_the_fallback_appends_the_schema_and_never_touches_the_prefix() -> None:
    """§32.32, which is the reason this retry is Eulen's code and not the library's.

    The system prompt is byte-identical between the rejected attempt and the retry, and
    the schema arrives as a **trailing user message**. `instructor`'s own JSON mode would
    have rewritten `messages[0]`, invalidating the cache in front of the entire
    conversation.
    """
    recorder = Recorder()
    client = build_client(_json_schema_rejection, recorder=recorder)

    await StructuredOutput(client).parse(router_request(), GroundingDecision)

    attempted, retried = recorder.body(0)["messages"], recorder.body(-1)["messages"]
    assert attempted[0] == retried[0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert retried[: len(attempted)] == attempted
    assert len(retried) == len(attempted) + 1
    assert retried[-1]["role"] == "user"
    assert "needs_grounding" in retried[-1]["content"]
    assert retried[-1]["content"].startswith(SCHEMA_INSTRUCTION.split("{schema}")[0][:20])


async def test_the_fallback_repairs_a_fenced_or_chatty_answer() -> None:
    """`json-repair`'s job (§9.6): recover what the model meant, then validate locally."""
    client = build_client(
        lambda request: (
            httpx.Response(400, json={"error": {"message": "json_schema unsupported"}})
            if json.loads(request.content).get("response_format", {}).get("type") == "json_schema"
            else httpx.Response(
                200,
                json=completion_payload(
                    content=(
                        "Sure, here you go:\n```json\n"
                        '{"needs_grounding": true, "is_course_specific": true,}\n```'
                    )
                ),
            )
        )
    )

    result = await StructuredOutput(client).parse(router_request(), GroundingDecision)

    assert result.value.needs_grounding is True
    assert result.value.is_course_specific is True


async def test_an_unrecoverable_answer_is_a_structured_output_error_not_a_provider_one() -> None:
    """§20.5's breaker is for a provider that is not answering.

    Counting a schema the model finds hard toward it would trip admission into a queued
    posture over something queueing cannot fix.
    """
    client = build_client(
        lambda request: (
            httpx.Response(400, json={"error": {"message": "json_schema unsupported"}})
            if json.loads(request.content).get("response_format", {}).get("type") == "json_schema"
            else httpx.Response(200, json=completion_payload(content="I'd rather not."))
        )
    )

    with pytest.raises(StructuredOutputError):
        await StructuredOutput(client).parse(router_request(), GroundingDecision)


async def test_a_validation_failure_records_the_discarded_attempt_as_platform_cost() -> None:
    """§18.9 Group B: a student is not charged for Eulen's own retry.

    The rejected-at-request-time case spends nothing. This one does — the route accepted
    the mode and the answer did not validate — so its tokens are held apart from the
    turn's.
    """
    attempts: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if json.loads(request.content).get("response_format", {}).get("type") == "json_schema":
            return httpx.Response(
                200,
                json=completion_payload(
                    content='{"needs_grounding": "not a boolean at all"}',
                    prompt_tokens=120,
                    completion_tokens=30,
                ),
            )
        return httpx.Response(
            200,
            json=completion_payload(
                content='{"needs_grounding": true, "is_course_specific": false}'
            ),
        )

    client = build_client(respond)

    result = await StructuredOutput(client).parse(router_request(), GroundingDecision)

    assert result.fallback_used is True
    assert result.discarded == (result.discarded[0],)
    assert result.discarded[0].input_tokens == 120
    assert result.discarded[0].output_tokens == 30
    assert len(attempts) == 2


async def test_a_retry_that_answers_nothing_still_returns_both_discarded_attempts() -> None:
    """Both calls were billed, so both reach the ledger as Eulen's (§18.9 `structured_retry`).

    The client refuses an answer of nothing (`EmptyResponseError`) for every caller, and
    `metered.parse` files only what a `StructuredOutputError` carries: an empty retry escaping
    as itself would take the first, invalid attempt's cost off the ledger with it.
    """

    def respond(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("response_format", {}).get("type") == "json_schema":
            return httpx.Response(
                200,
                json=completion_payload(
                    content='{"needs_grounding": "not a boolean at all"}',
                    prompt_tokens=120,
                    completion_tokens=30,
                ),
            )
        return httpx.Response(
            200, json=completion_payload(content="  \n", prompt_tokens=150, completion_tokens=4)
        )

    client = build_client(respond)

    with pytest.raises(StructuredOutputError) as failed:
        await StructuredOutput(client).parse(router_request(), GroundingDecision)

    assert [(usage.input_tokens, usage.output_tokens) for usage in failed.value.discarded] == [
        (120, 30),
        (150, 4),
    ]


async def test_a_response_cut_off_at_its_output_bound_is_a_typed_failure_with_its_cost() -> None:
    """`max_tokens` counts reasoning, so a structured call can spend its whole bound and
    return nothing complete. The library raises its own exception for that; it must reach
    the caller as an `InferenceError` — the router and the memory judge degrade on those and
    on nothing else — carrying the spent tokens so they are recorded as Eulen's (§18.9), and
    without a second bound spent retrying the same prompt."""
    attempts: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(
            200,
            json=completion_payload(
                content='{"needs_grounding": tr',
                prompt_tokens=900,
                completion_tokens=16_000,
                finish_reason="length",
            ),
        )

    client = build_client(respond)

    with pytest.raises(StructuredOutputError) as failed:
        await StructuredOutput(client).parse(router_request(), GroundingDecision)

    assert isinstance(failed.value, InferenceError)
    assert "output bound" in str(failed.value)
    [spent] = failed.value.discarded
    assert (spent.input_tokens, spent.output_tokens) == (900, 16_000)
    assert len(attempts) == 1


class Graded(BaseModel):
    """A response model whose second field has a default, so a cut-off object validates.

    That is the shape that makes truncation silent: `json-repair` closes the object where the
    provider stopped, and a field the model never reached falls back to its default.
    """

    needs_grounding: bool
    confidence: int = 0


async def test_a_retry_cut_off_at_its_output_bound_is_not_repaired_into_an_instance() -> None:
    """The JSON-object retry reads `finish_reason`, because `json-repair` cannot.

    `{"needs_grounding": true, "confidence": 9` is what a provider that stopped at its bound
    after the first digit of 95 sent; repaired it is a valid `Graded` with `confidence` 9,
    which is a wrong value that validated. Both attempts were billed, so both reach the
    ledger as Eulen's (§18.9).
    """

    def respond(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("response_format", {}).get("type") == "json_schema":
            return httpx.Response(
                200,
                json=completion_payload(
                    content='{"needs_grounding": "not a boolean at all"}',
                    prompt_tokens=120,
                    completion_tokens=30,
                ),
            )
        return httpx.Response(
            200,
            json=completion_payload(
                content='{"needs_grounding": true, "confidence": 9',
                prompt_tokens=150,
                completion_tokens=16_000,
                finish_reason="length",
            ),
        )

    client = build_client(respond)

    with pytest.raises(StructuredOutputError) as failed:
        await StructuredOutput(client).parse(router_request(), Graded)

    assert "output bound" in str(failed.value)
    assert [(usage.input_tokens, usage.output_tokens) for usage in failed.value.discarded] == [
        (120, 30),
        (150, 16_000),
    ]


async def test_a_fallback_cut_off_at_its_bound_after_a_rejected_mode_is_not_repaired() -> None:
    """The route that refuses `json_schema` reaches the retry with nothing discarded yet, and
    the retry's own cut-off is then the only cost the failure carries."""

    def respond(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("response_format", {}).get("type") == "json_schema":
            return httpx.Response(400, json={"error": {"message": "json_schema unsupported"}})
        return httpx.Response(
            200,
            json=completion_payload(
                content='{"needs_grounding": true, "confid',
                prompt_tokens=150,
                completion_tokens=16_000,
                finish_reason="length",
            ),
        )

    client = build_client(respond)

    with pytest.raises(StructuredOutputError) as failed:
        await StructuredOutput(client).parse(router_request(), Graded)

    [spent] = failed.value.discarded
    assert (spent.input_tokens, spent.output_tokens) == (150, 16_000)


async def test_a_retry_that_stopped_of_its_own_accord_is_still_accepted() -> None:
    """The guard is on `length` and nothing else: a `stop` is a finished answer."""

    def respond(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("response_format", {}).get("type") == "json_schema":
            return httpx.Response(400, json={"error": {"message": "json_schema unsupported"}})
        return httpx.Response(
            200,
            json=completion_payload(
                content='{"needs_grounding": true, "confidence": 95}', finish_reason="stop"
            ),
        )

    client = build_client(respond)

    result = await StructuredOutput(client).parse(router_request(), Graded)

    assert result.fallback_used is True
    assert result.value == Graded(needs_grounding=True, confidence=95)


# -------------------------------------------- the discarded attempt, as it happens ---


async def test_an_attempt_is_reported_when_it_is_discarded_not_when_the_call_ends() -> None:
    """The retry behind an invalid answer is a second trip to a provider that can fail.

    When it does, the `ProviderError` escapes as itself — that is the failure the caller
    degrades on — and it carries nothing. A caller reading only `StructuredResult.discarded`
    or `StructuredOutputError.discarded` therefore never learns about the first attempt,
    which the provider billed and which §18.9 Group B says is Eulen's own cost. The
    callback reports it before the retry runs, so no later outcome can take it off the
    ledger.
    """
    reported: list[tuple[int, int]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("response_format", {}).get("type") == "json_schema":
            return httpx.Response(
                200,
                json=completion_payload(
                    content='{"needs_grounding": "not a boolean at all"}',
                    prompt_tokens=120,
                    completion_tokens=30,
                ),
            )
        return httpx.Response(500, json={"error": {"message": "upstream exploded"}})

    client = build_client(respond)

    with pytest.raises(InferenceError) as failed:
        await StructuredOutput(client).parse(
            router_request(),
            GroundingDecision,
            on_discarded=lambda usage: reported.append((usage.input_tokens, usage.output_tokens)),
        )

    assert reported == [(120, 30)]
    # Not a `StructuredOutputError`: the provider is what failed, and §20.5's breaker is
    # for exactly this.
    assert not isinstance(failed.value, StructuredOutputError)


async def test_the_callback_reports_exactly_what_the_failure_carries() -> None:
    """One report per discarded attempt, and no attempt reported twice.

    The callback and `StructuredOutputError.discarded` are two views of one list: a caller
    that files the callback's usages and then reads the error's must not end up charging
    the same call twice.
    """
    reported: list[tuple[int, int]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("response_format", {}).get("type") == "json_schema":
            return httpx.Response(
                200,
                json=completion_payload(
                    content='{"needs_grounding": "not a boolean at all"}',
                    prompt_tokens=120,
                    completion_tokens=30,
                ),
            )
        return httpx.Response(
            200, json=completion_payload(content="  \n", prompt_tokens=150, completion_tokens=4)
        )

    client = build_client(respond)

    with pytest.raises(StructuredOutputError) as failed:
        await StructuredOutput(client).parse(
            router_request(),
            GroundingDecision,
            on_discarded=lambda usage: reported.append((usage.input_tokens, usage.output_tokens)),
        )

    assert reported == [
        (usage.input_tokens, usage.output_tokens) for usage in failed.value.discarded
    ]
    assert reported == [(120, 30), (150, 4)]


async def test_the_structured_call_carries_the_same_purpose_header_as_any_other() -> None:
    """§9.3 applies to a structured call exactly as it does to a generation."""
    recorder = Recorder()
    client = build_client(
        lambda _: httpx.Response(
            200,
            json=completion_payload(
                content='{"needs_grounding": true, "is_course_specific": true}'
            ),
        ),
        recorder=recorder,
    )

    await StructuredOutput(client).parse(router_request(), GroundingDecision)

    assert recorder.header("X-Eulen-Purpose") == Purpose.ROUTER.value
    # The internal level (`inference_internal_reasoning_level`); see `accounts/reasoning.py`.
    assert recorder.body()["reasoning_effort"] == "low"
