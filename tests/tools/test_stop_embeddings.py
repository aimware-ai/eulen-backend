from __future__ import annotations

import hashlib
import json
import math
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from config.base import AppSettings
from eulen.agent.stopcondition import unit
from tests.eulen.inference.conftest import build_client
from tools import stop_embeddings
from tools.stop_embeddings import MODEL, REQUEST_BATCH, _quantise, dequantise, plan
from tools.stop_evidence import prior_spend


@pytest.mark.parametrize("vector", [[], [0.0], [math.inf], [math.nan]])
def test_invalid_provider_vectors_cannot_become_calibration_evidence(vector: list[float]) -> None:
    with pytest.raises(ValueError):
        _quantise(vector)


def test_invalid_legacy_vectors_are_not_silently_accepted() -> None:
    with pytest.raises(ValueError):
        dequantise(127, "AAAA")


def test_paid_development_plan_names_the_actual_production_model_and_full_context_bound() -> None:
    registered = plan()
    assert registered["model"] == "qwen/qwen3-embedding-4b"
    assert registered["count"] == 636
    assert registered["calls"] == 20
    assert registered["texts_sha256"] == (
        "00f0f85bee8630f21a2084389d5b49f0a92a764afbc2db0a95526cb72d410194"
    )
    assert registered["context_tokens_per_text"] == 32768
    assert registered["validity"].startswith("Development only")


# ---------------------------------------------------------------------- emit, end to end ---

REGISTERED = {
    "inference_provider": "deepseek",
    "inference_service_tier": "standard",
    "inference_base_url": "https://api.deepseek.com",
    "model_gateway_provider": "openrouter",
    "model_gateway_base_url": "https://openrouter.ai/api/v1",
    "embedding_model": MODEL,
}


def _vector(text: str, width: int) -> list[float]:
    """A deterministic, text-specific vector, as a provider's would be."""
    seed = hashlib.sha256(text.encode()).digest()
    return [((seed[index % len(seed)] + index) % 17) - 8.5 for index in range(width)]


class _Provider:
    """The gateway's OpenAI-compatible embeddings route, answering through the production client."""

    def __init__(self, *, served: str = MODEL, width: int = 1024) -> None:
        self.served = served
        self.width = width
        self.batches: list[list[str]] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "openrouter.ai"
        assert request.url.path == "/api/v1/embeddings"
        body = json.loads(request.content)
        assert body["model"] == MODEL
        texts: list[str] = body["input"]
        self.batches.append(texts)
        tokens = sum(len(text.split()) + 2 for text in texts)
        return httpx.Response(
            200,
            json={
                "object": "list",
                "model": self.served,
                "data": [
                    {"object": "embedding", "index": index, "embedding": _vector(text, self.width)}
                    for index, text in enumerate(texts)
                ],
                "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
            },
        )


@pytest.fixture
def texts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Thirty-three texts: one full request batch and one partial."""
    rows = [(f"doc:d{index}:c0", f"Title {index}\nPassage {index} text") for index in range(30)]
    rows += [("query:en-1", "How do cells divide?"), ("query:ar-1", "كيف تنقسم الخلايا؟")]
    rows += [("query:pair-1", "What is mitosis?")]
    monkeypatch.setattr(stop_embeddings, "texts_to_embed", lambda: rows)
    return rows


def _route(
    monkeypatch: pytest.MonkeyPatch, settings: AppSettings, provider: _Provider, **changes: Any
) -> None:
    configured = settings.model_copy(update={**REGISTERED, **changes})
    monkeypatch.setattr(stop_embeddings, "load_settings", lambda environment: configured)

    def build(chosen: AppSettings) -> Any:
        assert chosen.inference_max_retries == 0
        return build_client(
            provider.answer, base_url=chosen.model_gateway_base_url, model=chosen.inference_model
        )

    monkeypatch.setattr(stop_embeddings, "build_gateway_client", build)


def _events(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def test_emission_holds_prices_and_records_every_batch(
    monkeypatch: pytest.MonkeyPatch,
    settings: AppSettings,
    tmp_path: Path,
    texts: list[tuple[str, str]],
) -> None:
    provider = _Provider()
    _route(monkeypatch, settings, provider)
    destination, evidence = tmp_path / "out" / "vectors.json", tmp_path / "journal.jsonl"

    document = await stop_embeddings.emit(destination, evidence, Decimal("1"), [])

    assert [len(batch) for batch in provider.batches] == [REQUEST_BATCH, 1]
    assert document["count"] == len(texts)
    assert document["tokens"] == sum(len(text.split()) + 2 for _, text in texts)
    stored = json.loads(destination.read_text(encoding="utf-8"))
    errors = []
    for key, text in texts:
        expected = list(unit(_vector(text, 1024)))
        assert stored["raw_vectors"][key] == pytest.approx(expected)
        restored = dequantise(stored["vectors"][key]["scale"], stored["vectors"][key]["vector"])
        errors.append(1 - sum(a * b for a, b in zip(expected, restored, strict=True)))
    # The int8 error is measured and reported, not assumed negligible.
    assert stored["maximum_self_cosine_quantisation_error"] == pytest.approx(max(errors))
    assert max(errors) > 0
    summary = json.loads((destination.parent / "summary.json").read_text(encoding="utf-8"))
    assert "vectors" not in summary and "raw_vectors" not in summary
    events = _events(evidence)
    kinds = [event["event"] for event in events]
    assert kinds == ["registration", *["intent", "receipt", "priced"] * 2, "complete"]
    # Every batch is released to its priced receipt, and the next attempt sees exactly that.
    assert prior_spend([evidence]) == sum(
        Decimal(event["catalogued_usd"]) for event in events if event["event"] == "priced"
    )


async def test_a_cap_that_cannot_hold_the_next_batch_stops_before_the_call(
    monkeypatch: pytest.MonkeyPatch,
    settings: AppSettings,
    tmp_path: Path,
    texts: list[tuple[str, str]],
) -> None:
    provider = _Provider()
    _route(monkeypatch, settings, provider)
    with pytest.raises(ValueError, match="cannot hold this embedding batch"):
        await stop_embeddings.emit(
            tmp_path / "vectors.json", tmp_path / "journal.jsonl", Decimal("0.0000001"), []
        )
    assert provider.batches == []


@pytest.mark.parametrize(
    ("provider", "message"),
    [
        (_Provider(served="Qwen/Qwen3-Embedding-8B"), "match the registered priced request"),
        (_Provider(width=768), "full 1024 dimensions"),
    ],
)
async def test_an_answer_outside_the_registration_is_not_evidence(
    monkeypatch: pytest.MonkeyPatch,
    settings: AppSettings,
    tmp_path: Path,
    texts: list[tuple[str, str]],
    provider: _Provider,
    message: str,
) -> None:
    _route(monkeypatch, settings, provider)
    destination = tmp_path / "vectors.json"
    with pytest.raises(ValueError, match=message):
        await stop_embeddings.emit(destination, tmp_path / "journal.jsonl", Decimal("1"), [])
    assert not destination.exists()


async def test_the_gateway_answering_in_the_upstreams_name_is_the_registered_model(
    monkeypatch: pytest.MonkeyPatch,
    settings: AppSettings,
    tmp_path: Path,
    texts: list[tuple[str, str]],
) -> None:
    """OpenRouter answers a request for `qwen/qwen3-embedding-4b` as `Qwen/Qwen3-Embedding-4B`
    (`visual_embedding.SERVED_AS`; run 49020994998), which is that model, not another."""
    _route(monkeypatch, settings, _Provider(served="Qwen/Qwen3-Embedding-4B"))
    document = await stop_embeddings.emit(
        tmp_path / "vectors.json", tmp_path / "journal.jsonl", Decimal("1"), []
    )
    assert document["count"] == len(texts)


async def test_only_the_production_embedding_model_is_collected(
    monkeypatch: pytest.MonkeyPatch, settings: AppSettings, tmp_path: Path
) -> None:
    _route(monkeypatch, settings, _Provider(), embedding_model="BAAI/bge-m3")
    with pytest.raises(ValueError, match="production embedding model"):
        await stop_embeddings.emit(
            tmp_path / "vectors.json", tmp_path / "journal.jsonl", Decimal("1"), []
        )


@pytest.mark.parametrize("budget", [Decimal("NaN"), Decimal(0), Decimal(-1)])
async def test_a_cap_must_be_finite_and_positive(
    monkeypatch: pytest.MonkeyPatch, settings: AppSettings, tmp_path: Path, budget: Decimal
) -> None:
    _route(monkeypatch, settings, _Provider())
    with pytest.raises(ValueError, match="new evidence paths"):
        await stop_embeddings.emit(tmp_path / "vectors.json", tmp_path / "j.jsonl", budget, [])


async def test_earlier_evidence_is_never_overwritten(
    monkeypatch: pytest.MonkeyPatch, settings: AppSettings, tmp_path: Path
) -> None:
    _route(monkeypatch, settings, _Provider())
    (tmp_path / "journal.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="new evidence paths"):
        await stop_embeddings.emit(
            tmp_path / "vectors.json", tmp_path / "journal.jsonl", Decimal("1"), []
        )


def test_absent_evidence_reads_as_no_vectors_and_present_evidence_as_written(
    tmp_path: Path,
) -> None:
    assert stop_embeddings.load(tmp_path / "missing.json") == {"model": None, "vectors": {}}
    path = tmp_path / "vectors.json"
    path.write_text(json.dumps({"model": MODEL, "vectors": {"query:a": {}}}), encoding="utf-8")
    assert stop_embeddings.load(path) == {"model": MODEL, "vectors": {"query:a": {}}}


def test_the_plan_command_writes_the_registration(tmp_path: Path) -> None:
    out = tmp_path / "plan.json"
    assert stop_embeddings.main(["plan", "--out", str(out)]) == stop_embeddings.EXIT_OK
    assert json.loads(out.read_text(encoding="utf-8"))["model"] == MODEL


@pytest.mark.parametrize(
    "argv",
    [["plan"], ["emit", "--out", "v.json"], ["emit", "--out", "v.json", "--journal", "j.jsonl"]],
)
def test_each_command_requires_its_paths_and_cap(argv: list[str]) -> None:
    with pytest.raises(ValueError, match="requires"):
        stop_embeddings.main(argv)


def test_the_emit_command_passes_its_cap_and_prior_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[object, ...]] = []

    async def record(*args: object) -> dict[str, Any]:
        seen.append(args)
        return {}

    monkeypatch.setattr(stop_embeddings, "emit", record)
    argv = ["emit", "--out", "v.json", "--journal", "j.jsonl", "--budget-usd", "0.5"]
    argv += ["--prior-journal", "p.jsonl"]
    assert stop_embeddings.main(argv) == stop_embeddings.EXIT_OK
    assert seen == [(Path("v.json"), Path("j.jsonl"), Decimal("0.5"), [Path("p.jsonl")])]
