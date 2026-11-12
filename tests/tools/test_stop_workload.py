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

from eulen.accounts.events.tinybird import CostEvent, CostLedgerStream, TokenMeasure
from eulen.accounts.metering import CreditLedgerEntry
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
        provider="deepseek",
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
        route = "https://api.deepseek.com/chat/completions"
        body.update(max_tokens=100, messages=[{"role": "user", "content": "question"}])
        reply = {
            "model": model,
            "usage": {
                "prompt_tokens": 100,
                "prompt_tokens_details": {"cached_tokens": 20},
                "completion_tokens": 10,
            },
        }
        # 80 uncached at $0.30, 20 cached at $0.006 and 10 out at $1.20 per million.
        expected = Decimal("0.00003612")
    elif model == EMBEDDING:
        route = "https://openrouter.ai/api/v1/embeddings"
        body["input"] = ["question"]
        reply = {"model": model, "usage": {"prompt_tokens": 100}, "data": []}
        expected = Decimal("0.00000211")
    else:
        route = "https://openrouter.ai/api/v1/rerank"
        body = {"model": RERANKER, "query": "question", "documents": ["document"]}
        reply = {"usage": {"total_tokens": 100}, "results": [{"index": 0, "relevance_score": 0.9}]}
        expected = Decimal("0.00000211")
    # Both native and SDK clients must support the hook and retain the response body.
    if model == RERANKER:
        async with httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=reply)),
            event_hooks={"request": [receipts.request], "response": [receipts.response]},
        ) as client:
            response = await client.post(route, json=body)
            assert response.json() == reply
    else:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=reply)),
            event_hooks={"request": [receipts.request], "response": [receipts.response]},
        ) as sdk:
            sdk_response = await sdk.post(route, json=body)
            assert sdk_response.json() == reply
    assert receipts.reserved == expected
    assert prior_spend([receipts.path]) == expected
    assert "authorization" not in receipts.path.read_text().lower()
    if model == EMBEDDING:
        assert json.loads(receipts.vectors.read_text())["response"] == reply


async def test_parallel_calls_cannot_exceed_the_aggregate_hold(tmp_path: Path) -> None:
    # One hold is the whole 1,048,576-token context at $0.30 plus 100 out at $1.20 per million
    # ($0.3146928), so the cap holds one call and not two.
    receipts = Receipts(tmp_path / "calls.jsonl", Decimal("0.50"), [])
    body = {"model": CHAT, "max_tokens": 100, "messages": []}
    outcomes = await asyncio.gather(
        *(
            receipts.request(
                httpx.Request("POST", "https://api.deepseek.com/chat/completions", json=body)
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
        "https://openrouter.ai/api/v1/rerank",
        json={"model": RERANKER, "query": "query", "documents": ["source"]},
    )
    await receipts.request(request)
    bound = receipts.reserved
    response = httpx2.Response(status, request=request, json={"usage": {"total_tokens": tokens}})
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
        "http://openrouter.ai/api/v1/embeddings",
        "https://evil.example/api/v1/embeddings",
        "https://openrouter.ai/api/v1/images/generations",
        "https://api.deepseek.com/api/v1/embeddings",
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
                "https://openrouter.ai/api/v1/embeddings",
                json={"model": model, "input": [[{"type": "text", "text": "question"}]]},
            )
        )
    assert not receipts.calls


async def test_visual_receipt_is_counted_against_its_own_cap(tmp_path: Path) -> None:
    receipts = Receipts(tmp_path / "calls.jsonl", Decimal("0.06"), [], visual_only=True)
    request = httpx2.Request(
        "POST",
        "https://openrouter.ai/api/v1/embeddings",
        json={"model": VISUAL, "input": [[{"type": "text", "text": "question"}]]},
    )
    await receipts.request(request)
    assert receipts.reserved == Decimal("0.054016")  # 128,000 tokens at $0.422 per million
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
    assert receipts.reserved == prior_spend([receipts.path]) == Decimal("0.0000422")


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
            "https://openrouter.ai/api/v1/rerank",
            json={"model": RERANKER, "query": "q", "documents": ["d"]},
        )
        reply: dict[str, Any] = {
            "usage": {"total_tokens": 100},
            "results": [{"index": 0, "relevance_score": 0.9}],
        }
    elif model == CHAT:
        request = httpx2.Request(
            "POST",
            "https://api.deepseek.com/chat/completions",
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
            "https://openrouter.ai/api/v1/embeddings",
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
        "https://openrouter.ai/api/v1/rerank",
        json={"model": RERANKER, "query": "q", "documents": ["d"]},
    )
    await receipts.request(request)
    await receipts.response(httpx2.Response(405, request=request, json={"error": "refused"}))

    assert register.filed == []


async def test_a_request_refused_before_any_work_gives_its_bound_back(tmp_path: Path) -> None:
    receipts = Receipts(tmp_path / "pilot.jsonl", Decimal(1), [])
    request = httpx2.Request(
        "POST",
        "https://openrouter.ai/api/v1/rerank",
        json={"model": RERANKER, "query": "q", "documents": ["d"]},
    )
    await receipts.request(request)
    assert receipts.reserved > 0

    await receipts.response(httpx2.Response(400, request=request, json={"error": "refused"}))

    assert receipts.reserved == 0


@pytest.mark.parametrize("sha", ["", "abc123", "A" * 40, "g" * 40, "0" * 39])
def test_an_evaluation_without_the_commit_it_measures_is_refused(sha: str) -> None:
    from tools.stop_evidence import require_commit

    with pytest.raises(ValueError, match="scoped GitHub Actions"):
        require_commit(sha)


def test_the_commit_the_workflow_passes_is_the_runs_provenance() -> None:
    from tools.stop_evidence import require_commit

    sha = "cfa9a3092f745dbda13a313006bd23f8a7e64e7d"
    assert require_commit(sha) == sha


# ----------------------------------------------------------------- the hold's refusals ---


@pytest.mark.parametrize("cap", [Decimal("NaN"), Decimal("Infinity"), Decimal(0), Decimal(-1)])
def test_a_pilot_needs_a_finite_positive_cap(tmp_path: Path, cap: Decimal) -> None:
    with pytest.raises(ValueError, match="finite approved cap"):
        Receipts(tmp_path / "calls.jsonl", cap, [])


def test_an_earlier_journal_or_vector_archive_is_never_reused(tmp_path: Path) -> None:
    journal = tmp_path / "calls.jsonl"
    journal.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="fresh journal"):
        Receipts(journal, Decimal(1), [])
    vectors = tmp_path / "vectors.jsonl"
    vectors.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="raw vector archive must also be fresh"):
        Receipts(tmp_path / "other.jsonl", Decimal(1), [], vectors)


def test_earlier_attempts_beyond_the_cap_stop_the_pilot(tmp_path: Path) -> None:
    earlier = tmp_path / "earlier.jsonl"
    earlier.write_text(
        json.dumps({"event": "intent", "id": "a", "bound_usd": "1.5"}) + "\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="already exceed the approved cap"):
        Receipts(tmp_path / "calls.jsonl", Decimal(1), [earlier])


CHAT_ROUTE = "https://api.deepseek.com/chat/completions"
EMBEDDING_ROUTE = "https://openrouter.ai/api/v1/embeddings"
RERANK_ROUTE = "https://openrouter.ai/api/v1/rerank"


@pytest.mark.parametrize(
    ("route", "body", "message"),
    [
        (CHAT_ROUTE, {"model": CHAT, "max_tokens": 10, "stream": True}, "nonstreaming"),
        (CHAT_ROUTE, {"model": CHAT, "max_tokens": 10, "service_tier": "priority"}, "standard"),
        (CHAT_ROUTE, {"model": EMBEDDING, "max_tokens": 10}, "unregistered generation"),
        (CHAT_ROUTE, {"model": CHAT, "max_tokens": 0}, "unregistered generation"),
        (CHAT_ROUTE, {"model": CHAT, "max_tokens": 2_000_000}, "unregistered generation"),
        (CHAT_ROUTE, {"model": CHAT, "max_tokens": 10.5}, "unregistered generation"),
        (EMBEDDING_ROUTE, {"model": CHAT, "input": ["q"]}, "unregistered embedding"),
        (EMBEDDING_ROUTE, {"model": EMBEDDING, "input": []}, "unregistered embedding"),
        (RERANK_ROUTE, {"model": RERANKER, "query": "q", "documents": []}, "Empty reranking"),
    ],
)
async def test_a_request_outside_the_registration_cannot_spend(
    tmp_path: Path, route: str, body: dict[str, Any], message: str
) -> None:
    receipts = Receipts(tmp_path / "calls.jsonl", Decimal(1), [])
    with pytest.raises(ValueError, match=message):
        await receipts.request(httpx2.Request("POST", route, json=body))
    assert not receipts.calls
    assert receipts.reserved == 0


async def _held_chat(receipts: Receipts) -> httpx2.Request:
    request = httpx2.Request("POST", CHAT_ROUTE, json={"model": CHAT, "max_tokens": 100})
    await receipts.request(request)
    return request


def _usage(**changes: Any) -> dict[str, Any]:
    return {"model": CHAT, "usage": {"prompt_tokens": 10, "completion_tokens": 5}, **changes}


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (b"<html>not json</html>", "No JSON usage receipt."),
        (_usage(model=EMBEDDING), "The returned model differs from the registration."),
        ({"model": CHAT}, "No usage block."),
        (
            _usage(usage={"prompt_tokens": 10, "completion_tokens": 101}),
            "Usage exceeds the registered request bounds.",
        ),
        (
            _usage(
                usage={
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "prompt_tokens_details": {"cached_tokens": 11},
                }
            ),
            "Usage exceeds the registered request bounds.",
        ),
    ],
)
async def test_a_successful_answer_without_a_valid_receipt_keeps_its_full_hold(
    tmp_path: Path, reply: bytes | dict[str, Any], reason: str
) -> None:
    receipts = Receipts(tmp_path / "calls.jsonl", Decimal(1), [])
    request = await _held_chat(receipts)
    bound = receipts.reserved
    response = (
        httpx2.Response(200, request=request, content=reply)
        if isinstance(reply, bytes)
        else httpx2.Response(200, request=request, json=reply)
    )

    with pytest.raises(ValueError, match="without valid usage is unverified"):
        await receipts.response(response)

    events = [json.loads(line) for line in receipts.path.read_text().splitlines()]
    assert events[-1] == {"event": "unverified_call", "id": events[0]["id"], "reason": reason}
    assert receipts.reserved == bound == prior_spend([receipts.path])


def test_a_pilot_missing_one_of_its_registered_questions_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools import stop_calibration

    gold, cases = stop_calibration.load_cases(stop_calibration.STOP_DIRECTORY)
    without = tuple(case for case in cases if case.id != "ar-stop-002")
    monkeypatch.setattr(stop_calibration, "load_cases", lambda directory: (gold, without))
    with pytest.raises(ValueError, match="must all exist"):
        registered_cases()
