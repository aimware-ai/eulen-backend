"""The reranker's activation rule, applied mechanically (§32.109)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from config import Environment, load_settings
from eulen.accounts.ledger import ComputePurpose, ModelCall
from tools import retrieval_activation as activation


def row(mean: float, lower: float) -> dict[str, float]:
    return {"mean": mean, "lower": lower, "upper": mean + 0.05, "pairs": 100}


def test_the_interval_brackets_a_real_gain() -> None:
    result = activation.difference([0.2] * 50 + [0.3] * 50, [0.3] * 50 + [0.4] * 50, samples=500)

    assert 0.09 < result["mean"] < 0.11
    assert result["lower"] <= result["mean"] <= result["upper"]


def test_a_stage_that_helps_and_hurts_nobody_is_adopted() -> None:
    comparison = {"pooled": row(0.02, 0.01), "en": row(0.02, 0.0), "ar": row(0.02, -0.005)}

    assert activation.decide(comparison)["adopt"] is True


def test_a_language_that_may_be_harmed_blocks_adoption_however_good_the_pool_is() -> None:
    comparison = {"pooled": row(0.2, 0.1), "en": row(0.3, 0.2), "ar": row(0.05, -0.02)}

    decision = activation.decide(comparison)

    assert decision["adopt"] is False
    assert decision["languages_not_shown_non_inferior"] == ["ar"]


def test_a_stage_that_loses_overall_is_not_adopted() -> None:
    comparison = {"pooled": row(-0.001, -0.005), "en": row(0.0, -0.005), "ar": row(0.0, -0.005)}

    assert activation.decide(comparison)["adopt"] is False


class _Scratch:
    url = "postgresql://scratch.test/eulen"
    dropped = False

    def __init__(self, *_: object, **__: object) -> None:
        pass

    async def create(self) -> None:
        return None

    async def drop(self) -> None:
        _Scratch.dropped = True


class _Database:
    def __init__(self, _settings: object) -> None:
        pass

    @asynccontextmanager
    async def session(self) -> AsyncIterator[object]:
        yield object()

    async def dispose(self) -> None:
        return None


def _install(
    monkeypatch: pytest.MonkeyPatch, *, tokens: int = 100, overrides: dict[str, None] | None = None
) -> None:
    """Everything `evaluate` reaches beyond its own arithmetic: the database and the gateway."""
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "database_url": "postgresql://real.test/eulen",
            "model_gateway_base_url": "https://gateway.test/v1",
            "model_gateway_api_key": "recorded-key",
            **(overrides or {}),
        }
    )
    captured: dict[str, Any] = {}

    def build(**options: Any) -> object:
        captured.update(options)
        return object()

    async def score(_session: object, _gold: object, *, k: int, reranker: object = None) -> Any:
        if reranker is not None:
            await captured["record"](
                ModelCall(
                    purpose=ComputePurpose.RERANKING,
                    model_requested=activation.MODEL,
                    occurred_at=datetime.now(UTC),
                    input_tokens=tokens,
                )
            )
        gain = 0.1 if reranker is not None else 0.0
        return SimpleNamespace(
            results=[
                SimpleNamespace(pair_id=f"{language}-{index}", language=language, ndcg=0.5 + gain)
                for language in ("en", "ar")
                for index in range(4)
            ]
        )

    async def load_corpus(_session: object, _gold: object) -> None:
        return None

    monkeypatch.setattr(activation, "load_settings", lambda _environment: settings)
    monkeypatch.setattr("tools.retrieval_activation.gold_set.load", lambda _directory: object())
    monkeypatch.setattr(activation, "ScratchDatabase", _Scratch)
    monkeypatch.setattr(activation, "Database", _Database)
    monkeypatch.setattr("tools.retrieval_activation.tier1.load_corpus", load_corpus)
    monkeypatch.setattr("tools.retrieval_activation.tier1.score", score)
    monkeypatch.setattr("tools.retrieval_activation.rerank.build", build)


def test_a_run_compares_the_same_pairs_with_and_without_the_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(monkeypatch)
    _Scratch.dropped = False

    assert activation.main(["--out", str(tmp_path), "--budget-usd", "1", "--k", "10"]) == 0

    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert report["metric"] == "nDCG@10"
    assert report["difference"]["pooled"]["pairs"] == 8
    assert report["difference"]["en"]["pairs"] == 4
    assert report["decision"]["adopt"] is True
    assert report["spent"]["calls"] == "1"
    assert _Scratch.dropped, "the scratch database is removed"


async def test_a_run_stops_at_its_budget_and_still_removes_its_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(monkeypatch, tokens=10_000_000)
    _Scratch.dropped = False

    with pytest.raises(activation.BudgetExceededError):
        await activation.evaluate(tmp_path, Decimal("0.0001"))

    assert _Scratch.dropped


@pytest.mark.parametrize(
    "missing",
    [
        {"database_url": None},
        {"model_gateway_base_url": None},
        {"model_gateway_api_key": None},
    ],
)
async def test_a_run_needs_a_database_and_a_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: dict[str, None]
) -> None:
    _install(monkeypatch, overrides=missing)

    with pytest.raises(ValueError, match="required"):
        await activation.evaluate(tmp_path, Decimal(1))
