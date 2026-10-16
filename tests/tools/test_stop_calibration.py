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
from tools import stop_embeddings
from tools.paths import text_sha256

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
    drifted["languages"]["ar"]["chosen_threshold"] = 0.95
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
    [row] = [
        row
        for row in block["arms"]["hybrid"]["single_answer"]["sweep"]
        if row["threshold"] == configured
    ]
    assert row["premature"] * calibration.PREMATURE_TOLERANCE_DENOMINATOR <= row["runs"]
    # The thresholds are calibrated for the hybrid; a run without an embedder does not stop at
    # all rather than reusing them (`StopWeights.semantic`), so nothing else applies them.
    assert settings.deep_research_stop_semantic


@pytest.mark.parametrize("language", ["en", "ar"])
def test_the_chosen_threshold_is_the_smallest_that_meets_the_tolerance(
    derived: dict[str, Any], language: str
) -> None:
    """The tolerance is enforced on **every** scenario, so the chosen threshold is the smallest
    that meets it on both — a scenario too small to resolve the rate still forbids a threshold
    that breaks it there."""
    block = derived["languages"][language]
    chosen = block["chosen_threshold"]
    sweeps = {name: block["arms"]["hybrid"][name]["sweep"] for name in block["arms"]["hybrid"]}

    assert block["single_answer"]["resolvable"]
    assert not block["multi_source"]["resolvable"]
    for name, rows in sweeps.items():
        for row in rows:
            meets = row["premature"] * calibration.PREMATURE_TOLERANCE_DENOMINATOR <= row["runs"]
            if row["threshold"] >= chosen:
                assert meets, (name, row)
            elif meets:
                # A threshold below the chosen one may meet the tolerance on this scenario alone
                # only if the other scenario is what raised the bar.
                other = "multi_source" if name == "single_answer" else "single_answer"
                [sibling] = [r for r in sweeps[other] if r["threshold"] == row["threshold"]]
                assert (
                    sibling["premature"] * calibration.PREMATURE_TOLERANCE_DENOMINATOR
                    > sibling["runs"]
                )


def test_englishs_threshold_does_not_transfer_to_arabic(derived: dict[str, Any]) -> None:
    """§12.3's reason for calibrating separately: the two term units are not comparable, so
    English's threshold applied to Arabic breaks the tolerance on one of the two scenarios."""
    english, arabic = derived["languages"]["en"], derived["languages"]["ar"]
    threshold = english["chosen_threshold"]
    breached = [
        name
        for name in ("single_answer", "multi_source")
        for row in [r for r in arabic[name]["sweep"] if r["threshold"] == threshold]
        if row["premature"] * calibration.PREMATURE_TOLERANCE_DENOMINATOR > row["runs"]
    ]

    assert arabic["chosen_threshold"] > threshold
    assert breached


def test_the_record_shows_the_premature_count_for_every_minimum_sources_checked(
    derived: dict[str, Any],
) -> None:
    """The minimum is a knob a reader can see the effect of, on both scenarios: the record
    carries a count for every value the tool checks, at the threshold it chose."""
    for block in derived["languages"].values():
        for scenario in ("single_answer", "multi_source"):
            counts = block[scenario]["premature_at_chosen_by_min_sources"]
            assert set(counts) == {str(minimum) for minimum in calibration.MIN_SOURCES_CHECKED}
            assert all(count is not None for count in counts.values())


def test_the_record_names_the_gold_set_it_was_derived_from(derived: dict[str, Any]) -> None:
    directory = gold_set.default_directory(calibration.REPOSITORY_ROOT)

    assert derived["gold"]["corpus_sha256"] == text_sha256(directory / gold_set.CORPUS_FILE)
    assert derived["gold"]["pairs_sha256"] == text_sha256(directory / gold_set.PAIRS_FILE)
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

    found = calibration.neighbours("mitosis cell division", documents, exclude={"a"})

    assert [document.id for document in found] == ["b", "d", "c"]
    assert found == calibration.neighbours("mitosis cell division", documents, exclude={"a"})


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


# ------------------------------------------------- the curated multi-source set ---


def test_the_curated_cases_name_documents_the_corpus_holds() -> None:
    gold, curated = calibration.load_cases(calibration.STOP_DIRECTORY)
    known = {document.id: document for document in gold.documents}

    assert curated
    for case in curated:
        assert len(case.sources) >= 2
        for source in case.sources:
            assert source.document in known
            assert known[source.document].language == case.language
            assert source.answers.strip()


def test_every_curated_source_survives_the_judge() -> None:
    """A curated source is the reference: it was read and verified, so a judge that misses one
    is recorded as a disagreement rather than obeyed."""
    annotation = calibration.load_labels(calibration.STOP_DIRECTORY)

    assert annotation["cases"]
    for block in annotation["cases"].values():
        assert set(block["curated"]) <= set(block["relevant"])


def test_the_judge_answered_for_every_document_and_recorded_its_disagreements() -> None:
    gold, curated = calibration.load_cases(calibration.STOP_DIRECTORY)
    annotation = calibration.load_labels(calibration.STOP_DIRECTORY)
    per_language = {
        language: len(calibration.documents_of(gold, language)) for language in gold_set.LANGUAGES
    }

    assert annotation["agreement"]["unanswered"] == []
    assert annotation["agreement"]["documents_judged"] == sum(
        per_language[case.language] for case in curated
    )
    judged = annotation["agreement"]["judge_relevant_not_curated"]
    assert isinstance(judged, list)


def test_each_case_arrives_in_the_batch_its_last_clause_is_covered() -> None:
    """Coverage is by clause: `arrival` is the batch every clause is first covered in, whichever
    document covered it — not the batch some particular listed document happened to arrive in."""
    gold, curated = calibration.load_cases(calibration.STOP_DIRECTORY)
    clauses = calibration.load_clauses(calibration.STOP_DIRECTORY)
    assert clauses["cases"]
    for case in curated:
        groups = [set(entry["satisfied_by"]) for entry in clauses["cases"][case.id]["clauses"]]
        runs = [
            one
            for one in calibration.multi_source_cases_for(gold, curated, clauses, case.language, 6)
            if one.query == case.query
        ]
        assert runs
        for run in runs:
            seen: set[str] = set()
            expected = None
            for number, batch in enumerate(run.batches, start=1):
                seen.update(document.id for document in batch)
                if expected is None and all(seen & group for group in groups):
                    expected = number
            assert expected is not None
            assert run.arrival == expected


def test_every_clause_is_satisfied_by_the_source_the_case_names_for_it() -> None:
    clauses = calibration.load_clauses(calibration.STOP_DIRECTORY)
    for block in clauses["cases"].values():
        for entry in block["clauses"]:
            assert entry["curated"] in entry["satisfied_by"]


def test_the_record_carries_the_clause_ground_truth(derived: dict[str, Any]) -> None:
    block = derived["clauses"]
    assert block["sha256"]
    assert block["model"]
    assert block["neighbourhood"] > 0
    assert all(count > 0 for count in block["clauses"].values())


def test_every_scenario_is_enforced_including_one_too_small_to_resolve_the_rate() -> None:
    """A few runs that stop early are still evidence, so a scenario of ninety runs may set the
    threshold; the record marks it not resolvable and carries the Wilson bound beside its rate."""
    resolvable = [
        {"threshold": 0.5, "premature": 2, "runs": 1000},
        {"threshold": 0.6, "premature": 0, "runs": 1000},
    ]
    small = [
        {"threshold": 0.5, "premature": 2, "runs": 50},
        {"threshold": 0.6, "premature": 0, "runs": 50},
    ]

    # On its own the larger scenario would stop at 0.5; the 50-run one forbids it.
    assert calibration.choose_combined(resolvable) == 0.5
    assert calibration.choose_combined(resolvable, small) == 0.6
    never = [{"threshold": 0.5, "premature": 100, "runs": 1000}]
    assert calibration.choose_combined(never) is None


def test_the_wilson_bound_says_how_little_a_small_scenario_resolves() -> None:
    assert calibration.wilson_upper(0, 94) > 0.02
    assert calibration.wilson_upper(0, 100_000) < 0.001
    assert calibration.wilson_upper(0, 0) == 0.0


def test_every_alternative_arm_is_reported_for_both_scenarios(derived: dict[str, Any]) -> None:
    for block in derived["languages"].values():
        assert set(block["arms"]) == {"term_only", "semantic", "hybrid"}
        for arm_name, arm in block["arms"].items():
            assert set(arm) == {"single_answer", "multi_source"}, arm_name
            for scenario in ("single_answer", "multi_source"):
                assert arm[scenario]["available"]
                assert arm[scenario]["model"] == derived["vectors"]["model"]
                assert arm[scenario]["sweep"]


def test_the_embedding_evidence_round_trips_through_its_quantisation() -> None:
    """The comparison reads committed int8 vectors: the error the quantisation adds has to stay
    far below the differences it reads, or the arm would be measuring its own rounding."""
    vector = [0.11, -0.72, 0.35, 0.002, 0.62, -0.18]
    scale, encoded = stop_embeddings._quantise(vector)

    restored = stop_embeddings.dequantise(scale, encoded)

    assert len(restored) == len(vector)
    norm = sum(value * value for value in vector) ** 0.5
    cosine = sum(a * b for a, b in zip(vector, restored, strict=True)) / norm
    assert cosine > 0.999


def test_the_committed_vectors_cover_every_document_and_query() -> None:
    gold, curated = calibration.load_cases(calibration.STOP_DIRECTORY)
    stored = stop_embeddings.load(calibration.STOP_DIRECTORY / calibration.STOP_VECTORS_FILE)
    keys = stored["vectors"]

    for document in gold.documents:
        for chunk in document.chunks:
            assert f"doc:{document.id}:{chunk.id}" in keys
    for case in curated:
        assert f"query:{case.id}" in keys
    for pair in gold.pairs:
        assert f"query:{pair.id}" in keys


def test_the_record_prices_its_tokens_from_the_committed_serving_model(
    derived: dict[str, Any],
) -> None:
    """A rate read from the ambient environment would derive differently in the gate than on a
    developer's machine, which is the one thing `--check` must not permit."""
    serving = calibration._serving_configuration()

    assert serving["INFERENCE_MODEL"]
    rate = calibration._input_rate(serving)
    assert rate is not None
    assert derived["languages"]["en"]["efficiency"]["cost_per_million_input_tokens_usd"] == str(
        rate
    )


# ------------------------------------------------------- the curated set's own refusals ---


def _cases_file(tmp_path: Path, *rows: dict[str, Any]) -> Path:
    (tmp_path / calibration.STOP_CASES_FILE).write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8"
    )
    return tmp_path


def _curated(identifier: str, language: str, *documents: str) -> dict[str, Any]:
    return {
        "id": identifier,
        "language": language,
        "query": "How do the sources differ?",
        "sources": [{"document": document, "answers": "a facet"} for document in documents],
    }


@pytest.mark.parametrize(
    ("row", "message"),
    [
        (_curated("c", "en"), "labels no source"),
        (_curated("c", "en", "en-doc-000", "en-doc-000"), "names one document twice"),
        (_curated("c", "en", "en-doc-000", "en-doc-999"), r"unknown documents: \['en-doc-999'\]"),
        (_curated("c", "en", "en-doc-000", "ar-doc-000"), r"mixes languages in \['ar-doc-000'\]"),
    ],
)
def test_a_curated_case_that_cannot_be_measured_is_refused_loudly(
    tmp_path: Path, row: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        calibration.load_cases(_cases_file(tmp_path, row))


def test_an_empty_curated_set_is_refused(tmp_path: Path) -> None:
    (tmp_path / calibration.STOP_CASES_FILE).write_text("\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no stop cases"):
        calibration.load_cases(tmp_path)


def test_a_missing_curated_set_is_refused(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="missing"):
        calibration.load_cases(tmp_path)


def test_absent_label_clause_and_adjudication_evidence_reads_as_none(tmp_path: Path) -> None:
    assert calibration.load_labels(tmp_path) == {"cases": {}}
    assert calibration.load_clauses(tmp_path) == {"cases": {}}
    assert calibration.load_adjudications(tmp_path) == {"cases": {}}


def test_only_cases_with_coverable_clauses_in_the_language_become_runs() -> None:
    gold, _ = calibration.load_cases(calibration.STOP_DIRECTORY)
    curated = [
        calibration.CuratedCase(
            id=identifier,
            language=language,
            query="How do mitosis and meiosis differ?",
            sources=(calibration.SourceLabel(document="en-doc-000", answers="facet"),),
        )
        for identifier, language in [
            ("other-language", "ar"),
            ("unclaused", "en"),
            ("empty-clauses", "en"),
            ("one-carrier", "en"),
        ]
    ]
    clauses = {
        "cases": {
            "other-language": {"clauses": [{"satisfied_by": ["ar-doc-000"]}], "neighbourhood": []},
            "empty-clauses": {"clauses": [{"satisfied_by": []}], "neighbourhood": []},
            # Both clauses are carried by one document: it is placed once, for the first.
            "one-carrier": {
                "clauses": [{"satisfied_by": ["en-doc-000"]}, {"satisfied_by": ["en-doc-000"]}],
                "neighbourhood": ["en-doc-001", "en-doc-002"],
            },
        }
    }

    cases = calibration.multi_source_cases_for(gold, curated, clauses, "en", ceiling=3)

    assert cases
    assert {case.query for case in cases} == {"How do mitosis and meiosis differ?"}
    for case in cases:
        placed = [[document.id for document in batch] for batch in case.batches]
        assert sum(batch.count("en-doc-000") for batch in placed) == 1
        # Its one carrier covers both clauses, so the answer is complete where it is read.
        assert "en-doc-000" in placed[case.arrival - 1]


def test_an_arm_without_vectors_for_a_question_skips_that_run() -> None:
    document = _document("d", "Title", "text")
    case = _run("unembedded question", 1, (document,))
    assert calibration.semantic_rows([case], {}, WEIGHTS)[0]["runs"] == 0
    assert calibration.hybrid_confidences([case], "en", {}, WEIGHTS) == []


def test_an_arm_with_no_rows_reports_why_it_has_no_result() -> None:
    assert calibration._arm_block([], [], {"model": "m"}, "semantic") == {
        "available": False,
        "model": "m",
        "reason": "no committed vectors for this scenario's queries",
    }


def test_a_threshold_the_sweep_never_tried_counts_nothing() -> None:
    rows = [{"threshold": 0.5, "premature": 1, "stopped": 2}]
    assert calibration.premature_count_rows([], rows, 0.75) == (0, 0)
    assert calibration.premature_count_rows([], rows, 0.5) == (1, 2)


def test_a_minimum_sources_outside_the_checked_set_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configured = load_settings(Environment.LOCAL).model_copy(
        update={"deep_research_stop_min_sources": 7}
    )
    monkeypatch.setattr(calibration, "load_settings", lambda environment: configured)
    with pytest.raises(ValueError, match="min sources 7 is outside"):
        calibration.build_evidence(gold_set.default_directory(calibration.REPOSITORY_ROOT))


def test_the_serving_configuration_is_read_from_its_committed_file(tmp_path: Path) -> None:
    assert calibration._serving_configuration(tmp_path / "absent.env") == {}
    path = tmp_path / "serving.env"
    path.write_text(
        "# how it is served\n\nINFERENCE_MODEL='a/b'\nnot a setting\nINFERENCE_PROVIDER = \"x\"\n",
        encoding="utf-8",
    )
    assert calibration._serving_configuration(path) == {
        "INFERENCE_MODEL": "a/b",
        "INFERENCE_PROVIDER": "x",
    }


def test_an_unnamed_or_uncatalogued_model_has_no_rate() -> None:
    assert calibration._input_rate({}) is None
    assert calibration._input_rate({"INFERENCE_MODEL": "nobody/uncatalogued-model"}) is None


def test_the_record_is_written_where_asked_and_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(calibration, "build_evidence", lambda directory: {"languages": {}})
    out = tmp_path / "nested" / "record.json"

    assert calibration.main(["--out", str(out)]) == calibration.EXIT_OK

    rendered = _rendered({"languages": {}})
    assert out.read_text(encoding="utf-8") == rendered
    assert capsys.readouterr().out == rendered + "\n"
