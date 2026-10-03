"""B6's decision record and the product agree (§11.5, `eval/launch/memory_parameters.json`).

Two halves, each failing loudly rather than drifting quietly. The record must derive byte for
byte from the committed evidence under the pre-registered rules, so a decision cannot outlive
the evidence it cites; and every value the record decides must be the value the product runs
with, so a constant cannot be edited — or a configuration moved — without the decision moving
in the same change. Tier 1 (`tools/retrieval_eval.py`) adds the third half: the product must
score on the gold set what the record says the decided configuration scores.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from eulen.inference.context import MEMORY_TOP_K
from eulen.knowledge.evaluation import memory as gold_set
from eulen.memory import lifecycle, service
from eulen.memory.models import EMBEDDING_DIMENSIONS
from tests.conftest import REPOSITORY_ROOT
from tools import economics_calibration, memory_eval

RECORD = json.loads(memory_eval.RECORD.read_text(encoding="utf-8"))
DECISIONS = RECORD["decisions"]


@pytest.mark.timeout(900)
def test_the_decision_record_derives_from_its_evidence() -> None:
    """`report --check`: re-deriving the record changes no byte of it."""
    status, payload = memory_eval.report(check=True)

    assert status == memory_eval.EXIT_OK, payload


def test_the_product_ranks_with_the_decided_configuration() -> None:
    adopted = DECISIONS["ranking"]["adopted"]

    assert memory_eval.production_ranking().as_json() == adopted
    assert RECORD["production"]["ranking"] == adopted


def test_the_product_selects_as_many_facts_as_was_decided() -> None:
    assert DECISIONS["cap"]["selected"] == MEMORY_TOP_K
    assert RECORD["production"]["k"] == MEMORY_TOP_K
    assert DECISIONS["cap"]["standing_limit"] == service.STANDING_LIMIT


def test_the_ceiling_in_force_is_the_one_measured_and_retained() -> None:
    assert DECISIONS["ceiling"]["selected"] == service.PER_USER_CEILING


def test_the_judge_runs_the_decided_instruction_and_comparison_set() -> None:
    selected = DECISIONS["extraction"]["selected"]

    assert selected["comparison_limit"] == lifecycle.COMPARISON_LIMIT
    assert selected["ordering"] == RECORD["production"]["comparison_ordering"] == "similar"
    assert (
        hashlib.sha256(lifecycle.EXTRACTION_INSTRUCTION.encode()).hexdigest()
        == selected["instruction_digest"]
    )


def test_the_configured_embedding_model_is_the_one_decided() -> None:
    """The committed serving configuration names the shipped model, called as it was measured:
    plain text on both sides, so no query instruction exists anywhere in the product."""
    shipped = DECISIONS["embedding"]["shipped"]
    declared = economics_calibration.declared_configuration()

    assert declared["embedding_model"] == shipped["model"]
    assert shipped["query_prefix"] == "" and shipped["document_prefix"] == ""
    assert DECISIONS["embedding"]["dimensions"] == EMBEDDING_DIMENSIONS
    assert DECISIONS["corpus"]["regression"] is False


def test_the_gate_carries_a_floor_for_every_cell_it_measures() -> None:
    gold = gold_set.load(gold_set.default_directory(REPOSITORY_ROOT))
    floors = gold.thresholds()

    for metric in ("ndcg", "recall"):
        for mode in gold_set.MODES:
            for size in gold_set.GATE_SIZES:
                assert isinstance(floors[metric][mode][str(size)], float)
    for size in gold_set.COMPARISON_SIZES:
        assert isinstance(floors["comparison_recall"][str(size)], float)
