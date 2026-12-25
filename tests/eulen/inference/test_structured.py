"""§9.6's structured-output stack, and the instruction that does not touch the prefix (§32.10,
§32.32).

The case that matters most here is not that the call validates — it is *where* the schema goes.
Inserting it into the **system** message would put divergence in front of the shared content and
invalidate the provider's prefix cache for the whole conversation. §32.32 calls that the single
largest identified input-token lever in the product, so the assertion that the system prompt is
untouched is doing more work than the one that the model validates.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator

import httpx2
import pytest
from pydantic import BaseModel

from eulen.accounts.ledger import Purpose
from eulen.inference.client import InferenceError, InferenceRequest, InterruptedResponseError
from eulen.inference.structured import (
    SCHEMA_INSTRUCTION,
    StructuredOutput,
    StructuredOutputError,
)
from eulen.inference.wire import Message
from tests.eulen.inference.conftest import Recorder, build_client, completion_payload

SYSTEM_PROMPT = "You are Eulen. This is the stable prefix that must never move."

VALID = '{"needs_grounding": true, "is_course_specific": false}'
INVALID = '{"needs_grounding": "not a boolean at all"}'


class GroundingDecision(BaseModel):
    """A response model shaped like the router §10.2 will actually need."""

    needs_grounding: bool
    is_course_specific: bool


class Graded(BaseModel):
    """A response model whose second field has a default, so a cut-off object validates.

    That is the shape that makes truncation silent: `json-repair` closes the object where the
    provider stopped, and a field the model never reached falls back to its default.
    """

    needs_grounding: bool
    confidence: int = 0


def router_request() -> InferenceRequest:
    return InferenceRequest(
        messages=(Message.system(SYSTEM_PROMPT), Message.user("what is mitosis?")),
        purpose=Purpose.ROUTER,
        effort="low",
    )


def _answers(*responses: httpx2.Response) -> Callable[[httpx2.Request], httpx2.Response]:
    """The provider answering each attempt with the next response, in order."""
    queue: Iterator[httpx2.Response] = iter(responses)
    return lambda _: next(queue)


def _ok(
    content: str,
    *,
    prompt_tokens: int = 800,
    completion_tokens: int = 700,
    finish_reason: str = "stop",
) -> httpx2.Response:
    return httpx2.Response(
        200,
        json=completion_payload(
            content=content,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            finish_reason=finish_reason,
        ),
    )


async def test_every_call_is_json_object_mode_with_the_schema_appended() -> None:
    """The served route has JSON-object mode only (`eval/reservations/AUDIT.md` R18), so the
    one request a structured call makes asks for it — never `json_schema` — and carries the
    schema as a trailing user message after the untouched conversation."""
    recorder = Recorder()
    client = build_client(_answers(_ok(VALID)), recorder=recorder)

    result = await StructuredOutput(client).parse(router_request(), GroundingDecision)

    assert result.value == GroundingDecision(needs_grounding=True, is_course_specific=False)
    assert result.discarded == ()
    [sent] = recorder.requests
    body = json.loads(sent.content)
    assert body["response_format"] == {"type": "json_object"}
    assert body["messages"][:2] == [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "what is mitosis?"},
    ]
    assert len(body["messages"]) == 3
    assert body["messages"][-1]["role"] == "user"
    assert "needs_grounding" in body["messages"][-1]["content"]
    assert body["messages"][-1]["content"].startswith(SCHEMA_INSTRUCTION.split("{schema}")[0])


async def test_the_retry_after_an_invalid_answer_sends_the_identical_body() -> None:
    """§32.32: the retry is the first attempt again, byte for byte, so the provider reads it
    from the cache the first attempt persisted and the prefix is never rewritten."""
    recorder = Recorder()
    client = build_client(_answers(_ok(INVALID), _ok(VALID)), recorder=recorder)

    await StructuredOutput(client).parse(router_request(), GroundingDecision)

    first, retried = recorder.requests
    assert first.content == retried.content


async def test_a_fenced_or_chatty_answer_is_repaired() -> None:
    """`json-repair`'s job (§9.6): recover what the model meant, then validate locally."""
    client = build_client(
        _answers(
            _ok(
                "Sure, here you go:\n```json\n"
                '{"needs_grounding": true, "is_course_specific": true,}\n```'
            )
        )
    )

    result = await StructuredOutput(client).parse(router_request(), GroundingDecision)

    assert result.value == GroundingDecision(needs_grounding=True, is_course_specific=True)


async def test_an_unrecoverable_answer_is_a_structured_output_error_not_a_provider_one() -> None:
    """§20.5's breaker is for a provider that is not answering.

    Counting a schema the model finds hard toward it would trip admission into a queued posture
    over something queueing cannot fix.
    """
    client = build_client(_answers(_ok("I'd rather not."), _ok("Still no.")))

    with pytest.raises(StructuredOutputError):
        await StructuredOutput(client).parse(router_request(), GroundingDecision)


async def test_a_validation_failure_records_the_discarded_attempt_as_platform_cost() -> None:
    """§18.9 Group B: a student is not charged for Eulen's own retry."""
    recorder = Recorder()
    client = build_client(
        _answers(_ok(INVALID, prompt_tokens=120, completion_tokens=30), _ok(VALID)),
        recorder=recorder,
    )

    result = await StructuredOutput(client).parse(router_request(), GroundingDecision)

    [discarded] = result.discarded
    assert (discarded.input_tokens, discarded.output_tokens) == (120, 30)
    assert len(recorder.requests) == 2


async def test_no_retry_is_made_where_none_could_be_afforded() -> None:
    """`allow_retry=False` (a student whose absorbed budget is spent): the invalid answer is the
    failure, and its cost travels with it."""
    recorder = Recorder()
    client = build_client(
        _answers(_ok(INVALID, prompt_tokens=120, completion_tokens=30)), recorder=recorder
    )

    with pytest.raises(StructuredOutputError) as failed:
        await StructuredOutput(client).parse(router_request(), GroundingDecision, allow_retry=False)

    assert len(recorder.requests) == 1
    [spent] = failed.value.discarded
    assert (spent.input_tokens, spent.output_tokens) == (120, 30)


async def test_a_blank_answer_is_discarded_and_retried_like_an_invalid_one() -> None:
    """The route replaces output that is not JSON with whitespace, so a blank reply means the
    model produced no JSON: billed, thrown away as Eulen's cost, and worth the one retry."""
    client = build_client(_answers(_ok("  \n", prompt_tokens=150, completion_tokens=4), _ok(VALID)))

    result = await StructuredOutput(client).parse(router_request(), GroundingDecision)

    [discarded] = result.discarded
    assert (discarded.input_tokens, discarded.output_tokens) == (150, 4)
    assert result.value.needs_grounding is True


async def test_an_answer_nested_without_end_is_discarded_and_retried_like_an_invalid_one() -> None:
    """A model that loops can write brackets until it stops. The repair gave up on them with an
    error of its own, and the turn failed with the call's cost unrecorded (2026-12-25)."""
    client = build_client(
        _answers(_ok("[" * 50_000, prompt_tokens=150, completion_tokens=9), _ok(VALID))
    )

    result = await StructuredOutput(client).parse(router_request(), GroundingDecision)

    [discarded] = result.discarded
    assert (discarded.input_tokens, discarded.output_tokens) == (150, 9)
    assert result.value.needs_grounding is True


async def test_a_retry_that_answers_nothing_still_returns_both_discarded_attempts() -> None:
    """Both calls were billed, so both reach the ledger as Eulen's (§18.9 `structured_retry`)."""
    client = build_client(
        _answers(
            _ok(INVALID, prompt_tokens=120, completion_tokens=30),
            _ok("  \n", prompt_tokens=150, completion_tokens=4),
        )
    )

    with pytest.raises(StructuredOutputError) as failed:
        await StructuredOutput(client).parse(router_request(), GroundingDecision)

    assert [(usage.input_tokens, usage.output_tokens) for usage in failed.value.discarded] == [
        (120, 30),
        (150, 4),
    ]


async def test_a_response_cut_off_at_its_output_bound_is_a_typed_failure_with_its_cost() -> None:
    """`max_tokens` counts reasoning, so a structured call can spend its whole bound and return
    nothing complete. It reaches the caller as an `InferenceError` — the router and the memory
    judge degrade on those — carrying the spent tokens, without a second bound spent retrying
    the same prompt."""
    recorder = Recorder()
    client = build_client(
        _answers(
            _ok(
                '{"needs_grounding": tr',
                prompt_tokens=900,
                completion_tokens=16_000,
                finish_reason="length",
            )
        ),
        recorder=recorder,
    )

    with pytest.raises(StructuredOutputError) as failed:
        await StructuredOutput(client).parse(router_request(), GroundingDecision)

    assert isinstance(failed.value, InferenceError)
    assert "output bound" in str(failed.value)
    [spent] = failed.value.discarded
    assert (spent.input_tokens, spent.output_tokens) == (900, 16_000)
    assert len(recorder.requests) == 1


async def test_a_retry_cut_off_at_its_output_bound_is_not_repaired_into_an_instance() -> None:
    """`finish_reason` is read because `json-repair` cannot tell: `{"needs_grounding": true,
    "confidence": 9` is a provider that stopped after the first digit of 95, and repaired it is
    a valid `Graded` with a wrong value. Both attempts were billed, so both reach the ledger."""
    client = build_client(
        _answers(
            _ok(INVALID, prompt_tokens=120, completion_tokens=30),
            _ok(
                '{"needs_grounding": true, "confidence": 9',
                prompt_tokens=150,
                completion_tokens=16_000,
                finish_reason="length",
            ),
        )
    )

    with pytest.raises(StructuredOutputError) as failed:
        await StructuredOutput(client).parse(router_request(), Graded)

    assert "output bound" in str(failed.value)
    assert [(usage.input_tokens, usage.output_tokens) for usage in failed.value.discarded] == [
        (120, 30),
        (150, 16_000),
    ]


async def test_an_answer_that_stopped_of_its_own_accord_is_accepted() -> None:
    """The guard is on `length` and nothing else: a `stop` is a finished answer."""
    client = build_client(
        _answers(_ok('{"needs_grounding": true, "confidence": 95}', finish_reason="stop"))
    )

    result = await StructuredOutput(client).parse(router_request(), Graded)

    assert result.value == Graded(needs_grounding=True, confidence=95)


# -------------------------------------------- the discarded attempt, as it happens ---


async def test_an_attempt_is_reported_when_it_is_discarded_not_when_the_call_ends() -> None:
    """The retry behind an invalid answer is a second trip to a provider that can fail.

    When it does, the `ProviderError` escapes as itself and carries nothing, so the callback
    reports the first attempt before the retry runs and no later outcome can take it off the
    ledger (§18.9 Group B).
    """
    reported: list[tuple[int, int]] = []
    client = build_client(
        _answers(
            _ok(INVALID, prompt_tokens=120, completion_tokens=30),
            *[httpx2.Response(500, json={"error": {"message": "upstream exploded"}})] * 4,
        )
    )

    with pytest.raises(InferenceError) as failed:
        await StructuredOutput(client).parse(
            router_request(),
            GroundingDecision,
            on_discarded=lambda usage: reported.append((usage.input_tokens, usage.output_tokens)),
        )

    assert reported == [(120, 30)]
    # Not a `StructuredOutputError`: the provider is what failed, and §20.5's breaker is for
    # exactly this.
    assert not isinstance(failed.value, StructuredOutputError)


@pytest.mark.parametrize("content", ["", '{"needs_grounding": tr'], ids=["empty", "cut off"])
async def test_an_answer_the_provider_interrupted_leaves_as_the_outage_it_is(content: str) -> None:
    """Asking again would meet the same outage, and §20.5's breaker counts a provider failure
    only if it arrives as one. It was billed, so it is reported before it leaves."""
    reported: list[tuple[int, int]] = []
    recorder = Recorder()
    client = build_client(
        _answers(
            _ok(
                content,
                prompt_tokens=120,
                completion_tokens=30,
                finish_reason="insufficient_system_resource",
            )
        ),
        recorder=recorder,
    )

    with pytest.raises(InterruptedResponseError):
        await StructuredOutput(client).parse(
            router_request(),
            GroundingDecision,
            on_discarded=lambda usage: reported.append((usage.input_tokens, usage.output_tokens)),
        )

    assert reported == [(120, 30)]
    assert len(recorder.requests) == 1


async def test_the_callback_reports_exactly_what_the_failure_carries() -> None:
    """One report per discarded attempt, and no attempt reported twice: a caller that files the
    callback's usages and then reads the error's must not charge the same call twice."""
    reported: list[tuple[int, int]] = []
    client = build_client(
        _answers(
            _ok(INVALID, prompt_tokens=120, completion_tokens=30),
            _ok("  \n", prompt_tokens=150, completion_tokens=4),
        )
    )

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
    client = build_client(_answers(_ok(VALID)), recorder=recorder)

    await StructuredOutput(client).parse(router_request(), GroundingDecision)

    assert recorder.header("X-Eulen-Purpose") == Purpose.ROUTER.value
    # The internal level (`inference_internal_reasoning_level`); see `accounts/reasoning.py`.
    assert recorder.body()["reasoning_effort"] == "low"
