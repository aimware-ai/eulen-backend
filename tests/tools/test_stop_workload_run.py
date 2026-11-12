"""The paired stopping pilot, run end to end through production Deep Research.

`tools.stop_workload.run` stands up a scratch database, loads the development corpus, embeds it, and
drives every registered question through `deep_research.start`/`execute` twice — once with semantic
stopping, once without — on the real admission, metering, retrieval and reranking. Only the
providers are replaced: DeepSeek's chat and the gateway's embedding and rerank routes answer
in-process in the wire shapes the recorded pilot
(`eval/stop/validation/evidence/workload-38659510195-1.jsonl`) shows, and every request still passes
through the tool's own receipt hooks.

What this proves is the harness and the billing it reports, not any model's behaviour: each
run completes, every hold is released only to a priced receipt, and every rerank receipt a run
caused is charged once to that run's reservation — none to the platform, none twice (§32.83).
"""

from __future__ import annotations

import base64
import json
import struct
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest

from config.base import AppSettings
from tests.eulen.inference.conftest import API_KEY
from tests.tools.product_path import harness_settings
from tools import stop_workload
from tools.stop_evidence import prior_spend
from tools.stop_workload import CHAT, EMBEDDING, RERANKER

SHA = "c" * 40
REPORT = "## What the reading shows\n\nThe sources read so far address the question directly."
SHARED_VECTOR: list[float] = [1.0] + [0.0] * 1023


def _vector(text: str) -> list[float]:
    """One shared unit vector for every text the stub embeds.

    The retrieval ranking is not what this test scores — the docstring above names what is:
    the receipt hooks and the rerank *charge*. The stub therefore claims every pair similar,
    so candidates clear `retrieval_relevance_floor` and reach the reranker whose charging is
    under test, whatever that floor is calibrated to. It used to return hash-derived noise,
    which the absolute relevance gate (added with the trailhead evaluation's F1) correctly
    reads as "nothing here matches" — measured: zero reranks across every run, and a
    charging test that charged nothing. The unused `text` stays in the signature because
    the embed route receives it and the fixture stands in for that route.
    """
    del text
    return SHARED_VECTOR


class _Providers:
    """The providers' three routes, answering each request in its recorded wire shape.

    The planning call gets a structured plan; a research round's first call searches once and
    its follow-up, after the tool result, ends the round; the report call answers in prose.
    """

    def __init__(self) -> None:
        self.routes: Counter[str] = Counter()

    def answer(self, request: httpx.Request | httpx2.Request) -> dict[str, Any]:
        body = json.loads(request.content)
        path = request.url.path
        self.routes[path] += 1
        if path == "/api/v1/embeddings":
            texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
            assert body["model"] == EMBEDDING
            encoded = body.get("encoding_format") == "base64"
            data = []
            for index, text in enumerate(texts):
                vector = _vector(text)
                embedding: Any = (
                    base64.b64encode(struct.pack(f"<{len(vector)}f", *vector)).decode()
                    if encoded
                    else vector
                )
                data.append({"object": "embedding", "index": index, "embedding": embedding})
            tokens = sum(len(text.split()) + 1 for text in texts)
            return {
                "object": "list",
                "model": EMBEDDING,
                "data": data,
                "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
            }
        if path == "/api/v1/rerank":
            assert body["model"] == RERANKER
            documents = body["documents"]
            return {
                "results": [
                    {"index": index, "relevance_score": 1.0 / (index + 1)}
                    for index in range(len(documents))
                ],
                "usage": {"total_tokens": sum(len(document.split()) for document in documents) + 8},
            }
        assert path == "/chat/completions"
        assert body["model"] == CHAT
        assert not body.get("stream")
        message: dict[str, Any]
        if "response_format" in body:
            plan = {"angles": ["How the process works", "What the evidence shows"]}
            message = {"role": "assistant", "content": json.dumps(plan)}
            finish = "stop"
        elif body.get("tools") and body["messages"][-1]["role"] != "tool":
            question = body["messages"][1]["content"]
            message = {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call-{self.routes[path]}",
                        "type": "function",
                        "function": {
                            "name": "search",
                            "arguments": json.dumps({"query": question[:120]}),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        elif body.get("tools"):
            message = {"role": "assistant", "content": "This round found relevant material."}
            finish = "stop"
        else:
            message = {"role": "assistant", "content": REPORT}
            finish = "stop"
        prompt = len(json.dumps(body["messages"])) // 4
        return {
            "id": f"chatcmpl-{self.routes[path]}",
            "object": "chat.completion",
            "created": 0,
            "model": CHAT,
            "choices": [{"index": 0, "finish_reason": finish, "message": message}],
            "usage": {
                "prompt_tokens": prompt,
                "completion_tokens": 40,
                "total_tokens": prompt + 40,
                "prompt_tokens_details": {"cached_tokens": 0},
            },
        }


def _serve(monkeypatch: pytest.MonkeyPatch, provider: _Providers) -> None:
    """Every client the pilot opens answers from `provider`; its receipt hooks stay its own."""

    def sdk(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=provider.answer(request))

    def web(request: httpx2.Request) -> httpx2.Response:
        if request.url.host not in ("api.deepseek.com", "openrouter.ai"):
            raise AssertionError(f"The pilot called {request.url.host}")
        return httpx2.Response(200, json=provider.answer(request))

    class Sdk(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(transport=httpx.MockTransport(sdk), **kwargs)

    class Web(httpx2.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(transport=httpx2.MockTransport(web), **kwargs)

    class SdkModule:
        AsyncClient = Sdk

    class WebModule:
        AsyncClient = Web

    monkeypatch.setattr(stop_workload, "httpx", SdkModule)
    monkeypatch.setattr(stop_workload, "httpx2", WebModule)


@pytest.fixture
def registered(api_settings: AppSettings) -> AppSettings:
    """The pilot's registered models and route, on the suite's Postgres and Redis."""
    return harness_settings(api_settings).model_copy(
        update={
            "inference_provider": "deepseek",
            "inference_service_tier": "standard",
            "inference_base_url": "https://api.deepseek.com",
            "inference_model": CHAT,
            "inference_api_key": API_KEY,
            "model_gateway_provider": "openrouter",
            "model_gateway_base_url": "https://openrouter.ai/api/v1",
            "model_gateway_api_key": API_KEY,
            "embedding_model": EMBEDDING,
            "retrieval_reranker_model": RERANKER,
            "deep_research_batch_ceiling": 2,
        }
    )


def _events(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_every_paired_run_completes_and_every_rerank_is_charged_to_its_run_once(
    registered: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(stop_workload, "load_settings", lambda environment: registered)
    real = stop_workload.Receipts

    def beside_the_run(
        path: Path, cap: Decimal, priors: list[Path], vectors: Path | None = None, **options: Any
    ) -> stop_workload.Receipts:
        # The raw vector archive goes beside this run, not into the checkout CI writes it to.
        return real(path, cap, priors, tmp_path / "vectors.jsonl", **options)

    monkeypatch.setattr(stop_workload, "Receipts", beside_the_run)
    provider = _Providers()
    _serve(monkeypatch, provider)
    journal = tmp_path / "workload.jsonl"
    argv = ["stop_workload", "--out", str(journal), "--budget-usd", "2", "--sha", SHA]
    monkeypatch.setattr("sys.argv", argv)

    stop_workload.main()

    events = _events(journal)
    [registration] = [event for event in events if event["event"] == "registration"]
    assert registration["sha"] == SHA
    assert len(registration["order"]) == 8
    runs = [event for event in events if event["event"] == "run"]
    assert sorted((run["case"], run["arm"]) for run in runs) == sorted(
        tuple(pair) for pair in registration["order"]
    )
    assert {run["status"] for run in runs} == {"completed"}
    assert events[-1]["event"] == "complete"
    # Every provider call was held, answered and priced; nothing is left unverified.
    kinds = Counter(event["event"] for event in events)
    assert kinds["intent"] == kinds["receipt"] == kinds["priced"] == sum(provider.routes.values())
    assert kinds["unverified_call"] == 0
    assert Decimal(events[-1]["accounted_usd"]) == prior_spend([journal])

    intents = {event["id"]: event for event in events if event["event"] == "intent"}
    priced = [event for event in events if event["event"] == "priced"]
    reranked = 0
    for run in runs:
        phase = f"{run['case']}:{run['arm']}"
        receipts = [
            event
            for event in priced
            if event["model"] == RERANKER and intents[event["id"]]["phase"] == phase
        ]
        lines = [line for line in run["lines"] if line["purpose"] == "reranking"]
        # One ledger line per rerank receipt this run caused, on this run's own reservation.
        assert len(lines) == len(receipts)
        assert {line["reservation_id"] for line in lines} <= {run["ledger"]["reservation_id"]}
        assert sorted(int(line["input_tokens"]) for line in lines) == sorted(
            event["usage"]["input_tokens"] for event in receipts
        )
        reranked += len(receipts)
    assert reranked > 0, "no run reranked; the charge was never exercised"
    # No rerank reached the platform's own cost stream.
    rows = [event["row"] for event in events if event["event"] == "cost_ledger"]
    platform = [row for row in rows if row["purpose"] == "reranking" and not row["reservation_id"]]
    assert platform == []
    # The corpus load is platform work, filed as such before any student run.
    assert any(row["purpose"] == "embedding" and not row["reservation_id"] for row in rows)
