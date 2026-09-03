"""§32.13's reference lane: the TEI parse, and the scope that keeps it away from textbooks.

**"Scholarly-article input only, never textbooks"** is asserted structurally rather than by
reading a comment: `batch.py` — the book-library pipeline — contains no call to this module, so
a textbook cannot reach Grobid by any path. That assertion is the last test here, and it is on
the source tree, because a scope enforced by absence stops being enforced the moment somebody
adds an import.

The TEI cases run against a recorded response rather than a live service, which is what §29.3
means by exercising a dependency against fixtures in CI and a live instance in staging.
"""

from __future__ import annotations

import ast

import httpx2

from eulen.knowledge.ingestion.grobid import (
    CONSOLIDATE_NONE,
    PROCESS_REFERENCES,
    GrobidClient,
    parse_tei,
)
from tests.conftest import REPOSITORY_ROOT

TEI = """<?xml version="1.0" encoding="UTF-8"?>
<TEI xmlns="http://www.tei-c.org/ns/1.0">
  <text><back><listBibl>
    <biblStruct>
      <analytic>
        <title level="a" type="main">Photosynthesis in arid climates</title>
        <author><persName><forename>Nadia</forename><surname>Haddad</surname></persName></author>
        <author><persName><forename>Layth</forename><surname>Nasser</surname></persName></author>
        <idno type="DOI">10.1000/arid.2021</idno>
      </analytic>
      <monogr>
        <title level="j">Journal of Plant Physiology</title>
        <imprint><date type="published" when="2021-06-01"/></imprint>
      </monogr>
      <note type="raw">Haddad N., Nasser L. Photosynthesis in arid climates.
        J Plant Phys 2021.</note>
    </biblStruct>
    <biblStruct>
      <analytic><title level="a" type="main">Cell wall biogenesis</title></analytic>
      <monogr><imprint><date type="published" when="2019"/></imprint></monogr>
    </biblStruct>
  </listBibl></back></text>
</TEI>
"""


def test_a_reference_list_is_parsed_into_records() -> None:
    references = parse_tei(TEI)

    assert len(references) == 2
    assert references[0].title == "Photosynthesis in arid climates"
    assert references[0].doi == "10.1000/arid.2021"
    assert references[0].journal == "Journal of Plant Physiology"
    assert references[0].year == "2021"


def test_authors_are_kept_in_order_with_their_forenames() -> None:
    """What a BibTeX or RIS export renders (§16.4). A surname alone is not a citation."""
    assert parse_tei(TEI)[0].authors == ("Nadia Haddad", "Layth Nasser")


def test_the_raw_reference_is_kept_verbatim() -> None:
    """§10.12's discipline applied here: an entry Grobid parsed imperfectly is still quotable
    against what the document actually says, and an export offering only the parsed fields
    would silently lose everything the parse missed."""
    assert "J Plant Phys 2021" in parse_tei(TEI)[0].raw


def test_a_record_with_nothing_identifying_is_dropped() -> None:
    """A `biblStruct` with no title, no DOI and no raw text is a parse that found a container
    and no reference. Keeping it would put an empty row in a student's bibliography."""
    empty = TEI.replace(
        '<analytic><title level="a" type="main">Cell wall biogenesis</title></analytic>',
        "<analytic></analytic>",
    )

    assert len(parse_tei(empty)) == 1


def test_unparseable_tei_yields_nothing_rather_than_raising() -> None:
    """A missing bibliography is an absent export affordance, never a failed ingestion."""
    assert parse_tei("<TEI><unclosed>") == ()


def test_an_external_entity_is_not_resolved() -> None:
    """The same posture §21.4 takes to fetched HTML, applied to a service's XML answer.

    A TEI response is data from another service; a parser that resolved entities would fetch
    whatever the document named, from inside the ingestion worker.
    """
    hostile = (
        '<?xml version="1.0"?><!DOCTYPE t [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
        '<TEI xmlns="http://www.tei-c.org/ns/1.0"><biblStruct>'
        '<analytic><title level="a">&x;</title></analytic></biblStruct></TEI>'
    )

    references = parse_tei(hostile)

    assert all("root:" not in reference.title for reference in references)


# ------------------------------------------------------------------- the client ---


def test_an_unconfigured_service_is_unavailable_rather_than_broken() -> None:
    """§32.44: configuration is not availability, and an absent Grobid removes an export
    affordance rather than failing an upload."""
    client = GrobidClient(None, httpx2.AsyncClient(), timeout_seconds=1.0)

    assert not client.available()


async def test_an_unconfigured_service_returns_no_references() -> None:
    client = GrobidClient(None, httpx2.AsyncClient(), timeout_seconds=1.0)

    assert await client.references(b"%PDF-1.4") == ()


async def test_the_client_posts_to_the_reference_endpoint_only() -> None:
    """§32.13 scopes Grobid to the reference lane.

    A client that could reach the full-text endpoint would be a second document parser sitting
    beside §32.12's, resolving nothing and diverging quietly.
    """
    seen: dict[str, str] = {}

    async def handler(request: httpx2.Request) -> httpx2.Response:
        seen["url"] = str(request.url)
        seen["body"] = request.content.decode("utf-8", errors="replace")
        return httpx2.Response(200, text=TEI)

    transport = httpx2.MockTransport(handler)
    async with httpx2.AsyncClient(transport=transport) as http:
        client = GrobidClient("https://grobid.internal", http, timeout_seconds=5.0)
        references = await client.references(b"%PDF-1.4 pretend")

    assert seen["url"].endswith(PROCESS_REFERENCES)
    assert CONSOLIDATE_NONE in seen["body"]
    assert len(references) == 2


async def test_a_refused_document_yields_no_references() -> None:
    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http:
        client = GrobidClient("https://grobid.internal", http, timeout_seconds=5.0)

        assert await client.references(b"%PDF-1.4") == ()


async def test_an_unreachable_service_yields_no_references() -> None:
    """Every failure mode means the same thing to the caller: this document has no extracted
    bibliography. Raising would make an optional affordance able to fail an ingestion."""

    async def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http:
        client = GrobidClient("https://grobid.internal", http, timeout_seconds=5.0)

        assert await client.references(b"%PDF-1.4") == ()


# ------------------------------------------------------------------------- scope ---


def test_the_book_library_pipeline_cannot_reach_grobid() -> None:
    """§32.13: "Scholarly-article input only, never textbooks."

    Enforced by absence rather than by a check, which only stays true while something asserts
    the absence — a scope somebody can undo with one convenient import is not a scope.
    """
    source = (REPOSITORY_ROOT / "eulen" / "knowledge" / "ingestion" / "batch.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)

    imported = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }

    assert not [module for module in imported if "grobid" in module]
    assert "GrobidClient" not in source
    assert "references(" not in source


def test_the_scope_note_is_present_in_the_batch_module() -> None:
    """The absence above is only legible if the reason for it is written down where a reader
    would otherwise add the import."""
    source = (REPOSITORY_ROOT / "eulen" / "knowledge" / "ingestion" / "batch.py").read_text(
        encoding="utf-8"
    )

    assert "Grobid is not reachable from here" in source
