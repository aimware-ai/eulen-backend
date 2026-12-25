from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import httpx2
import openai
import pytest
from openai.types.chat import ChatCompletion
from pydantic import BaseModel, ValidationError

from tools import clients, spend, stop_adjudication
from tools.stop_adjudication import (
    PANEL,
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


# ------------------------------------------------------------------ validation refusals ---


def test_a_source_identifier_used_twice_is_refused() -> None:
    case = _case().model_dump()
    case["sources"][1]["id"] = case["sources"][0]["id"]
    with pytest.raises(ValidationError, match="unique within its case"):
        Case.model_validate(case)


def test_a_whitespace_clause_is_not_a_requirement() -> None:
    with pytest.raises(ValidationError, match="cannot be whitespace"):
        Requirements(clauses=["Measured benefit", "  "], rationale="Question")


def _checked(change: Callable[[dict[str, Any]], None], sources: dict[str, Source]) -> None:
    raw = cast(dict[str, Any], copy.deepcopy(_review()))
    change(raw)
    checked_review(
        Review.model_validate(raw),
        Requirements(clauses=["Measured benefit"], rationale="Question"),
        sources,
    )


def test_a_blank_span_cannot_be_evidence() -> None:
    blank = _case().sources[0].model_copy(update={"text": "Measured.\n\n \n\nMore."})
    with pytest.raises(ValueError, match="Blank spans"):
        _checked(
            lambda raw: raw["clauses"][0]["evidence"][0].update(span=1),
            {"s000": blank, "s001": _case().sources[1]},
        )


def test_a_full_clause_needs_supporting_not_merely_contextual_evidence() -> None:
    with pytest.raises(ValueError, match="requires actual supporting evidence"):
        _checked(lambda raw: raw["clauses"][0]["evidence"][0].update(stance="context"), _mapped())


def test_a_missing_clause_cannot_cite_support() -> None:
    def missing(raw: dict[str, Any]) -> None:
        raw["clauses"][0]["status"] = "missing"
        raw["answer_sufficient"] = False

    with pytest.raises(ValueError, match="missing clause cannot cite"):
        _checked(missing, _mapped())


def test_single_source_must_name_exactly_one_supporting_family() -> None:
    def two_families(raw: dict[str, Any]) -> None:
        raw["clauses"][0]["evidence"].append({"source": "s001", "span": 0, "stance": "support"})

    with pytest.raises(ValueError, match="exactly one supporting family"):
        _checked(two_families, _mapped())


@pytest.mark.parametrize("agreement", ["conflicting", "insufficient"])
def test_unresolved_agreement_cannot_be_sufficient(agreement: str) -> None:
    with pytest.raises(ValueError, match="Unresolved evidence"):
        _checked(lambda raw: raw.update(agreement=agreement), _mapped())


@pytest.mark.parametrize("spent", ["3", "4", "-1", "NaN"])
def test_earlier_attempts_must_leave_room_under_the_cap(tmp_path: Path, spent: str) -> None:
    with pytest.raises(ValueError, match="leave room"):
        Panel(tmp_path / "journal.jsonl", Decimal(3), 42, Decimal(spent))


# ----------------------------------------------------------- the judge route, end to end ---

REGISTERED = {
    "inference_provider": "deepseek",
    "inference_service_tier": "standard",
    "inference_base_url": "https://api.deepseek.com",
    "model_gateway_provider": "openrouter",
    "model_gateway_base_url": "https://openrouter.ai/api/v1",
    "inference_api_key": "test-credential-0123456789abcdef",
    "model_gateway_api_key": "test-credential-0123456789abcdef",
}


class _Judges:
    """The three preregistered judges on the gateway's chat route, in its wire shape.

    Each answers the schema it was asked for: requirements from the question, a review that
    supports the first clause from the first blinded source, and an adjudication that disposes
    every anonymous proposal. `tamper` rewrites one answer to probe a receipt check.
    """

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.tamper: Callable[[dict[str, Any]], None] | None = None
        self.status = 200
        self.finish = "stop"

    def answer(self, request: httpx2.Request) -> httpx2.Response:
        assert request.url.host == "openrouter.ai"
        assert request.url.path == "/api/v1/chat/completions"
        body = json.loads(request.content)
        self.requests.append(body)
        if self.status != 200:
            return httpx2.Response(self.status, json={"error": {"message": "unavailable"}})
        schema = body["response_format"]["json_schema"]["name"]
        task = json.loads(body["messages"][1]["content"])
        content: dict[str, Any]
        if schema == "Requirements":
            content = {"clauses": ["Measured benefit"], "rationale": "From the question"}
        else:
            content = cast(dict[str, Any], copy.deepcopy(_review()))
            if schema == "CompleteAdjudication":
                content["dispositions"] = [
                    {
                        "proposal": identifier,
                        "decision": "included",
                        "final_clause_indices": [0],
                        "reason": "The same facet",
                    }
                    for identifier in task["required_disposition_ids"]
                ]
        reply: dict[str, Any] = {
            "id": f"chatcmpl-{len(self.requests)}",
            "object": "chat.completion",
            "created": 0,
            "model": body["model"],
            "choices": [
                {
                    "index": 0,
                    "finish_reason": self.finish,
                    "message": {"role": "assistant", "content": json.dumps(content)},
                }
            ],
            "usage": {
                "prompt_tokens": 900,
                "completion_tokens": 120,
                "total_tokens": 1020,
                "prompt_tokens_details": {"cached_tokens": 256},
            },
        }
        if self.tamper is not None:
            self.tamper(reply)
        return httpx2.Response(200, json=reply)


def _sdk(judges: _Judges) -> openai.AsyncOpenAI:
    return openai.AsyncOpenAI(
        api_key=REGISTERED["model_gateway_api_key"],
        base_url=REGISTERED["model_gateway_base_url"],
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(judges.answer)),
        max_retries=0,
    )


def _panel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, judges: _Judges, budget: str = "3"
) -> Panel:
    panel = Panel(tmp_path / "journal.jsonl", Decimal(budget), 42)
    panel.settings = panel.settings.model_copy(update=REGISTERED)
    monkeypatch.setattr(clients, "gateway", lambda settings: _sdk(judges))
    return panel


def _events(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def test_a_case_is_reviewed_twice_blind_and_adjudicated_with_every_call_priced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    judges = _Judges()
    panel = _panel(tmp_path, monkeypatch, judges)

    await panel.run([_case()])

    # Requirements then review for each judge, in panel order; nothing beyond them.
    assert [(r["model"], r["response_format"]["json_schema"]["name"]) for r in judges.requests] == [
        (PANEL[0][0], "Requirements"),
        (PANEL[0][0], "Review"),
        (PANEL[1][0], "Requirements"),
        (PANEL[1][0], "Review"),
        (PANEL[2][0], "Requirements"),
        (PANEL[2][0], "CompleteAdjudication"),
    ]
    assert all(r["temperature"] == 0 and r["service_tier"] == "default" for r in judges.requests)
    # The initial judges never see an original identifier; the adjudicator sees proposals.
    first_review = json.loads(judges.requests[1]["messages"][1]["content"])
    assert "original-a" not in json.dumps(first_review)
    assert "anonymous_proposals" not in first_review
    final = json.loads(judges.requests[5]["messages"][1]["content"])
    assert set(final["required_disposition_ids"]) == {"p0:c0", "p1:c0"}
    events = _events(panel.destination)
    kinds = [event["event"] for event in events]
    assert kinds[0] == "registration"
    assert kinds.count("intent") == kinds.count("receipt") == kinds.count("priced") == 6
    assert kinds.count("validated_review") == 3
    assert kinds[-2:] == ["adjudicated", "complete"]
    priced = [event for event in events if event["event"] == "priced"]
    assert all(
        event["usage"]
        == {
            "input_tokens": 644,
            "cached_input_tokens": 256,
            "output_tokens": 120,
        }
        for event in priced
    )
    # Every hold is released to its receipt, and a resumed attempt is charged exactly that.
    assert prior_spend([panel.destination]) == sum(Decimal(e["catalogued_usd"]) for e in priced)
    assert panel.reserved == prior_spend([panel.destination])
    assert panel.sdk is None


def _reroute(reply: dict[str, Any]) -> None:
    reply["model"] = "meta-llama/Llama-3.3-70B-Instruct"


def _drop_usage(reply: dict[str, Any]) -> None:
    del reply["usage"]


def _overspend(reply: dict[str, Any]) -> None:
    reply["usage"]["completion_tokens"] = 1_000_000


def _negative(reply: dict[str, Any]) -> None:
    reply["usage"]["completion_tokens"] = -1


def _over_cached(reply: dict[str, Any]) -> None:
    reply["usage"]["prompt_tokens_details"]["cached_tokens"] = 901


@pytest.mark.parametrize(
    ("tamper", "message"),
    [
        (_reroute, "rerouted judge"),
        (_drop_usage, "Missing provider usage"),
        (_overspend, "exceeded its declared bounds"),
        (_over_cached, "exceeded its declared bounds"),
        (_negative, "nonnegative integers"),
    ],
)
async def test_a_receipt_outside_its_registration_keeps_the_full_hold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tamper: Callable[[dict[str, Any]], None],
    message: str,
) -> None:
    judges = _Judges()
    judges.tamper = tamper
    panel = _panel(tmp_path, monkeypatch, judges)

    with pytest.raises(ValueError, match=message):
        await panel.run([_case()])

    events = _events(panel.destination)
    [intent] = [event for event in events if event["event"] == "intent"]
    assert [event["event"] for event in events].count("priced") == 0
    assert prior_spend([panel.destination]) == Decimal(intent["bound_usd"])


async def test_a_failed_call_keeps_its_hold_without_persisting_the_error_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    judges = _Judges()
    judges.status = 503
    panel = _panel(tmp_path, monkeypatch, judges)

    with pytest.raises(RuntimeError, match="unverified usage"):
        await panel.run([_case()])

    events = _events(panel.destination)
    [failure] = [event for event in events if event["event"] == "unverified_call"]
    assert failure == {
        "event": "unverified_call",
        "id": "case:0:requirements:0",
        "error_type": "InternalServerError",
    }
    [intent] = [event for event in events if event["event"] == "intent"]
    assert prior_spend([panel.destination]) == Decimal(intent["bound_usd"])


async def test_a_truncated_answer_is_never_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    judges = _Judges()
    judges.finish = "length"
    panel = _panel(tmp_path, monkeypatch, judges)

    with pytest.raises(ValueError, match="Incomplete judge output"):
        await panel.run([_case()])

    # Three bounded attempts, each priced, none accepted.
    events = _events(panel.destination)
    assert [event["event"] for event in events].count("priced") == 3
    assert [event["event"] for event in events].count("validated_call") == 0


async def test_a_cap_that_cannot_hold_the_next_call_stops_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    judges = _Judges()
    panel = _panel(tmp_path, monkeypatch, judges, budget="0.000001")

    with pytest.raises(ValueError, match="cannot hold the next judge call"):
        await panel.run([_case()])

    assert judges.requests == []


async def test_evidence_beyond_the_judge_context_is_refused_not_truncated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    judges = _Judges()
    panel = _panel(tmp_path, monkeypatch, judges)
    monkeypatch.setattr(stop_adjudication, "PANEL", ((PANEL[0][0], 8_192 + 50), *PANEL[1:]))

    with pytest.raises(ValueError, match="does not fit the judge context"):
        await panel.run([_case()])

    assert judges.requests == []


async def test_a_reused_answer_needs_no_validator_and_spends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    judges = _Judges()
    first = _panel(tmp_path, monkeypatch, judges)
    first.sdk = _sdk(judges)
    recorder = cast(spend.DevelopmentSpend, _Register())
    await first.call(_case(), 0, "requirements", {"question": "Q"}, Requirements, recorder)
    resumed = Panel(tmp_path / "resumed.jsonl", Decimal(3), 42, prior_journals=[first.destination])
    resumed.sdk = _sdk(judges)

    value = await resumed.call(
        _case(), 0, "requirements", {"question": "Q"}, Requirements, recorder
    )

    assert isinstance(value, Requirements)
    assert len(judges.requests) == 1
    assert [event["event"] for event in _events(resumed.destination)] == ["reused_call"]


class _Register:
    async def record(self, *args: object, **kwargs: object) -> bool:
        return True


async def test_an_existing_journal_is_never_resumed_as_a_fresh_evaluation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = _panel(tmp_path, monkeypatch, _Judges())
    panel.destination.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="cannot be overwritten"):
        await panel.run([_case()])


async def test_one_question_entered_twice_is_not_two_observations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = _panel(tmp_path, monkeypatch, _Judges())
    with pytest.raises(ValueError, match="not independent observations"):
        await panel.run([_case(), _case()])
    assert not panel.destination.exists()


async def test_only_the_registered_route_may_judge(tmp_path: Path) -> None:
    panel = Panel(tmp_path / "journal.jsonl", Decimal(3), 42)
    panel.settings = panel.settings.model_copy(
        update={**REGISTERED, "inference_service_tier": "priority"}
    )
    with pytest.raises(ValueError, match="registered DeepSeek and gateway routes"):
        await panel.run([_case()])


def _adjudication(dispositions: list[dict[str, Any]]) -> dict[str, Any]:
    raw = cast(dict[str, Any], copy.deepcopy(_review()))
    raw["dispositions"] = dispositions
    return raw


@pytest.mark.parametrize(
    ("disposition", "message"),
    [
        ({"decision": "included", "final_clause_indices": [3]}, "existing final clauses"),
        ({"decision": "not_required", "final_clause_indices": [0]}, "final clause mapping"),
        ({"decision": "merged", "final_clause_indices": []}, "final clause mapping"),
    ],
)
async def test_every_disposition_maps_to_the_final_clauses_it_claims(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    disposition: dict[str, Any],
    message: str,
) -> None:
    judges = _Judges()

    def bad_mapping(reply: dict[str, Any]) -> None:
        content = json.loads(reply["choices"][0]["message"]["content"])
        if "dispositions" in content:
            for item in content["dispositions"]:
                item.update(disposition)
            reply["choices"][0]["message"]["content"] = json.dumps(content)

    judges.tamper = bad_mapping
    panel = _panel(tmp_path, monkeypatch, judges)

    with pytest.raises(ValueError, match=message):
        await panel.run([_case()])

    assert "adjudicated" not in [event["event"] for event in _events(panel.destination)]


async def test_the_right_number_of_dispositions_must_still_cover_every_proposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The schema fixes how many dispositions there are; only the check sees that one
    # reviewer's proposal was disposed twice and the other's not at all.
    judges = _Judges()

    def one_reviewer_twice(reply: dict[str, Any]) -> None:
        content = json.loads(reply["choices"][0]["message"]["content"])
        if "dispositions" in content:
            for item in content["dispositions"]:
                item["proposal"] = "p0:c0"
            reply["choices"][0]["message"]["content"] = json.dumps(content)

    judges.tamper = one_reviewer_twice
    panel = _panel(tmp_path, monkeypatch, judges)

    with pytest.raises(ValueError, match="unique explicit disposition"):
        await panel.run([_case()])

    rejections = [e for e in _events(panel.destination) if e["event"] == "validation_rejection"]
    assert len(rejections) == 3
    assert "Missing: ['p1:c0']" in rejections[0]["reason"]


# ------------------------------------------------------------------ preparation and CLI ---


def test_preparation_exports_every_calibration_question_as_development_input(
    tmp_path: Path,
) -> None:
    from tools import stop_calibration

    out = tmp_path / "cases.jsonl"
    stop_adjudication.prepare(out)

    cases = [Case.model_validate_json(line) for line in out.read_text("utf-8").splitlines()]
    _, curated = stop_calibration.load_cases(stop_adjudication_directory())
    assert [case.id for case in cases] == [case.id for case in curated]
    assert {case.split for case in cases} == {"development"}
    assert {case.authorship for case in cases} == {"unverified"}
    assert all(case.cluster == case.id for case in cases)
    # Every source's family is its normalised origin, so a shared origin is one family.
    for case in cases:
        for source in case.sources:
            assert (
                source.family == hashlib.sha256(source.provenance.casefold().encode()).hexdigest()
            )
    with pytest.raises(FileExistsError):
        stop_adjudication.prepare(out)


def stop_adjudication_directory() -> Path:
    return Path(stop_adjudication.__file__).resolve().parent.parent / "eval" / "stop" / "v1"


def test_the_prepare_command_writes_development_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Path] = []
    monkeypatch.setattr(stop_adjudication, "prepare", seen.append)
    monkeypatch.setattr("sys.argv", ["stop_adjudication", "prepare", "--out", str(tmp_path)])
    stop_adjudication.main()
    assert seen == [tmp_path]


@pytest.mark.parametrize("extra", [[], ["--input", "cases.jsonl"], ["--budget-usd", "1"]])
def test_rating_requires_its_input_and_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: list[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["stop_adjudication", "rate", "--out", "j.jsonl", *extra])
    with pytest.raises(SystemExit):
        stop_adjudication.main()


def test_rating_an_empty_case_set_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "cases.jsonl"
    empty.write_text("\n", encoding="utf-8")
    argv = ["stop_adjudication", "rate", "--out", "j.jsonl", "--input", str(empty)]
    monkeypatch.setattr("sys.argv", [*argv, "--budget-usd", "1"])
    with pytest.raises(SystemExit):
        stop_adjudication.main()


def test_rating_charges_earlier_attempts_and_reuses_their_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cases = tmp_path / "cases.jsonl"
    cases.write_text(_case().model_dump_json() + "\n", encoding="utf-8")
    prior = tmp_path / "prior.jsonl"
    prior.write_text(
        json.dumps({"event": "intent", "id": "a", "bound_usd": "0.25"})
        + "\n"
        + json.dumps({"event": "validated_call", "request_sha256": "k", "content": "{}"})
        + "\n",
        encoding="utf-8",
    )
    started: list[tuple[Panel, list[Case]]] = []

    async def run(self: Panel, chosen: list[Case]) -> None:
        started.append((self, chosen))

    monkeypatch.setattr(Panel, "run", run)
    argv = ["stop_adjudication", "rate", "--out", str(tmp_path / "j.jsonl")]
    argv += ["--input", str(cases), "--budget-usd", "1", "--prior-journal", str(prior)]
    monkeypatch.setattr("sys.argv", argv)

    stop_adjudication.main()

    [(panel, chosen)] = started
    assert [case.id for case in chosen] == ["case"]
    assert panel.spent_before == Decimal("0.25")
    assert panel.cache == {"k": ("{}", str(prior))}
