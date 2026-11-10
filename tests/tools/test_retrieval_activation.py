"""The reranker's activation rule, applied mechanically (§32.109)."""

from __future__ import annotations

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
