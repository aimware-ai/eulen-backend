"""`tools.router_eval`: the sets it measures and the arithmetic it reports (§10.2)."""

from __future__ import annotations

import collections
import json
from datetime import UTC, datetime
from typing import Any

from eulen.accounts.pricing import catalog
from tools import router_eval


def _price() -> catalog.ModelPrice:
    key = catalog.ModelKey(
        provider="deepinfra", model="deepseek-ai/DeepSeek-V4-Flash-0731", service_tier="standard"
    )
    return catalog.default_catalog().model_price(key, datetime.now(UTC))


def test_the_conversational_set_is_balanced_labelled_and_well_formed() -> None:
    rows = [
        json.loads(line)
        for line in router_eval.CONVERSATIONAL.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    assert len({row["id"] for row in rows}) == len(rows) == 100
    assert collections.Counter(row["language"] for row in rows) == {"en": 50, "ar": 50}
    for language in router_eval.LANGUAGES:
        labels = collections.Counter(
            (row["category"], row["expected_needs_retrieval"])
            for row in rows
            if row["language"] == language
        )
        # Every category carries one label, so a category is a statement of policy rather
        # than a mix the reader has to untangle.
        assert len({category for category, _ in labels}) == len(labels)
        assert sum(count for (_, expected), count in labels.items() if expected) == 19
    for row in rows:
        assert row["text"].strip()
        for turn in row.get("history", ()):
            assert turn["role"] in {"user", "assistant"} and turn["content"].strip()
        # A seeded exchange ends with the assistant, so the case is the student's next turn.
        if row.get("history"):
            assert row["history"][-1]["role"] == "assistant"


def test_cases_cover_every_set_with_its_expected_decision() -> None:
    found = router_eval.cases(router_eval.SETS)
    counted = collections.Counter((case.set, case.expected) for case in found)

    assert counted[("gold", True)] == 211
    assert counted[("c4", True)] == 500
    assert counted[("conversational", True)] + counted[("conversational", False)] == 100
    assert len({(case.set, case.id) for case in found}) == len(found)


def _event(
    case_id: str, *, expected: bool, retrieved: bool, degraded: bool = False
) -> dict[str, Any]:
    return {
        "id": case_id,
        "set": "conversational",
        "language": "en",
        "expected": expected,
        "needs_retrieval": retrieved,
        "degraded": degraded,
        "latency_ms": 1000,
        "calls": [{"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 300}],
    }


def test_the_summary_scores_each_label_and_leaves_fallbacks_out_of_both_rates() -> None:
    events = [
        _event("a", expected=True, retrieved=True),
        _event("b", expected=True, retrieved=False),
        _event("c", expected=False, retrieved=False),
        _event("d", expected=False, retrieved=True),
        # A fallback says retrieve because the classifier did not answer, not because it
        # judged the turn, so it is counted apart rather than credited to either rate.
        _event("e", expected=False, retrieved=True, degraded=True),
    ]

    row = router_eval.summarise(events, _price())["conversational:en"]

    assert row["cases"] == 5
    assert row["fell_back"] == 1
    assert row["retrieval_recall"] == 0.5
    assert row["missed"] == ["b"]
    assert row["no_retrieval_specificity"] == 0.5
    assert row["over_retrieved"] == ["d"]
    assert row["output_tokens"]["max"] == 300
    assert float(row["cost_usd"]) > 0
