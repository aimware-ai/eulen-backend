"""The language-agnostic decision's rules (C4 close-out).

Each test holds one pre-registered rule
(`FREE_STACK_LANGUAGE_AGNOSTIC_PREREGISTRATION.md`) to the sentence that states it: what a query
must have to be scored, how a contrast is called, which configuration §6 selects and why, what a
provider must do to pass an operational gate, and how the capacity model reads a ceiling. The last
group runs the whole decision over a small campaign written to disk.
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any

import pytest

from tests.tools.v2 import event, write_lines
from tools import free_stack_data as data
from tools import free_stack_decide as decide
from tools import free_stack_lattice as lattice
from tools import free_stack_split as split
from tools.free_stack_metrics import Grades

CONFIGS = {config.name: config for config in lattice.everything()}
NO_OPERATIONS: dict[str, dict[str, float | None]] = {}


def vectors_for(**named: list[float]) -> dict[str, list[float]]:
    return dict(named)


# --------------------------------------------------------------------- the analysis set ---


class FakeEvidence:
    """Just enough of `Evidence` for `analysis_set`: the grades."""

    def __init__(self, grades: dict[tuple[str, str], int]) -> None:
        self.grades = Grades(grades)


def test_a_query_is_scored_only_if_its_pool_and_every_configurations_page_are_graded() -> None:
    grades = {
        ("q1", "a"): 3,  # complete
        ("q2", "a"): 2,
        ("q2", "b"): -1,  # its pool has an ungraded pair
        ("q3", "a"): 1,  # graded, but a page shows a work nobody graded
    }
    pages = {"C": {"q1": ["a"], "q2": ["a"], "q3": ["a", "never-graded"]}}

    kept, left_out = decide.analysis_set(FakeEvidence(grades), ["q1", "q2", "q3"], pages)

    assert kept == ["q1"]
    assert left_out == {
        "pool_has_ungraded_pair": 1,
        "a_configurations_page_has_an_ungraded_work": 1,
    }


def test_a_missing_page_leaves_the_query_out_rather_than_scoring_it_zero() -> None:
    kept, left_out = decide.analysis_set(
        FakeEvidence({("q1", "a"): 3}),
        ["q1"],
        {"C": {"q1": None}},
    )

    assert kept == []
    assert left_out == {"a_configurations_page_has_an_ungraded_work": 1}


# ------------------------------------------------------------------- the confirmatory family ---


def test_a_contrast_is_confirmed_contradicted_or_not_confirmed_by_the_holm_adjusted_test() -> None:
    queries = 40
    baseline = [0.30 + 0.002 * (i % 7) for i in range(queries)]
    vectors = {
        "A0": baseline,
        "A5": [v + 0.10 + 0.001 * (i % 5) for i, v in enumerate(baseline)],  # clearly better
        "A1": [v - 0.10 - 0.001 * (i % 5) for i, v in enumerate(baseline)],  # clearly worse
        "A2": [v + (0.004 if i % 2 else -0.004) for i, v in enumerate(baseline)],  # indistinct
        "A3": [v + 0.10 for v in baseline],
        "A4": [v + 0.10 for v in baseline],
    }
    disciplines = [f"d{i % 4}" for i in range(queries)]
    ids = [f"q{i}" for i in range(queries)]

    class Stub:
        def discipline(self, query_id: str) -> str:
            return disciplines[ids.index(query_id)]

    result = decide.confirmatory(vectors, ids, Stub())
    tests = result["tests"]

    assert tests["A5"]["verdict"] == "confirmed"
    assert tests["A1"]["verdict"] == "contradicted"
    assert tests["A2"]["verdict"] == "not confirmed"
    assert set(tests) == set(lattice.CONFIRMATORY)
    assert all(t["holm"]["adjusted"] >= t["p_value"] - 1e-9 for t in tests.values())
    assert tests["A5"]["means"]["A0"] == round(statistics.fmean(baseline), 4)


# ------------------------------------------------------------------------------ selection ---


def operations(**providers: tuple[float, float]) -> dict[str, dict[str, float | None]]:
    return {
        name: {"p90_call_ms": p90, "calls_per_query": calls}
        for name, (p90, calls) in providers.items()
    }


def test_the_fewest_sources_among_the_non_inferior_configurations_is_chosen() -> None:
    """OpenAlex alone is 0.001 below OpenAlex plus Crossref and well inside δ = 0.02, so the
    simpler configuration is the one that ships — the point of §6 step 3."""
    n = 60
    base = [0.4 + 0.004 * (i % 9) for i in range(n)]
    configs = {name: CONFIGS[name] for name in ("A1", "A2", "A3")}
    vectors = {
        "A1": base,
        "A2": [v + 0.001 for v in base],
        "A3": [v - 0.15 for v in base],  # a clearly worse, larger configuration
    }

    picked = decide.select(vectors, configs, operations(openalex=(1500, 1.3)), resamples=500)

    assert picked.best == "A2"
    assert picked.chosen == "A1"
    assert set(picked.non_inferior) == {"A1", "A2"}


def test_a_configuration_worse_than_the_best_by_the_margin_is_not_chosen_for_being_small() -> None:
    n = 60
    base = [0.5 + 0.004 * (i % 9) for i in range(n)]
    configs = {name: CONFIGS[name] for name in ("A1", "A2")}
    vectors = {"A1": [v - 0.10 for v in base], "A2": base}

    picked = decide.select(vectors, configs, NO_OPERATIONS, resamples=500)

    assert picked.chosen == "A2"


def test_equal_sizes_are_separated_by_the_slower_providers_p90_then_the_quota_burn() -> None:
    n = 40
    base = [0.4 + 0.003 * (i % 6) for i in range(n)]
    lattice_by_name = {config.name: config for config in lattice.lattice()}
    fast = lattice_by_name["L0:openalex"]
    slow = lattice_by_name["L0:crossref"]
    vectors = {fast.name: base, slow.name: list(base)}
    configs = {fast.name: fast, slow.name: slow}
    ops = operations(openalex=(3000, 1.3), crossref=(500, 1.0))

    picked = decide.select(vectors, configs, ops, resamples=500)

    assert picked.chosen == slow.name  # crossref's p90 is lower: 500 ms against 3 000 ms


def test_the_selection_is_deterministic() -> None:
    n = 30
    base = [0.4 + 0.004 * (i % 5) for i in range(n)]
    configs = {name: CONFIGS[name] for name in ("A1", "A2", "A3")}
    vectors = {"A1": base, "A2": [v + 0.002 for v in base], "A3": [v + 0.001 for v in base]}

    first = decide.select(vectors, configs, NO_OPERATIONS, resamples=300)
    second = decide.select(vectors, configs, NO_OPERATIONS, resamples=300)

    assert first == second


def test_cross_validation_scores_every_query_with_a_selection_made_without_its_discipline() -> None:
    n = 40
    ids = [f"q{i}" for i in range(n)]
    disciplines = [f"d{i % 4}" for i in range(n)]
    base = [0.4 + 0.004 * (i % 9) for i in range(n)]
    configs = {name: CONFIGS[name] for name in ("A1", "A2")}
    vectors = {"A1": base, "A2": [v + 0.05 for v in base]}

    result = decide.cross_validated(
        vectors, ids, disciplines, configs, NO_OPERATIONS, resamples=200
    )

    assert set(result["folds"]) == {"d0", "d1", "d2", "d3"}
    assert set(result["folds"].values()) == {"A2"}  # better by 0.05 in every fold
    assert result["by_query"] == vectors["A2"]  # one cross-validated score per query, in order


# ----------------------------------------------------------------------------- operations ---


def call(
    provider: str,
    query_id: str,
    *,
    first: str = "answered",
    outcome: str = "answered",
    arm: str = "after",
    call_ms: int = 100,
    chars: int = 800,
    works: int = 2,
    exchanges: int = 1,
) -> dict[str, Any]:
    found = event(query_id, provider, arm=arm, outcome=outcome, call_ms=call_ms)
    found["attempts"] = [{"outcome": first, "exchanges": [{"elapsed_ms": call_ms}] * exchanges}]
    found["works"] = [
        {
            "key": f"{query_id}-{i}",
            "canonical_id": f"{query_id}-{i}",
            "rank": i,
            "chars": chars,
            "verified": True,
        }
        for i in range(works if outcome in {"answered", "empty"} else 0)
    ]
    return found


def test_availability_is_the_first_attempts_not_the_eventual_answer() -> None:
    """A provider that answered only after refusing once is a provider a student's turn would have
    met refusing: the retry passes that completed the sweep are not the request path."""
    calls = [
        call("arxiv", "q1", first="rate_limited", outcome="answered"),
        call("arxiv", "q2", first="answered"),
        call("arxiv", "q3", first="answered"),
        call("arxiv", "q4", first="rate_limited", outcome="answered"),
    ]

    card = decide.scorecard(calls)["arxiv"]

    assert card["cells_asked"] == 4
    assert card["first_attempt_measured"]["count"] == 2
    assert card["first_attempt_measured"]["rate"] == 0.5
    assert card["first_attempt_measured"]["low"] < 0.5 < card["first_attempt_measured"]["high"]


def test_only_production_shaped_arms_describe_a_provider() -> None:
    calls = [call("openalex", "q1"), call("openalex", "q2", arm="before", first="rate_limited")]

    card = decide.scorecard(calls)["openalex"]

    assert card["cells_asked"] == 1  # the legacy arm's request shape is nothing a student makes


def test_a_provider_with_no_credential_is_not_counted_as_unavailable() -> None:
    unkeyed = call("springer", "q1", first="unavailable", outcome="unavailable")
    unkeyed["attempts"] = []

    assert "springer" not in decide.scorecard([unkeyed])


def test_latency_text_and_calls_per_query_are_read_from_the_answers() -> None:
    calls = [
        call("crossref", f"q{i}", call_ms=ms, chars=chars, exchanges=2)
        for i, (ms, chars) in enumerate([(100, 800), (200, 100), (300, 900), (1000, 50)])
    ]

    card = decide.scorecard(calls)["crossref"]

    assert card["p50_call_ms"] == 250.0
    assert card["p90_call_ms"] is not None and 300 < card["p90_call_ms"] <= 1000
    assert card["calls_per_query"] == 2.0
    assert card["citable_text_share"] == 0.5  # two of four works clear the citation floor
    assert card["works_returned"] == 8


def test_a_ceiling_money_removes_is_reported_with_its_price_and_one_it_does_not_is_a_wall() -> None:
    card = {
        "openalex": {"calls_per_query": 1.5},
        "arxiv": {"calls_per_query": 1.0},
        "springer": {"calls_per_query": 1.0},
    }

    table = decide.capacity(card)

    openalex = table["openalex"]["loads"]
    assert openalex["1000"]["sustained_participation"] == pytest.approx(0.6, abs=0.01)  # 900/1500
    assert openalex["10000"]["daily_cost_usd"] == 15.0  # 10 000 × 1.5 × $0.001
    arxiv = table["arxiv"]["loads"]
    assert arxiv["1000"]["sustained_participation"] == 1.0
    assert arxiv["100000"]["sustained_participation"] < 0.3  # one request per three seconds
    assert "daily_cost_usd" not in arxiv["1000"]
    assert table["springer"]["loads"]["1000"]["sustained_participation"] == pytest.approx(
        0.4, abs=0.01
    )  # 400 calls a day against 1 000 queries


def test_a_peak_is_read_against_the_per_second_rate_and_never_beats_the_daily_allowance() -> None:
    table = decide.capacity({"arxiv": {"calls_per_query": 1.0}})

    at_10k = table["arxiv"]["loads"]["10000"]

    assert at_10k["peak_participation"] <= at_10k["sustained_participation"]


def scorecard_row(low: float, p90: float | None, text: float | None) -> dict[str, Any]:
    return {
        "first_attempt_measured": {"low": low},
        "p90_call_ms": p90,
        "citable_text_share": text,
        "calls_per_query": 1.0,
    }


def test_a_provider_must_be_available_and_fast_to_be_eligible_and_have_capacity_to_be_sole() -> (
    None
):
    card = {
        "openalex": scorecard_row(0.99, 1500.0, 0.9),
        "pubmed": scorecard_row(0.99, 7400.0, 0.9),  # too slow
        "arxiv": scorecard_row(0.55, 400.0, 0.9),  # refuses on first attempt
        "doaj": scorecard_row(0.99, 400.0, 0.9),
    }
    capacities = {
        "openalex": {"loads": {"10000": {"sustained_participation": 0.06}}},
        "doaj": {"loads": {"10000": {"sustained_participation": 1.0}}},
    }

    verdicts = decide.gates(card, capacities)

    assert verdicts["pubmed"]["eligible"] is False
    assert verdicts["arxiv"]["eligible"] is False
    assert verdicts["openalex"]["eligible"] is True
    assert verdicts["openalex"]["sole_capable"] is False  # at 10 000 a day it is present on 6 %
    assert verdicts["openalex"]["fallback_only"] is True
    assert verdicts["doaj"]["sole_capable"] is True


def test_a_provider_whose_works_cannot_support_a_quote_is_fallback_only() -> None:
    card = {"crossref": scorecard_row(0.99, 500.0, 0.1)}
    capacities = {"crossref": {"loads": {"10000": {"sustained_participation": 1.0}}}}

    verdict = decide.gates(card, capacities)["crossref"]

    assert verdict["citable_text"] is False
    assert verdict["fallback_only"] is True
    assert verdict["eligible"] is True  # it may still ship — as a fallback, not as the plan


def test_eligibility_is_by_provider_across_both_query_languages() -> None:
    verdicts = {"openalex": {"eligible": True}, "doaj": {"eligible": False}}

    allowed = decide.eligible_sources(verdicts)

    assert allowed == {"openalex-ar", "openalex-en"}


# ----------------------------------------------------------------------------- reranked ---


class RerankEvidence:
    def __init__(self) -> None:
        self.grades = Grades({("q1", key): 1 for key in ("a", "b", "c")} | {("q2", "a"): 3})
        self.shipped = {
            "q1": {"reranked": ["a", "b"], "rerank_calls": [{"outcome": "reordered"}]},
            "q2": {"reranked": ["a"], "rerank_calls": [{"outcome": "degraded:error"}]},
        }
        self.ranked = {
            ("A1", "question", "q1"): {
                "reranked": ["c", "a"],
                "rerank_calls": [{"outcome": "reordered"}],
            },
            ("A1", "question", "q2"): {
                "reranked": ["a", "never-graded"],
                "rerank_calls": [{"outcome": "reordered"}],
            },
        }


def test_a_degraded_rerank_call_is_missing_not_a_page() -> None:
    evidence = RerankEvidence()

    assert decide.reranked_vectors(evidence, ["q1", "q2"], "A0", "question") == {"q1": ["a", "b"]}


def test_a_page_with_nothing_to_rerank_is_an_empty_page_not_a_missing_one() -> None:
    evidence = RerankEvidence()
    evidence.ranked[("A1", "question", "q1")] = {
        "reranked": [],
        "candidates": 0,
        "rerank_calls": [],
    }

    found = decide.reranked_vectors(evidence, ["q1"], "A1", "question")

    assert found == {"q1": []}


def test_a_reranked_page_with_an_ungraded_work_is_not_scored() -> None:
    evidence = RerankEvidence()

    found = decide.reranked_vectors(evidence, ["q1", "q2"], "A1", "question")

    assert found == {"q1": ["c", "a"]}


def test_nothing_is_reported_reranked_where_a_configuration_was_never_ranked() -> None:
    evidence = RerankEvidence()

    assert decide.reranked_vectors(evidence, ["q1"], "A3", "question") is None


# --------------------------------------------------------------- the whole decision ---


def campaign(root: Path, *, per_discipline: int = 10) -> None:
    """A small campaign on disk: Arabic questions across three disciplines, every provider asked,
    OpenAlex's English list strong, DOAJ's weak, and every work graded."""
    rows = [row for row in split.load(split.HELD_OUT) if row.language == "ar"]
    disciplines = sorted({row.discipline for row in rows})[:3]
    chosen = [
        row for d in disciplines for row in [r for r in rows if r.discipline == d][:per_discipline]
    ]
    events: list[dict[str, Any]] = []
    grades: list[dict[str, Any]] = []
    for row in chosen:
        query_id = row.id
        lists: dict[tuple[str, str], list[str]] = {
            ("after", "openalex"): [f"{query_id}:oa-ar:{i}" for i in range(6)],
            ("after", "doaj"): [f"{query_id}:dj-ar:{i}" for i in range(6)],
            ("after", "crossref"): [f"{query_id}:cr:{i}" for i in range(6)],
            ("after", "pubmed"): [f"{query_id}:pm:{i}" for i in range(6)],
            ("after", "springer"): [f"{query_id}:sp:{i}" for i in range(6)],
            ("after", "arxiv"): [f"{query_id}:ax:{i}" for i in range(6)],
            ("english", "openalex"): [f"{query_id}:oa-en:{i}" for i in range(6)],
            ("english", "doaj"): [f"{query_id}:dj-en:{i}" for i in range(6)],
        }
        for (arm, provider), keys in lists.items():
            found = call(provider, query_id, arm=arm, works=0)
            found["language"] = "ar"
            found["asked_language"] = "ar"
            found["extra"] = arm == "after" and provider in {"pubmed", "springer", "arxiv"}
            found["works"] = [
                {"key": key, "canonical_id": key, "rank": rank, "chars": 800, "verified": True}
                for rank, key in enumerate(keys)
            ]
            events.append(found)
            strong = provider == "openalex" and arm == "english"
            for rank, key in enumerate(keys):
                grades.append(
                    {"query_id": query_id, "key": key, "grade": 3 if strong and rank < 3 else 0}
                )
    write_lines(data.calls_path(data.Split.HELD_OUT), events)
    write_lines(data.grades_path(data.Split.HELD_OUT), grades)
    write_lines(
        data.runs_path(),
        [{"kind": "run", "run": "r", "stage": "discover", "split": "heldout", "now_year": 2026}],
    )


@pytest.fixture
def evidence_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    campaign(tmp_path / "v2")
    return tmp_path


def test_the_decision_is_assembled_from_the_evidence_and_chooses_the_strong_single_provider(
    evidence_dir: Path,
) -> None:
    document = decide.build(data.Split.HELD_OUT)

    assert document["decision"]["decided"] is True
    assert document["analysis_set"]["arabic"]["scored"] == 30
    assert document["selection"]["chosen"] in document["selection"]["non_inferior"]
    # OpenAlex asked in English is the only source that surfaces a relevant work, so the smallest
    # configuration non-inferior to the best is OpenAlex alone.
    assert document["decision"]["D2_sources"] == ["openalex-en"]
    assert document["decision"]["D1_language_agnostic_retrieval"] is True
    assert document["confirmatory"]["tests"]["A1"]["verdict"] in {"confirmed", "not confirmed"}
    assert set(document["confirmatory"]["tests"]) == set(lattice.CONFIRMATORY)
    assert document["selection"]["cross_validation"]["agreement"] > 0.0
    assert document["provenance"]["preregistration_sha256"]


def test_the_decision_document_is_byte_stable(evidence_dir: Path, tmp_path: Path) -> None:
    first = decide.write(decide.build(data.Split.HELD_OUT), tmp_path / "a.json").read_bytes()
    second = decide.write(decide.build(data.Split.HELD_OUT), tmp_path / "b.json").read_bytes()

    assert first == second
    assert json.loads(first)["_set"] == "free-stack-v2-decision"


def test_a_query_with_an_ungraded_pair_is_left_out_of_the_decision(evidence_dir: Path) -> None:
    grades = data.grades_path(data.Split.HELD_OUT)
    lines = [json.loads(line) for line in grades.read_text(encoding="utf-8").splitlines()]
    write_lines(grades, [{**lines[0], "grade": -1}, *lines[1:]])

    document = decide.build(data.Split.HELD_OUT)

    assert document["analysis_set"]["arabic"]["scored"] == 29
    assert document["analysis_set"]["arabic"]["left_out"] == {"pool_has_ungraded_pair": 1}


def test_fewer_than_two_scoreable_queries_decide_nothing_rather_than_something(
    evidence_dir: Path,
) -> None:
    grades = data.grades_path(data.Split.HELD_OUT)
    lines = [json.loads(line) for line in grades.read_text(encoding="utf-8").splitlines()]
    seen: set[str] = set()
    ungraded = []
    for line in lines:  # every query but one gets an ungraded pair
        first = line["query_id"] not in seen
        seen.add(line["query_id"])
        ungraded.append({**line, "grade": -1} if first and len(seen) > 1 else line)
    write_lines(grades, ungraded)

    document = decide.build(data.Split.HELD_OUT)

    assert document["decision"]["decided"] is False
    assert "confirmatory" not in document


def test_the_command_line_writes_the_document(
    evidence_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(decide, "OUTPUT", evidence_dir / "out" / "decision.json")

    assert decide.main(["--split", "heldout"]) == 0

    written = json.loads((evidence_dir / "out" / "decision.json").read_text(encoding="utf-8"))
    assert written["decision"]["decided"] is True


def test_no_decision_is_made_when_no_configuration_passes_the_operational_gates(
    evidence_dir: Path,
) -> None:
    """Every provider refusing on its first attempt leaves nothing eligible, and the document says
    so, rather than choosing among providers the gates have removed."""
    calls = data.calls_path(data.Split.HELD_OUT)
    lines = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
    for line in lines:
        line["attempts"][0]["outcome"] = "rate_limited"
    write_lines(calls, lines)

    document = decide.build(data.Split.HELD_OUT)

    assert document["decision"]["decided"] is False
    assert "gates" in document["decision"]["reason"]


def test_the_v1_replication_says_why_it_cannot_be_measured() -> None:
    """The tuning campaign never asked OpenAlex in English: its translated arm reused OpenAlex's
    Arabic list, so there is nothing to compare and the report must not print a zero difference."""
    result = decide.replication_v1()

    assert result["measured"] is False
    assert "never asked" in result["reason"]
    assert result["queries"] >= 2
