"""§32.10's reproduction, against the real route (§9.6, §29.3, §33.1 item 4).

**This module is the one place in the suite that reaches a provider.** §29.3 exercises the
inference provider against recorded fixtures in CI and against a live sandbox in staging,
and §32.10 requires one thing that a fixture cannot give: *"reproduce the documented
`json_schema`-rejection failure against the real DeepInfra route before relying on default
mode selection."* A recorded fixture answers whatever it was recorded to answer, so it can
prove the fallback works and cannot prove which path the real route takes.

Every test here **skips** unless a provider is configured in the ambient environment — and
**fails instead under `CI`**, which injects the three variables from the `ci` environment's
secrets, so a run that cannot reach the route is never read as one that passed. Each one
costs real tokens when it runs. That is deliberate and it is the point: the answer is only
worth having when it came from the endpoint the product will actually use.

**What running these settles.** `StructuredResult.fallback_used` on the real route answers
§32.10's open question with a measurement rather than an assumption: if it is always true,
native `json_schema` is dead weight on this route and the mode selection should be
inverted; if it is always false, the fallback is insurance and stays. The
`cached_input_tokens` assertion is the same idea for §33.1 item 4 — it establishes whether
the route reports cached input at all, which is the precondition for measuring §32.32's
prefix-cache saving.
"""

from __future__ import annotations

import math
import os
import secrets
from collections.abc import Mapping
from typing import Any, Final, NoReturn

import httpx
import openai
import pytest
from pydantic import BaseModel

from config import Environment, load_settings
from eulen.accounts.ledger import Purpose
from eulen.inference.client import (
    Completion,
    CredentialReference,
    Finished,
    InferenceClient,
    InferenceError,
    InferenceRequest,
    ProviderRefusal,
    ProviderRejectedRequestError,
    StreamEvent,
    UsageReported,
    failure_facts,
    translate,
)
from eulen.inference.reasoning import INTERNAL_EFFORT, LADDER, ReasoningEffort
from eulen.inference.structured import StructuredOutput
from eulen.inference.tokens import RECONCILIATION_TOLERANCE, count_messages
from eulen.inference.wire import Message, serialise
from tests.conftest import AMBIENT_ENVIRONMENT
from tests.eulen.inference.conftest import ATTACHMENT_BYTE_BUDGET, OUTPUT_CAPS

REQUIRED = ("INFERENCE_BASE_URL", "INFERENCE_API_KEY", "INFERENCE_MODEL")

WINDOW: Final = int(
    AMBIENT_ENVIRONMENT.get("INFERENCE_CONTEXT_WINDOW_TOKENS")
    or load_settings(Environment.TEST).inference_context_window_tokens
)
"""The served window this client is built with — the deployment's, or the profile's default.

Read from the ambient environment rather than from the isolated test settings for the same
reason the client's endpoint is: a staging run that configures a different window must have its
overflow classification exercised against *that* number, not against the suite's default.
"""

PAYMENT_REQUIRED = 402
"""The status the route returns when the account cannot pay for a generation.

Matched on the **status code**, not on the provider's wording — `client.translate`
deliberately discards provider text so a message that echoed a key could never propagate
(§21.1), which leaves the code as the only thing that survives to here. It is also the
more precise signal: `402 Payment Required` means exactly "this account cannot pay".

The distinction it draws matters. An unfunded account is a **provisioning** state — Phase
5's listed provisioning is a DeepInfra account *and* the funds behind it — whereas a
rejected parameter or a malformed request is a defect in this backend. Collapsing the two
would let a real bug hide behind a billing message, so everything that is not a 402 still
fails.
"""


def cannot_run(reason: str) -> NoReturn:
    """End a test that could not reach the route: a skip on a developer's machine, a
    failure under `CI`.

    CI injects the provider from the `ci` environment's secrets (`ci.yml`'s "Inference provider"
    step) and pays for the funding behind them, so there an unreachable route means a
    reproduction that quietly stopped running — and a skip reads as a pass.
    """
    if os.environ.get("CI"):
        pytest.fail(f"{reason} CI is configured to run this reproduction.")
    pytest.skip(reason)


def require_provider() -> None:
    """Skip, or fail under `CI`, unless the three variables are in the ambient environment."""
    missing = [name for name in REQUIRED if not AMBIENT_ENVIRONMENT.get(name)]
    if missing:
        cannot_run(f"No inference provider configured ({', '.join(missing)}).")


def _skip_if_unfunded(error: BaseException) -> None:
    """End the test on an unfunded account; re-raise anything else."""
    if isinstance(error, ProviderRejectedRequestError) and error.status_code == PAYMENT_REQUIRED:
        cannot_run(
            "The provider account has no balance, so no generation can be performed. "
            "§32.10's reproduction stays outstanding until funds are added — this is a "
            "provisioning gap, not a passing test."
        )
    raise error


@pytest.fixture
def live_client() -> InferenceClient:
    """A client against the configured provider, or a skip (a failure under `CI`).

    Read from the ambient environment rather than from settings, exactly as the Postgres
    and Redis fixtures are: `isolated_environment` strips every declared variable before
    each test, so a live endpoint cannot be reached by accident — only on purpose.
    """
    require_provider()

    key = AMBIENT_ENVIRONMENT["INFERENCE_API_KEY"]
    return InferenceClient(
        base_url=AMBIENT_ENVIRONMENT["INFERENCE_BASE_URL"],
        model=AMBIENT_ENVIRONMENT["INFERENCE_MODEL"],
        credential=CredentialReference(entry_point="INFERENCE_API_KEY", read=lambda: key),
        timeout_seconds=60.0,
        max_retries=1,
        attachment_byte_budget=65_536,
        max_output_tokens=OUTPUT_CAPS,
        context_window_tokens=WINDOW,
    )


class Classification(BaseModel):
    """A response model the size of the ones §9.6's four subsystems actually use."""

    needs_grounding: bool
    confidence: float


def _request(*, effort: ReasoningEffort = INTERNAL_EFFORT) -> InferenceRequest:
    return InferenceRequest(
        messages=(
            Message.system("You classify study questions. Answer only in the required shape."),
            Message.user("Does 'what did my lecture slides say about mitosis' need grounding?"),
        ),
        purpose=Purpose.ROUTER,
        effort=effort,
    )


@pytest.mark.parametrize("effort", sorted({effort.value for effort in LADDER.values()}))
async def test_every_effort_the_ladder_can_emit_is_one_the_route_accepts(
    live_client: InferenceClient, effort: str
) -> None:
    """§9.5's ladder is only correct if the route validates every value it can emit.

    Parameter validation runs **before** the balance check on this route, so a rejected
    value returns `422` while an accepted one gets as far as generation. That ordering is
    what makes this checkable independently of funding, and it is what caught the
    architecture's original `off` literal.

    Parametrised over `LADDER` rather than a written-out list, so adding a rung without
    checking it against the route is not something this suite can be quiet about.
    """
    try:
        response = await live_client.sdk.post(
            "/chat/completions",
            body={
                "model": AMBIENT_ENVIRONMENT["INFERENCE_MODEL"],
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 1,
                "reasoning_effort": effort,
            },
            cast_to=httpx.Response,
        )
    except openai.APIStatusError as rejected:
        assert rejected.status_code != 422, (
            f"the route rejects {effort!r}, which §9.5's ladder can emit: {rejected}"
        )
        _skip_if_unfunded(translate(rejected))
        raise
    finally:
        await live_client.aclose()

    assert response is not None


async def test_the_route_still_rejects_the_literal_the_architecture_first_recorded(
    live_client: InferenceClient,
) -> None:
    """The measurement that corrected §9.3, pinned so it cannot quietly drift back.

    §9.3 originally recorded the vocabulary as `off | low | high | max` on the evidence of
    DeepSeek's published integration. This route rejects `off` outright and names what it
    accepts. The value is a claim about a third party, so it is a test rather than a
    sentence: if the route ever starts accepting `off`, the correction in §32.34 deserves
    re-reading rather than silently becoming wrong in the other direction.
    """
    try:
        with pytest.raises(openai.APIStatusError) as raised:
            await live_client.sdk.post(
                "/chat/completions",
                body={
                    "model": AMBIENT_ENVIRONMENT["INFERENCE_MODEL"],
                    "messages": [{"role": "user", "content": "ping"}],
                    "max_tokens": 1,
                    "reasoning_effort": "off",
                },
                cast_to=httpx.Response,
            )
    finally:
        await live_client.aclose()

    assert raised.value.status_code == 422, "parameter validation, not a balance refusal"
    message = str(raised.value)
    assert "reasoning_effort" in message
    for accepted in ("none", "low", "medium", "high", "max"):
        assert accepted in message


async def test_the_route_answers_a_structured_call_one_way_or_the_other(
    live_client: InferenceClient,
) -> None:
    """§32.10, reproduced rather than assumed.

    The assertion is deliberately not "the primary path works" or "the fallback runs" —
    either outcome is a valid answer, and which one it is has never been established for
    this route. What must hold is that a structured call **succeeds**, and that whichever
    path produced it is reported rather than hidden.
    """
    try:
        result = await StructuredOutput(live_client).parse(_request(), Classification)
    except InferenceError as error:
        _skip_if_unfunded(error)
        raise
    finally:
        await live_client.aclose()

    assert isinstance(result.value, Classification)
    assert result.usage.output_tokens > 0
    # Recorded to stderr rather than asserted: the value is the measurement §32.10 asks
    # for, and pinning it would turn a provider-side change into a red test rather than
    # into the signal it actually is.
    print(  # noqa: T201
        f"[§32.10] json_schema rejected on this route: {result.fallback_used}",
    )


async def test_a_streamed_call_returns_usage_before_it_finishes(
    live_client: InferenceClient,
) -> None:
    """§9.3's `include_usage` rule, against the endpoint that has to honour it.

    The whole settle path rests on this: if the real route omits `usage` from a streamed
    call, §18.6 has nothing to reconcile against and the credit model has no verification
    mechanism at all (§25.2). A fixture cannot answer that question.
    """
    events: list[StreamEvent] = []
    try:
        async for event in live_client.stream(
            InferenceRequest(
                messages=(Message.user("Reply with the single word: ready."),),
                purpose=Purpose.CHAT,
                effort=ReasoningEffort.LOW,
            )
        ):
            events.append(event)
    except InferenceError as error:
        _skip_if_unfunded(error)
        raise
    finally:
        await live_client.aclose()

    kinds = [type(event) for event in events]
    assert UsageReported in kinds, "the route must return a usage block (§9.3)"
    assert kinds.index(UsageReported) < kinds.index(Finished)

    finished = events[-1]
    assert isinstance(finished, Finished)
    assert finished.message.content != ""


CACHE_THRESHOLD_TOKENS = 1024
"""The block size this route caches in, measured 2026-08-25.

A prefix shorter than this reports **zero** cached input however many times it is
replayed, which is not the same fact as "the route does not report cached input" — the
first version of this test measured below the threshold and concluded the latter. The
prefix below is deliberately past it, because a measurement taken where the mechanism
cannot engage answers nothing.
"""

CACHEABLE_PREFIX = "You are Eulen, an academically grounded study assistant. " * 120


async def test_an_identical_prefix_is_reported_as_cached_input(
    live_client: InferenceClient,
) -> None:
    """§33.1 item 4, and the precondition §32.32's whole cost argument rests on.

    §32.32 makes "auxiliary calls append, never prepend" the single largest identified
    input-token lever in the product, and §25.3 watches the cached-versus-uncached ratio
    for regressions. Neither is worth anything if the route does not break cached input
    out of the prompt total — so this establishes that it does, against a prefix large
    enough for the cache to engage.

    The **totals** are asserted because they are a real invariant: two identical requests
    consume the same prompt, however it is split. The split itself is reported rather than
    pinned, since cache residency is the provider's business and an eviction between the
    two calls is not a defect in this backend.
    """
    request = InferenceRequest(
        messages=(
            Message.system(CACHEABLE_PREFIX),
            Message.user("Reply with one word: ok."),
        ),
        purpose=Purpose.ROUTER,
        effort=INTERNAL_EFFORT,
    )
    try:
        first = await live_client.complete(request)
        second = await live_client.complete(request)
    except InferenceError as error:
        _skip_if_unfunded(error)
        raise
    finally:
        await live_client.aclose()

    def total(completion: Completion) -> int:
        return completion.usage.input_tokens + completion.usage.cached_input_tokens

    assert total(first) == total(second), "identical requests consume identical prompts"
    assert total(first) > CACHE_THRESHOLD_TOKENS, "the prefix must be past the cache block"
    assert second.usage.cached_input_tokens % CACHE_THRESHOLD_TOKENS == 0, (
        "the route reports cached input in whole blocks"
    )
    print(  # noqa: T201
        "[§33.1 item 4] cached input on an identical prefix: "
        f"{first.usage.cached_input_tokens} then {second.usage.cached_input_tokens} "
        f"of {total(first)} prompt tokens",
    )


async def test_the_route_does_not_count_a_reasoning_trace_it_was_sent(
    live_client: InferenceClient,
) -> None:
    """The measurement §8.1's budget now depends on, against the endpoint that decides it.

    §9.3 requires `reasoning_content` to round-trip and `wire.py` sends it. Whether the
    route *reads* it had never been established, and `eulen/inference/tokens.py` assumed it
    did — which charged the shared context budget several thousand phantom tokens on every
    reasoning-carrying turn, evicting real passages and real history to make room for text
    the model never saw. The error grew with the reasoning dial, so it was worst exactly
    where a student had asked for the most thought.

    Three requests, identical but for where the trace sits. The assertion is the *contrast*
    rather than an absolute count: a trace in `reasoning_content` must cost what no trace
    costs, and the same text in `content` must cost more. If the route ever starts reading
    the field, `UNCOUNTED_KEYS` deserves re-reading and this test is what says so.
    """
    trace = "Let me think about this carefully. " * 400
    base: list[dict[str, str]] = [
        {"role": "user", "content": "What is six times seven?"},
        {"role": "assistant", "content": "Forty-two."},
        {"role": "user", "content": "And nine times nine?"},
    ]

    async def prompt_tokens(messages: list[dict[str, str]]) -> int:
        response = await live_client.sdk.post(
            "/chat/completions",
            body={
                "model": AMBIENT_ENVIRONMENT["INFERENCE_MODEL"],
                "messages": messages,
                "max_tokens": 1,
                "reasoning_effort": ReasoningEffort.LOW.value,
            },
            cast_to=httpx.Response,
        )
        return int(response.json()["usage"]["prompt_tokens"])

    try:
        without = await prompt_tokens(base)
        with_trace = await prompt_tokens(
            [base[0], {**base[1], "reasoning_content": trace}, base[2]]
        )
        as_content = await prompt_tokens(
            [base[0], {"role": "assistant", "content": trace + "Forty-two."}, base[2]]
        )
    except openai.APIStatusError as rejected:
        _skip_if_unfunded(translate(rejected))
        raise
    finally:
        await live_client.aclose()

    assert with_trace == without, (
        "the route now counts `reasoning_content`; `tokens.UNCOUNTED_KEYS` excludes it on "
        "the measurement that it does not"
    )
    assert as_content > without, (
        "the same text in `content` must be counted, or the probe is measuring nothing"
    )


OVERFLOW_MARGIN: Final = 1.0 + RECONCILIATION_TOLERANCE
"""How far past the window the probe's prompt is built: the tolerance §8.7 reconciles within.

Ten percent over the *declared* window, calibrated against the provider's own count on a
sample of the same text (`_provider_count`), so the probe is past the provider's window and not
merely past an estimate of it. The allowance is the one `tokens.RECONCILIATION_TOLERANCE`
already gives every assembled request rather than a number chosen for this test.
"""

WINDOW_FIELDS: Final = (
    "context_length",
    "max_context_window",
    "max_context_tokens",
    "context_window",
)
"""What a model catalogue entry may call its window.

Read from `metadata` first — the served route nests it there (`metadata.context_length`, with
`max_tokens` beside it; `eval/inference/route_window.json` is the measurement) — and from the
entry's top level as a fallback, because that is where an OpenAI-shaped record would put it.
"""


def _declared_window(record: Mapping[str, Any]) -> int | None:
    """The window a catalogue entry declares, or `None` where it declares none."""
    metadata = record.get("metadata")
    for source in (metadata if isinstance(metadata, Mapping) else {}, record):
        for field in WINDOW_FIELDS:
            value = source.get(field)
            if isinstance(value, int) and value > 0:
                return value
    return None


def _random_text(characters: int) -> str:
    """`characters` of random hex.

    **High entropy is the point, not a convenience.** A repeated sentence compresses under the
    provider's tokenizer — a 4.69 MB prompt built from one sentence counted 692,070 tokens while
    a 2.00 MB random prompt counted 1,155,530 — so the ratio measured on a small sample of
    repeated text does not extrapolate to a large one. Random hex has no repeated structure for
    BPE to merge, which is what makes a 40,000-character sample a valid calibration for a
    2,000,000-character request.
    """
    return secrets.token_hex(characters // 2 + 1)[:characters]


async def _provider_count(client: InferenceClient, text: str) -> int:
    """What the provider itself counts `text` as, from one `max_tokens: 1` call.

    The reference call is the calibration: a sample of the *same* text answers how many tokens
    this route spends per character, so the oversized prompt below is sized in the provider's
    units rather than in this backend's estimate of them.
    """
    response = await client.sdk.post(
        "/chat/completions",
        body={
            "model": AMBIENT_ENVIRONMENT["INFERENCE_MODEL"],
            "messages": [{"role": "user", "content": text}],
            "max_tokens": 1,
            "reasoning_effort": INTERNAL_EFFORT.value,
        },
        cast_to=httpx.Response,
    )
    return int(response.json()["usage"]["prompt_tokens"])


async def _catalogue(live_client: InferenceClient) -> dict[str, Any]:
    """This deployment's entry in the provider's model catalogue, or `{}`.

    The read `InferenceClient.probe` makes. It is evidence rather than the measurement, so a
    route that will not serve a catalogue does not fail the tests below — they fall back to the
    configured window and to the refusal itself.
    """
    try:
        response = await live_client.sdk.get("/models", cast_to=httpx.Response)
        payload = response.json()
    except (openai.OpenAIError, httpx.HTTPError, ValueError):
        return {}
    if not isinstance(payload, Mapping):
        return {}
    entries = payload.get("data")
    if not isinstance(entries, list):
        return {}
    model = AMBIENT_ENVIRONMENT["INFERENCE_MODEL"]
    for entry in entries:
        if isinstance(entry, Mapping) and entry.get("id") == model:
            return dict(entry)
    return {}


async def test_the_route_declares_the_window_this_deployment_configures(
    live_client: InferenceClient,
) -> None:
    """The configured window is the provider's own declaration, checked rather than assumed.

    The overflow classification compares the prompt this process counted against
    `inference_context_window_tokens`, so that number has to be the window the route enforces.
    The catalogue states it — `metadata.context_length` on the served route, measured on
    2026-10-17 and recorded with the refusal below in `eval/inference/route_window.json` — and a
    drift on either side is a red test rather than a cause that is quietly wrong.
    """
    try:
        entry = await _catalogue(live_client)
        # The catalogue read is the probe; calling it here is what pins that the readiness
        # check works against the live route at all (`GET /models/{id}` answers 404 on it).
        await live_client.probe()
    finally:
        await live_client.aclose()

    declared = _declared_window(entry)
    assert declared is not None, (
        "the catalogue entry declares no window, so `inference_context_window_tokens` cannot "
        f"be checked against it (entry: {entry})"
    )
    assert declared == WINDOW, (
        f"the route declares {declared} but this deployment configures {WINDOW}: re-measure "
        "`inference_context_window_tokens` (eval/inference/route_window.json) before the "
        "overflow classification decides against a window nobody serves"
    )


async def test_the_route_refuses_a_prompt_past_its_window(
    live_client: InferenceClient,
) -> None:
    """§20.5's overflow, measured against the route rather than inferred from its wording.

    **What the route does, measured on 2026-10-17** (`eval/inference/route_window.json`): a
    prompt of 1,155,530 tokens against the declared 1,048,576 answers `400` with a *top-level*
    envelope carrying `code: "context_length_exceeded"` and an `x-request-id` — and an
    over-window `max_tokens` alone is accepted, so the window is enforced on the prompt. That
    is exactly what `_refusal_of` reads, and this asserts the whole chain against it: our own
    count classifies the refusal, the provider's declared code classifies it *without* our
    count, the status is kept, the request id survives to the log, and the provider's wording
    does not reach the exception (§21.1).

    **Cheap by design.** The prompt is random hex sized from a 40,000-character calibration
    sample: a repeated sentence compresses under the provider's tokenizer (4.69 MB of one
    sentence counted 692,070 tokens), so only high-entropy text lets a small sample predict a
    large request. The request is then refused before generation, and the sample costs about a
    fifth of a cent.
    """
    model = AMBIENT_ENVIRONMENT["INFERENCE_MODEL"]
    try:
        declared = _declared_window(await _catalogue(live_client)) or WINDOW

        sample_characters = 40_000
        sample = _random_text(sample_characters)
        sample_tokens = await _provider_count(live_client, sample)
        per_character = sample_tokens / sample_characters
        assert per_character > 0, "the reference call reported no prompt tokens"

        target = math.ceil(declared * OVERFLOW_MARGIN)
        prompt = Message.user(_random_text(math.ceil(target / per_character)))
        messages = serialise((prompt,), attachment_byte_budget=ATTACHMENT_BYTE_BUDGET)
        counted = count_messages(messages)
        assert counted > WINDOW, (
            "the probe must be sized past the window it is testing, or it measures nothing"
        )

        try:
            response = await live_client.sdk.post(
                "/chat/completions",
                body={
                    "model": model,
                    "messages": messages,
                    "max_tokens": 1,
                    "reasoning_effort": INTERNAL_EFFORT.value,
                },
                cast_to=httpx.Response,
            )
        except openai.APIStatusError as rejected:
            if rejected.status_code == PAYMENT_REQUIRED:
                # An unfunded account refuses everything, so the overflow measurement stays
                # outstanding — the module's own posture for a provisioning state (§32.10).
                _skip_if_unfunded(translate(rejected))

            # The provider's own declaration, with none of this process's facts: if the route
            # names an overflow code, the classification must read it.
            declared_only = translate(rejected)
            assert isinstance(declared_only, ProviderRejectedRequestError)
            assert declared_only.refusal is ProviderRefusal.CONTEXT_WINDOW_EXCEEDED, (
                f"a {rejected.status_code} classified as {declared_only.refusal} from the "
                f"route's own envelope (body: {rejected.body})"
            )

            translated = translate(rejected, prompt_tokens=counted, window_tokens=WINDOW)
            assert isinstance(translated, ProviderRejectedRequestError), (
                "an oversized prompt is a refusal the provider understood, not a transient one"
            )
            assert translated.refusal is ProviderRefusal.CONTEXT_WINDOW_EXCEEDED
            assert translated.status_code == rejected.status_code
            assert rejected.response.headers.get("x-request-id") == (
                failure_facts(translated).get("provider_request_id")
            ), "the provider's own request id must survive to the log"
            assert "Input too long" not in str(translated), (
                "the provider's wording must not reach the exception (§21.1)"
            )
            print(  # noqa: T201
                f"[§20.5] {counted} estimated / {sample_tokens} reference tokens against a "
                f"declared {declared} and a configured {WINDOW}: status "
                f"{rejected.status_code}, classified {translated.refusal.value}, request id "
                f"{translated.provider_request_id is not None}"
            )
            return

        pytest.fail(
            f"the route answered a ~{target}-token prompt with status {response.status_code}, so "
            f"the {WINDOW}-token `inference_context_window_tokens` this deployment configures is "
            "not the window it enforces: re-measure it, or the overflow classification will be "
            f"deciding against a window nobody is serving (usage: {response.json().get('usage')})"
        )
    finally:
        await live_client.aclose()


def test_the_live_module_is_skipped_rather_than_stubbed() -> None:
    """A guard on the guard: this module must never quietly run against a stub.

    If the required variables were ever satisfied by the suite's own defaults rather than
    by a real deployment's environment, these tests would pass while proving nothing —
    which is the exact failure §32.10 says not to accept.
    """
    assert all(name.startswith("INFERENCE_") for name in REQUIRED)
    assert all(os.environ.get(name) is None for name in REQUIRED), (
        "the isolated-environment fixture must have stripped these; a value here means "
        "the suite is supplying its own provider configuration"
    )
