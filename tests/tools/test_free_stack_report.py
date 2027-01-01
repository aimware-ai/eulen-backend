"""The v2 report reads the pre-registered family correctly (C4).

The corpus here is built to have known answers, in the tests only: providers whose works are graded
so that the production plan is better than the alternatives in some places and worse in one, so each
verdict the report can give — confirmed, not confirmed, contradicted — is reached by the data that
should reach it, and the arithmetic (signs, Holm, coverage, what counts as missing) is checked
against a case whose outcome is known.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.tools.v2 import signals
from tools import free_stack_data as data
from tools import free_stack_report as report
from tools.free_stack_data import Replay, Split
from tools.free_stack_metrics import WEIGHTS

STAMP = datetime(2026, 9, 30, 12, 0, tzinfo=UTC)
YEAR = 2026

PLANNED = {
    "en": ("openalex", "doaj", "crossref", "arxiv", "springer"),
    "ar": ("openalex", "doaj", "crossref"),
}
EXTRAS = {"en": ("pubmed",), "ar": ("pubmed", "springer", "arxiv")}

# How many of each provider's twelve works are relevant, per language: the production plan's
# providers are good, the extras and the legacy list are not.
RELEVANT = {
    "openalex": 4,
    "doaj": 2,
    "crossref": 5,
    "arxiv": 1,
    "springer": 3,
    "pubmed": 0,
}


def ids(language: str, count: int) -> list[str]:
    return [f"ho-{language}-{n:03d}" for n in range(1, count + 1)]


class Built:
    """A corpus written to disk, and what was put in it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.grades: dict[tuple[str, str], int] = {}
        self.events: list[dict[str, Any]] = []
        self.ranked: list[dict[str, Any]] = []
        self.router: list[dict[str, Any]] = []


def works_for(query_id: str, provider: str, n: int = 12) -> list[str]:
    return [f"{query_id}:{provider}:{j}" for j in range(n)]


def call(
    query_id: str,
    language: str,
    arm: str,
    provider: str,
    keys: Iterable[str],
    *,
    outcome: str = "answered",
    extra: bool = False,
    call_ms: int = 100,
    with_signals: bool = False,
) -> dict[str, Any]:
    refs = []
    for rank, key in enumerate(keys):
        sig = (
            signals(
                f"10.1/{key.replace(':', '-')}",
                citations=(sum(map(ord, provider)) % 50) * 3 + rank,
                year=YEAR - rank,
            )
            if with_signals
            else None
        )
        refs.append(
            data.WorkRef(
                key=key, canonical_id=f"doi:{key}", rank=rank, chars=800, verified=True, signals=sig
            ).as_dict()
        )
    return {
        "kind": "call",
        "schema": data.SCHEMA,
        "run": "run-1",
        "split": "heldout",
        "arm": arm,
        "query_id": query_id,
        "language": language,
        "asked_language": language,
        "provider": provider,
        "extra": extra,
        "outcome": outcome,
        "wait_ms": 5,
        "call_ms": call_ms,
        "started_at": STAMP.isoformat(),
        "note": None,
        "policy": None,
        "attempts": [
            {
                "outcome": outcome,
                "exchanges": [{"host": "h", "path": "/p", "status": 200, "elapsed_ms": call_ms}],
            }
        ],
        "works": refs,
    }


def build(
    root: Path,
    *,
    per_language: int = 24,
    refuse_arxiv: bool = False,
    reranker: bool = True,
    router: bool = True,
    with_signals: bool = False,
) -> Built:
    built = Built(root)
    for language in ("en", "ar"):
        for i, query_id in enumerate(ids(language, per_language)):
            relevant_shift = i % 3  # variation between queries, so no interval is degenerate
            for provider in (*PLANNED[language], *EXTRAS[language]):
                extra = provider in EXTRAS[language]
                keys = works_for(query_id, provider)
                # Providers outside the plan are, in this world, no good: they add works nobody
                # would want. The plan's own providers are good to differing degrees per query.
                strong = 0 if extra else RELEVANT[provider] + relevant_shift
                for j, key in enumerate(keys):
                    built.grades[(query_id, key)] = 3 if j < strong else 0
                refused = refuse_arxiv and provider == "arxiv"
                built.events.append(
                    call(
                        query_id,
                        language,
                        "after",
                        provider,
                        [] if refused else keys,
                        outcome="rate_limited" if refused else "answered",
                        extra=extra,
                        call_ms=80 + 7 * i,
                        with_signals=with_signals,
                    )
                )
            # The legacy arm: every provider's list, every work ungood except the first two.
            for provider in data.PROVIDERS:
                keys = [f"{query_id}:before:{provider}:{j}" for j in range(10)]
                for j, key in enumerate(keys):
                    built.grades[(query_id, key)] = 3 if (provider == "openalex" and j < 1) else 0
                built.events.append(call(query_id, language, "before", provider, keys))

            production = Replay(
                {
                    e["provider"]: data.Cell.from_event(e)
                    for e in built.events
                    if e["query_id"] == query_id and e["arm"] == "after" and not e["extra"]
                },
                language=language,
                now_year=YEAR,
            ).order(PLANNED[language], WEIGHTS)
            baseline = [item.key for item in production][:40]
            # English: the reranker puts the relevant works first. Arabic: it buries them.

            def by_grade(key: str, q: str = query_id) -> int:
                return built.grades[(q, key)]

            ordered = sorted(baseline, key=by_grade, reverse=language == "en")
            built.ranked.append(
                {
                    "kind": "ranked",
                    "query_id": query_id,
                    "language": language,
                    "baseline": baseline,
                    "reranked": ordered,
                    "candidates_without_text": 0,
                    "rerank_calls": [
                        {
                            "candidates": 40,
                            "latency_ms": 60 + i,
                            "outcome": "reordered",
                            "input_tokens": 9000 + i,
                        }
                    ],
                }
            )
            built.router.append(
                {
                    "kind": "decision",
                    "query_id": query_id,
                    "language": language,
                    "decision": {
                        "needs_retrieval": i % 6 != 5,
                        "sources": ["web_search"] if i % 6 == 4 else [],
                        "detected_language": language,
                        "scope_hint": "topic" if i % 2 else None,
                        "retrieval_terms": ["alpha", "beta"],
                        "retrieval_phrases": ["alpha beta"],
                    },
                    "degraded": False,
                    "latency_ms": 900 + i,
                    "usage": [
                        {
                            "purpose": "router",
                            "input_tokens": 1500,
                            "cached_input_tokens": 1200,
                            "output_tokens": 40,
                        }
                    ],
                }
            )
    write(built, reranker=reranker, router=router)
    return built


def write(built: Built, *, reranker: bool = True, router: bool = True) -> None:
    def lines(path: Path, rows: Iterable[dict[str, Any]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    lines(data.calls_path(Split.HELD_OUT), built.events)
    lines(
        data.grades_path(Split.HELD_OUT),
        [{"query_id": q, "key": k, "grade": g} for (q, k), g in built.grades.items()],
    )
    lines(
        data.runs_path(),
        [
            {
                "kind": "run",
                "run": "run-1",
                "stage": "discover",
                "split": "heldout",
                "started_at": STAMP.isoformat(),
                "now_year": YEAR,
                "network": "test-network",
                "git": {"commit": "abc123", "branch": "b", "dirty": False},
                "retrieval_code_sha256": "f" * 64,
            }
        ],
    )
    if reranker:
        lines(data.ranked_path(Split.HELD_OUT), built.ranked)
    if router:
        lines(data.router_path(Split.HELD_OUT), built.router)


@pytest.fixture
def built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Built:
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    monkeypatch.setattr(report, "OUTPUT_DIRECTORY", tmp_path / "out")
    return build(tmp_path / "v2")


def document() -> dict[str, Any]:
    return report.build(Split.HELD_OUT)


# ---------------------------------------------------------------- the confirmatory ---


def test_each_verdict_is_reached_by_the_data_that_should_reach_it(built: Built) -> None:
    tests = document()["confirmatory"]["tests"]

    decisions = {tid: entry["decision"] for tid, entry in tests.items()}

    assert decisions == {
        "T1": "confirmed",
        "T2": "confirmed",
        "T3": "confirmed",
        "T4": "confirmed",
        "T5": "confirmed",
        "T6": "contradicted",  # the Arabic reranker was built to bury the relevant works
        "T7": "confirmed",
    }


def test_every_test_carries_its_interval_its_sample_and_what_it_could_have_seen(
    built: Built,
) -> None:
    entry = document()["confirmatory"]["tests"]["T3"]
    primary = entry["metrics"]["ndcg"]

    assert entry["n"] == 24
    assert primary["low"] <= primary["difference"] <= primary["high"]
    assert primary["low"] > 0 and primary["separated"]
    assert primary["minimum_detectable"] > 0
    assert entry["clustered"]["n"] == 24
    assert set(entry["metrics"]) == {"ndcg", "ndcg_self", "p10", "p10_returned"}
    assert entry["holm"]["adjusted"] >= primary["p_value"]
    assert entry["holm"]["rejected"] is True
    assert entry["contrast"] == "production - openalex_only"


def test_the_holm_adjustment_is_applied_to_the_whole_family(built: Built) -> None:
    tests = document()["confirmatory"]["tests"]
    raw = {tid: e["metrics"]["ndcg"]["p_value"] for tid, e in tests.items()}
    adjusted = {tid: e["holm"]["adjusted"] for tid, e in tests.items()}

    smallest = min(raw, key=lambda tid: raw[tid])

    assert adjusted[smallest] == pytest.approx(min(1.0, raw[smallest] * len(tests)), abs=1e-4)
    assert all(adjusted[tid] >= raw[tid] - 1e-9 for tid in tests)


def test_the_english_plan_is_reported_against_the_non_inferiority_margin(built: Built) -> None:
    t2 = document()["confirmatory"]["tests"]["T2"]

    non_inferior = t2["non_inferior"]
    assert non_inferior["margin"] == report.NON_INFERIORITY_MARGIN
    assert non_inferior["holds"] is True
    assert non_inferior["could_be_established"] is True


def test_a_null_is_not_confirmed_and_is_not_read_as_equality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every work relevant, so no arm can be better than another: nothing to find. The report must
    decline to confirm, and must not call the arms equal."""
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    flat = build(tmp_path / "v2", per_language=12, reranker=False)
    flat.grades = dict.fromkeys(flat.grades, 3)
    write(flat, reranker=False)

    tests = document()["confirmatory"]["tests"]

    for tid in ("T1", "T2", "T3", "T4", "T5"):
        assert tests[tid]["decision"] == "not confirmed", tid
        assert tests[tid]["metrics"]["ndcg"]["separated"] is False
        assert tests[tid]["holm"]["rejected"] is False
    assert tests["T6"]["decision"] == tests["T7"]["decision"] == "not measured"


def test_a_reranker_that_was_not_run_is_not_measured_rather_than_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    build(tmp_path / "v2", per_language=12, reranker=False)

    result = document()

    assert result["confirmatory"]["tests"]["T6"]["decision"] == "not measured"
    assert result["reranker"] == {"measured": False}
    # The five that could be run are still a family of five.
    assert all(
        result["confirmatory"]["tests"][tid]["holm"]["adjusted"] <= 1.0
        for tid in ("T1", "T2", "T3", "T4", "T5")
    )


def test_a_reranker_whose_calls_degraded_is_not_measured_and_is_not_a_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused route returns the order it was given, so its reranked page equals the baseline
    page by construction. That is a failed call, not the finding "the reranker changes nothing"."""
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    made = build(tmp_path / "v2", per_language=12)
    for row in made.ranked:
        row["reranked"] = list(row["baseline"])
        row["rerank_calls"] = [
            {"candidates": 40, "latency_ms": 900, "outcome": "degraded:error", "input_tokens": None}
        ]
    write(made)

    result = document()

    assert result["confirmatory"]["tests"]["T6"]["decision"] == "not measured"
    assert result["confirmatory"]["tests"]["T7"]["decision"] == "not measured"
    assert result["reranker"]["measured"] is False
    assert result["reranker"]["en"]["outcomes"] == {"degraded:error": 12}
    assert result["reranker"]["en"]["queries_reranked"] == 0
    # What the failed calls still prove is unaffected: the recorded baseline is production's order.
    assert result["reranker"]["en"]["replay_matches_recorded_baseline"] == {"queries": 12, "of": 12}


def test_a_query_with_an_ungraded_pair_is_left_out_of_every_score_and_the_report_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its ideal ranking is unknown, so any nDCG for it is a guess. It stays in the coverage and
    latency the sweep measured — those never depended on a grade."""
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    made = build(tmp_path / "v2", per_language=12)
    left_out = ids("en", 12)[:3]
    for (query_id, key), _ in list(made.grades.items()):
        if query_id in left_out:
            made.grades[(query_id, key)] = -1
    write(made)

    result = document()
    english = result["analysis_set"]["languages"]["en"]

    assert result["queries"]["en"] == 9
    assert english["queries_discovered"] == 12
    assert english["queries_scored"] == 9
    assert english["queries_left_out_for_ungraded_pairs"] == 3
    assert english["pairs_ungraded"] > 0
    assert result["arms"]["production"]["en"]["n"] == 9
    assert result["confirmatory"]["tests"]["T2"]["n"] == 9
    # The sweep's own measurements still cover all twelve.
    assert sum(result["coverage"]["en"]["after"]["openalex"]["outcomes"].values()) == 12
    assert result["contribution"]["en"]["openalex"]["queries_measured"] == 12
    assert result["contribution"]["en"]["openalex"]["queries_scored"] == 9


def test_the_english_non_inferiority_reading_says_whether_the_sample_could_have_shown_it(
    built: Built,
) -> None:
    non_inferior = document()["confirmatory"]["tests"]["T2"]["non_inferior"]

    assert non_inferior["interval_half_width"] >= 0
    assert non_inferior["could_be_established"] is (
        non_inferior["interval_half_width"] < non_inferior["margin"]
    )


def test_a_production_contrast_is_repeated_on_the_page_the_ranking_stage_recorded(
    built: Built,
) -> None:
    tests = document()["confirmatory"]["tests"]

    # The fixture's recorded baseline is the replay, so the two readings agree exactly.
    for tid in ("T1", "T2", "T3", "T4", "T5"):
        assert tests[tid]["production_as_recorded"]["n"] == tests[tid]["n"]
        assert (
            tests[tid]["production_as_recorded"]["metrics"]["ndcg"]["difference"]
            == tests[tid]["metrics"]["ndcg"]["difference"]
        )
    assert "production_as_recorded" not in tests["T6"]


def write_the_tuning_splits_router_run() -> None:
    """The only run that split has: no provider sweep was made on it."""
    ran = header("router-run", "f" * 64) | {"stage": "router", "split": "tuning"}
    data.runs_path().write_text(json.dumps(ran) + "\n", encoding="utf-8")


def test_the_tuning_split_has_no_confirmatory_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Those queries chose the decisions, so nothing computed on them confirms one."""
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    data.calls_path(Split.TUNING).parent.mkdir(parents=True)
    data.calls_path(Split.TUNING).write_text("", encoding="utf-8")
    write_the_tuning_splits_router_run()

    result = report.build(Split.TUNING)

    assert "confirmatory" not in result
    assert "Exploratory" in result["_what"]
    assert "No provider sweep" in result["_what"]


# ---------------------------------------------------------------------- estimation ---


def test_a_planned_providers_contribution_is_the_page_with_it_against_the_page_without(
    built: Built,
) -> None:
    contribution = document()["contribution"]["en"]["crossref"]

    assert contribution["role"] == "planned"
    assert contribution["queries_asked"] == contribution["queries_measured"] == 24
    assert contribution["estimable"] is True
    assert contribution["metrics"]["ndcg"]["difference"] > 0  # positive means it helps
    assert contribution["queries_where_the_page_changes"] > 0
    assert contribution["relevant_works_only_with_it"] > 0


def test_an_extra_providers_contribution_is_signed_so_that_positive_still_means_it_helps(
    built: Built,
) -> None:
    """PubMed adds only irrelevant works: the page with it is worse, so the number is negative."""
    pubmed = document()["contribution"]["en"]["pubmed"]

    assert pubmed["role"] == "extra"
    assert pubmed["metrics"]["ndcg"]["difference"] < 0
    assert pubmed["metrics"]["ndcg"]["separated"]


def test_a_provider_that_was_never_asked_has_no_contribution_rather_than_a_zero(
    built: Built,
) -> None:
    assert document()["contribution"]["ar"]["springer"]["role"] == "extra"
    assert document()["contribution"]["en"]["pubmed"]["queries_asked"] == 24


def test_a_provider_the_sweep_could_not_reach_is_missing_not_zero_and_not_estimable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    build(tmp_path / "v2", per_language=12, refuse_arxiv=True)

    result = document()
    arxiv = result["contribution"]["en"]["arxiv"]

    assert arxiv["queries_asked"] == 12
    assert arxiv["queries_measured"] == 0
    assert arxiv["estimable"] is False
    assert "metrics" not in arxiv  # nothing to compare: the provider never answered
    assert result["coverage"]["en"]["after"]["arxiv"]["outcomes"] == {"rate_limited": 12}
    assert result["coverage"]["en"]["after"]["arxiv"]["measured"]["count"] == 0
    # The page a refused provider leaves is the page production would have produced.
    assert result["arms"]["production"]["en"]["n"] == 12


def test_coverage_counts_a_provider_that_was_not_asked_for_lack_of_a_key_apart_from_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    made = build(tmp_path / "v2", per_language=12)
    for event in made.events:
        if event["provider"] == "springer" and event["arm"] == "before":
            event["outcome"], event["works"] = "unavailable", []
    write(made)

    springer = document()["coverage"]["en"]["before"]["springer"]

    assert springer["outcomes"] == {"unavailable": 12}
    assert springer["asked"] == 0  # never asked, so no rate to report
    assert "measured" not in springer


def test_cells_read_as_an_answer_are_counted_so_the_reading_is_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Springer no-match logged as a failure is read as the empty answer it was; the coverage
    section says how many cells were read that way rather than doing it silently."""
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    made = build(tmp_path / "v2", per_language=12)
    for event in made.events:
        if event["provider"] == "springer" and event["arm"] == "before":
            event["outcome"], event["works"] = "failed", []
            event["attempts"] = [{"outcome": "failed", "status": 404, "exchanges": []}]
    write(made)

    coverage = document()["coverage"]["en"]

    assert coverage["before"]["springer"]["outcomes"] == {"empty": 12}
    assert coverage["before"]["springer"]["cells_read_as_an_answer"] == 12
    assert "cells_read_as_an_answer" not in coverage["after"]["springer"]


# ------------------------------------------------------------------- observability ---


def test_latency_is_reported_per_provider_with_intervals(built: Built) -> None:
    latency = document()["latency"]

    assert set(latency) == set(data.PROVIDERS)
    openalex = latency["openalex"]
    block = openalex["by_outcome"]["answered"]
    assert block["n"] > 40
    assert block["p50"]["low"] <= block["p50"]["value"] <= block["p50"]["high"]
    assert openalex["wait_ms"]["mean"] == 5
    assert openalex["http_exchange_ms"]["n"] == block["n"]


def test_credibility_signals_reorder_ties_and_the_report_says_by_how_much(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    build(tmp_path / "v2", per_language=12, with_signals=True)

    credibility = document()["credibility"]["en"]

    assert credibility["exact_tie_groups"] > 0
    assert credibility["queries_where_signals_change_the_page"] > 0
    envelope = credibility["nDCG@10_tie_envelope"]
    assert envelope["worst"] <= envelope["production"] <= envelope["best"]
    assert credibility["signals"]["openalex"]["with_signals"] > 0
    assert credibility["signals"]["openalex"]["citation_count"] > 0


def test_the_router_section_reports_yield_cost_and_fallbacks(built: Built) -> None:
    router = document()["router"]["ar"]

    assert router["queries"] == 24
    assert router["degraded"] == 0
    assert router["detected_language_matches"] == {"count": 24, "of": 24}
    assert router["terms_per_query"] == 2 and router["phrases_per_query"] == 1
    assert router["queries_with_latin_only_terms"] == 24
    assert router["with_scope_hint"] == 12
    # Four in every six 'need retrieval and name no narrower source' or name the academic rung; one
    # is routed to the web alone and one declines retrieval: the academic rung is reachable for the
    # first group only.
    assert router["needs_retrieval_false"] == 4
    assert router["academic_rung_reachable"] == 16
    assert router["tokens_per_call"] == {"input": 1500, "cached_input": 1200, "output": 40}
    assert router["calls_per_query"] == 1
    assert router["latency_ms"]["p50"]["value"] > 0


def test_the_reranker_section_reports_quality_outcomes_and_latency(built: Built) -> None:
    section = document()["reranker"]

    assert section["measured"] is True
    english = section["en"]
    assert english["reranked_minus_baseline"]["metrics"]["ndcg"]["difference"] > 0
    assert section["ar"]["reranked_minus_baseline"]["metrics"]["ndcg"]["difference"] < 0
    assert english["outcomes"] == {"reordered": 24}
    assert english["input_tokens_mean"] > 9000
    assert english["latency_ms"]["p90"]["value"] >= english["latency_ms"]["p50"]["value"]
    assert english["replay_matches_recorded_baseline"] == {"queries": 24, "of": 24}


def test_the_provenance_pins_the_inputs_and_flags_a_campaign_whose_code_changed(
    built: Built,
) -> None:
    provenance = document()["provenance"]

    assert len(provenance["queries_sha256"]) == 64
    assert set(provenance["inputs"]) >= {"calls", "grades", "router", "ranked"}
    assert provenance["inputs"]["calls"]["lines"] == len(built.events)
    assert provenance["retrieval_code_consistent"] is True
    assert provenance["now_year"] == YEAR
    assert provenance["runs"][0]["network"] == "test-network"


def header(run: str, digest: str) -> dict[str, Any]:
    return {
        "kind": "run",
        "run": run,
        "stage": "discover",
        "split": "heldout",
        "started_at": STAMP.isoformat(),
        "now_year": YEAR,
        "network": "test-network",
        "git": {"commit": "abc123", "branch": "b", "dirty": False},
        "retrieval_code_sha256": digest,
    }


def test_a_discover_run_that_wrote_no_call_is_not_part_of_the_code_the_report_describes(
    built: Built,
) -> None:
    """An attempt stopped before it produced anything leaves its header in the append-only log; it
    pinned code that no evidence in the calls file came from."""
    with data.runs_path().open("a", encoding="utf-8") as handle:
        print(json.dumps(header("aborted-run", "0" * 64)), file=handle)

    provenance = document()["provenance"]

    assert provenance["retrieval_code_consistent"] is True
    assert provenance["retrieval_code_sha256"] == ["f" * 64]


def test_two_runs_that_wrote_calls_under_different_code_are_flagged(built: Built) -> None:
    with data.runs_path().open("a", encoding="utf-8") as handle:
        print(json.dumps(header("run-2", "1" * 64)), file=handle)
    made = list(data.load_events(data.calls_path(Split.HELD_OUT)))
    made[0]["run"] = "run-2"
    with data.calls_path(Split.HELD_OUT).open("w", encoding="utf-8") as handle:
        for event in made:
            print(json.dumps(event), file=handle)

    assert document()["provenance"]["retrieval_code_consistent"] is False


# --------------------------------------------------------------------- the artifact ---


def test_the_report_is_deterministic_bytes(built: Built) -> None:
    first = report.write(Split.HELD_OUT).read_bytes()
    second = report.write(Split.HELD_OUT).read_bytes()

    assert first == second
    assert json.loads(first)["_at"] == STAMP.isoformat()


def test_a_split_with_no_recorded_run_has_no_year_and_is_refused(built: Built) -> None:
    """Nothing says when its evidence was read, and the clock is not an answer."""
    data.runs_path().unlink()

    with pytest.raises(ValueError, match="no recorded run of the heldout split"):
        report.write(Split.HELD_OUT)


def test_the_year_is_the_discoverys_and_another_runs_only_without_one() -> None:
    router = {"stage": "router", "now_year": 2026}
    grade = {"stage": "grade", "now_year": 2027}

    assert data.evidence_year(Split.TUNING, [router]) == 2026
    assert (
        data.evidence_year(Split.TUNING, [{"stage": "discover", "now_year": 2026}, grade]) == 2026
    )


def test_an_ungraded_work_on_a_page_stops_the_report_rather_than_scoring_it_zero(
    built: Built, capsys: pytest.CaptureFixture[str]
) -> None:
    victim = next(iter(built.grades))
    built.grades.pop(victim)
    write(built)

    assert report.main(["--split", "heldout"]) == 1
    assert "the pool missed a work" in capsys.readouterr().out


def test_the_command_line_writes_the_report(built: Built) -> None:
    assert report.main(["--split", "heldout"]) == 0
    assert report.output_path(Split.HELD_OUT).exists()


def test_the_arm_summaries_cover_every_arm_the_report_names(built: Built) -> None:
    arms = document()["arms"]

    assert set(arms) == set(report.ARM_NAMES)
    assert arms["production"]["en"]["ndcg"]["low"] <= arms["production"]["en"]["ndcg"]["mean"]
    assert arms["before"]["ar"]["n"] == 24
    assert (
        "ar" not in arms["production_plus_pubmed"] or arms["production_plus_pubmed"]["ar"]["n"] > 0
    )


def test_the_shipping_router_is_compared_with_the_ad_hoc_prompt_question_for_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tuning campaign's translated arm rested on the ad hoc prompt's terms. The comparison says
    how far the shipping router's own terms are from them: 3 of 7 shared words on one question, and
    two empty answers on the other, which agree."""
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    monkeypatch.setattr(report, "AD_HOC_TERMS", tmp_path / "terms.json")
    (tmp_path / "terms.json").write_text(
        json.dumps(
            {
                "items": [
                    {
                        "query_id": "ar-01",
                        "terms": ["type 1 diabetes", "insulin"],
                        "phrases": ["pancreatic beta cells"],
                    },
                    {"query_id": "ar-02", "terms": [], "phrases": []},
                    {"query_id": "ar-03", "terms": ["x"], "phrases": []},
                ]
            }
        ),
        encoding="utf-8",
    )

    def decided(query_id: str, terms: list[str]) -> dict[str, Any]:
        return {
            "kind": "decision",
            "query_id": query_id,
            "language": "ar",
            "decision": {
                "needs_retrieval": True,
                "detected_language": None,
                "scope_hint": None,
                "retrieval_terms": terms,
                "retrieval_phrases": [],
            },
            "degraded": False,
            "latency_ms": 1000,
            "usage": [],
        }

    path = data.router_path(Split.TUNING)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(
            json.dumps(e) + "\n"
            for e in (decided("ar-01", ["type 1 diabetes"]), decided("ar-02", []))
        ),
        encoding="utf-8",
    )
    write_the_tuning_splits_router_run()

    comparison = report.router(report.Corpus(Split.TUNING))["compared_with_the_ad_hoc_prompt"]

    assert comparison["queries"] == 2  # ar-03 has no shipping decision, so it is not compared
    assert comparison["mean_token_overlap"]["mean"] == pytest.approx((3 / 7 + 1) / 2, abs=1e-4)
    assert comparison["both_produced_terms_or_both_did_not"] == 2


def test_the_held_out_split_has_no_ad_hoc_comparison(built: Built) -> None:
    assert "compared_with_the_ad_hoc_prompt" not in document()["router"]
