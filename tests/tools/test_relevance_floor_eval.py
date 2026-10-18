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
from pathlib import Path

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
        "recall": {"shipped": 1.0, "absolute": 1.0, "shipped_lexical_only": 1.0},
        "ndcg": {"shipped": 1.0, "absolute": 1.0, "shipped_lexical_only": 1.0},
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


def test_recorded_vectors_load_under_the_model_they_were_embedded_with(
    tmp_path: Path,
) -> None:
    path = tmp_path / "vectors-Qwen--Qwen3-Embedding-0.6B.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        handle.write(json.dumps({"key": "query:en-000", "vector": [0.25, 0.5]}) + "\n")

    model, vectors = relevance_floor_eval.load_vectors(path)

    assert model == "Qwen/Qwen3-Embedding-0.6B"
    assert vectors == {"query:en-000": [0.25, 0.5]}
