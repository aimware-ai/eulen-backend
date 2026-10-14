"""Fast financial-boundary checks; production workload evaluation runs only in CI."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest

from tools.stop_evidence import prior_spend
from tools.stop_workload import CHAT, EMBEDDING, RERANKER, Receipts, corpus_digest, registered_cases


@pytest.mark.parametrize("model", [CHAT, EMBEDDING, RERANKER])
async def test_provider_receipts_release_only_the_measured_cost(tmp_path: Path, model: str) -> None:
    receipts = Receipts(tmp_path / "calls.jsonl", Decimal(1), [])
    body: dict[str, Any] = {"model": model}
    reply: dict[str, Any]
    if model == CHAT:
        route = "/v1/openai/chat/completions"
        body.update(max_tokens=100, messages=[{"role": "user", "content": "question"}])
        reply = {
            "model": model,
            "usage": {
                "prompt_tokens": 100,
                "prompt_tokens_details": {"cached_tokens": 20},
                "completion_tokens": 10,
            },
        }
        expected = Decimal("0.0000069")
    elif model == EMBEDDING:
        route = "/v1/openai/embeddings"
        body["input"] = ["question"]
        reply = {"model": model, "usage": {"prompt_tokens": 100}, "data": []}
        expected = Decimal("0.000001")
    else:
        route = f"/v1/inference/{RERANKER}"
        body = {"queries": ["question"], "documents": ["document"]}
        reply = {"input_tokens": 100, "scores": [0.9]}
        expected = Decimal("0.000001")
    # Both native and SDK clients must support the hook and retain the response body.
    if model == RERANKER:
        async with httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=reply)),
            event_hooks={"request": [receipts.request], "response": [receipts.response]},
        ) as client:
            response = await client.post(f"https://api.deepinfra.com{route}", json=body)
            assert response.json() == reply
    else:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=reply)),
            event_hooks={"request": [receipts.request], "response": [receipts.response]},
        ) as sdk:
            sdk_response = await sdk.post(f"https://api.deepinfra.com{route}", json=body)
            assert sdk_response.json() == reply
    assert receipts.reserved == expected
    assert prior_spend([receipts.path]) == expected
    assert "authorization" not in receipts.path.read_text().lower()
    if model == EMBEDDING:
        assert json.loads(receipts.vectors.read_text())["response"] == reply


async def test_parallel_calls_cannot_exceed_the_aggregate_hold(tmp_path: Path) -> None:
    receipts = Receipts(tmp_path / "calls.jsonl", Decimal("0.07"), [])
    body = {"model": CHAT, "max_tokens": 100, "messages": []}
    outcomes = await asyncio.gather(
        *(
            receipts.request(
                httpx.Request(
                    "POST", "https://api.deepinfra.com/v1/openai/chat/completions", json=body
                )
            )
            for _ in range(2)
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(outcome, ValueError) for outcome in outcomes) == 1
    assert prior_spend([receipts.path]) == receipts.reserved
    assert len(receipts.calls) == 1


@pytest.mark.parametrize("status,tokens", [(503, None), (200, None), (200, True), (200, -1)])
async def test_unverified_work_keeps_its_full_hold(
    tmp_path: Path, status: int, tokens: object
) -> None:
    receipts = Receipts(tmp_path / "calls.jsonl", Decimal(1), [])
    request = httpx2.Request(
        "POST",
        f"https://api.deepinfra.com/v1/inference/{RERANKER}",
        json={"queries": ["query"], "documents": ["source"]},
    )
    await receipts.request(request)
    bound = receipts.reserved
    response = httpx2.Response(status, request=request, json={"input_tokens": tokens})
    if status == 200:
        with pytest.raises(ValueError, match="unverified"):
            await receipts.response(response)
    else:
        await receipts.response(response)
    assert receipts.reserved == bound == prior_spend([receipts.path])


@pytest.mark.parametrize(
    "route",
    [
        "http://api.deepinfra.com/v1/openai/embeddings",
        "https://evil.example/v1/openai/embeddings",
        "https://api.deepinfra.com/v1/openai/images/generations",
    ],
)
async def test_unregistered_routes_never_authorize_spend(tmp_path: Path, route: str) -> None:
    receipts = Receipts(tmp_path / "calls.jsonl", Decimal(1), [])
    with pytest.raises(ValueError, match="registered"):
        await receipts.request(
            httpx.Request("POST", route, json={"model": EMBEDDING, "input": "q"})
        )
    assert not receipts.calls
    assert not receipts.path.exists()


def test_the_pilot_scope_is_fixed_and_development_only() -> None:
    cases = registered_cases()
    assert len(cases) == 4
    assert {case.language for case in cases} == {"ar", "en"}
    assert all(case.id.endswith(("001", "002")) for case in cases)
    assert len(corpus_digest()) == 64
