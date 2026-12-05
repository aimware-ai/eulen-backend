"""The v2 evidence's event log and the offline replay of production's order (C4).

The replay is exercised against the production functions it calls — `fuse` and `adjustment` — on
cases whose right answer is derivable by hand, one behaviour per test. Its equality with the real
`candidate_ranking.rank` against Postgres is `test_free_stack_replay.py`'s.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eulen.knowledge.external.credibility import (
    CITATION_BOOST_CEILING,
    DOAJ_BOOST,
    RECENCY_BOOST_CEILING,
    adjustment,
)
from eulen.knowledge.external.fusion import RRF_K
from tests.tools.v2 import cell, event, grade_lines, record, signals, work, write_lines
from tools import free_stack_data as data
from tools.free_stack_data import Replay, Split
from tools.free_stack_trace import Outcome

WEIGHTS = dict.fromkeys(data.PROVIDERS, 1.0)
YEAR = 2026


def keys(order: tuple[data.Ranked, ...]) -> list[str]:
    return [item.key for item in order]


# ------------------------------------------------------------------- the event log ---


def test_a_measurement_replaces_a_refusal_however_late_the_refusal_was_written(
    tmp_path: Path,
) -> None:
    """The log is only ever appended to: a provider refused on Tuesday and answered on Wednesday
    has both events, and the cell is the measurement."""
    path = tmp_path / "calls.jsonl"
    write_lines(
        path,
        [
            event("q1", "arxiv", outcome="rate_limited"),
            event("q1", "arxiv", outcome="answered", keys=["a", "b"], run="run-2"),
            event("q1", "arxiv", outcome="rate_limited", run="run-3"),
        ],
    )

    resolved = data.load_calls(path)["q1"].cells("after")["arxiv"]

    assert resolved.outcome is Outcome.ANSWERED
    assert [w.key for w in resolved.works] == ["a", "b"]


def test_between_two_refusals_the_later_wins(tmp_path: Path) -> None:
    path = tmp_path / "calls.jsonl"
    first, later = (
        event("q1", "arxiv", outcome="rate_limited"),
        event("q1", "arxiv", outcome="unmeasured", run="run-2"),
    )
    write_lines(path, [first, later])

    assert data.load_calls(path)["q1"].cells("after")["arxiv"].outcome is Outcome.UNMEASURED


def test_arms_and_languages_are_kept_apart(tmp_path: Path) -> None:
    path = tmp_path / "calls.jsonl"
    write_lines(
        path,
        [
            event("q1", "crossref", arm="after", keys=["a"]),
            event("q1", "crossref", arm="before", keys=["b"]),
            event("q2", "doaj", keys=["c"], language="ar"),
        ],
    )

    loaded = data.load_calls(path)

    assert [w.key for w in loaded["q1"].cells("after")["crossref"].works] == ["a"]
    assert [w.key for w in loaded["q1"].cells("before")["crossref"].works] == ["b"]
    assert loaded["q2"].language == "ar"
    assert loaded["q1"].cells("nonexistent") == {}


def test_run_headers_and_a_missing_file_are_not_calls(tmp_path: Path) -> None:
    path = tmp_path / "calls.jsonl"
    write_lines(path, [{"kind": "run", "run": "run-1"}, event("q1", "crossref", keys=["a"])])

    assert set(data.load_calls(path)) == {"q1"}
    assert data.load_calls(tmp_path / "absent.jsonl") == {}
    assert list(data.load_events(tmp_path / "absent.jsonl")) == []


def test_a_grade_written_later_replaces_an_ungraded_mark(tmp_path: Path) -> None:
    """`-1` is a pair the grader could not grade; a later line for the pair is the regrade."""
    path = tmp_path / "grades.jsonl"
    write_lines(path, [*grade_lines("q1", {"a": -1, "b": 2}), *grade_lines("q1", {"a": 3})])

    assert data.load_grades(path) == {("q1", "a"): 3, ("q1", "b"): 2}


def test_signals_survive_a_round_trip_through_json() -> None:
    original = signals("10.1/x", citations=12, year=2021, in_doaj=True, retracted=False)

    restored = data.Signals.from_dict(original.as_dict())

    assert restored == original
    assert original.credibility().key == "doi:10.1/x"
    assert data.Signals.of(None) is None
    assert data.Signals.from_dict(None) is None


def test_a_work_survives_a_round_trip_through_json() -> None:
    original = work(
        "k", 3, canonical="doi:10.1/k", chars=900, verified=False, sig=signals("10.1/k")
    )

    assert data.WorkRef.from_dict(original.as_dict()) == original


def test_a_works_language_is_recorded_when_known_and_absent_from_older_evidence() -> None:
    import dataclasses

    known = dataclasses.replace(work("k", 0), language="en")

    assert data.WorkRef.from_dict(known.as_dict()) == known
    assert known.as_dict()["language"] == "en"
    # Evidence recorded before C4 has no such field, and must still load.
    assert "language" not in work("k", 0).as_dict()
    assert data.WorkRef.from_dict(work("k", 0).as_dict()).language is None


def springer_event(*statuses: int | None, outcome: str = "failed") -> dict[str, object]:
    found = event("q1", "springer", outcome=outcome)
    found["attempts"] = [
        {"outcome": outcome, "status": status, "exchanges": []} for status in statuses
    ]
    return found


def test_a_no_match_status_recorded_as_a_failure_is_read_as_the_answer_it_was(
    tmp_path: Path,
) -> None:
    """The tuning campaign's before arm reads only the HTTP status of code it does not own, and that
    code returns an empty list for any non-200. Springer says "nothing matched" with a 404, so its
    legacy calls were logged `failed` when they had answered. The log is not edited; the meaning
    is restored where the log is read, and the cell says it was."""
    path = tmp_path / "calls.jsonl"
    write_lines(path, [springer_event(404)])

    cell = data.load_calls(path)["q1"].cells("after")["springer"]

    assert cell.outcome is Outcome.EMPTY
    assert cell.measured and cell.reinterpreted
    assert json.loads(path.read_text(encoding="utf-8"))["outcome"] == "failed"  # untouched


@pytest.mark.parametrize(
    ("statuses", "outcome"),
    [
        ((500,), "failed"),  # a real failure is still a failure
        ((404, 500), "failed"),  # a mixed history is not an answer
        ((), "failed"),  # nothing recorded, nothing to reinterpret
        ((404,), "answered"),  # already an answer: nothing to do
    ],
)
def test_only_a_uniformly_no_match_history_is_reinterpreted(
    tmp_path: Path, statuses: tuple[int, ...], outcome: str
) -> None:
    path = tmp_path / "calls.jsonl"
    write_lines(path, [springer_event(*statuses, outcome=outcome)])

    cell = data.load_calls(path)["q1"].cells("after")["springer"]

    assert cell.outcome is Outcome(outcome)
    assert not cell.reinterpreted


def test_another_provider_answering_404_is_still_a_failure(tmp_path: Path) -> None:
    """The rule is Springer's alone: for anyone else a 404 is a request that went wrong."""
    path = tmp_path / "calls.jsonl"
    found = springer_event(404)
    found["provider"] = "crossref"
    write_lines(path, [found])

    assert data.load_calls(path)["q1"].cells("after")["crossref"].outcome is Outcome.FAILED


def test_paths_follow_the_split() -> None:
    assert data.calls_path(Split.HELD_OUT).name == "calls-heldout.jsonl"
    assert data.grades_path(Split.TUNING).name == "grades-tuning.jsonl"
    assert data.works_path(Split.HELD_OUT).name == "works-heldout.jsonl.gz"
    assert data.texts_path(Split.HELD_OUT).parent == data.SCRATCH


# ----------------------------------------------------------------------- the replay ---


def test_fusion_orders_by_reciprocal_rank_and_a_corroborated_work_outscores_a_lone_one() -> None:
    cells = {
        "openalex": cell("openalex", ["a", "shared", "c"]),
        "crossref": cell("crossref", ["shared", "d"]),
    }

    order = Replay(cells, language="en", now_year=YEAR).order(["openalex", "crossref"], WEIGHTS)

    assert keys(order)[0] == "shared"
    assert order[0].score == pytest.approx(1 / (RRF_K + 1) + 1 / (RRF_K + 0))
    assert set(keys(order)) == {"a", "shared", "c", "d"}


def test_a_provider_that_was_not_a_measurement_contributes_nothing() -> None:
    """Exactly what production does with a refused provider."""
    cells = {
        "openalex": cell("openalex", ["a"]),
        "arxiv": cell("arxiv", [], outcome=Outcome.RATE_LIMITED, call_ms=None),
    }

    order = Replay(cells, language="en", now_year=YEAR).order(["openalex", "arxiv"], WEIGHTS)

    assert keys(order) == ["a"]


def test_no_measured_provider_is_an_empty_page_not_an_error() -> None:
    cells = {"arxiv": cell("arxiv", [], outcome=Outcome.RATE_LIMITED, call_ms=None)}

    assert Replay(cells, language="en", now_year=YEAR).order(["arxiv"], WEIGHTS) == ()
    assert Replay({}, language="en", now_year=YEAR).order(["openalex"], WEIGHTS) == ()


def test_a_work_that_fails_the_language_check_is_dropped_after_fusion() -> None:
    """Production fuses first and verifies the fused candidate, so the dropped work still took the
    positions it took: the survivors keep their fused scores."""
    cells = {
        "openalex": cell("openalex", ["a", work("mislabelled", 1, verified=False), "c"]),
    }

    order = Replay(cells, language="ar", now_year=YEAR).order(
        ["openalex"], WEIGHTS, language_gate=True
    )

    assert keys(order) == ["a", "c"]
    assert order[1].score == pytest.approx(1 / (RRF_K + 2))


def test_no_work_is_dropped_for_its_language_unless_the_pre_c4_gate_is_asked_for() -> None:
    """Production no longer drops a work whose text is not in the question's language, so the
    replay does not either; the gate exists to reproduce the round that was measured under it."""
    cells = {"openalex": cell("openalex", ["a", work("mislabelled", 1, verified=False), "c"])}
    replay = Replay(cells, language="ar", now_year=YEAR)

    assert keys(replay.order(["openalex"], WEIGHTS)) == ["a", "mislabelled", "c"]


def test_the_rendering_fusion_keeps_decides_the_language_check() -> None:
    """Two providers returned one work; the longer rendering survives the merge and the check is
    made on it — a short mislabelled stub does not veto a full abstract."""
    cells = {
        "openalex": cell("openalex", [work("w", 0, chars=60, verified=False)]),
        "crossref": cell("crossref", [work("w", 0, chars=900, verified=True)]),
    }

    order = Replay(cells, language="en", now_year=YEAR).order(
        ["openalex", "crossref"], WEIGHTS, language_gate=True
    )

    assert keys(order) == ["w"]


def test_on_equal_length_the_earlier_provider_decides() -> None:
    """`fusion._merge` keeps the left record on a tie, and the left is the provider fused first."""
    cells = {
        "openalex": cell("openalex", [work("w", 0, chars=500, verified=False)]),
        "crossref": cell("crossref", [work("w", 0, chars=500, verified=True)]),
    }

    replay = Replay(cells, language="en", now_year=YEAR)

    assert keys(replay.order(["openalex", "crossref"], WEIGHTS, language_gate=True)) == []
    assert keys(replay.order(["crossref", "openalex"], WEIGHTS, language_gate=True)) == ["w"]


def test_a_retracted_work_is_excluded_whichever_provider_reported_it() -> None:
    """The flag is sticky through the merge: one provider's report is enough."""
    cells = {
        "openalex": cell("openalex", [work("w", 0, sig=signals("10.1/w", retracted=True)), "b"]),
        "crossref": cell("crossref", [work("w", 0, sig=signals("10.1/w", retracted=False))]),
    }

    order = Replay(cells, language="en", now_year=YEAR).order(["openalex", "crossref"], WEIGHTS)

    assert keys(order) == ["b"]


def test_credibility_orders_exact_ties_and_only_exact_ties() -> None:
    cited = work("cited", 0, sig=signals("10.1/cited", citations=900, year=2020))
    bare = work("bare", 0, sig=signals("10.1/bare"))
    cells = {"openalex": cell("openalex", [bare]), "crossref": cell("crossref", [cited])}
    replay = Replay(cells, language="en", now_year=YEAR)

    refined = replay.order(["openalex", "crossref"], WEIGHTS)
    plain = replay.order(["openalex", "crossref"], WEIGHTS, refine=False)

    assert keys(refined) == ["cited", "bare"]
    assert keys(plain) == sorted(["cited", "bare"])  # fusion's own tie-break: identifier
    assert refined[0].credibility > refined[1].credibility == 0.0


def test_credibility_cannot_reorder_what_relevance_separates() -> None:
    """The lower-ranked work is the famous, DOAJ-listed one; it stays below."""
    famous = work("famous", 1, sig=signals("10.1/f", citations=5000, in_doaj=True, year=2026))
    cells = {"openalex": cell("openalex", ["plain", famous])}

    order = Replay(cells, language="en", now_year=YEAR).order(["openalex"], WEIGHTS)

    assert keys(order) == ["plain", "famous"]
    assert order[1].credibility > order[0].credibility


def test_the_credibility_figure_is_the_production_adjustment_of_the_merged_signals() -> None:
    merged = work("w", 0, sig=signals("10.1/w", citations=1000, in_doaj=True, year=YEAR))
    cells = {"doaj": cell("doaj", [merged])}

    (ranked,) = Replay(cells, language="en", now_year=YEAR).order(["doaj"], WEIGHTS)

    assert merged.signals is not None
    expected = adjustment(data.source_record(merged.signals.credibility()), now_year=YEAR)
    assert ranked.credibility == pytest.approx(expected)
    assert ranked.credibility == pytest.approx(
        DOAJ_BOOST + CITATION_BOOST_CEILING + RECENCY_BOOST_CEILING
    )
    assert data.source_record(None) is None


def test_two_production_identities_for_one_work_are_one_work_on_the_page() -> None:
    cells = {
        "openalex": cell("openalex", [work("same", 0, canonical="openalex:W1")]),
        "crossref": cell("crossref", [work("same", 0, canonical="doi:10.1/same"), "other"]),
    }

    order = Replay(cells, language="en", now_year=YEAR).order(["openalex", "crossref"], WEIGHTS)

    assert sorted(keys(order)) == ["other", "same"]
    assert keys(order).count("same") == 1


def test_subsets_enumerate_every_non_empty_combination_once() -> None:
    combos = list(data.subsets(("a", "b", "c")))

    assert len(combos) == 7
    assert len(set(combos)) == 7
    assert ("a", "b", "c") in combos and ("b",) in combos
    assert () not in combos


def test_the_pool_holds_the_top_of_every_subset_and_the_production_shortlist() -> None:
    """A work only some subset's page could hold must still be graded, or that arm is scored on
    material nobody read."""
    cells = {
        "openalex": cell("openalex", [f"o{i}" for i in range(15)]),
        "arxiv": cell("arxiv", [f"x{i}" for i in range(15)], extra=True),
    }

    pool = data.pool_keys(
        cells,
        ("openalex", "arxiv"),
        WEIGHTS,
        language="en",
        now_year=YEAR,
        production=("openalex",),
        shortlist=12,
    )

    assert {f"o{i}" for i in range(12)} <= pool  # the production shortlist
    assert {f"x{i}" for i in range(10)} <= pool  # the extra provider's own page
    assert "x14" not in pool and "o14" not in pool  # nothing that no subset's page can hold


def test_measured_providers_are_in_campaign_order() -> None:
    cells = {
        "springer": cell("springer", ["s"]),
        "openalex": cell("openalex", ["o"]),
        "arxiv": cell("arxiv", [], outcome=Outcome.RATE_LIMITED, call_ms=None),
    }

    assert data.measured_providers(cells) == ("openalex", "springer")


def test_chunks_cover_the_items_in_order() -> None:
    assert [list(part) for part in data.chunks(list(range(7)), 3)] == [[0, 1, 2], [3, 4, 5], [6]]


def test_a_query_record_exposes_its_cells_by_arm() -> None:
    built = record("q1", after={"openalex": cell("openalex", ["a"])})

    assert set(built.cells("after")) == {"openalex"}
    assert built.cells("before") == {}


def test_each_work_s_credibility_is_the_figure_its_own_signals_give() -> None:
    """`Replay` computes the figure once per distinct DOAJ, citation and year reading; every work
    still carries exactly `adjustment(source_record(signals))`, including two works whose
    readings coincide and one with none."""
    readings = {
        "doaj": signals("10.1/doaj", citations=40, year=2019, in_doaj=True),
        "twin-a": signals("10.1/twin-a", citations=7, year=2022),
        "twin-b": signals("10.1/twin-b", citations=7, year=2022),
        "old": signals("10.1/old", citations=0, year=1990),
    }
    cells = {
        "openalex": cell(
            "openalex",
            [
                *(work(key, rank, sig=sig) for rank, (key, sig) in enumerate(readings.items())),
                work("bare", 4),
            ],
        )
    }

    order = Replay(cells, language="en", now_year=YEAR).order(["openalex"], WEIGHTS)

    figures = {ranked.key: ranked.credibility for ranked in order}
    for key, sig in readings.items():
        assert figures[key] == adjustment(data.source_record(sig.credibility()), now_year=YEAR)
    assert figures["bare"] == 0.0
