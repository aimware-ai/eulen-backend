"""Fast financial-boundary checks; production workload evaluation runs only in CI."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest

from eulen.accounts.metering import CreditLedgerEntry
from eulen.analytics.tinybird import CostEvent, CostLedgerStream, TokenMeasure
from tools.stop_evidence import prior_spend
from tools.stop_workload import (
    CHAT,
    EMBEDDING,
    RERANKER,
    VISUAL,
    Receipts,
    RecordedLedger,
    corpus_digest,
    ledger_record,
    registered_cases,
)


def test_ledger_export_preserves_mapped_hold_and_settlement() -> None:
    row = CreditLedgerEntry(held_credits=Decimal("2.5"), charged_credits=Decimal("0.4"))
    exported = ledger_record(row)
    assert exported["held_credits"] == "2.5"
    assert exported["charged_credits"] == "0.4"
    assert "estimated_credits" not in exported
    assert "settled_credits" not in exported


async def test_cost_stream_records_locally_without_claiming_publication(tmp_path: Path) -> None:
    receipts = Receipts(tmp_path / "calls.jsonl", Decimal(1), [])
    event = CostEvent(
        occurred_at=datetime.now(UTC),
        purpose="reranking",
        measure=TokenMeasure(input_tokens=100, cached_input_tokens=0, output_tokens=0),
        real_cost_usd=Decimal("0.000001"),
        provider="deepinfra",
        model=RERANKER,
        price_version="test-price",
    )
    async with httpx2.AsyncClient() as client:
        ledger: CostLedgerStream = RecordedLedger(client, receipts)
        assert not await ledger.record(event)
    saved = json.loads(receipts.path.read_text())
    assert saved["event"] == "cost_ledger"
    assert saved["row"] == event.as_row()
    assert saved["published_to_analytics"] is False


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
        unverified = json.loads(receipts.path.read_text().splitlines()[-1])
        assert unverified["reason"].startswith(f"HTTP {status} without a usage receipt")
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


@pytest.mark.parametrize("visual_only,model", [(False, VISUAL), (True, EMBEDDING)])
async def test_visual_diagnostic_and_workload_spending_are_separate(
    tmp_path: Path, visual_only: bool, model: str
) -> None:
    receipts = Receipts(tmp_path / "calls.jsonl", Decimal(1), [], visual_only=visual_only)
    with pytest.raises(ValueError, match="registered scope"):
        await receipts.request(
            httpx2.Request(
                "POST",
                "https://api.deepinfra.com/v1/openai/embeddings",
                json={"model": model, "input": [[{"type": "text", "text": "question"}]]},
            )
        )
    assert not receipts.calls


async def test_visual_receipt_is_counted_against_its_own_cap(tmp_path: Path) -> None:
    receipts = Receipts(tmp_path / "calls.jsonl", Decimal("0.01"), [], visual_only=True)
    request = httpx2.Request(
        "POST",
        "https://api.deepinfra.com/v1/openai/embeddings",
        json={"model": VISUAL, "input": [[{"type": "text", "text": "question"}]]},
    )
    await receipts.request(request)
    assert receipts.reserved == Decimal("0.0001024")
    await receipts.response(
        httpx2.Response(
            200,
            request=request,
            json={
                "model": VISUAL,
                "data": [],
                "usage": {"prompt_tokens": 100},
            },
        )
    )
    assert receipts.reserved == prior_spend([receipts.path]) == Decimal("0.000001")


def test_the_pilot_scope_is_fixed_and_development_only() -> None:
    cases = registered_cases()
    assert len(cases) == 4
    assert {case.language for case in cases} == {"ar", "en"}
    assert all(case.id.endswith(("001", "002")) for case in cases)
    assert len(corpus_digest()) == 64


class _Register:
    """`tools.spend.DevelopmentSpend`'s `record`, kept in memory."""

    def __init__(self) -> None:
        self.filed: list[tuple[Any, Any, str | None]] = []

    async def record(
        self, usage: Any, *, purpose: Any = None, at: Any = None, model: str | None = None
    ) -> bool:
        self.filed.append((usage, purpose, model))
        return True


@pytest.mark.parametrize(
    "model,expected",
    [(CHAT, "chat"), (EMBEDDING, "embedding"), (RERANKER, "reranking")],
)
async def test_each_priced_receipt_reaches_the_register_once(
    tmp_path: Path, model: str, expected: str
) -> None:
    from typing import cast

    from tools.spend import DevelopmentSpend

    receipts = Receipts(tmp_path / "calls.jsonl", Decimal(1), [])
    register = _Register()
    receipts.spend = cast("DevelopmentSpend", register)
    if model == RERANKER:
        request = httpx2.Request(
            "POST",
            f"https://api.deepinfra.com/v1/inference/{RERANKER}",
            json={"queries": ["q"], "documents": ["d"]},
        )
        reply: dict[str, Any] = {"input_tokens": 100, "scores": [0.9]}
    elif model == CHAT:
        request = httpx2.Request(
            "POST",
            "https://api.deepinfra.com/v1/openai/chat/completions",
            json={"model": CHAT, "max_tokens": 10, "messages": []},
        )
        reply = {
            "model": CHAT,
            "usage": {
                "prompt_tokens": 100,
                "prompt_tokens_details": {"cached_tokens": 20},
                "completion_tokens": 5,
            },
        }
    else:
        request = httpx2.Request(
            "POST",
            "https://api.deepinfra.com/v1/openai/embeddings",
            json={"model": EMBEDDING, "input": ["q"]},
        )
        reply = {"model": EMBEDDING, "usage": {"prompt_tokens": 100}, "data": []}
    await receipts.request(request)
    await receipts.response(httpx2.Response(200, request=request, json=reply))

    [(usage, purpose, filed_model)] = register.filed
    assert purpose.value == expected
    assert filed_model == model
    assert usage.input_tokens + usage.cached_input_tokens == 100
    events = [json.loads(line) for line in receipts.path.read_text().splitlines()]
    assert [event["event"] for event in events][-1] == "registered"
    assert events[-1]["activity"] == "retrieval_eval_tier2"


async def test_a_rejected_call_files_nothing_in_the_register(tmp_path: Path) -> None:
    from typing import cast

    from tools.spend import DevelopmentSpend

    receipts = Receipts(tmp_path / "calls.jsonl", Decimal(1), [])
    register = _Register()
    receipts.spend = cast("DevelopmentSpend", register)
    request = httpx2.Request(
        "POST",
        f"https://api.deepinfra.com/v1/inference/{RERANKER}",
        json={"queries": ["q"], "documents": ["d"]},
    )
    await receipts.request(request)
    await receipts.response(httpx2.Response(405, request=request, json={"error": "refused"}))

    assert register.filed == []


@pytest.mark.parametrize("sha", ["", "abc123", "A" * 40, "g" * 40, "0" * 39])
def test_an_evaluation_without_the_commit_it_measures_is_refused(sha: str) -> None:
    from tools.stop_evidence import require_commit

    with pytest.raises(ValueError, match="scoped GitHub Actions"):
        require_commit(sha)


def test_the_commit_the_workflow_passes_is_the_runs_provenance() -> None:
    from tools.stop_evidence import require_commit

    sha = "cfa9a3092f745dbda13a313006bd23f8a7e64e7d"
    assert require_commit(sha) == sha
