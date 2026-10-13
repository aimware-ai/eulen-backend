"""§12.3's per-language stop calibration: the record is what the tool derives, the configured
thresholds are the calibrated ones, and the tool's arithmetic is the production stop condition's.

The record is re-derived from the committed gold set -- offline, deterministically, in seconds --
so a change to the gold set, to the term units or to a default cannot leave
`eval/launch/stop_calibration.json` claiming what it no longer shows.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from config import Environment, load_settings
from eulen.agent.stopcondition import StopWeights, new_statistics
from eulen.knowledge.evaluation import gold as gold_set
from tools import stop_calibration as calibration

WEIGHTS = StopWeights(coverage=0.4, consistency=0.3, saturation=0.3, threshold=0.7, min_sources=3)


@pytest.fixture(scope="module")
def derived() -> Iterator[dict[str, Any]]:
    yield calibration.build_evidence(gold_set.default_directory(calibration.REPOSITORY_ROOT))


def _rendered(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def test_the_committed_record_is_exactly_what_the_tool_derives(derived: dict[str, Any]) -> None:
    committed = calibration.EVIDENCE_PATH.read_text(encoding="utf-8")

    assert _rendered(derived) == committed


def test_the_check_command_passes_on_the_committed_record_and_fails_on_a_drifted_one(
    derived: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(calibration, "build_evidence", lambda directory: derived)
    assert calibration.main(["--check"]) == calibration.EXIT_OK

    drifted = json.loads(_rendered(derived))
    drifted["languages"]["ar"]["chosen_threshold"] = 0.7
    monkeypatch.setattr(calibration, "build_evidence", lambda directory: drifted)
    assert calibration.main(["--check"]) == calibration.EXIT_DRIFT


@pytest.mark.parametrize("language", ["en", "ar"])
def test_each_languages_configured_threshold_is_its_calibrated_one(
    derived: dict[str, Any], language: str
) -> None:
    """The defaults in `config/base.py` are the record's choice, not a number that drifted."""
    settings = load_settings(Environment.LOCAL)
    configured = {
        "en": settings.deep_research_stop_threshold,
        "ar": settings.deep_research_stop_threshold_ar,
    }[language]
    block = derived["languages"][language]

    assert block["chosen_threshold"] == configured
    [row] = [row for row in block["sweep"] if row["threshold"] == configured]
    assert row["premature"] * calibration.PREMATURE_TOLERANCE_DENOMINATOR <= row["runs"]


@pytest.mark.parametrize("language", ["en", "ar"])
def test_the_chosen_threshold_is_the_smallest_that_meets_the_tolerance(
    derived: dict[str, Any], language: str
) -> None:
    rows = derived["languages"][language]["sweep"]
    chosen = derived["languages"][language]["chosen_threshold"]

    for row in rows:
        meets = row["premature"] * calibration.PREMATURE_TOLERANCE_DENOMINATOR <= row["runs"]
        assert meets == (row["threshold"] >= chosen)


def test_arabic_needs_a_higher_threshold_than_english_and_the_record_shows_why(
    derived: dict[str, Any],
) -> None:
    """The finding the calibration exists for: English's threshold applied to Arabic stops
    prematurely often, so the two are not interchangeable (§12.3)."""
    english, arabic = derived["languages"]["en"], derived["languages"]["ar"]
    at_english = [row for row in arabic["sweep"] if row["threshold"] == english["chosen_threshold"]]

    assert arabic["chosen_threshold"] > english["chosen_threshold"]
    [row] = at_english
    assert row["premature_rate"] > 10 * (1 / calibration.PREMATURE_TOLERANCE_DENOMINATOR)


def test_the_minimum_sources_do_not_change_what_the_chosen_threshold_lets_through(
    derived: dict[str, Any],
) -> None:
    for block in derived["languages"].values():
        counts = set(block["premature_at_chosen_by_min_sources"].values())
        assert len(counts) == 1


def test_the_record_names_the_gold_set_it_was_derived_from(derived: dict[str, Any]) -> None:
    directory = gold_set.default_directory(calibration.REPOSITORY_ROOT)

    assert derived["gold"]["corpus_sha256"] == calibration._sha256(directory / gold_set.CORPUS_FILE)
    assert derived["gold"]["pairs_sha256"] == calibration._sha256(directory / gold_set.PAIRS_FILE)
    assert derived["gold"]["documents"] == {"en": 108, "ar": 107}


# ------------------------------------------------------------------ the arithmetic ---


def _document(identifier: str, title: str, *chunks: str) -> calibration.Document:
    return calibration.Document(id=identifier, title=title, chunks=chunks)


def _run(query: str, arrival: int, *batches: tuple[calibration.Document, ...]) -> calibration.Case:
    return calibration.Case(query=query, batches=batches, arrival=arrival)


def test_the_decomposition_into_eligible_and_confident_is_the_production_satisfied() -> None:
    """The tool replays a run once and applies every threshold to the readings. That must be
    the same decision `RunTermStatistics.satisfied` makes -- checked here against the production
    object itself, over runs that cross a threshold at different batches."""
    topic = "causes of the french revolution taxation crisis"
    on_topic = [
        _document(
            f"d{index}",
            f"Revolution {index}",
            "The french revolution had causes in taxation and a fiscal crisis of the crown.",
            "Taxation of the third estate and the fiscal crisis were causes of the revolution.",
        )
        for index in range(6)
    ]
    elsewhere = [
        _document(f"e{index}", f"Sea {index}", "Tides and currents move across ocean basins.")
        for index in range(6)
    ]
    cases = [
        _run(topic, 3, tuple(on_topic[0:1]), tuple(on_topic[1:3]), tuple(on_topic[3:5])),
        _run(topic, 1, tuple(elsewhere[0:2]), tuple(elsewhere[2:4]), tuple(elsewhere[4:6])),
        _run(topic, 2, tuple(on_topic[0:2]), tuple(elsewhere[0:1]), tuple(on_topic[2:6])),
    ]
    for case in cases:
        run = calibration.readings(case, "en", WEIGHTS)
        for threshold in (0.0, 0.3, 0.5, 0.7, 0.95):
            for minimum in calibration.MIN_SOURCES_CHECKED:
                weights = StopWeights(
                    coverage=0.4,
                    consistency=0.3,
                    saturation=0.3,
                    threshold=threshold,
                    min_sources=minimum,
                )
                expected = None
                production = new_statistics(case.query, language="en")
                for number, batch in enumerate(case.batches, start=1):
                    production.observe_batch(
                        [item for document in batch for item in document.evidence()]
                    )
                    if production.satisfied(weights):
                        expected = number
                        break
                assert calibration.stopped_at(run, threshold, minimum) == expected


def test_a_stop_before_the_relevant_document_is_read_is_premature_and_a_stop_after_it_is_not() -> (
    None
):
    readings = [
        calibration.Reading(confidence=0.8, eligible=(True,) * 4),
        calibration.Reading(confidence=0.9, eligible=(True,) * 4),
    ]
    early = _run("q", 2, (), ())
    late = _run("q", 1, (), ())

    assert calibration.premature_count([(early, readings), (late, readings)], 0.7, 3) == (1, 2)
    assert calibration.premature_count([(early, readings)], 0.95, 3) == (0, 0)


def test_the_neighbours_are_the_most_alike_documents_best_first_with_ties_broken_by_id() -> None:
    documents = {
        document.id: document
        for document in (
            _document("a", "Mitosis and cell division", "chromosomes separate during mitosis"),
            _document("b", "Cell division", "mitosis divides a cell"),
            _document("c", "Tides", "the moon moves the sea"),
            _document("d", "Cell division", "mitosis divides a cell"),
        )
    }

    found = calibration.neighbours("mitosis cell division", documents, exclude="a")

    assert [document.id for document in found] == ["b", "d", "c"]
    assert found == calibration.neighbours("mitosis cell division", documents, exclude="a")


def test_a_corpus_the_tolerance_cannot_be_met_on_has_no_chosen_threshold() -> None:
    rows = [
        {"threshold": 0.5, "premature": 5, "runs": 100},
        {"threshold": 0.6, "premature": 2, "runs": 100},
    ]

    assert calibration.choose(rows) is None
    assert calibration.choose([*rows, {"threshold": 0.7, "premature": 0, "runs": 100}]) == 0.7


def test_the_tool_refuses_a_missing_gold_set(tmp_path: Path) -> None:
    with pytest.raises((gold_set.GoldSetError, FileNotFoundError)):
        calibration.build_evidence(tmp_path)
