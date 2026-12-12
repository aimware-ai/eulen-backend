"""`tools/relevance_floor_eval.py`'s decision logic, tested where it decides.

The curves it reads are evidence (`eval/launch/relevance_floor.json`, the recorded gold
vectors); what is tested here is the arithmetic that turns them into `retrieval_relevance_
floor`'s default — the rate boundary and the two operating-point rules. A derivation rule
that drifted would move the shipped floor while every number it was built from stayed
exactly where the evidence left it, and nothing downstream could see the substitution.
"""

from __future__ import annotations

import gzip
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from config.base import AppSettings
from tests.eulen.inference.conftest import build_client
from tools import relevance_floor_eval


def _pair(identifier: str, grounding: float, stray: float) -> dict[str, object]:
    return {
        "pair_id": identifier,
        "language": "en",
        "answerable": {
            "relevance": grounding,
            "blend_max": grounding,
            "lexical_only": grounding,
        },
        "unanswerable": {"relevance": stray, "blend_max": stray, "lexical_only": stray},
        "recall": {
            "shipped": 1.0,
            "absolute": 1.0,
            "shipped_lexical_only": 1.0,
            "similarity_ordered": 1.0,
        },
        "ndcg": {
            "shipped": 1.0,
            "absolute": 1.0,
            "shipped_lexical_only": 1.0,
            "similarity_ordered": 1.0,
        },
    }


def test_a_rate_counts_the_threshold_itself() -> None:
    values = {"a": 0.5, "b": 0.5 - 1e-9}

    assert relevance_floor_eval._rates(values, 0.5) == 0.5


def test_each_recommendation_rule_takes_the_largest_floor_its_bound_allows() -> None:
    """Nineteen pairs ground at 0.6 and one at 0.4: perfect grounding can spend the floor
    up to and including that weaker pair's own relevance (the boundary counts), and the
    95% rule — which tolerates exactly that one pair falling through — can spend it up to
    and including the nineteen's."""
    report = relevance_floor_eval._summarise(
        "test-model",
        [
            *(_pair(f"strong-{index}", 0.6, 0.2) for index in range(19)),
            _pair("weak", 0.4, 0.2),
        ],
    )

    assert report["recommendation"]["perfect"]["floor"] == 0.4
    assert report["recommendation"]["point_95"]["floor"] == 0.6
    assert report["recommendation"]["point_95"]["answerable_grounding"] == {"en": 0.95}


def test_the_reconciliation_flags_the_gates_from_the_same_cells_the_curves_carry() -> None:
    """The two Arabic numbers are reconciled in prose; the acceptance flags are computed,
    so a gate that stops holding says so in the record rather than in somebody's memory.
    The trade states the choice the founders made per hundred pairs, at the three operating
    points they chose between."""
    strong = relevance_floor_eval._summarise(
        "test-model", [_pair(f"strong-{index}", 0.6, 0.2) for index in range(3)]
    )
    weak = relevance_floor_eval._summarise("test-model", [_pair("weak", 0.1, 0.2)])

    assert strong["reconciliation"]["acceptance_criteria"]["en"]["hybrid_holds"] is True
    assert strong["reconciliation"]["acceptance_criteria"]["en"]["lexical_grounding_holds"] is True
    assert weak["reconciliation"]["acceptance_criteria"]["en"]["hybrid_holds"] is False
    assert sorted(strong["reconciliation"]["trade_off"]["en"]) == ["0.28", "0.42", "0.46"]
    # The fixture's unanswerable stray sits at 0.2, beneath every candidate floor: each one
    # sends all of them through, which is the number the trade records.
    assert (
        strong["reconciliation"]["trade_off"]["en"]["0.42"][
            "hybrid_unanswerable_falls_through_per_100"
        ]
        == 100.0
    )
    assert "founder_decision" in strong


def test_recorded_vectors_load_under_the_model_they_were_embedded_with(
    tmp_path: Path,
) -> None:
    path = tmp_path / "vectors-Qwen--Qwen3-Embedding-0.6B.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        handle.write(json.dumps({"key": "query:en-000", "vector": [0.25, 0.5]}) + "\n")

    model, vectors = relevance_floor_eval.load_vectors(path)

    assert model == "Qwen/Qwen3-Embedding-0.6B"
    assert vectors == {"query:en-000": [0.25, 0.5]}


# ------------------------------------------------------------------- record, end to end ---


def _gateway(served: str) -> Any:
    """The gateway's embeddings route, answering in `served`'s name for the model."""

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/embeddings"
        body = json.loads(request.content)
        assert body["model"] == "qwen/qwen3-embedding-4b"
        texts: list[str] = body["input"]
        return httpx.Response(
            200,
            json={
                "object": "list",
                "model": served,
                "data": [
                    {"object": "embedding", "index": index, "embedding": [0.5] * 1024}
                    for index, _ in enumerate(texts)
                ],
                "usage": {"prompt_tokens": 7 * len(texts), "total_tokens": 7 * len(texts)},
            },
        )

    return answer


def _registered(monkeypatch: pytest.MonkeyPatch, settings: AppSettings, served: str) -> None:
    configured = settings.model_copy(
        update={
            "inference_provider": "deepseek",
            "inference_service_tier": "standard",
            "inference_base_url": "https://api.deepseek.com",
            "model_gateway_provider": "openrouter",
            "model_gateway_base_url": "https://openrouter.ai/api/v1",
            "embedding_model": "qwen/qwen3-embedding-4b",
        }
    )
    monkeypatch.setattr(relevance_floor_eval, "load_settings", lambda _environment: configured)
    monkeypatch.setattr(
        relevance_floor_eval,
        "build_gateway_client",
        lambda chosen: build_client(
            _gateway(served), base_url=chosen.model_gateway_base_url, model=chosen.inference_model
        ),
    )


async def test_the_gateway_answering_in_the_upstreams_name_is_the_registered_model(
    monkeypatch: pytest.MonkeyPatch, settings: AppSettings, tmp_path: Path
) -> None:
    # Run 49020994998: OpenRouter answers a request for `qwen/qwen3-embedding-4b` as
    # `Qwen/Qwen3-Embedding-4B` (`visual_embedding.SERVED_AS`), and an exact comparison
    # refused the first batch of every recording.
    _registered(monkeypatch, settings, "Qwen/Qwen3-Embedding-4B")
    destination = relevance_floor_eval.vectors_path("qwen/qwen3-embedding-4b", tmp_path)
    journal = tmp_path / "journal.jsonl"

    await relevance_floor_eval.record(destination, journal, Decimal("1"), [])

    model, vectors = relevance_floor_eval.load_vectors(destination)
    assert model == "qwen/qwen3-embedding-4b"
    assert len(vectors) == relevance_floor_eval.plan("qwen/qwen3-embedding-4b")["count"]


async def test_another_model_is_still_refused(
    monkeypatch: pytest.MonkeyPatch, settings: AppSettings, tmp_path: Path
) -> None:
    _registered(monkeypatch, settings, "Qwen/Qwen3-Embedding-8B")
    destination = tmp_path / "vectors.jsonl.gz"
    with pytest.raises(ValueError, match="registered model"):
        await relevance_floor_eval.record(destination, tmp_path / "j.jsonl", Decimal("1"), [])
    assert not destination.exists()
