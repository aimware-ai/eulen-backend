"""The production-order replay: tie envelope, spine, leave-one-out, and the decision rule.

The fixtures are synthetic and small, as in the sibling tools' tests: every property under test
is a property of the *derivation* — that ties are exactly-equal fused scores, that the case
orders bound what any refinement of a tie can do, that the spine is the production
`fusion.fuse`, and that the pre-declared removal rule reads the interval and the worst case the
way it says it does. The record itself is checked against the committed evidence by its
reproduction test.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tools import free_stack_production as fsp
from tools.free_stack_contribution import ProviderRecord
from tools.paper_retrieval_comparison import Work


def work(key: str, rank: int = 0, *, language: str = "en") -> Work:
    """One recorded work, with the fields the composition actually reads populated."""
    return Work(
        key=key,
        rank=rank,
        title=f"title of {key}",
        abstract=f"abstract of {key}",
        passage="",
        url="",
        doi="",
        authors=(),
        year=None,
        venue="",
        language=language,
    )


def record(
    query_id: str, per_provider: dict[str, list[Work]], *, language: str = "en"
) -> ProviderRecord:
    return ProviderRecord(
        arm="after",
        query_id=query_id,
        language=language,
        works=tuple(item for works in per_provider.values() for item in works),
        per_provider={name: tuple(works) for name, works in per_provider.items()},
        failures={},
        latency_ms=0.0,
    )


def test_the_case_orders_bound_every_refinement() -> None:
    """A tie is an exactly-equal score, and the case orders are its two extremes.

    The reference order is `fuse`'s — identifier ascending within the tie. The best case puts
    the highest-graded tied work first and the worst case puts it last, so any refinement of
    ties (including §10.7's, whose signals the raw file does not carry) lands between them.
    """
    pairs = (
        ("doi:10.1/aaa", 1 / 60),
        ("doi:10.1/bbb", 1 / 60),
        ("doi:10.1/ccc", 1 / 61),
    )
    marks = {
        ("en-01", "doi:10.1/aaa"): 0,
        ("en-01", "doi:10.1/bbb"): 3,
        ("en-01", "doi:10.1/ccc"): 2,
    }

    assert fsp.ordered_keys(pairs, marks, "en-01", rule="identifier") == (
        "doi:10.1/aaa",
        "doi:10.1/bbb",
        "doi:10.1/ccc",
    )
    assert fsp.ordered_keys(pairs, marks, "en-01", rule="best_case")[:2] == (
        "doi:10.1/bbb",
        "doi:10.1/aaa",
    )
    assert fsp.ordered_keys(pairs, marks, "en-01", rule="worst_case")[:2] == (
        "doi:10.1/aaa",
        "doi:10.1/bbb",
    )
    assert fsp.ordered_keys(pairs, marks, "en-01", rule="best_case")[2] == "doi:10.1/ccc"


def test_an_unknown_tie_order_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown tie order"):
        fsp.ordered_keys((), {}, "en-01", rule="middle")


def test_the_spine_is_the_production_fusion() -> None:
    """Reciprocal-rank fusion's defining property, through the tool's own composition: a work
    two providers agree on outranks a work only one returned."""
    pairs = fsp.fused_pairs(
        {
            "openalex": [work("doi:10.1/shared"), work("doi:10.1/only")],
            "crossref": [work("doi:10.1/shared")],
        },
        {"openalex": 1.0, "crossref": 1.0},
    )

    assert pairs[0][0] == "doi:10.1/shared"


def _measured(difference: float, low: float) -> dict[str, float]:
    return {"difference": difference, "low": low, "high": difference + 0.01}


def _block(*, difference: float, low: float, worst: float, precision: float) -> dict[str, Any]:
    """A leave-one-out block shaped like `_leave_one_out`'s output, for the rule's own tests."""
    return {
        "metrics": {
            "identifier": {
                "ndcg_at_10_fixed": _measured(difference, low),
                "precision_at_10_fixed": _measured(0.0, 0.0),
            },
            "best_case": {
                "ndcg_at_10_fixed": _measured(difference, low),
                "precision_at_10_fixed": _measured(0.0, 0.0),
            },
            "worst_case": {
                "ndcg_at_10_fixed": _measured(worst, worst),
                "precision_at_10_fixed": _measured(precision, precision),
            },
        }
    }


def test_the_rule_removes_when_every_clause_holds() -> None:
    verdict = fsp.decide(_block(difference=0.0861, low=0.0562, worst=0.031, precision=0.0))

    assert verdict["verdict"] == "remove from the plan"


def test_the_rule_keeps_when_the_worst_case_flips_the_sign() -> None:
    verdict = fsp.decide(_block(difference=0.0861, low=0.0562, worst=-0.004, precision=0.0))

    assert verdict["verdict"] == "keep in the plan"


def test_the_rule_keeps_when_precision_falls_anywhere() -> None:
    verdict = fsp.decide(_block(difference=0.0861, low=0.0562, worst=0.031, precision=-0.002))

    assert verdict["verdict"] == "keep in the plan"


def test_the_rule_keeps_when_the_interval_touches_zero() -> None:
    verdict = fsp.decide(_block(difference=0.0100, low=-0.0001, worst=0.005, precision=0.0))

    assert verdict["verdict"] == "keep in the plan"


def _work_json(key: str, *, language: str = "en") -> dict[str, object]:
    """One recorded work, in the raw file's own JSON shape."""
    return {
        "key": key,
        "rank": 0,
        "title": f"title of {key}",
        "abstract": f"abstract of {key}",
        "passage": "",
        "url": "",
        "doi": "",
        "authors": [],
        "year": None,
        "venue": "",
        "language": language,
    }


def _campaign(tmp_path: Path) -> tuple[Path, Path]:
    """A complete 200-record campaign, every work graded.

    Two providers answer every query and PubMed answers the English ones — the shape the real
    campaign has, and the shape that exercises the plan's participation gate: PubMed is not in
    the shipping plan, so the shipping block must not see it while the campaign block does.
    """
    lines = [json.dumps({"_set": "test", "_limit": 10})]
    grades: list[dict[str, object]] = []
    for index in range(1, 51):
        for language, prefix in (("en", "en"), ("ar", "ar")):
            query_id = f"{prefix}-{index:02d}"
            one = f"doi:10.1/{prefix}-{index:02d}-one"
            two = f"doi:10.1/{prefix}-{index:02d}-two"
            per_provider = {
                "openalex": [_work_json(one, language=language)],
                "crossref": [_work_json(two, language=language)],
            }
            grades.append({"query_id": query_id, "key": one, "grade": 2})
            grades.append({"query_id": query_id, "key": two, "grade": 0})
            if language == "en":
                three = f"doi:10.1/{prefix}-{index:02d}-three"
                per_provider["pubmed"] = [_work_json(three, language=language)]
                grades.append({"query_id": query_id, "key": three, "grade": 1})
            payload: dict[str, object] = {
                "query_id": query_id,
                "language": language,
                "works": [item for works in per_provider.values() for item in works],
                "calls": len(per_provider),
                "errors": 0,
                "latency_ms": 1.0,
                "per_provider": per_provider,
                "failures": {},
            }
            # Both arms, as the campaign file carries them: the readiness guard is 201 lines.
            lines.append(json.dumps({"arm": "after", **payload}))
            lines.append(json.dumps({"arm": "before", **payload}))

    raw = tmp_path / "raw.jsonl"
    raw.write_text("\n".join(lines) + "\n", encoding="utf-8")
    marks = tmp_path / "grades.jsonl"
    marks.write_text("\n".join(json.dumps(grade) for grade in grades) + "\n", encoding="utf-8")
    return raw, marks


def test_analyse_measures_the_shipping_plan_and_every_provider(tmp_path: Path) -> None:
    raw, grades = _campaign(tmp_path)
    document = fsp.analyse(raw, grades)

    assert document["_source"]["raw"]["lines"] == 201

    for language in ("en", "ar"):
        block = document["orders"][language]
        assert block["shipping"]["queries"] == 50
        assert block["shipping"]["identifier"]["mean_returned"] >= 1.0
        # A provider that was never consulted cannot change an order: every leave-one-out for
        # the consulted providers is measured, and so is every other plan provider's.
        assert set(block["leave_one_out"]) == set(fsp.CAMPAIGN_PROVIDERS)
        assert block["leave_one_out"]["openalex"]["queries_whose_order_changed"] == 50
        assert "verdict" in block["decisions"]["pubmed"]

    # PubMed answered English only, so only English carries its contribution and its split.
    assert document["orders"]["en"]["leave_one_out"]["pubmed"]["queries_whose_order_changed"] == 50
    assert document["orders"]["ar"]["leave_one_out"]["pubmed"]["queries_whose_order_changed"] == 0
    assert document["orders"]["en"]["pubmed_per_discipline"]
    assert "pubmed_per_discipline" not in document["orders"]["ar"]

    assert document["orders"]["en"]["campaign"]["queries"] == 50
    assert document["orders"]["ar"]["campaign"]["queries"] == 50
