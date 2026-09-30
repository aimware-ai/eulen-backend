"""The committed v2 evidence is well formed, complete, consistent and free of credentials (C4).

These read the files the campaign committed — not a recording of them — and hold them to the
properties the pre-registration (`eval/papers/FREE_STACK_HELDOUT_PREREGISTRATION.md`) and the report
rest on: every call event says how it ended and which run made it, nothing secret was written, the
held-out set was asked in full, the run headers pin one implementation and one grader, and every
work a page can hold was graded. The report itself is regenerated and compared byte for byte.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tools import free_stack_data as data
from tools import free_stack_report as report
from tools import free_stack_split as split
from tools import free_stack_v2 as campaign
from tools.free_stack_data import Split
from tools.free_stack_trace import Outcome

TEXT_EVIDENCE = sorted(
    path
    for path in (*data.ROOT.glob("*.jsonl"), *data.ROOT.glob("*.json"))
    if path.name != "MANIFEST.json"
)
"""Every committed text file of the v2 evidence, less the manifest (which lists names only)."""

SECRET_SHAPES = (
    re.compile(r"api[_-]?key", re.IGNORECASE),
    re.compile(r"authorization", re.IGNORECASE),
    re.compile(r"bearer\s", re.IGNORECASE),
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
)
"""What a credential, a contact address or an auth header looks like in text."""

HELD_OUT = Split.HELD_OUT


def test_the_evidence_directory_is_not_empty() -> None:
    assert data.calls_path(HELD_OUT).exists()
    assert data.grades_path(HELD_OUT).exists()
    assert data.works_path(HELD_OUT).exists()
    assert data.router_path(HELD_OUT).exists()
    assert data.ranked_path(HELD_OUT).exists()
    assert data.runs_path().exists() and data.gates_path().exists()


@pytest.mark.parametrize("path", TEXT_EVIDENCE, ids=lambda path: path.name)
def test_no_credential_or_contact_address_is_in_the_committed_evidence(path: Path) -> None:
    text = path.read_text(encoding="utf-8")

    for shape in SECRET_SHAPES:
        assert shape.search(text) is None, f"{path.name} matches {shape.pattern}"


def test_no_committed_report_or_evidence_line_holds_a_query_string() -> None:
    """The HTTP record keeps a host, a path and a status. What follows a `?` is where the
    providers' credentials travel."""
    for event in data.load_events(data.calls_path(HELD_OUT)):
        for attempt in event.get("attempts") or ():
            for exchange in attempt.get("exchanges") or ():
                assert "?" not in exchange["path"], (event["query_id"], exchange["host"])


def test_every_call_event_says_how_it_ended_and_which_run_made_it() -> None:
    runs = {e["run"] for e in data.load_events(data.runs_path()) if e.get("kind") == "run"}

    for split_ in (Split.HELD_OUT, Split.TUNING):
        for event in data.load_events(data.calls_path(split_)):
            if event.get("kind") != "call":
                continue
            assert Outcome(event["outcome"])
            assert event["run"] in runs
            assert event["arm"] in data.ARMS
            assert event["provider"] in data.PROVIDERS
            for work in event["works"]:
                assert data.WorkRef.from_dict(work).key
            if event["outcome"] not in ("answered", "empty"):
                assert event["works"] == [], "a missing cell must not carry works"


def test_the_held_out_set_was_asked_in_full_in_both_arms() -> None:
    calls = data.load_calls(data.calls_path(HELD_OUT))
    queries = {q.id for q in split.load(split.HELD_OUT)}

    assert set(calls) == queries
    for record in calls.values():
        assert record.cells("after"), record.query_id
        assert set(record.cells("before")) == set(data.PROVIDERS), record.query_id


def test_an_aborted_attempt_is_preserved_beside_the_evidence_that_replaced_it() -> None:
    """Nothing is deleted quietly: an attempt stopped because a defect was found is kept, named,
    and not read by any report."""
    aborted = sorted((data.ROOT / "aborted").glob("*.jsonl"))

    assert aborted
    for path in aborted:
        assert "attempt" in path.name
        assert all(e["kind"] in {"call", "run"} for e in data.load_events(path))


def test_the_router_decided_every_held_out_query_once_through_the_shipping_path() -> None:
    decisions = [e for e in data.load_events(data.router_path(HELD_OUT)) if e["kind"] == "decision"]

    assert {e["query_id"] for e in decisions} == {q.id for q in split.load(split.HELD_OUT)}
    assert all("Router.classify" in e["path"] for e in decisions)


def test_every_run_that_produced_evidence_pins_the_same_retrieval_code_and_the_grader() -> None:
    """An attempt that was aborted before it produced anything the report reads keeps its header in
    the log — the log is append-only — but the evidence comes from runs that share one
    implementation. A run counts only if a committed evidence file carries its id."""
    headers = [e for e in data.load_events(data.runs_path()) if e.get("kind") == "run"]
    contributing = {
        e["run"]
        for split_ in (Split.HELD_OUT, Split.TUNING)
        for path in (data.calls_path(split_), data.ranked_path(split_))
        for e in data.load_events(path)
    }

    for stage in ("discover", "rank"):
        digests = {
            e["retrieval_code_sha256"]
            for e in headers
            if e["stage"] == stage and e["split"] and e["run"] in contributing
        }
        assert len(digests) == 1, f"{stage} runs pinned {len(digests)} different retrieval codes"
    graders = {
        e["inputs"]["grader_prompt"] for e in headers if e["stage"] == "grade" and e["split"]
    }
    assert graders == {campaign.grader_digest()}
    assert all(e["settings"]["fetch_user_agent"] for e in headers)


def test_every_pooled_work_has_a_grade_line_and_the_report_scores_only_fully_graded_queries() -> (
    None
):
    """Grading stopped when the inference account ran out of balance, so some pairs carry `-1`.
    Nothing is scored as if it were irrelevant: the report's scored queries are exactly the
    discovered ones with no ungraded pair, and it says how many were left out."""
    graded = data.load_grades(data.grades_path(HELD_OUT))
    pooled = set(campaign.load_works(HELD_OUT))
    ungraded_queries = {query_id for (query_id, _key), mark in graded.items() if mark < 0}

    assert pooled == set(graded)
    document = json.loads(report.output_path(HELD_OUT).read_text(encoding="utf-8"))
    languages = document["analysis_set"]["languages"]
    assert sum(v["queries_left_out_for_ungraded_pairs"] for v in languages.values()) == len(
        ungraded_queries
    )
    assert sum(v["pairs_ungraded"] for v in languages.values()) == sum(
        1 for mark in graded.values() if mark < 0
    )
    assert all(v["queries_scored"] > 0 for v in languages.values())


def test_the_gate_recorded_every_provider_and_says_which_were_measurable() -> None:
    gates = [e for e in data.load_events(data.gates_path()) if e.get("kind") == "gate"]

    assert {g["provider"] for g in gates} == set(data.PROVIDERS)
    assert all(isinstance(g["measurable"], bool) for g in gates)
    assert all(g["network"] for g in gates)
    assert all(len(g["attempts"]) <= 1 for g in gates), "the gate never retries"


@pytest.mark.parametrize("split_", [Split.HELD_OUT, Split.TUNING], ids=lambda s: s.value)
def test_the_committed_report_is_reproduced_from_the_committed_evidence(
    split_: Split, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regenerating the report from the evidence gives the committed bytes: the figure is the
    tool's output, and nothing in it was edited or came from a file that has since changed."""
    committed = report.output_path(split_)
    monkeypatch.setattr(report, "OUTPUT_DIRECTORY", tmp_path)

    regenerated = report.write(split_)

    assert regenerated.read_text(encoding="utf-8") == committed.read_text(encoding="utf-8")


def test_the_held_out_report_carries_the_whole_preregistered_family() -> None:
    document = json.loads(report.output_path(HELD_OUT).read_text(encoding="utf-8"))
    tests = document["confirmatory"]["tests"]

    assert set(tests) == {contrast.id for contrast in report.CONFIRMATORY}
    assert all(
        entry["decision"] in {"confirmed", "not confirmed", "contradicted"}
        for entry in tests.values()
    )
    assert document["provenance"]["retrieval_code_consistent"] is True
    assert document["provenance"]["queries_sha256"] == split.frozen_digest()
