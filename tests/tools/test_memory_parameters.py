"""B6's decision record and the product agree (§11.5, `eval/launch/memory_parameters.json`).

Every value the record decides must be the value the product runs with, so a constant cannot
be edited — or a configuration moved — without the decision moving in the same change. Two
CI steps beside this hold the rest: `tools.memory_eval report --check` re-derives the record
from the committed evidence byte for byte, so a decision cannot outlive the evidence it cites
(a step rather than a test, because its grid search under coverage tracing outruns any
reasonable test timeout); and Tier 1 (`tools/retrieval_eval.py`) holds that the product scores
on the gold set what the record says the decided configuration scores.
"""

from __future__ import annotations

import hashlib
import json

from eulen.inference.context import MEMORY_TOP_K
from eulen.memory import lifecycle, service
from eulen.memory.models import EMBEDDING_DIMENSIONS
from tests.conftest import REPOSITORY_ROOT
from tools import economics_calibration, memory_eval
from tools.evaluation import memory as gold_set

RECORD = json.loads(memory_eval.RECORD.read_text(encoding="utf-8"))
DECISIONS = RECORD["decisions"]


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


AUTHORIZED_INSTRUCTION_REPLACEMENT = {"P1e": memory_eval.SHIPPED}
"""The judge the memory decision measured, and the one the founder put in its place (2026-12-12,
`eval/memory/PREREGISTRATION.md` D13): one answer of many operations, with the student's own work
named as durable. The decision record does not cover the replacement — its re-measurement is owed
— and any other change still fails."""


def test_the_judge_runs_the_decided_instruction_and_comparison_set() -> None:
    selected = DECISIONS["extraction"]["selected"]

    assert selected["comparison_limit"] == lifecycle.COMPARISON_LIMIT
    assert selected["ordering"] == RECORD["production"]["comparison_ordering"] == "ranked"
    replacement = AUTHORIZED_INSTRUCTION_REPLACEMENT[selected["instruction"]]
    assert memory_eval.PROMPTS[replacement] == lifecycle.EXTRACTION_INSTRUCTION
    assert memory_eval.SCHEMAS[replacement] is lifecycle.MemoryJudgements
    # The record still describes what it measured, byte for byte: the replacement is admitted
    # beside it, never written into it.
    measured = memory_eval.PROMPTS[selected["instruction"]]
    assert measured is not None
    assert hashlib.sha256(measured.encode()).hexdigest() == selected["instruction_digest"]


def test_no_stale_fact_is_left_for_the_judge_to_retire() -> None:
    """D11: the shipped judge is never asked to retire by inference; a stale fact retires by
    context, which Tier 1 checks through the write path."""
    assert DECISIONS["extraction"]["selected"]["retires_by_inference"] is False
    assert memory_eval.RETIREMENT not in lifecycle.EXTRACTION_INSTRUCTION
    assert not hasattr(service, "NAMED_LIMIT") and not hasattr(service, "named")


AUTHORIZED_EMBEDDING_REPLACEMENT = {"Qwen/Qwen3-Embedding-0.6B": "qwen/qwen3-embedding-4b"}
"""The embedding model the memory decision measured, and the one the founder put in its place
(2026-11-07): the measured model is not served by the model gateway. The decision record does not
cover the replacement — its re-measurement is owed — and any other change still fails."""


def test_the_configured_embedding_model_is_the_one_decided() -> None:
    """The committed serving configuration names the shipped model (or its one authorized
    replacement), called as it was measured: plain text on both sides, so no query instruction
    exists anywhere in the product."""
    shipped = DECISIONS["embedding"]["shipped"]
    declared = economics_calibration.declared_configuration()

    assert declared["embedding_model"] == shipped["model"] or (
        AUTHORIZED_EMBEDDING_REPLACEMENT.get(shipped["model"]) == declared["embedding_model"]
    )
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
