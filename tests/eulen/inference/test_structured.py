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
from collections.abc import Callable

import httpx
import pytest
from pydantic import BaseModel

from eulen.accounts.ledger import Purpose
from eulen.inference.client import InferenceRequest
from eulen.inference.reasoning import INTERNAL_EFFORT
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
        effort=INTERNAL_EFFORT,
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
    # The internal rung, one step above the route's floor; see `reasoning.py`.
    assert recorder.body()["reasoning_effort"] == INTERNAL_EFFORT.value


# ------------------------------------------------- an answer cut off at the output limit ---


def _cut_off_then(answer: str | None) -> Callable[[httpx.Request], httpx.Response]:
    """A route whose native `json_schema` answer is cut off at `max_tokens`, and whose
    JSON-object answer is `answer` — or is cut off too, when `answer` is `None`."""

    def handler(request: httpx.Request) -> httpx.Response:
        native = json.loads(request.content).get("response_format", {}).get("type") == "json_schema"
        if native or answer is None:
            return httpx.Response(
                200,
                json=completion_payload(
                    content='{"needs_grounding": tr', finish_reason="length", completion_tokens=64
                ),
            )
        return httpx.Response(200, json=completion_payload(content=answer))

    return handler


async def test_an_answer_cut_off_at_the_output_limit_is_a_failed_attempt_and_is_retried() -> None:
    """`instructor` raises `IncompleteOutputException` for a truncated answer instead of wrapping it
    as it does a validation failure, and that used to reach the student's turn as an untyped
    error. It is now what it is to this stack: an attempt whose tokens were spent and discarded."""
    recorder = Recorder()
    client = build_client(
        _cut_off_then('{"needs_grounding": true, "is_course_specific": false}'), recorder=recorder
    )

    result = await StructuredOutput(client).parse(router_request(), GroundingDecision)

    assert result.fallback_used is True
    assert result.value.needs_grounding is True
    assert len(result.discarded) == 1  # the cut-off attempt, held apart as platform cost
    assert result.discarded[0].output_tokens == 64
    assert len(recorder.requests) == 2


async def test_a_cut_off_answer_with_no_retry_allowed_is_a_structured_output_error() -> None:
    """Once the absorbed budget is spent the retry is withheld; the failure is typed, so the
    router degrades to its fallback instead of failing the turn."""
    recorder = Recorder()
    client = build_client(_cut_off_then('{"needs_grounding": true}'), recorder=recorder)

    with pytest.raises(StructuredOutputError, match="cut off at the output limit") as raised:
        await StructuredOutput(client).parse(router_request(), GroundingDecision, allow_retry=False)

    assert len(raised.value.discarded) == 1
    assert len(recorder.requests) == 1


async def test_a_cut_off_answer_that_is_cut_off_again_is_a_structured_output_error() -> None:
    client = build_client(_cut_off_then(None))

    with pytest.raises(StructuredOutputError) as raised:
        await StructuredOutput(client).parse(router_request(), GroundingDecision)

    assert len(raised.value.discarded) >= 1
