"""What a DOI or a web address is, for a reference a student adds themselves (§16.1)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast

import httpx2
import pytest

from eulen.knowledge.external import works
from eulen.knowledge.external.boundary import Judgement, RawResponse
from eulen.knowledge.external.fetch import AuthenticationWallError, FetchLadder
from eulen.knowledge.external.pacing import PacingDecision, ProviderPacer
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from eulen.knowledge.external.providers.datacite import DataCiteProvider
from eulen.knowledge.external.reader import MarkupReader
from eulen.knowledge.external.works import LookupFailure, Name, WorkFinder, WorkKind

ARTICLE: dict[str, Any] = {
    "type": "journal-article",
    "title": ["The role of <i>Escherichia coli</i>"],
    "author": [
        {"given": "Lina", "family": "Haddad"},
        {"name": "The Gut Consortium"},
    ],
    "container-title": ["Gut"],
    "volume": "12",
    "issue": "3",
    "page": "45-67",
    "publisher": "BMJ",
    "published-print": {"date-parts": [[2020, 3]]},
    "published": {"date-parts": [[2019, 11, 2]]},
}
PAGE = """<html><head><title>Photosynthesis | Plant Notes</title>
<meta property="og:site_name" content="Plant Notes">
<meta name="author" content="Omar Nasser">
<meta property="article:published_time" content="2024-03-02">
</head><body><h1>Photosynthesis</h1><p>Leaves make sugar from light.</p></body></html>"""


class Pacer:
    def __init__(self, allowed: bool = True) -> None:
        self.allowed = allowed

    @asynccontextmanager
    async def reserve(
        self, vendor: str, *, timeout_seconds: float
    ) -> AsyncIterator[PacingDecision]:
        yield PacingDecision(allowed=self.allowed)


class Ladder:
    def __init__(self, answer: RawResponse | Exception | None = None) -> None:
        self.answer = answer
        self.fetched: list[str] = []

    async def fetch(self, url: str, *, meter: object) -> RawResponse:
        self.fetched.append(url)
        if isinstance(self.answer, Exception):
            raise self.answer
        assert self.answer is not None
        return self.answer


class Reader:
    async def run(self, function: Any, argument: Any) -> Any:
        return function(argument)


def page(body: str = PAGE, *, judgement: Judgement | None = None) -> RawResponse:
    return RawResponse(
        url="https://plants.example.org/light",
        status=200,
        headers={"content-type": "text/html"},
        body=body,
        rung="impersonate",
        judgement=judgement or Judgement(),
    )


def finder(
    records: dict[str, httpx2.Response] | None = None,
    *,
    ladder: Ladder | None = None,
    pacer: Pacer | None = None,
) -> tuple[WorkFinder, list[str]]:
    asked: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        asked.append(request.url.host)
        held = (records or {}).get(request.url.host)
        if held is not None:
            return held
        if request.url.host == "api.crossref.org":
            return httpx2.Response(404, text="Resource not found.")
        return httpx2.Response(404, json={"errors": [{"status": "404", "title": "Not found"}]})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(answer))
    return (
        WorkFinder(
            crossref=CrossrefProvider(client, contact_email=None),
            datacite=DataCiteProvider(client),
            ladder=cast(FetchLadder, ladder or Ladder()),
            reader=cast(MarkupReader, Reader()),
            pacer=cast(ProviderPacer, pacer or Pacer()),
        ),
        asked,
    )


def crossref(record: dict[str, Any]) -> dict[str, httpx2.Response]:
    return {"api.crossref.org": httpx2.Response(200, json={"message": record})}


@pytest.mark.parametrize(
    "identifier", ["10.1000/ABC", "https://doi.org/10.1000/abc", "doi: 10.1000/abc"]
)
async def test_a_doi_is_answered_by_its_registrant(identifier: str) -> None:
    find, asked = finder(crossref(ARTICLE))
    work = await find.find(identifier)

    assert asked == ["api.crossref.org"]
    assert work.title == "The role of Escherichia coli"
    assert work.authors == (Name("Lina", "Haddad"), Name(literal="The Gut Consortium"))
    assert (work.kind, work.venue, work.volume, work.issue, work.pages) == (
        WorkKind.ARTICLE,
        "Gut",
        "12",
        "3",
        "45-67",
    )
    # The printed issue's date, not the earlier online one: it is what the volume belongs to.
    assert (work.year, work.published_on, work.doi) == (2020, "2020-03", "10.1000/abc")


async def test_a_book_carries_its_publisher_place_edition_and_editors() -> None:
    find, _ = finder(
        crossref(
            {
                "type": "edited-book",
                "title": ["Cells"],
                "subtitle": ["An introduction"],
                "editor": [{"given": "Rana", "family": "Aziz"}],
                "publisher": "Oxford University Press",
                "publisher-location": "Oxford",
                "edition-number": 2,
                "container-title": ["A series"],
                "issued": {"date-parts": [[2018]]},
            }
        )
    )
    work = await find.find("10.1000/book")

    assert work.title == "Cells: An introduction"
    assert (work.kind, work.venue, work.place, work.edition) == (
        WorkKind.BOOK,
        "Oxford University Press",
        "Oxford",
        "2",
    )
    assert work.editors == (Name("Rana", "Aziz"),)


async def test_datacite_answers_for_what_crossref_does_not_hold() -> None:
    record = {
        "titles": [{"title": "Rainfall data"}],
        "creators": [{"name": "Nasser, Omar", "givenName": "Omar", "familyName": "Nasser"}],
        "publicationYear": 2021,
        "publisher": {"name": "Zenodo"},
        "types": {"resourceTypeGeneral": "Dataset"},
        "dates": [{"date": "2021-05-04", "dateType": "Issued"}],
    }
    find, asked = finder(
        {"api.datacite.org": httpx2.Response(200, json={"data": {"attributes": record}})}
    )
    work = await find.find("10.5281/zenodo.1")

    assert asked == ["api.crossref.org", "api.datacite.org"]
    assert (work.kind, work.venue, work.published_on) == (WorkKind.DATASET, "Zenodo", "2021-05-04")


async def test_a_doi_nobody_holds_is_not_found() -> None:
    find, _ = finder()
    with pytest.raises(works.WorkLookupError) as refused:
        await find.find("10.1000/none")
    assert refused.value.reason is LookupFailure.NOT_FOUND


@pytest.mark.parametrize("allowed", [True, False])
async def test_a_registrant_that_did_not_answer_is_not_called_not_found(allowed: bool) -> None:
    find, _ = finder({"api.crossref.org": httpx2.Response(503)}, pacer=Pacer(allowed))
    with pytest.raises(works.WorkLookupError) as refused:
        await find.find("10.1000/abc")
    assert refused.value.reason is LookupFailure.UNAVAILABLE


async def test_a_publishers_address_is_answered_by_its_doi_without_opening_it() -> None:
    ladder = Ladder()
    find, _ = finder(crossref(ARTICLE), ladder=ladder)
    work = await find.find("https://journal.example.org/doi/full/10.1000/abc?src=x")

    assert (work.doi, ladder.fetched) == ("10.1000/abc", [])


@pytest.mark.parametrize(
    ("address", "doi"),
    [
        ("https://a.org/doi/10.1000/abc", "10.1000/abc"),
        ("https://a.org/doi/pdf/10.1000/abc.pdf", "10.1000/abc"),
        ("https://a.org/content/10.1000/abc/full", "10.1000/abc"),
        ("https://a.org/10.5/abc", None),
        ("https://a.org/news", None),
    ],
)
def test_the_doi_in_an_address(address: str, doi: str | None) -> None:
    assert works.doi_in_address(address) == doi


async def test_a_page_with_no_doi_is_described_by_its_own_tags() -> None:
    find, asked = finder(ladder=Ladder(page()))
    work = await find.find("plants.example.org/light")

    assert asked == []
    assert (work.kind, work.title, work.venue) == (
        WorkKind.WEBPAGE,
        "Photosynthesis",
        "Plant Notes",
    )
    assert work.authors == (Name(literal="Omar Nasser"),)
    assert (work.published_on, work.url) == ("2024-03-02", "https://plants.example.org/light")


async def test_an_xhtml_page_is_read_like_any_other() -> None:
    find, _ = finder(ladder=Ladder(page(f'<?xml version="1.0" encoding="utf-8"?>\n{PAGE}')))

    assert (await find.find("https://plants.example.org/light")).title == "Photosynthesis"


async def test_a_page_that_declares_a_doi_is_answered_by_the_registrant() -> None:
    body = PAGE.replace("</head>", '<meta name="citation_doi" content="10.1000/abc"></head>')
    find, _ = finder(crossref(ARTICLE), ladder=Ladder(page(body)))

    assert (await find.find("https://plants.example.org/light")).venue == "Gut"


async def test_a_page_keeps_what_it_says_where_its_doi_is_not_registered() -> None:
    body = PAGE.replace(
        "</head>",
        '<meta name="citation_doi" content="10.1000/none">'
        '<meta name="citation_title" content="Light">'
        '<meta name="citation_author" content="Nasser, Omar">'
        '<meta name="citation_journal_title" content="Leaves">'
        '<meta name="citation_firstpage" content="4"><meta name="citation_lastpage" content="9">'
        "</head>",
    )
    find, _ = finder(ladder=Ladder(page(body)))
    work = await find.find("https://plants.example.org/light")

    assert (work.title, work.kind, work.venue, work.pages, work.doi) == (
        "Light",
        WorkKind.ARTICLE,
        "Leaves",
        "4-9",
        "10.1000/none",
    )
    assert work.authors == (Name("Omar", "Nasser"),)


@pytest.mark.parametrize(
    "ladder",
    [
        Ladder(AuthenticationWallError("locked")),
        Ladder(page(judgement=Judgement(refused="too large"))),
        Ladder(page("<html><body><p>Nothing</p></body></html>")),
        Ladder(page("<iframe>html")),
        Ladder(page("")),
    ],
)
async def test_a_page_that_cannot_be_read_says_so(ladder: Ladder) -> None:
    find, _ = finder(ladder=ladder)
    with pytest.raises(works.WorkLookupError) as refused:
        await find.find("https://plants.example.org/light")
    assert refused.value.reason is LookupFailure.UNAVAILABLE


@pytest.mark.parametrize(
    "identifier", ["not a link", "http://127.0.0.1/admin", "file:///etc/passwd"]
)
async def test_what_is_neither_a_doi_nor_an_open_address_is_refused(identifier: str) -> None:
    ladder = Ladder(page())
    find, _ = finder(ladder=ladder)
    with pytest.raises(works.WorkLookupError) as refused:
        await find.find(identifier)

    assert (refused.value.reason, ladder.fetched) == (LookupFailure.NOT_RECOGNISED, [])


@pytest.mark.parametrize(
    ("address", "key"),
    [
        ("https://a.org/doi/full/10.1000/abc", "doi:10.1000/abc"),
        ("https://pubmed.ncbi.nlm.nih.gov/31072562/", "pmid:31072562"),
        ("https://pmc.ncbi.nlm.nih.gov/articles/PMC123/", "pmcid:123"),
        ("https://www.ncbi.nlm.nih.gov/pmc/articles/PMC123/pdf/a.pdf", "pmcid:123"),
        ("https://arxiv.org/pdf/2101.00001v3", "doi:10.48550/arxiv.2101.00001"),
        ("https://arxiv.org/abs/hep-th/9901001", "doi:10.48550/arxiv.hep-th/9901001"),
        ("https://a.org/news/31072562", None),
        (
            "https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0123456",
            "doi:10.1371/journal.pone.0123456",
        ),
        (
            "https://journals.plos.org/plosone/article/file?type=printable"
            "&id=10.1371%2Fjournal.pone.0123456",
            "doi:10.1371/journal.pone.0123456",
        ),
        ("https://a.org/news?cites=10.1371/journal.pone.0123456", None),
        ("https://link.springer.com/article/10.1007/s1-2/fulltext.html", "doi:10.1007/s1-2"),
        ("https://b.biomedcentral.com/articles/10.1186/s1-2/figures/1", "doi:10.1186/s1-2"),
        ("https://europepmc.org/article/MED/31072562", "pmid:31072562"),
        ("https://europepmc.org/article/PMC/PMC123", "pmcid:123"),
        ("https://europepmc.org/articles/PMC123", "pmcid:123"),
        ("https://www.ncbi.nlm.nih.gov/pubmed/31072562", "pmid:31072562"),
        ("https://export.arxiv.org/abs/2101.00001", "doi:10.48550/arxiv.2101.00001"),
    ],
)
def test_an_address_names_the_paper_it_is_a_page_of(address: str, key: str | None) -> None:
    readings = works.paper_at(address)

    assert (readings[0].key if readings else None) == key


@pytest.mark.parametrize(
    ("address", "readings"),
    [
        (
            "https://www.biorxiv.org/content/10.64898/2026.01.02.123456v1",
            ["10.64898/2026.01.02.123456v1", "10.64898/2026.01.02.123456"],
        ),
        (
            "https://www.biorxiv.org/content/10.1101/2020.01.02.123456v2.full.pdf+html",
            ["10.1101/2020.01.02.123456v2", "10.1101/2020.01.02.123456"],
        ),
        *(
            (
                f"https://www.biorxiv.org/content/{doi}v1.{tab}",
                [f"{doi}v1.{tab}", doi],
            )
            for doi in ("10.1101/2020.01.30.927871", "10.64898/2026.01.02.123456")
            for tab in (
                "supplementary-material",
                "article-metrics",
                "article-info",
                "external-links",
            )
        ),
        (
            "https://academic.oup.com/brain/advance-article/doi/10.1093/brain/awaa001/5736064",
            ["10.1093/brain/awaa001/5736064", "10.1093/brain/awaa001", "10.1093/brain"],
        ),
    ],
)
def test_an_address_that_adds_to_the_doi_is_read_every_way_it_can_be(
    address: str, readings: list[str]
) -> None:
    """What a publisher writes after a DOI cannot always be told from the DOI."""
    assert [paper.doi for paper in works.paper_at(address)] == readings
