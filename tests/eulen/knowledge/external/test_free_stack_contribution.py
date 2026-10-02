"""The free-stack contribution tool: reconstruction, contribution arithmetic and leave-one-out.

The reconstruction is asserted against the production `fusion.fuse`, not against a hand-rolled
stand-in, so a change to the fusion arithmetic is reflected here rather than diverging. The
leave-one-out classification is asserted on a toy evidence set whose answer is known by
construction: one provider owns every relevant work (essential) and one owns only irrelevant
works (redundant), which is the distinction the whole analysis exists to draw.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.free_stack_contribution import (
    IncompleteArtifactError,
    analyse,
    classify,
    declared_rungs,
    fused_keys,
    load_records,
    weights_for,
)
from tools.paper_retrieval_comparison import Work


def _work(key: str, *, language: str = "en") -> Work:
    return Work(
        key=key,
        rank=0,
        title=f"title {key}",
        abstract="an abstract",
        passage="",
        url="",
        doi="",
        authors=(),
        year=None,
        venue="",
        language=language,
    )


def test_reconstruction_uses_the_production_fusion() -> None:
    """A work two providers agree on must outrank a work only one returned.

    Reciprocal-rank fusion's defining property, asserted through the tool's own reconstruction:
    a work at rank 1 in two lists scores twice what a work at rank 1 in one list does.
    """
    ranked = {
        "openalex": [_work("doi:10.1/shared"), _work("doi:10.1/only-a")],
        "doaj": [_work("doi:10.1/shared")],
    }
    order = fused_keys(ranked, {"openalex": 1.0, "doaj": 1.0})

    assert order[0] == "doi:10.1/shared"


def test_the_plan_supplies_the_weights_and_the_rung_budget() -> None:
    """The ablation must use the production plan, not a chosen number."""
    assert weights_for("ar") == {"openalex": 1.0, "doaj": 1.0}
    assert weights_for("en")["openalex"] == 1.0
    # OpenAlex and DOAJ may walk two rungs; the rest one. This is the declared call budget.
    assert declared_rungs("en")["openalex"] == 2
    assert declared_rungs("en")["crossref"] == 1
    # Without a translation only the two Arabic-capable surfaces are reached.
    assert declared_rungs("ar") == {"openalex": 2, "doaj": 2}
    # The removal decision, pinned where the plan is: PubMed measured net-negative on the
    # English page and is no longer consulted (`eval/launch/free_stack_production.json`); its
    # provider module stays registered for a future, measured topic route. The composition
    # above still attributes it — `fuse` composes a provider the plan does not name at the
    # same weight — so the measurement that justified the decision stays reproducible.
    assert "pubmed" not in weights_for("en")
    assert "pubmed" not in declared_rungs("en")


def _record_lines(records: list[dict[str, object]]) -> str:
    lines = [json.dumps({"_set": "test", "_limit": 10})]
    lines.extend(json.dumps(record) for record in records)
    return "\n".join(lines) + "\n"


def _work_json(key: str, *, language: str = "en") -> dict[str, object]:
    return {
        "key": key,
        "rank": 0,
        "title": f"title {key}",
        "abstract": "an abstract",
        "passage": "",
        "url": "",
        "doi": "",
        "authors": [],
        "year": None,
        "venue": "",
        "language": language,
    }


def _evidence(tmp_path: Path) -> tuple[Path, Path]:
    """A complete 200-record campaign where one provider owns every relevant work.

    `openalex` returns the relevant work `A`; `doaj` returns only the irrelevant work `B`. Fusion
    puts `A` first, so removing `openalex` destroys the top of the order and removing `doaj` does
    not — the two classifications the toy set is built to separate.

    The two works are keyed so the relevant one sorts first lexicographically. The Arabic plan
    gives both surfaces the *same* weight (1.0), so their rank-1 works tie on fused score and the
    tie is broken by canonical identifier; without the ordering here the toy set would assert a
    classification that the identifier string, not the relevance, decided.
    """
    records: list[dict[str, object]] = []
    grades: list[dict[str, object]] = []
    for index in range(1, 51):
        for language, prefix in (("en", "en"), ("ar", "ar")):
            query_id = f"{prefix}-{index:02d}"
            relevant = f"doi:10.1/{prefix}-{index:02d}-a-relevant"
            irrelevant = f"doi:10.1/{prefix}-{index:02d}-z-irrelevant"
            per_provider = {
                "openalex": [_work_json(relevant, language=language)],
                "doaj": [_work_json(irrelevant, language=language)],
            }
            records.append(
                {
                    "arm": "after",
                    "query_id": query_id,
                    "language": language,
                    "works": [per_provider["openalex"][0], per_provider["doaj"][0]],
                    "calls": 2,
                    "errors": 0,
                    "latency_ms": 100.0,
                    "per_provider": per_provider,
                    "failures": {},
                }
            )
            records.append(
                {
                    "arm": "before",
                    "query_id": query_id,
                    "language": language,
                    "works": [per_provider["openalex"][0]],
                    "calls": 6,
                    "errors": 0,
                    "latency_ms": 200.0,
                    "per_provider": per_provider,
                    "failures": {},
                }
            )
            grades.append({"query_id": query_id, "key": relevant, "grade": 2})
            grades.append({"query_id": query_id, "key": irrelevant, "grade": 0})

    raw = tmp_path / "raw.jsonl"
    raw.write_text(_record_lines(records), encoding="utf-8")
    grades_path = tmp_path / "grades.jsonl"
    grades_path.write_text(
        "\n".join(json.dumps(grade) for grade in grades) + "\n", encoding="utf-8"
    )
    return raw, grades_path


def test_a_partial_file_is_refused(tmp_path: Path) -> None:
    """A campaign still writing must not be analysed: two records is not two hundred."""
    raw = tmp_path / "raw.jsonl"
    raw.write_text(
        _record_lines(
            [
                {
                    "arm": "after",
                    "query_id": "en-01",
                    "language": "en",
                    "works": [],
                    "per_provider": {"openalex": []},
                    "failures": {},
                    "calls": 0,
                    "errors": 0,
                    "latency_ms": 0.0,
                }
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(IncompleteArtifactError):
        load_records(raw)


def test_leave_one_out_separates_essential_from_redundant(tmp_path: Path) -> None:
    """The measurement that decides the topology, on evidence whose answer is known."""
    raw, grades_path = _evidence(tmp_path)
    document = analyse(raw, grades_path)

    for language in ("en", "ar"):
        classified = document["classification"][language]
        assert classified["openalex"]["class"] == "essential"
        assert classified["doaj"]["class"] == "redundant"

        contribution = document["contribution"][language]
        assert contribution["openalex"]["relevant_contributed"] == 50
        assert contribution["openalex"]["unique_relevant_contributed"] == 50
        assert contribution["doaj"]["relevant_contributed"] == 0
        assert contribution["doaj"]["unique_relevant_contributed"] == 0
        # Removing the provider that owned every relevant work must lower nDCG@10 with an
        # interval that excludes zero.
        ndcg = contribution["openalex"]["leave_one_out"]["ndcg_at_10_fixed"]
        assert ndcg["difference"] < 0.0
        assert ndcg["high"] < 0.0

    # A provider the Arabic plan reaches only through a translation was never consulted here, so
    # its contribution is conditional on a fact this campaign did not supply.
    assert document["classification"]["ar"]["crossref"]["class"] == "conditional"
    assert document["contribution"]["ar"]["crossref"]["consulted_queries"] == 0
    # Every provider the language's plan names is named in that language's table, even the ones
    # with no activity. The Arabic plan names three rather than six, because PubMed, Springer and
    # arXiv measured 3.4%, 3.0% and unmeasurably on translated Arabic questions and their volume
    # displaced the Arabic evidence that worked.
    from tools import free_stack_plans_v1 as plans

    for language in ("en", "ar"):
        expected = {policy.provider for policy in plans.plans_for(language)}
        assert set(document["contribution"][language]) >= expected


def test_classify_falls_back_to_redundant_without_unique_relevant_works() -> None:
    """A provider that returns volume but nothing unique is redundant regardless of volume."""
    block = {
        "succeeded_queries": 50,
        "consulted_queries": 50,
        "failures_by_type": {},
        "relevant_contributed": 40,
        "unique_relevant_contributed": 0,
        "leave_one_out": {
            "ndcg_at_10_fixed": {"difference": 0.0, "low": -0.01, "high": 0.01},
            "precision_at_10_returned": {"difference": 0.0, "low": -0.01, "high": 0.01},
        },
    }
    label, why = classify(block, consulted=True)

    assert label == "redundant"
    assert "no other provider returned" in why


def test_classify_calls_a_fully_failing_provider_conditional() -> None:
    """A provider that never answered is unmeasured, not proven redundant."""
    block = {
        "succeeded_queries": 0,
        "consulted_queries": 50,
        "failures_by_type": {"ProviderRejectedError": 50},
        "relevant_contributed": 0,
        "unique_relevant_contributed": 0,
        "leave_one_out": None,
    }
    label, why = classify(block, consulted=True)

    assert label == "conditional"
    assert "ProviderRejectedError" in why
