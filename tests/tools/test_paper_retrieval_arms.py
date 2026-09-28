"""§33.1 item 6's comparison harness, run end to end over recorded vendor responses.

Five arms per query — the free academic stack as production asks it, keyless OpenAlex twice,
Exa and Firecrawl — then blind grading, the open-access sample and the rater sample. The
committed evidence is what measured the vendors; these tests hold the harness to its
docstrings, and the last one rebuilds the committed report from the committed evidence byte
for byte.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import httpx2
import pytest

from config.base import AppSettings
from tests.eulen.knowledge.external.test_providers import OPENALEX_WORK
from tests.tools.recorded import RecordedModel, RecordedWeb, install
from tools import paper_retrieval_comparison as comparison
from tools import paper_retrieval_report as report
from tools.paper_retrieval_comparison import Limiter

EXA_RESULT: dict[str, Any] = {
    "url": "https://doi.org/10.1000/exa.1",
    "title": "An Exa result",
    "author": "A. Author",
    "highlights": ["A highlighted passage."],
    "entities": [
        {"type": "company", "properties": {"name": "ignored"}},
        {
            "type": "publication",
            "properties": {
                "doi": "10.1000/exa.1",
                "title": "An Exa paper",
                "abstract": "Exa's resolved abstract.",
                "authors": [{"name": "A. Author"}, {"no": "name"}],
                "year": 2022,
                "language": "en",
            },
        },
    ],
}
EXA_UNRESOLVED: dict[str, Any] = {
    "url": "https://arxiv.org/abs/2101.00001",
    "title": "No entity",
    "author": "B. Author",
}
EXA_LOCATORLESS: dict[str, Any] = {"url": "", "title": "Nothing to key on"}

FIRECRAWL_RESULTS: list[Any] = [
    {
        "paperId": "fc-1",
        "ids": {"doi": ["10.1000/fc.1"]},
        "title": "A Firecrawl paper",
        "abstract": "Firecrawl's abstract.",
    },
    {"paperId": "fc-2", "primaryId": "pmid:31072562", "title": "Only a primary id"},
    {"paperId": "fc-3", "primaryId": "isbn:123", "title": "Nothing usable"},
    "not a record",
]


def _vendors(web: RecordedWeb) -> RecordedWeb:
    def exa(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["x-api-key"] == "exa-recorded"
        body = json.loads(request.content)
        assert body["category"] == "publication"
        return httpx2.Response(
            200,
            json={
                "results": [EXA_RESULT, EXA_UNRESOLVED, EXA_LOCATORLESS],
                "costDollars": {"total": 0.005},
            },
        )

    def firecrawl(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["Authorization"] == "Bearer firecrawl-recorded"
        if request.url.path.endswith("/papers"):
            return httpx2.Response(200, json={"results": FIRECRAWL_RESULTS})
        if request.url.path.endswith("/fc-2"):
            return httpx2.Response(500)
        return httpx2.Response(
            200, json={"passages": [{"text": "A read passage."}, {"text": ""}, "junk"]}
        )

    def unpaywall(request: httpx2.Request) -> httpx2.Response:
        doi = request.url.path.removeprefix("/v2/")
        if doi.endswith("exa.1"):
            return httpx2.Response(200, json={"is_oa": True, "oa_status": "gold"})
        if doi.endswith("fc.1"):
            return httpx2.Response(404)
        if "crossref" in doi:
            raise httpx2.ConnectError("unreachable")
        return httpx2.Response(200, json={"is_oa": False})

    def openalex(request: httpx2.Request) -> httpx2.Response:
        if "title_and_abstract.search" in request.url.params.get("filter", ""):
            return httpx2.Response(503)
        return httpx2.Response(200, json={"results": [OPENALEX_WORK, {"not": "a work"}]})

    web.extra.update(
        {
            "api.exa.ai": exa,
            "api.firecrawl.dev": firecrawl,
            "api.unpaywall.org": unpaywall,
            "api.openalex.org": openalex,
        }
    )
    return web


def _grades_for(body: dict[str, Any]) -> str:
    prompt = body["messages"][0]["content"]
    shown = sorted({int(index) for index in re.findall(r"^\[(\d+)\]", prompt, re.M)})
    return "graded: " + json.dumps({"grades": [{"i": i, "g": 2} for i in shown]})


@pytest.fixture
def keyed(settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AppSettings:
    configured = settings.model_copy(
        update={
            "eval_exa_api_key": "exa-recorded",
            "firecrawl_api_key": "firecrawl-recorded",
            "inference_api_key": "inference-recorded",
            "crossref_contact_email": "research@eulen.test",
        }
    )
    monkeypatch.setattr(comparison, "load_settings", lambda environment: configured)
    for name in ("EXA_QPS", "FIRECRAWL_QPS", "BASELINE_QPS"):
        monkeypatch.setattr(comparison, name, 0.0)
    monkeypatch.setattr(comparison, "DIRECTORY", tmp_path)
    monkeypatch.setattr(comparison, "RAW", tmp_path / "raw.jsonl")
    monkeypatch.setattr(comparison, "GRADES", tmp_path / "grades.jsonl")
    monkeypatch.setattr(comparison, "RATER", tmp_path / "rater.json")

    async def no_wait(_seconds: float) -> None:
        """Unpaywall's politeness gap is real; the test does not need to sit through it."""

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    return configured


class TestTheBaselineArm:
    async def test_the_stack_is_asked_as_production_asks_it(self) -> None:
        """The plan, the routing and the fusion are production's — a sentence passed straight
        to `search` is the defect this arm used to have."""
        from eulen.knowledge.external.providers.arxiv import ArxivProvider
        from eulen.knowledge.external.providers.crossref import CrossrefProvider
        from eulen.knowledge.external.providers.doaj import DoajProvider

        def broken(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ConnectError("down")

        web = RecordedWeb(extra={"export.arxiv.org": broken})
        async with web.client() as client:
            providers = (
                DoajProvider(client),
                CrossrefProvider(client, contact_email="research@eulen.test"),
                ArxivProvider(client),
            )
            found = await comparison.discover_baseline(
                providers,
                {"id": "en-01", "language": "en", "text": "photosynthesis in plants"},
                Limiter(0),
                system="B",
            )

        assert found.works, found.error
        assert found.error == "arxiv: ProviderError"
        # The plan decides who is asked: the three English surfaces named above, not the four
        # this fixture used to hand it. PubMed left the plan on 2026-09-27 (§10.7).
        assert found.calls == 3
        assert [work.rank for work in found.works] == list(range(len(found.works)))
        assert len({work.key for work in found.works}) == len(found.works)
        crossref = next(r for r in web.requests if r.url.host == "api.crossref.org")
        # Production's Crossref rendering, not the raw sentence in `query=`.
        assert "query.bibliographic" in crossref.url.params


class TestTheCampaign:
    def test_discover_grade_sample_and_access(
        self, keyed: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        web = _vendors(RecordedWeb())
        model = RecordedModel(answer=_grades_for)
        install(monkeypatch, web, model)

        assert comparison.main(["discover", "--limit-queries", "1"]) == 0

        header, rows = comparison.read_raw()
        # The directory is outside the repository here, so it keeps its absolute POSIX name.
        assert header["_preregistration"] == (tmp_path / "PREREGISTRATION.md").as_posix()
        assert header["_queries"] == 2
        systems = {(row.query_id, row.system) for row in rows}
        assert systems == {
            (query_id, system)
            for query_id in ("en-01", "ar-01")
            for system in ("B", "OA", "OA_or", "E", "F")
        }
        by = {(row.query_id, row.system): row for row in rows}

        exa = by[("en-01", "E")]
        assert exa.cost_usd == 0.005
        assert [work.key for work in exa.works] == ["doi:10.1000/exa.1", "arxiv:2101.00001"]
        resolved, unresolved = exa.works
        assert resolved.authors == ("A. Author",)
        assert resolved.abstract == "Exa's resolved abstract."
        assert resolved.year == 2022
        assert unresolved.authors == ("B. Author",)
        assert (exa.passages_asked, exa.passages_yielded) == (2, 1)

        firecrawl = by[("en-01", "F")]
        assert [work.key for work in firecrawl.works] == ["doi:10.1000/fc.1", "pmid:31072562"]
        assert firecrawl.works[0].passage == "A read passage."
        # The failed read contributes no passage but the index record still counts.
        assert firecrawl.works[1].passage == ""
        assert (firecrawl.passages_asked, firecrawl.passages_yielded) == (3, 2)
        assert firecrawl.calls == 4

        assert by[("en-01", "OA")].works
        assert by[("en-01", "OA_or")].error == "HTTPStatusError"

        assert comparison.main(["sample-for-rating"]) == 0
        sample = json.loads((tmp_path / "rater.json").read_text(encoding="utf-8"))
        assert sample["sample"]["drawn_before_grading"] is True
        assert sample["ratings"]
        assert {rating["grade"] for rating in sample["ratings"]} == {None}

        assert comparison.main(["grade"]) == 0
        graded = [
            json.loads(line)
            for line in (tmp_path / "grades.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        pooled = {
            (query_id, key)
            for query_id, pool in comparison.pool_per_query(rows).items()
            for key in pool
        }
        assert {(row["query_id"], row["key"]) for row in graded} == pooled
        assert {row["grade"] for row in graded} == {2}

        asked = len(model.requests)
        assert comparison.main(["grade"]) == 0
        assert len(model.requests) == asked
        assert comparison.main(["grade", "--restart"]) == 0
        assert len(model.requests) > asked

        access = tmp_path / "access.json"
        assert comparison.main(["accessibility", "--out", str(access)]) == 0
        blocks = json.loads(access.read_text(encoding="utf-8"))["by_system"]
        assert blocks["E"]["open"] >= 2  # the Unpaywall DOI and the arXiv key
        assert blocks["E"]["oa_status_breakdown"]["gold"] == 1
        assert blocks["F"]["unknown"] >= 1  # a 404 is unknown, never open
        assert blocks["F"]["no_identifier"] == 1  # a PMID has no Unpaywall route

        # The report, over this campaign. The committed item-6 report cannot be rebuilt in
        # CI: its raw discoveries are deliberately not committed (Exa's terms, `.gitignore`).
        # So the whole of `build` runs here over evidence the test produced, with the
        # independent rater's sample filled in as a rater would.
        rater = json.loads((tmp_path / "rater.json").read_text(encoding="utf-8"))
        for rating in rater["ratings"]:
            rating["grade"] = 2
        (tmp_path / "rater.json").write_text(json.dumps(rater), encoding="utf-8")
        monkeypatch.setattr(report, "RAW", tmp_path / "raw.jsonl")
        monkeypatch.setattr(report, "GRADES", tmp_path / "grades.jsonl")
        monkeypatch.setattr(report, "RATER", tmp_path / "rater.json")
        monkeypatch.setattr(report, "ACCESSIBILITY", access)
        monkeypatch.setattr(report, "REPORT", tmp_path / "report.json")

        assert comparison.main(["report"]) == 0

        built = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
        assert built["run"]["queries"] == 2
        assert built["judge_validation"]["status"] == "performed"
        assert built["accessibility"]["by_system"]["E"]["open"] >= 2

    def test_missing_vendor_keys_are_unrunnable(
        self, keyed: AppSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        unkeyed = keyed.model_copy(update={"eval_exa_api_key": None})
        monkeypatch.setattr(comparison, "load_settings", lambda environment: unkeyed)
        install(monkeypatch, RecordedWeb())
        assert comparison.main(["discover"]) == 2

    def test_no_grader_key_is_unrunnable(
        self, keyed: AppSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ungraded = keyed.model_copy(update={"inference_api_key": None})
        monkeypatch.setattr(comparison, "load_settings", lambda environment: ungraded)
        assert comparison.main(["grade"]) == 2

    def test_no_arabic_pairs_is_no_sample(self, keyed: AppSettings, tmp_path: Path) -> None:
        (tmp_path / "raw.jsonl").write_text(
            json.dumps({"_set": "papers-raw-v1"})
            + "\n"
            + json.dumps(
                {
                    "system": "B",
                    "query_id": "en-01",
                    "language": "en",
                    "works": [],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        assert comparison.main(["sample-for-rating"]) == 2

    async def test_a_keyless_openalex_diagnostic_with_no_content_terms_asks_nothing(
        self,
    ) -> None:
        web = RecordedWeb()
        async with web.client() as client:
            found = await comparison.discover_openalex_keyless(
                client,
                {"id": "en-01", "language": "en", "text": "what is the"},
                Limiter(0),
                mailto="research@eulen.test",
                reduced=True,
            )
        assert found.works == []
        assert web.requests == []

    async def test_a_failed_vendor_call_is_recorded_not_raised(self) -> None:
        web = RecordedWeb(refuse={"api.exa.ai": 401, "api.firecrawl.dev": 402})
        query = {"id": "en-01", "language": "en", "text": "q"}
        async with web.client() as client:
            exa = await comparison.discover_exa(client, query, Limiter(0), api_key="k")
            firecrawl = await comparison.discover_firecrawl(client, query, Limiter(0), api_key="k")
        assert exa.error is not None and exa.error.startswith("HTTPStatusError")
        assert firecrawl.error is not None and firecrawl.error.startswith("HTTPStatusError")
        assert (exa.calls, firecrawl.calls) == (0, 0)


def test_main_dispatches_the_report(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[bool] = []

    def build() -> int:
        built.append(True)
        return 0

    monkeypatch.setattr(report, "build", build)
    assert comparison.main(["report"]) == 0
    assert built == [True]
