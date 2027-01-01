"""The committed v2 evidence is well formed, complete, consistent and free of credentials (C4).

These read the files the campaign committed — not a recording of them — and hold them to the
properties the pre-registration (`eval/papers/FREE_STACK_HELDOUT_PREREGISTRATION.md`) and the report
rest on: every call event says how it ended and which run made it, nothing secret was written, the
held-out set was asked in full, the run headers pin one implementation and one grader, and every
work a page can hold was graded. The report itself is regenerated and compared byte for byte.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

import pytest

from eulen.knowledge.external import plans
from tools import free_stack_data as data
from tools import free_stack_decide as decide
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
    re.compile(r"[\"']authorization[\"']\s*:", re.IGNORECASE),
    re.compile(r"bearer\s", re.IGNORECASE),
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
)
"""What a credential, a contact address or an auth header looks like in text. The header is the
quoted key a recorded header would be (a paper titled "... Authorization Scheme" is not one); its
value is caught by `bearer`."""

HELD_OUT = Split.HELD_OUT


PUBLISHED: dict[str, str] = {
    "grades-heldout.jsonl": "aaaa72f883e843445ccd0f4933ead8f9e26b925247f68d7f0ace0c79a2a80e0e",
    "ranked-heldout.jsonl": "c8115016884ac879c9a69a40827d6b5dc7d6e1ff55253e84584e115efd6d678e",
    "router-heldout.jsonl": "59b810bd3e9c4a5a5eac6b30feb6d28859e5adb47eded2a3030ec346eff0dec0",
    "works-heldout.jsonl.gz": "ee11d8898576cb81ba56427fd5caa93e550169f5b5a9c64c50f220868e1c1130",
    "grades-heldout-close-out.jsonl": (
        "84f1da181ed33439769daf5785fb7d4dbcac84387efcfaee75ba08e606e1e346"
    ),
    "ranked-lattice-heldout.jsonl": (
        "777fb23b369a492b543d50a5c5e80172192745d996a875d15bcfe352733ce7ce"
    ),
}
"""The held-out round's evidence files as they were published (commit `1da6b30`), and the C4
close-out's grades and ranked pages as they were when it closed (commit `7db663c`). Later work adds
to them in files of its own (`*-added.jsonl`) and never rewrites them: the C4 decision is computed
from the pool it was published with, and these digests are what hold it to that.

One amendment is pinned here rather than in a file of its own: the held-out pre-registration's D9
(2026-10-17) re-derived the pool under the corrected fusion rule, and the one pair the language-
agnostic family's pool newly required was graded into the close-out's file, where that family's
decision reads it. `test_the_close_outs_grades_were_only_appended_to` holds what it had already
graded to the bytes it closed with."""

PUBLISHED_CALLS_LINES = 3132
PUBLISHED_CALLS_SHA256 = "6715eaad84aba97e1710ddfb4759cfc4e7d9fd0e073fa568452c13f28c12fd7c"

CLOSE_OUT_PUBLISHED_LINES = 10217
CLOSE_OUT_PUBLISHED_SHA256 = "fea1ece1f66c92af4d550579e806a402752daa2b57b96d95bc6625c7244ba097"
CLOSE_OUT_D9_PAIRS = {("ho-ar-082", "doi:10.1111/jcc4.12030")}
"""The close-out's grades as it closed (commit `7db663c`), and the pairs D9 appended to them."""


def test_the_evidence_directory_is_not_empty() -> None:
    assert data.calls_path(HELD_OUT).exists()
    assert data.grades_path(HELD_OUT).exists()
    assert data.close_out_grades_path(HELD_OUT).exists()
    assert data.works_path(HELD_OUT).exists()
    assert data.router_path(HELD_OUT).exists()
    assert data.ranked_path(HELD_OUT).exists()
    assert data.lattice_ranked_path(HELD_OUT).exists()
    assert data.runs_path().exists() and data.gates_path().exists()
    assert decide.OUTPUT.exists()


@pytest.mark.parametrize(("name", "digest"), sorted(PUBLISHED.items()))
def test_the_rounds_published_files_are_exactly_what_was_published(name: str, digest: str) -> None:
    """The close-out graded new pages, ranked new configurations and asked a new arm. None of that
    may have changed a byte of what the round published: a figure in the round's report is only as
    good as the file it was computed from."""
    assert hashlib.sha256((data.ROOT / name).read_bytes()).hexdigest() == digest


def test_the_rounds_calls_file_was_only_appended_to() -> None:
    lines = data.calls_path(HELD_OUT).read_bytes().splitlines(keepends=True)

    assert len(lines) >= PUBLISHED_CALLS_LINES
    published = b"".join(lines[:PUBLISHED_CALLS_LINES])
    assert hashlib.sha256(published).hexdigest() == PUBLISHED_CALLS_SHA256
    for line in lines[PUBLISHED_CALLS_LINES:]:
        # The only things appended: the close-out's English arm and the CORE / S2 arms.
        assert json.loads(line)["arm"] in {"english", "added-en", "added-ar"}


def test_the_close_outs_grades_were_only_appended_to() -> None:
    """D9's re-derivation added a grade; it did not change one the close-out had made."""
    lines = data.close_out_grades_path(HELD_OUT).read_bytes().splitlines(keepends=True)

    published = b"".join(lines[:CLOSE_OUT_PUBLISHED_LINES])
    assert hashlib.sha256(published).hexdigest() == CLOSE_OUT_PUBLISHED_SHA256
    appended = {
        (str(row["query_id"]), str(row["key"]))
        for row in map(json.loads, lines[CLOSE_OUT_PUBLISHED_LINES:])
    }
    assert appended == CLOSE_OUT_D9_PAIRS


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
            assert event["provider"] in (*data.PROVIDERS, *data.ADDED_PROVIDERS)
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
        if e.get("arm", "after") in data.DEFAULT_ARMS  # the round's; the close-out has its own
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


def pooled_in(path: Path) -> set[tuple[str, str]]:
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        lines = (json.loads(line) for line in handle if line.strip())
        return {(str(line["query_id"]), str(line["key"])) for line in lines}


def test_every_work_the_round_pooled_has_a_grade_line_and_the_report_scores_only_full_pools() -> (
    None
):
    """Grading stopped when the inference balance ran out, so some of the round's pairs carry `-1`.
    Nothing is scored as if it were irrelevant: the round report's scored queries are the discovered
    ones with no ungraded pair, and it says how many were left out. The close-out grades those
    pages it needed in a file of its own; this is about the round's."""
    graded = data.load_grades(data.grades_path(HELD_OUT))
    pooled = pooled_in(data.works_path(HELD_OUT))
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


def test_the_close_out_leaves_no_ungraded_pair_on_a_page_its_decision_scored() -> None:
    document = json.loads(decide.OUTPUT.read_text(encoding="utf-8"))
    analysis = document["analysis_set"]

    assert analysis["arabic"]["left_out"] == {}
    assert analysis["arabic"]["scored"] == analysis["arabic"]["discovered"]
    assert document["decision"]["decided"] is True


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


@pytest.mark.parametrize("split_", [Split.HELD_OUT, Split.TUNING], ids=lambda s: s.value)
def test_a_report_of_recorded_runs_is_read_at_their_year_and_not_the_clocks(
    split_: Split, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both splits have recorded runs, so neither report asks what time it is. The tuning split
    has no discovery run of its own, and its report took the clock's year: the committed bytes
    stopped being reproduced on 2027-01-01."""

    def clock() -> datetime:
        raise AssertionError("a report of recorded runs read the clock")

    monkeypatch.setattr(report, "now", clock)
    corpus = report.Corpus(split_)

    assert corpus.now_year == 2026
    assert report.stamp(corpus).startswith("2026-")


def test_the_campaign_and_the_decision_read_a_split_at_its_runs_year_without_a_discovery() -> None:
    """The tuning split's only run is its router's. The campaign took the clock's year for it and
    the decision took year 0."""
    assert campaign.discovery_year(Split.TUNING) == 2026
    assert decide.load_evidence(Split.TUNING).now_year == 2026


def test_a_split_with_no_recorded_run_has_no_year(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(data, "ROOT", tmp_path)

    with pytest.raises(ValueError, match="no recorded run of the tuning split"):
        campaign.discovery_year(Split.TUNING)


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


def test_the_decision_is_reproduced_from_the_committed_evidence(tmp_path: Path) -> None:
    """Regenerating the decision gives the committed bytes: nothing in it was edited, and none of
    it came from a file that has since changed."""
    regenerated = decide.write(decide.build(HELD_OUT), tmp_path / "decision.json")

    assert regenerated.read_bytes() == decide.OUTPUT.read_bytes()


def test_the_plan_production_runs_is_the_plan_the_decision_chose() -> None:
    """A plan change without evidence, or evidence without a plan change, fails here.

    The sources the pre-registered selection chose are exactly the sources production consults, the
    Arabic-native source is the only Arabic one, and everything else in the stack is parked."""
    document = json.loads(decide.OUTPUT.read_text(encoding="utf-8"))["decision"]
    chosen = {source.rsplit("-", 1)[0] for source in document["D2_sources"]}
    chosen_by_language = {
        (source.rsplit("-", 1)[0], source.rsplit("-", 1)[1]) for source in document["D2_sources"]
    }

    consulted = {(policy.provider, policy.language) for policy in (*plans.PRIMARY, *plans.NATIVE)}
    parked = {policy.provider for policy in plans.PARKED}
    enrichment = {policy.provider for policy in plans.ENRICHMENT}

    assert consulted == chosen_by_language
    assert parked | enrichment == {*data.PROVIDERS, *data.ADDED_PROVIDERS} - chosen
    assert enrichment == set(data.ADDED_PROVIDERS)
    assert document["D1_language_agnostic_retrieval"] is True


def test_the_decision_was_made_by_the_preregistered_rules() -> None:
    document = json.loads(decide.OUTPUT.read_text(encoding="utf-8"))

    assert document["provenance"]["preregistration_sha256"]
    assert document["decision"]["the_reranked_page_governs"] is True
    cross = document["reranked_selection"]
    assert cross["agreement"] >= decide.AGREEMENT_FLOOR or cross["chosen"] in cross["non_inferior"]
    assert cross["chosen"] == document["decision"]["chosen"]
    assert set(document["confirmatory"]["tests"]) == {"A5", "A1", "A2", "A3", "A4"}
