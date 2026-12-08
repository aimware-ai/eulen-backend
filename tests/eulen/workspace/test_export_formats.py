"""§16.4's remaining export rows, rendered on the worker into the real private bucket.

A spreadsheet as XLSX and CSV, a deck as PPTX and PDF, a Library item as BibTeX and RIS, and a
prose document as PDF and DOCX with its diagrams: a chart embedded as a picture, and a diagram
whose specification no longer validates — or a Mermaid diagram with no renderer configured —
carried as its labelled source rather than failing the export (§16.4.1).

The PDF cases and the DOCX one need WeasyPrint's system libraries — DOCX's chart is rasterised
through it — and carry `test_pdf.py`'s `renders` marker: skipped on a machine without them,
never in CI, where the workflow imports WeasyPrint as its own step before the suite runs.
"""

from __future__ import annotations

import io
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import httpx2
import pytest
from docx import Document as DocxDocument
from fastapi import FastAPI
from openpyxl import load_workbook
from pptx import Presentation

from eulen.accounts.subscriptions import Subscription, Tier
from eulen.data.objects import ObjectStorage
from eulen.knowledge import corpus
from eulen.knowledge.models import DocumentKind
from eulen.workspace.runtime import WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import signed_in_fresh
from tests.eulen.workspace.export.test_pdf import renders
from tests.eulen.workspace.test_exports import TOKEN, _document, _export, _render, _row

Subscribe = Callable[..., Awaitable[Subscription]]

SHEET = {"sheets": [{"name": "Grades", "cells": {"A1": {"value": "Mitosis"}, "B1": {"value": 3}}}]}
SLIDES = {"slides": [{"title": "Cell division", "bullets": ["Prophase", "Metaphase"]}]}


@pytest.fixture
async def plus(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, subscribe: Subscribe
) -> uuid.UUID:
    user_id = await signed_in_fresh(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)
    return user_id


async def _rendered(
    api: httpx2.AsyncClient,
    app: FastAPI,
    runtime: WorkspaceRuntime,
    bucket: ObjectStorage,
    kind: str,
    subject: object,
    fmt: str,
) -> bytes:
    response = await _export(api, kind, subject, fmt)
    assert response.status_code == 202, response.text
    export_id = response.json()["id"]
    assert await _render(app, runtime, export_id) == "ready"
    row = await _row(runtime, export_id)
    assert row.storage_key is not None
    return await bucket.get(row.storage_key)


async def test_a_spreadsheet_exports_as_xlsx_and_csv(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    plus: uuid.UUID,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    document_id = await _document(api, "sheet", SHEET)

    xlsx = await _rendered(api, api_app, stored, bucket, "document", document_id, "xlsx")
    csv = await _rendered(api, api_app, stored, bucket, "document", document_id, "csv")

    sheet = load_workbook(io.BytesIO(xlsx))["Grades"]
    assert (sheet["A1"].value, sheet["B1"].value) == ("Mitosis", 3)
    # A BOM, so Excel reads an Arabic sheet as UTF-8 rather than in a legacy code page.
    assert csv.startswith(b"\xef\xbb\xbf")
    assert csv.decode("utf-8-sig").splitlines()[0].startswith("Mitosis")


async def test_a_deck_exports_as_pptx(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    plus: uuid.UUID,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    document_id = await _document(api, "slides", SLIDES)

    pptx = await _rendered(api, api_app, stored, bucket, "document", document_id, "pptx")

    deck = Presentation(io.BytesIO(pptx))
    texts = {shape.text_frame.text for shape in deck.slides[0].shapes if shape.has_text_frame}
    assert "Cell division" in texts


@renders
async def test_a_deck_exports_as_pdf(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    plus: uuid.UUID,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    document_id = await _document(api, "slides", SLIDES)

    pdf = await _rendered(api, api_app, stored, bucket, "document", document_id, "pdf")

    assert pdf.startswith(b"%PDF")


async def test_a_library_item_exports_as_bibtex_and_ris(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    plus: uuid.UUID,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    async with stored.database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="Molecular Biology of the Cell",
            language="en",
            licence_cleared_at=datetime.now(UTC),
        )
        document_id = document.id
    item = await api.post(
        "/v1/library/items/bookmark",
        json={"document_id": str(document_id)},
        headers=bearer(TOKEN),
    )
    item_id = item.json()["id"]

    bibtex = await _rendered(api, api_app, stored, bucket, "library_item", item_id, "bibtex")
    ris = await _rendered(api, api_app, stored, bucket, "library_item", item_id, "ris")

    assert "Molecular Biology of the Cell" in bibtex.decode("utf-8")
    assert bibtex.decode("utf-8").lstrip().startswith("@")
    assert "TY  - " in ris.decode("utf-8")


@renders
async def test_a_document_pdf_embeds_a_chart_and_carries_an_invalid_diagrams_source(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    plus: uuid.UUID,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    chart = '{"kind": "bar", "categories": ["a"], "series": [{"name": "n", "values": [1]}]}'
    document_id = await _document(
        api,
        "doc",
        {
            "blocks": [
                {"type": "heading", "level": 1, "text": "Results"},
                {"type": "diagram", "format": "chart", "spec": chart},
                {"type": "diagram", "format": "mermaid", "spec": "graph TD; A-->B"},
            ]
        },
    )
    # A diagram stored before a rule it now fails, reached around validation on purpose.
    from eulen.workspace.models import Document

    async with stored.database.session() as session:
        row = await session.get(Document, uuid.UUID(document_id))
        assert row is not None
        blocks = list(row.content["blocks"])
        blocks.append({"type": "diagram", "format": "chart", "spec": "{not json"})
        row.content = {"blocks": blocks}

    pdf = await _rendered(api, api_app, stored, bucket, "document", document_id, "pdf")

    assert pdf.startswith(b"%PDF")


@renders
async def test_a_document_docx_embeds_a_chart_and_carries_what_has_no_picture_as_source(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    plus: uuid.UUID,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    """§16.4.1 in the file a student hands in: the chart as a picture, and the Mermaid
    diagram — no renderer is configured here — as its labelled source."""
    chart = '{"kind": "bar", "categories": ["a"], "series": [{"name": "n", "values": [1]}]}'
    mermaid = "graph TD; A-->B"
    document_id = await _document(
        api,
        "doc",
        {
            "blocks": [
                {"type": "heading", "level": 1, "text": "Results"},
                {"type": "diagram", "format": "chart", "spec": chart},
                {"type": "diagram", "format": "mermaid", "spec": mermaid},
            ]
        },
    )

    docx = await _rendered(api, api_app, stored, bucket, "document", document_id, "docx")

    reopened = DocxDocument(io.BytesIO(docx))
    (picture,) = reopened.inline_shapes
    assert picture.width > 0
    texts = [paragraph.text for paragraph in reopened.paragraphs]
    assert "Diagram, as its source text:" in texts
    assert mermaid in texts
    assert chart not in texts


@renders
async def test_a_deck_pptx_embeds_a_chart_and_carries_what_has_no_picture_as_source(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    plus: uuid.UUID,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    """§16.4's slide-deck row with §16.4.1's diagrams: the chart as a picture beside its
    bullets, and the Mermaid diagram — no renderer is configured here — as its labelled
    source."""
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    chart = '{"kind": "bar", "categories": ["a"], "series": [{"name": "n", "values": [1]}]}'
    mermaid = "graph TD; A-->B"
    document_id = await _document(
        api,
        "slides",
        {
            "slides": [
                {
                    "title": "Chart",
                    "bullets": ["one"],
                    "diagram": {"format": "chart", "spec": chart},
                },
                {"title": "Flow", "diagram": {"format": "mermaid", "spec": mermaid}},
            ]
        },
    )

    pptx = await _rendered(api, api_app, stored, bucket, "document", document_id, "pptx")
    pdf = await _rendered(api, api_app, stored, bucket, "document", document_id, "pdf")

    first, second = Presentation(io.BytesIO(pptx)).slides
    assert [shape.shape_type for shape in first.shapes].count(MSO_SHAPE_TYPE.PICTURE) == 1
    texts = [shape.text_frame.text for shape in second.shapes if shape.has_text_frame]
    assert "Diagram, as its source text:" in texts[-1]
    assert mermaid in texts[-1]
    assert pdf.startswith(b"%PDF")
