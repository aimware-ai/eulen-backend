from __future__ import annotations

import math

import pytest

from tools.stop_embeddings import _quantise, dequantise, plan


@pytest.mark.parametrize("vector", [[], [0.0], [math.inf], [math.nan]])
def test_invalid_provider_vectors_cannot_become_calibration_evidence(vector: list[float]) -> None:
    with pytest.raises(ValueError):
        _quantise(vector)


def test_invalid_legacy_vectors_are_not_silently_accepted() -> None:
    with pytest.raises(ValueError):
        dequantise(127, "AAAA")


def test_paid_development_plan_names_the_actual_production_model_and_full_context_bound() -> None:
    registered = plan()
    assert registered["model"] == "Qwen/Qwen3-Embedding-0.6B"
    assert registered["count"] == 636
    assert registered["calls"] == 20
    assert registered["texts_sha256"] == (
        "00f0f85bee8630f21a2084389d5b49f0a92a764afbc2db0a95526cb72d410194"
    )
    assert registered["context_tokens_per_text"] == 32768
    assert registered["validity"].startswith("Development only")
