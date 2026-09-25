"""§10.7's DOAJ investigation harness, run over recorded responses.

`probe` asks a fixed endpoint matrix and keeps every answer verbatim; `arm` asks the
production DOAJ provider the Arabic questions and refuses to call a partly-refused pass a
measurement; `measure` composes a DOAJ-inclusive arm through the production fuser and grades
only what no earlier grade covers; `record` merges another client's captures, labelled with
where they came from. Reproduction of the committed evidence is
`test_free_stack_reproduction.py`'s; these hold the network halves to their docstrings.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx2
import pytest

from config.base import AppSettings
from tests.tools.recorded import RecordedModel, RecordedWeb, install
from tools import free_stack_doaj as doaj
from tools.paper_retrieval_comparison import Work

WORK_FIELDS = {
    "rank": 0,
    "abstract": "An abstract.",
    "passage": "",
    "url": "",
    "doi": "",
    "authors": [],
    "year": None,
    "venue": "",
    "language": "ar",
}


def _work(key: str, rank: int = 0) -> dict[str, Any]:
    return {**WORK_FIELDS, "key": key, "rank": rank, "title": f"Title {key}"}


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: AppSettings) -> Path:
    """Every file the tool reads or writes, moved under `tmp_path`, and no pacing."""
    for name in ("EVIDENCE", "ARM", "NEW_GRADES", "CAMPAIGN", "CAMPAIGN_GRADES"):
        monkeypatch.setattr(doaj, name, tmp_path / f"{name.lower()}.json")
    monkeypatch.setattr(doaj, "RATE_PER_SECOND", 0.0)
    monkeypatch.setattr(doaj, "load_settings", lambda: settings)
    return tmp_path


class TestTheProbe:
    def test_one_round_records_every_answer_verbatim(
        self, isolated: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        page = "<html>" + "x" * (doaj.BODY_PREVIEW_CHARACTERS + 10) + "</html>"

        def edge(request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/":
                return httpx2.Response(200, text=page, headers={"Server": "edge"})
            if request.url.path.startswith("/api/search/journals"):
                raise httpx2.ConnectTimeout("no route")
            return httpx2.Response(403, text="<html>blocked</html>")

        web = RecordedWeb(extra={"doaj.org": edge})
        install(monkeypatch, web)

        assert doaj.main(["probe", "--spacing", "0", "--vantage", "test"]) == 0

        document = json.loads(doaj.EVIDENCE.read_text(encoding="utf-8"))
        assert document["_set"] == "free-stack-doaj-v1"
        (round_,) = document["rounds"]
        assert round_["round"] == 1
        assert round_["vantage"] == "test"
        labels = [probe["label"] for probe in round_["probes"]]
        assert labels == [endpoint.label for endpoint in doaj.probe_matrix()]
        by_label = {probe["label"]: probe for probe in round_["probes"]}
        root = by_label["root"]
        assert root["status"] == 200
        assert root["headers"]["server"] == "edge"
        assert root["body_truncated"] is True
        assert len(root["body"]) == doaj.BODY_PREVIEW_CHARACTERS
        assert root["body_bytes"] == len(page.encode())
        assert root["body_sha256"] == hashlib.sha256(page.encode()).hexdigest()
        failed = by_label["journals-search"]
        assert failed["status"] is None
        assert failed["error"].startswith("ConnectTimeout")
        assert by_label["articles-strict"]["status"] == 403
        # Every request carried the identifying agent.
        assert {r.headers["User-Agent"] for r in web.requests} == {doaj.USER_AGENT}

    def test_a_narrowed_round_asks_only_the_named_routes_and_appends(
        self, isolated: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        web = RecordedWeb()
        install(monkeypatch, web)
        assert doaj.main(["probe", "--spacing", "0"]) == 0
        asked = len(web.requests)

        assert doaj.main(["probe", "--spacing", "0", "--only", "root,articles-ascii"]) == 0

        assert len(web.requests) == asked + 2
        rounds = json.loads(doaj.EVIDENCE.read_text(encoding="utf-8"))["rounds"]
        assert [r["round"] for r in rounds] == [1, 2]
        assert [p["label"] for p in rounds[1]["probes"]] == ["root", "articles-ascii"]


class TestTheArm:
    def test_an_answered_pass_is_usable(
        self, isolated: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        web = RecordedWeb()
        install(monkeypatch, web)

        assert doaj.main(["arm", "--limit-queries", "2", "--spacing", "0"]) == 0

        lines = doaj.ARM.read_text(encoding="utf-8").splitlines()
        header = json.loads(lines[0])
        assert header["_contaminated"] == []
        assert header["_provider"] == "doaj"
        rows = [json.loads(line) for line in lines[1:]]
        assert [row["query_id"] for row in rows] == ["ar-01", "ar-02"]
        assert all(row["works"] and row["status"] is None for row in rows)
        assert set(doaj.read_arm()) == {"ar-01", "ar-02"}
        summary = json.loads(doaj.EVIDENCE.read_text(encoding="utf-8"))["arm"]
        assert summary["queries"] == 2
        assert summary["contaminated"] == []
        assert summary["queries_without_works"] == 0

    def test_one_refusal_contaminates_the_whole_pass(
        self, isolated: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        answered = 0

        def refuse_after_one(request: httpx2.Request) -> httpx2.Response:
            nonlocal answered
            answered += 1
            if answered == 1:
                return RecordedWeb().respond(request)
            return httpx2.Response(403, text="<html>blocked</html>")

        install(monkeypatch, RecordedWeb(extra={"doaj.org": refuse_after_one}))

        assert doaj.main(["arm", "--limit-queries", "2", "--spacing", "0"]) == 0

        rows = [json.loads(line) for line in doaj.ARM.read_text(encoding="utf-8").splitlines()[1:]]
        assert rows[0]["works"]
        assert rows[1] == {**rows[1], "status": 403, "error": "ProviderRejectedError", "works": []}
        # The answered half is not a measurement of DOAJ either.
        assert doaj.read_arm() == {}

    def test_a_server_failure_is_recorded_without_a_status(
        self, isolated: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install(monkeypatch, RecordedWeb(refuse={"doaj.org": 500}))

        assert doaj.main(["arm", "--limit-queries", "1", "--spacing", "0"]) == 0

        (row,) = [
            json.loads(line) for line in doaj.ARM.read_text(encoding="utf-8").splitlines()[1:]
        ]
        assert row["status"] is None
        assert row["error"] == "ProviderError"
        assert doaj.read_arm() == {"ar-01": []}

    def test_no_arm_file_is_no_arm(self, isolated: Path) -> None:
        assert doaj.read_arm() == {}


def _campaign(path: Path, rows: list[dict[str, Any]]) -> None:
    lines = [json.dumps({"_set": "free-stack-raw-v1", "_limit": 10})]
    lines += [json.dumps(row, ensure_ascii=False) for row in rows]
    lines.insert(2, "")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _arm(path: Path, works: dict[str, list[dict[str, Any]]]) -> None:
    header = {"_set": "free-stack-doaj-arm-v1", "_contaminated": []}
    lines = [json.dumps(header)]
    lines += [json.dumps({"query_id": key, "works": value}) for key, value in works.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestTheComposition:
    def test_doaj_is_composed_in_and_only_new_works_are_graded(
        self, isolated: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        openalex = [_work("doi:10.1/a", 0), _work("doi:10.1/b", 1)]
        fused = doaj.fuse_works(
            {"openalex": tuple(Work(**w) for w in openalex)}, doaj.arabic_weights()
        )
        _campaign(
            doaj.CAMPAIGN,
            [
                {
                    "arm": "after",
                    "query_id": "ar-01",
                    "language": "ar",
                    "works": [asdict(work) for work in fused],
                    "per_provider": {"openalex": openalex},
                    "failures": {"doaj": "ProviderRejectedError"},
                },
                {
                    "arm": "before",
                    "query_id": "ar-01",
                    "language": "ar",
                    "works": openalex,
                    "per_provider": {"openalex": openalex, "doaj": []},
                },
            ],
        )
        doaj.CAMPAIGN_GRADES.write_text(
            "\n".join(
                json.dumps({"query_id": "ar-01", "key": key, "grade": grade})
                for key, grade in (("doi:10.1/a", 3), ("doi:10.1/b", 0))
            )
            + "\n\n",
            encoding="utf-8",
        )
        _arm(doaj.ARM, {"ar-01": [_work("doaj:new-1", 0)]})

        model = RecordedModel(answer=lambda body: json.dumps({"grades": [{"i": 0, "g": 2}]}))
        install(monkeypatch, RecordedWeb(), model)

        assert doaj.main(["measure"]) == 0

        # The one work only DOAJ returned is the one work sent to the grader.
        (asked,) = model.requests
        assert "Title doaj:new-1" in asked["messages"][0]["content"]
        assert "Title doi:10.1/a" not in asked["messages"][0]["content"]
        (new,) = [
            json.loads(line)
            for line in doaj.NEW_GRADES.read_text(encoding="utf-8").splitlines()
            if line
        ]
        assert new == {
            "query_id": "ar-01",
            "key": "doaj:new-1",
            "grade": 2,
            "source": "doaj-composition",
            "title": "Title doaj:new-1",
        }
        section = json.loads(doaj.EVIDENCE.read_text(encoding="utf-8"))["measurement"]
        assert section["reconstruction"] == {**section["reconstruction"], "matched": 1}
        assert section["reconstruction"]["checked"] == 1
        assert section["doaj_arm"] == {"usable": True, "queries": 1}
        assert section["arms"]["after"]["precision"] == 0.5
        assert section["arms"]["after+doaj"]["returned_mean"] == 3.0
        assert section["arms"]["after+doaj"]["precision"] == round(2 / 3, 4)
        assert section["per_query"] == [
            {"query_id": "ar-01", "returned_baseline": 2, "returned_composed": 3}
        ]
        assert section["spend"]["calls"] == 1

    def test_without_a_usable_arm_the_contribution_comes_from_the_campaign(
        self, isolated: Path
    ) -> None:
        openalex = [_work("doi:10.1/a")]
        _campaign(
            doaj.CAMPAIGN,
            [
                {
                    "arm": "after",
                    "query_id": "ar-01",
                    "language": "ar",
                    "works": openalex,
                    "per_provider": {"openalex": openalex},
                    "failures": {"doaj": "ProviderRejectedError"},
                },
                {
                    "arm": "before",
                    "query_id": "ar-01",
                    "language": "ar",
                    "works": openalex,
                    "per_provider": {"openalex": openalex, "doaj": []},
                },
            ],
        )

        assert doaj.main(["measure"]) == 0

        section = json.loads(doaj.EVIDENCE.read_text(encoding="utf-8"))["measurement"]
        by_arm = section["doaj_arm"]["attribution_from_campaign"]["by_arm"]
        assert section["doaj_arm"]["usable"] is False
        assert by_arm["after"]["failures_by_type"] == {"ProviderRejectedError": 1}
        assert by_arm["before"] == {
            "discoveries": 1,
            "works_contributed": 0,
            "discoveries_listing_doaj": 1,
            "failures_by_type": {},
        }
        assert section["ceiling"]["vacant_slots_mean"] == 9.0

    def test_no_after_rows_have_no_ceiling(self) -> None:
        assert doaj.composition_ceiling([]) == {}

    def test_an_empty_arm_has_no_precision(self) -> None:
        assert doaj.precision_of((), "ar-01", {}) == 0.0

    def test_no_grades_have_no_interval(self) -> None:
        interval = doaj.proportion_interval([])
        assert interval["low"] != interval["low"]  # NaN: nothing to bound


class TestACapture:
    def test_another_clients_answers_are_merged_with_their_source(self, isolated: Path) -> None:
        capture = isolated / "capture.json"
        long_body = "{" + "a" * doaj.BODY_PREVIEW_CHARACTERS + "}"
        capture.write_text(
            json.dumps(
                [
                    {
                        "label": "articles-strict",
                        "url": "https://doaj.org/api/search/articles/x",
                        "status": 200,
                        "body": long_body,
                        "at": "2026-09-19T10:00:00+00:00",
                    },
                    {"label": "root", "url": "https://doaj.org/", "status": None},
                ]
            ),
            encoding="utf-8",
        )

        assert (
            doaj.main(["record", "--capture", str(capture), "--vantage", "a browser elsewhere"])
            == 0
        )
        assert doaj.main(["record", "--capture", str(capture), "--vantage", "again"]) == 0

        observed = json.loads(doaj.EVIDENCE.read_text(encoding="utf-8"))["cross_vantage"]
        assert [item["vantage"] for item in observed] == [
            "a browser elsewhere",
            "a browser elsewhere",
            "again",
            "again",
        ]
        first, second = observed[:2]
        assert first["status"] == 200
        assert first["captured_at"] == "2026-09-19T10:00:00+00:00"
        assert first["body_truncated"] is True
        assert first["body_characters"] == len(long_body)
        assert first["captured_by"] == "an external HTTP client, not this process"
        assert second["status"] is None
        assert second["body"] == ""


def test_an_unknown_probe_label_is_refused(isolated: Path) -> None:
    with pytest.raises(SystemExit):
        doaj.main(["probe", "--only", "root,nowhere"])
    assert not doaj.EVIDENCE.exists()
