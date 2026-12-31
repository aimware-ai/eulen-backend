"""§10.7's per-provider shape probe, run over recorded provider responses.

The probe's evidence is the vendor's own total, the rows returned and how many Eulen would
keep, per provider per query shape. These tests hold it to that: every shape is asked in the
shape its label claims, a refusal is recorded with its status and body rather than dropped, and
the OpenAlex credit cost is read from the vendor's header rather than assumed.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx2
import pytest

from config.base import AppSettings
from tests.eulen.knowledge.external.test_providers import DOAJ_ARTICLE, OPENALEX_WORK, PMC_XML
from tests.tools.recorded import CROSSREF_ITEM, CROSSREF_RETRACTED, RecordedWeb, install
from tools import free_stack_probe as probe


def _answering(web: RecordedWeb) -> RecordedWeb:
    """The recorded providers, with the totals and headers each vendor reports."""

    def openalex(request: httpx2.Request) -> httpx2.Response:
        results = [OPENALEX_WORK, {**OPENALEX_WORK, "language": "ar"}]
        return httpx2.Response(
            200,
            json={"meta": {"count": 1234}, "results": results},
            headers={"x-ratelimit-credits-used": "2"},
        )

    def doaj(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, json={"results": [DOAJ_ARTICLE]}, headers={"x-total-count": "57"}
        )

    def crossref(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={"message": {"total-results": 99, "items": [CROSSREF_ITEM, CROSSREF_RETRACTED]}},
        )

    def pubmed(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("esearch.fcgi"):
            term = request.url.params["term"]
            found = [] if "AND" in term.split(")")[0] else ["1", "2"]
            return httpx2.Response(
                200, json={"esearchresult": {"count": "4000000", "idlist": found}}
            )
        return httpx2.Response(200, text=PMC_XML)

    web.extra.update(
        {
            "api.openalex.org": openalex,
            "doaj.org": doaj,
            "api.crossref.org": crossref,
            "eutils.ncbi.nlm.nih.gov": pubmed,
        }
    )
    return web


@pytest.fixture
def keyed(settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AppSettings:
    configured = settings.model_copy(
        update={
            "openalex_api_key": "openalex-recorded",
            "pubmed_api_key": "pubmed-recorded",
            "springer_nature_api_key": "springer-recorded",
            "crossref_contact_email": "research@eulen.test",
        }
    )
    monkeypatch.setattr(probe, "load_settings", lambda: configured)
    monkeypatch.setattr(probe, "RATES", dict.fromkeys(probe.RATES, 0.0))
    monkeypatch.setattr(probe, "OUTPUT", tmp_path / "probes.json")
    return configured


def test_every_provider_is_probed_under_every_shape(
    keyed: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    web = _answering(RecordedWeb())
    install(monkeypatch, web)

    assert probe.main(["--per-language", "1"]) == 0

    document = json.loads(probe.OUTPUT.read_text(encoding="utf-8"))
    assert document["_sample"]["source"] == "eval/websearch/queries-v1.json"
    by = {(p["provider"], p["language"]): p for p in document["probes"]}
    assert set(by) == {(name, lang) for name in probe.RATES for lang in ("en", "ar")}

    # The language filter is an Arabic-only shape: English gets four, Arabic five.
    assert len(by[("openalex", "en")]["shapes"]) == 4
    assert len(by[("openalex", "ar")]["shapes"]) == 5
    # 2 credits per OpenAlex call, read from the vendor's header.
    assert document["_openalex_credits_used"] == 2 * 9
    shipping = by[("openalex", "en")]["shapes"][0]
    assert shipping["shape"].startswith("shipping (sentence + has_abstract)")
    assert (shipping["total"], shipping["returned"], shipping["kept"]) == (1234, 2, 2)
    assert shipping["arabic_rows"] == 1

    doaj = by[("doaj", "ar")]["shapes"][0]
    assert "bibjson.journal.language:ar" in doaj["shape"]
    assert (doaj["total"], doaj["returned"], doaj["kept"]) == (57, 1, 1)

    crossref = by[("crossref", "en")]["shapes"]
    assert [shape["shape"].split(" :: ")[0] for shape in crossref] == [
        "shipping (query=)",
        "bibliographic",
    ]
    # A retraction reported without an abstract is no candidate, so it is not kept.
    assert (crossref[0]["total"], crossref[0]["returned"], crossref[0]["kept"]) == (99, 2, 1)

    pubmed = by[("pubmed", "en")]["shapes"]
    assert pubmed[0]["returned"] == 2
    assert pubmed[0]["kept"] >= 1
    # A search that found nothing fetches nothing.
    assert pubmed[1]["returned"] == 0
    assert pubmed[1]["kept"] == 0
    assert pubmed[2]["total"] == 4_000_000

    arxiv = by[("arxiv", "en")]["shapes"]
    assert arxiv[0]["returned"] == arxiv[0]["total"] >= 1
    springer = by[("springer", "en")]["shapes"]
    assert springer[0]["kept"] == 1
    springer_request = next(r for r in web.requests if r.url.host == "api.springernature.com")
    assert springer_request.url.params["api_key"] == "springer-recorded"


def test_a_refusal_keeps_its_status_and_body(
    keyed: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    hosts = (
        "api.openalex.org",
        "doaj.org",
        "api.crossref.org",
        "eutils.ncbi.nlm.nih.gov",
        "export.arxiv.org",
        "api.springernature.com",
    )
    install(monkeypatch, RecordedWeb(refuse=dict.fromkeys(hosts, 403)))

    assert probe.main(["--per-language", "1", "--providers", ",".join(probe.RATES)]) == 0

    document = json.loads(probe.OUTPUT.read_text(encoding="utf-8"))
    shapes = [shape for p in document["probes"] for shape in p["shapes"]]
    assert {shape["status"] for shape in shapes} == {403}
    assert all(shape["error"] for shape in shapes)
    assert all(shape["returned"] == 0 for shape in shapes)
    assert document["_openalex_credits_used"] == 0


def test_an_empty_arxiv_refusal_is_still_an_error(
    keyed: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    web = RecordedWeb(extra={"export.arxiv.org": lambda request: httpx2.Response(503)})
    install(monkeypatch, web)

    assert probe.main(["--per-language", "1", "--providers", "arxiv"]) == 0

    document = json.loads(probe.OUTPUT.read_text(encoding="utf-8"))
    assert {p["provider"] for p in document["probes"]} == {"arxiv"}
    assert {s["error"] for p in document["probes"] for s in p["shapes"]} == {"(empty body)"}


def test_an_unknown_provider_is_refused(keyed: AppSettings) -> None:
    with pytest.raises(SystemExit):
        probe.main(["--providers", "openalex,scholar"])
    assert not probe.OUTPUT.exists()


def test_the_sample_is_evenly_spaced_and_reproducible() -> None:
    chosen = probe.sample_queries(5)
    assert [row["id"] for row in chosen] == [
        "en-01",
        "en-11",
        "en-21",
        "en-31",
        "en-41",
        "ar-01",
        "ar-11",
        "ar-21",
        "ar-31",
        "ar-41",
    ]
    assert probe.sample_queries(5) == chosen


def test_content_terms_are_the_longest_words_without_punctuation() -> None:
    assert probe.content_terms("What is the loop of Henle? (nephron)", limit=3) == [
        "nephron",
        "Henle",
        "What",
    ]


def test_a_failed_fetch_after_a_search_is_recorded(
    keyed: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def search_then_fail(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("esearch.fcgi"):
            return httpx2.Response(200, json={"esearchresult": {"count": "3", "idlist": ["1"]}})
        return httpx2.Response(502, text="bad gateway")

    install(monkeypatch, RecordedWeb(extra={"eutils.ncbi.nlm.nih.gov": search_then_fail}))

    assert probe.main(["--per-language", "1", "--providers", "pubmed"]) == 0

    document = json.loads(probe.OUTPUT.read_text(encoding="utf-8"))
    shapes = [shape for p in document["probes"] for shape in p["shapes"]]
    assert {shape["error"] for shape in shapes} == {"efetch 502: bad gateway"}
    assert {(shape["returned"], shape["kept"]) for shape in shapes} == {(1, 0)}
