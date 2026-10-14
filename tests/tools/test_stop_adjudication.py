from __future__ import annotations

import copy
import json
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from openai.types.chat import ChatCompletion
from pydantic import BaseModel, ValidationError

from tools import spend
from tools.stop_adjudication import (
    Case,
    Panel,
    Requirements,
    Review,
    Source,
    blind_sources,
    checked_review,
)
from tools.stop_evidence import prior_spend


def _case() -> Case:
    return Case(
        id="case",
        query="Compare the measured benefits and limitations.",
        language="ar",
        split="development",
        cluster="family",
        authorship="unverified",
        question_provenance="test fixture",
        sources=[
            Source(
                id="original-a",
                family="paper-a",
                title="A",
                text="انخفض الوقت بنسبة ٢٠٪.",
                provenance="test fixture",
            ),
            Source(
                id="original-b",
                family="paper-b",
                title="B",
                text="لم تتحسن الدقة.",
                provenance="test fixture",
            ),
        ],
    )


def _review() -> dict[str, object]:
    return {
        "clauses": [
            {
                "requirement": "Measured benefit",
                "status": "full",
                "reason": "Observed",
                "evidence": [{"source": "s000", "span": 0, "stance": "support"}],
            }
        ],
        "answer_sufficient": True,
        "agreement": "single_source",
        "diversity_reason": "One study supports this facet",
        "evidence_independence": "uncertain",
        "limitations": "Only the supplied text was reviewed",
    }


def _mapped() -> dict[str, Source]:
    return {"s000": _case().sources[0], "s001": _case().sources[1]}


def test_arabic_support_is_an_exact_span_with_original_source_and_content_digest() -> None:
    verdict = checked_review(
        Review.model_validate(_review()),
        Requirements(clauses=["Measured benefit"], rationale="Question-derived"),
        _mapped(),
    )
    citation = verdict["clauses"][0]["evidence"][0]
    assert citation["source"] == "original-a"
    assert _mapped()["s000"].text[citation["start"] : citation["end"]] == citation["quote"]
    assert len(citation["source_sha256"]) == 64


@pytest.mark.parametrize("span", [2, 1000])
def test_a_judge_cannot_manufacture_support(span: int) -> None:
    raw = copy.deepcopy(_review())
    raw["clauses"][0]["evidence"][0]["span"] = span  # type: ignore[index]
    with pytest.raises(ValueError, match="exact span"):
        checked_review(
            Review.model_validate(raw),
            Requirements(clauses=["Measured benefit"], rationale="Question-derived"),
            _mapped(),
        )


def test_a_judge_cannot_omit_the_questions_limitation_clause() -> None:
    with pytest.raises(ValueError, match="every question-derived clause"):
        checked_review(
            Review.model_validate(_review()),
            Requirements(clauses=["Measured benefit", "Limitation"], rationale="Question"),
            _mapped(),
        )


def test_source_counts_cannot_replace_actual_supporting_spans() -> None:
    checked = checked_review(
        Review.model_validate(_review()),
        Requirements(clauses=["Measured benefit"], rationale="Question"),
        _mapped(),
    )
    assert checked["supporting_families"] == ["paper-a"]
    raw = _review()
    raw["supporting_families"] = ["paper-a", "paper-b"]
    with pytest.raises(ValidationError, match="Extra inputs"):
        Review.model_validate(raw)


def test_unresolved_clauses_cannot_yield_a_sufficient_answer() -> None:
    raw = copy.deepcopy(_review())
    raw["clauses"][0]["status"] = "partial"  # type: ignore[index]
    with pytest.raises(ValueError, match="unresolved"):
        checked_review(
            Review.model_validate(raw),
            Requirements(clauses=["Measured benefit"], rationale="Question"),
            _mapped(),
        )


def test_one_supporting_source_cannot_be_declared_corroborated() -> None:
    raw = _review()
    raw["agreement"] = "corroborated"
    with pytest.raises(ValueError, match="two supporting families"):
        checked_review(
            Review.model_validate(raw),
            Requirements(clauses=["Measured benefit"], rationale="Question"),
            _mapped(),
        )


@pytest.mark.parametrize("independence", ["uncertain", "overlapping"])
def test_source_counts_do_not_prove_independent_multi_source_sufficiency(
    independence: str,
) -> None:
    raw = _review()
    raw["agreement"] = "complementary"
    raw["evidence_independence"] = independence
    raw["clauses"][0]["evidence"].append(  # type: ignore[index]
        {"source": "s001", "span": 0, "stance": "support"}
    )
    with pytest.raises(ValueError, match="evidence independence"):
        checked_review(
            Review.model_validate(raw),
            Requirements(clauses=["Measured benefit"], rationale="Question"),
            _mapped(),
        )


def test_initial_judges_do_not_receive_original_ids_or_other_reviews() -> None:
    rows, mapped = blind_sources(_case(), 0, 42)
    assert set(mapped) == {"s000", "s001"}
    assert all(set(row) == {"id", "family", "title", "provenance", "spans"} for row in rows)
    assert all(row["provenance"] == mapped[row["id"]].provenance for row in rows)
    assert {row["family"] for row in rows} == {"f000", "f001"}
    assert not {row["family"] for row in rows} & {source.family for source in mapped.values()}
    assert {source.id for source in mapped.values()} == {"original-a", "original-b"}


def test_holdout_rejects_unverified_or_generated_authorship() -> None:
    raw = _case().model_dump()
    raw["split"] = "holdout"
    with pytest.raises(ValidationError, match="human authorship"):
        Case.model_validate(raw)
    raw["authorship"] = "human"
    assert Case.model_validate(raw).split == "holdout"


def test_copied_text_cannot_supply_another_independent_family() -> None:
    raw = _case().model_dump()
    raw["sources"][1]["text"] = raw["sources"][0]["text"]
    with pytest.raises(ValidationError, match="Copied evidence"):
        Case.model_validate(raw)


def test_the_failed_live_attempt_is_charged_before_any_retry() -> None:
    evidence = Path(__file__).resolve().parents[2] / "eval/stop/validation/evidence"
    assert prior_spend([evidence / "judges-38565835200-1.jsonl"]) == Decimal("0.00017584")


@pytest.mark.parametrize("cap", ["NaN", "Infinity", "-1", "0"])
def test_provider_caps_cannot_be_unbounded(tmp_path: Path, cap: str) -> None:
    with pytest.raises(ValueError, match="finite and positive"):
        Panel(tmp_path / "journal.jsonl", Decimal(cap), 42)


def test_crash_without_a_verified_receipt_keeps_the_full_hold(tmp_path: Path) -> None:
    path = tmp_path / "journal.jsonl"
    path.write_text(
        json.dumps({"event": "intent", "id": "call", "bound_usd": "0.1"}) + "\n",
        encoding="utf-8",
    )
    assert prior_spend([path]) == Decimal("0.1")


@pytest.mark.parametrize("cost", ["NaN", "Infinity", "-0.1", "0.2"])
def test_invalid_or_over_bound_historical_cost_cannot_authorise_more_calls(
    tmp_path: Path, cost: str
) -> None:
    path = tmp_path / "journal.jsonl"
    path.write_text(
        json.dumps({"event": "intent", "id": "call", "bound_usd": "0.1"})
        + "\n"
        + json.dumps({"event": "priced", "id": "call", "catalogued_usd": cost})
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        prior_spend([path])


@pytest.mark.parametrize("repairable", [True, False])
async def test_invalid_evidence_is_repaired_boundedly_without_accepting_bad_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repairable: bool
) -> None:
    panel = Panel(tmp_path / "journal.jsonl", Decimal(3), 42)
    attempts: list[dict[str, object]] = []

    async def response(*args: object) -> ChatCompletion:
        body = args[3]
        assert isinstance(body, dict)
        attempts.append(body)
        raw = _review()
        if not repairable or len(attempts) == 1:
            raw["clauses"][0]["evidence"][0]["span"] = 1000  # type: ignore[index]
        return ChatCompletion.model_validate(
            {
                "id": "test",
                "created": 0,
                "model": "test",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": json.dumps(raw)},
                    }
                ],
            }
        )

    def validate(value: object) -> None:
        assert isinstance(value, Review)
        checked_review(
            value, Requirements(clauses=["Measured benefit"], rationale="Question"), _mapped()
        )

    monkeypatch.setattr(panel, "_call_once", response)

    async def call() -> object:
        return await panel.call(
            _case(),
            0,
            "review",
            {"question": _case().query},
            Review,
            cast(spend.DevelopmentSpend, None),
            validate,
        )

    if repairable:
        assert isinstance(await call(), Review)
        assert len(attempts) == 2
        resumed = Panel(
            tmp_path / "resumed.jsonl", Decimal(3), 42, prior_journals=[panel.destination]
        )

        async def unexpected(*args: object) -> ChatCompletion:
            raise AssertionError("An identical validated request must not spend again.")

        monkeypatch.setattr(resumed, "_call_once", unexpected)
        assert isinstance(
            await resumed.call(
                _case(),
                0,
                "review",
                {"question": _case().query},
                Review,
                cast(spend.DevelopmentSpend, None),
                validate,
            ),
            Review,
        )
    else:
        with pytest.raises(ValueError, match="exact span"):
            await call()
        assert len(attempts) == 3
    assert "validation_error" in attempts[1]
    assert "desired verdict" in str(attempts[1]["repair_instruction"])
    events = [json.loads(line) for line in panel.destination.read_text().splitlines()]
    assert sum(event["event"] == "validated_call" for event in events) == int(repairable)


async def test_duplicate_requirements_can_be_scoped_to_their_question_subjects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = Panel(tmp_path / "journal.jsonl", Decimal(3), 42)
    attempts: list[dict[str, object]] = []

    async def response(*args: object) -> ChatCompletion:
        body = args[3]
        assert isinstance(body, dict)
        attempts.append(body)
        clauses = (
            ["Explain the evidence", "Explain the evidence"]
            if len(attempts) == 1
            else ["Explain the evidence for molecular evolution", "Explain the evidence for waves"]
        )
        return ChatCompletion.model_validate(
            {
                "id": "test",
                "created": 0,
                "model": "test",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({"clauses": clauses, "rationale": "Question"}),
                        },
                    }
                ],
            }
        )

    monkeypatch.setattr(panel, "_call_once", response)
    value = await panel.call(
        _case(), 1, "requirements", {}, Requirements, cast(spend.DevelopmentSpend, None)
    )
    assert isinstance(value, Requirements)
    assert len(value.clauses) == 2
    assert "specific subject" in str(attempts[1]["repair_instruction"])
    assert "without dropping requested" in str(attempts[1]["repair_instruction"])


async def test_adjudicator_must_dispose_both_initial_reviewers_proposals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = Panel(tmp_path / "journal.jsonl", Decimal(3), 42)
    review_attempts: list[dict[str, Any]] = []

    async def response(*args: object) -> ChatCompletion:
        body, schema = args[3], args[4]
        assert isinstance(body, dict)
        assert isinstance(schema, type)
        assert issubclass(schema, BaseModel)
        if schema is Requirements:
            raw: dict[str, Any] = {"clauses": ["Measured benefit"], "rationale": "Question"}
        else:
            review_attempts.append(body)
            raw = _review()
            required = body["required_disposition_ids"]
            assert set(required) == {"p0:c0", "p1:c0"}
            count = schema.model_json_schema()["properties"]["dispositions"]
            assert count["minItems"] == count["maxItems"] == 2
            raw["dispositions"] = [
                {
                    "proposal": identifier,
                    "decision": "included",
                    "final_clause_indices": [0],
                    "reason": "Same facet",
                }
                for identifier in (required[:1] if len(review_attempts) == 1 else required)
            ]
        return ChatCompletion.model_validate(
            {
                "id": "test",
                "created": 0,
                "model": "test",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": json.dumps(raw)},
                    }
                ],
            }
        )

    monkeypatch.setattr(panel, "_call_once", response)
    first = checked_review(
        Review.model_validate(_review()),
        Requirements(clauses=["Measured benefit"], rationale="Question"),
        _mapped(),
    )
    final = await panel.review(_case(), 2, cast(spend.DevelopmentSpend, None), [first, first])
    assert len(review_attempts) == 2
    assert len(final["dispositions"]) == 2
    assert "validation_error" in review_attempts[1]
