"""§10.7's free-stack campaign harness, run end to end over recorded provider responses.

`discover` asks six providers twice per query — once the way the stack shipped, once through
the planner and fusion — and `grade` scores every pooled (query, work) pair blind. The
committed campaign is what measured the vendors; these tests hold the harness to what its
docstrings promise: that both arms ask every provider, that a provider which fails is
recorded by class rather than dropped, that the pool includes works fusion pushed below the
cut, and that a resumed grading run does not grade a pair twice.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx2
import pytest

from config.base import AppSettings
from tests.tools.recorded import RecordedModel, RecordedWeb, install
from tools import free_stack_retrieval as campaign
from tools.paper_retrieval_comparison import Limiter

PROVIDERS = ("openalex", "doaj", "crossref", "pubmed", "arxiv", "springer")


def _unpaced() -> dict[str, Limiter]:
    return {name: Limiter(0) for name in PROVIDERS}


def _keyed(settings: AppSettings) -> AppSettings:
    return settings.model_copy(
        update={
            "springer_nature_api_key": "springer-recorded",
            "pubmed_api_key": "pubmed-recorded",
            "openalex_api_key": "openalex-recorded",
            "crossref_contact_email": "research@eulen.test",
        }
    )


def _grades_for(body: dict[str, Any]) -> str:
    """A grade per candidate the grader was actually shown, highest for the first."""
    prompt = body["messages"][0]["content"]
    shown = sorted({int(index) for index in re.findall(r"^\[(\d+)\]", prompt, re.M)})
    return json.dumps({"grades": [{"i": i, "g": 3 if i == 0 else 1} for i in shown]})


class TestTheBeforeArm:
    async def test_every_provider_is_asked_the_shipping_way(self, settings: AppSettings) -> None:
        web = RecordedWeb()
        async with web.client() as client:
            found = await campaign.discover_before(
                client,
                _keyed(settings),
                text="photosynthesis in plants",
                language="en",
                limiters=_unpaced(),
            )

        assert found.arm == "before"
        # PubMed is two calls: the search, then the fetch of what it found.
        assert found.calls == 7
        assert found.errors == 0
        assert set(found.per_provider) == set(PROVIDERS)
        assert all(found.per_provider[name] for name in PROVIDERS)
        # Concatenated in declaration order and cut at the arm's depth, with no re-sorting.
        assert found.works[0].key == found.per_provider["openalex"][0].key
        assert len(found.works) <= campaign.LIMIT
        # The student's sentence, unmodified, in each provider's own parameter.
        openalex = next(r for r in web.requests if r.url.host == "api.openalex.org")
        assert openalex.url.params["search"] == "photosynthesis in plants"
        assert openalex.url.params["filter"] == "has_abstract:true"
        arxiv = next(r for r in web.requests if r.url.host == "export.arxiv.org")
        assert arxiv.url.params["search_query"] == "all:photosynthesis in plants"
        pubmed = next(r for r in web.requests if r.url.path.endswith("esearch.fcgi"))
        assert pubmed.url.params["api_key"] == "pubmed-recorded"

    async def test_arabic_restricts_by_language_where_the_provider_could(
        self, settings: AppSettings
    ) -> None:
        web = RecordedWeb()
        async with web.client() as client:
            await campaign.discover_before(
                client, _keyed(settings), text="التمثيل الضوئي", language="ar", limiters=_unpaced()
            )

        openalex = next(r for r in web.requests if r.url.host == "api.openalex.org")
        assert openalex.url.params["filter"] == "has_abstract:true,language:ar"
        doaj = next(r for r in web.requests if r.url.host == "doaj.org")
        assert "bibjson.journal.language" in doaj.url.path

    async def test_a_refusing_provider_contributes_nothing_and_is_not_an_error(
        self, settings: AppSettings
    ) -> None:
        """The shipping stack read a non-200 as an empty list, and so does the arm that
        reproduces it; only an exception is a failure."""
        refused = dict.fromkeys(
            (
                "api.openalex.org",
                "doaj.org",
                "api.crossref.org",
                "export.arxiv.org",
                "api.springernature.com",
            ),
            503,
        )
        web = RecordedWeb(refuse=refused)
        async with web.client() as client:
            found = await campaign.discover_before(
                client, _keyed(settings), text="q", language="en", limiters=_unpaced()
            )

        assert found.errors == 0
        assert {name: len(works) for name, works in found.per_provider.items()} == {
            "openalex": 0,
            "doaj": 0,
            "crossref": 0,
            "pubmed": 1,
            "arxiv": 0,
            "springer": 0,
        }

    async def test_pubmed_stops_when_its_search_fails_or_finds_nothing(
        self, settings: AppSettings
    ) -> None:
        def nothing(request: httpx2.Request) -> httpx2.Response:
            if request.url.path.endswith("esearch.fcgi"):
                return httpx2.Response(200, json={"esearchresult": {"idlist": []}})
            return httpx2.Response(500)

        for web in (
            RecordedWeb(extra={"eutils.ncbi.nlm.nih.gov": nothing}),
            RecordedWeb(refuse={"eutils.ncbi.nlm.nih.gov": 429}),
        ):
            async with web.client() as client:
                found = await campaign.discover_before(
                    client, _keyed(settings), text="q", language="en", limiters=_unpaced()
                )
            assert found.per_provider["pubmed"] == []
            assert web.hosts().count("eutils.ncbi.nlm.nih.gov") == 1

    async def test_a_failed_fetch_after_a_search_is_empty(self, settings: AppSettings) -> None:
        def fetch_fails(request: httpx2.Request) -> httpx2.Response:
            if request.url.path.endswith("esearch.fcgi"):
                return httpx2.Response(200, json={"esearchresult": {"idlist": ["1"]}})
            return httpx2.Response(502)

        web = RecordedWeb(extra={"eutils.ncbi.nlm.nih.gov": fetch_fails})
        async with web.client() as client:
            found = await campaign.discover_before(
                client, _keyed(settings), text="q", language="en", limiters=_unpaced()
            )
        assert found.per_provider["pubmed"] == []
        assert found.calls == 7

    async def test_springer_without_a_key_is_not_asked(self, settings: AppSettings) -> None:
        unkeyed = _keyed(settings).model_copy(update={"springer_nature_api_key": None})
        web = RecordedWeb()
        async with web.client() as client:
            found = await campaign.discover_before(
                client, unkeyed, text="q", language="en", limiters=_unpaced()
            )
        assert "api.springernature.com" not in web.hosts()
        assert found.per_provider["springer"] == []
        assert found.calls == 6

    async def test_an_exception_is_recorded_by_class_not_by_message(
        self, settings: AppSettings
    ) -> None:
        def broken(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ConnectError("the response body a scrubber would have to catch")

        web = RecordedWeb(extra={"doaj.org": broken})
        async with web.client() as client:
            found = await campaign.discover_before(
                client, _keyed(settings), text="q", language="en", limiters=_unpaced()
            )
        assert found.errors == 1
        assert found.failures == {"doaj": "ConnectError"}
        assert "doaj" not in found.per_provider


class TestTheAfterArm:
    async def test_the_planner_decides_who_is_asked_and_fusion_orders_it(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        keyed = _keyed(settings)
        web = RecordedWeb()
        monkeypatch.setattr(campaign, "load_settings", lambda: keyed)
        install(monkeypatch, web)

        async with web.client() as client:
            providers = _providers(client, keyed)
            found = await campaign.discover_after(
                client,
                keyed,
                providers,
                text="photosynthesis in plants",
                language="en",
                translated=(),
                limiters=_unpaced(),
            )

        assert found.arm == "after"
        assert found.errors == 0
        assert found.calls == len(found.per_provider)
        assert found.works
        assert {work.key for work in found.works} <= {
            work.key for works in found.per_provider.values() for work in works
        }

    async def test_a_provider_that_raises_is_recorded_and_the_rest_are_fused(
        self, settings: AppSettings
    ) -> None:
        keyed = _keyed(settings)

        def broken(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ReadTimeout("slow")

        web = RecordedWeb(extra={"api.openalex.org": broken})
        async with web.client() as client:
            found = await campaign.discover_after(
                client,
                keyed,
                _providers(client, keyed),
                text="photosynthesis in plants",
                language="en",
                translated=(),
                limiters=_unpaced(),
            )

        assert found.errors == 1
        assert set(found.failures) == {"openalex"}
        assert found.works


def _providers(client: httpx2.AsyncClient, settings: AppSettings) -> tuple[Any, ...]:
    from eulen.knowledge.external.providers.arxiv import ArxivProvider
    from eulen.knowledge.external.providers.crossref import CrossrefProvider
    from eulen.knowledge.external.providers.doaj import DoajProvider
    from eulen.knowledge.external.providers.openalex import OpenAlexProvider
    from eulen.knowledge.external.providers.pubmed import PubMedProvider
    from eulen.knowledge.external.providers.springer import SpringerProvider

    return (
        OpenAlexProvider(
            client, api_key=settings.openalex_api_key, mailto=settings.crossref_contact_email
        ),
        DoajProvider(client),
        CrossrefProvider(client, contact_email=settings.crossref_contact_email),
        PubMedProvider(
            client, api_key=settings.pubmed_api_key, contact_email=settings.crossref_contact_email
        ),
        ArxivProvider(client),
        SpringerProvider(client, api_key=settings.springer_nature_api_key),
    )


class TestTheCampaign:
    def test_discover_then_grade_then_report(
        self, settings: AppSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        keyed = _keyed(settings)
        web = RecordedWeb()
        model = RecordedModel(answer=_grades_for)
        monkeypatch.setattr(campaign, "load_settings", lambda: keyed)
        monkeypatch.setattr(campaign, "RATES", dict.fromkeys(PROVIDERS, 0.0))
        monkeypatch.setattr(campaign, "RAW", tmp_path / "raw.jsonl")
        monkeypatch.setattr(campaign, "GRADES", tmp_path / "grades.jsonl")
        monkeypatch.setattr(campaign, "OUTPUT", tmp_path / "report.json")
        install(monkeypatch, web, model)

        assert campaign.main(["discover", "--limit-queries", "1"]) == 0

        lines = (tmp_path / "raw.jsonl").read_text(encoding="utf-8").splitlines()
        assert json.loads(lines[0]) == {"_set": "free-stack-raw-v1", "_limit": campaign.LIMIT}
        records = [json.loads(line) for line in lines[1:]]
        # One English and one Arabic query, each through both arms.
        assert sorted((r["language"], r["arm"]) for r in records) == [
            ("ar", "after"),
            ("ar", "before"),
            ("en", "after"),
            ("en", "before"),
        ]
        assert all(r["query_id"] for r in records)

        assert campaign.main(["grade"]) == 0
        graded = [
            json.loads(line)
            for line in (tmp_path / "grades.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        pooled = {
            (r["query_id"], work["key"])
            for r in records
            for works in (r["works"], *r["per_provider"].values())
            for work in works
        }
        # Every pooled pair graded exactly once, including works only a provider list holds.
        assert {(g["query_id"], g["key"]) for g in graded} == pooled
        assert len(graded) == len(pooled)
        assert {g["grade"] for g in graded} <= {1, 3}
        assert model.requests

        # A resumed run grades nothing twice and asks the model nothing.
        asked = len(model.requests)
        assert campaign.main(["grade"]) == 0
        assert len(model.requests) == asked
        assert len((tmp_path / "grades.jsonl").read_text(encoding="utf-8").splitlines()) == len(
            graded
        )

        assert campaign.main(["report"]) == 0
        report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
        assert set(report["summary"]) == {"en", "ar"}
        for language in ("en", "ar"):
            assert report["summary"][language]["queries"] == 1
