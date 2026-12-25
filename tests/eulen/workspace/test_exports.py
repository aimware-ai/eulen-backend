"""§16.4's exports over the wire and on the worker: offered formats, ownership, rendering,
and an honest terminal state for every way a render can end.

**The route refuses what can never be rendered** — a format §16.4 does not offer, a chat
answer, another student's subject — before a row exists, and **the job records `failed`
with a code for anything that goes wrong after** (`ExportErrorReason`, never English, §22.1),
so no export sits in `processing` with nothing ever coming to finish it. Rendering runs against
the real private bucket (§29.3).
"""

from __future__ import annotations

import csv
import io
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, cast

import httpx2
import pytest
from docx import Document as DocxDocument
from fastapi import FastAPI, status
from sqlalchemy import select, update

from eulen.accounts.dependencies import STATE_ATTRIBUTE as ACCOUNTS_STATE_ATTRIBUTE
from eulen.accounts.dependencies import AccountsRuntime
from eulen.accounts.models import Language, User
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.agent.models import (
    CouncilSession,
    CouncilStage,
    CouncilStatus,
    CouncilTake,
    DeepResearchRun,
    DeepResearchStatus,
)
from eulen.blocks import JobQueue
from eulen.chat.models import MessageCitation, MessageRole, Thread
from eulen.data.objects import ObjectStorage, StoragePrefix
from eulen.knowledge import corpus
from eulen.knowledge.models import CorpusChunk, CorpusDocument, DocumentKind
from eulen.workspace import exports, library
from eulen.workspace import jobs as workspace_jobs
from eulen.workspace.export_router import RENDER_EXPORT_JOB
from eulen.workspace.exports import ExportErrorReason
from eulen.workspace.models import (
    Document,
    EditorKind,
    Export,
    ExportFormat,
    ExportStatus,
    LibraryIngestStatus,
    LibraryItem,
    LibraryItemKind,
)
from eulen.workspace.runtime import WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import RecordingQueue, signed_in_fresh
from tests.eulen.workspace.conftest import ctx, jobs_for
from tests.eulen.workspace.export.test_pdf import renders

Subscribe = Callable[..., Awaitable[Subscription]]

TOKEN = "writer"
OTHER = "someone-else"
PASSAGE = "Mitosis separates the chromosomes in its nucleus into two identical sets."


async def _export(api: httpx2.AsyncClient, kind: str, subject: object, fmt: str) -> httpx2.Response:
    return await api.post(
        "/v1/exports",
        json={"subject_kind": kind, "subject_id": str(subject), "format": fmt},
        headers=bearer(TOKEN),
    )


async def _document(api: httpx2.AsyncClient, kind: str, content: dict[str, Any]) -> str:
    created = await api.post(
        "/v1/documents",
        json={"kind": kind, "title": "My essay", "content": content},
        headers=bearer(TOKEN),
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    return str(created.json()["id"])


DOC = {
    "blocks": [
        {"type": "heading", "level": 1, "text": "Introduction"},
        {"type": "paragraph", "runs": [{"text": "An essay paragraph."}]},
        {
            "type": "diagram",
            "format": "chart",
            "spec": (
                '{"kind": "bar", "categories": ["a"], "series": [{"name": "n", "values": [1]}]}'
            ),
        },
    ]
}


async def _render(app: FastAPI, runtime: WorkspaceRuntime, export_id: str) -> str:
    return await workspace_jobs.render_export(ctx(jobs_for(app, runtime)), export_id)


async def _row(runtime: WorkspaceRuntime, export_id: str) -> Export:
    async with runtime.database.session() as session:
        export = await session.get(Export, uuid.UUID(export_id))
        assert export is not None
        session.expunge(export)
        return export


# --------------------------------------------------------------------------- routing ---


async def test_an_offered_export_is_accepted_and_dispatched(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    await signed_in_fresh(api, identity, TOKEN)
    document_id = await _document(api, "doc", DOC)

    response = await _export(api, "document", document_id, "docx")

    assert response.status_code == status.HTTP_202_ACCEPTED, response.text
    body = response.json()
    assert body["status"] == ExportStatus.PENDING.value
    assert body["url"] is None
    assert queue.jobs == [(RENDER_EXPORT_JOB, (body["id"],))]
    assert queue.queues == [JobQueue.LONG_RUNNING.value]
    read = await api.get(f"/v1/exports/{body['id']}", headers=bearer(TOKEN))
    assert read.json()["status"] == ExportStatus.PENDING.value


@pytest.mark.parametrize(
    ("kind", "fmt", "detail"),
    [
        ("doc", "xlsx", "docx or pdf"),
        ("sheet", "pdf", "csv or xlsx"),
        ("slides", "docx", "pdf or pptx"),
    ],
)
async def test_a_format_not_offered_for_the_document_is_refused_up_front(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    workspace: WorkspaceRuntime,
    queue: RecordingQueue,
    kind: str,
    fmt: str,
    detail: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    user_id = await signed_in_fresh(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)
    contents: dict[str, dict[str, Any]] = {
        "doc": DOC,
        "sheet": {"sheets": [{"name": "Sheet1", "cells": {"A1": {"value": 1}}}]},
        "slides": {"slides": [{"title": "One"}]},
    }
    document_id = await _document(api, kind, contents[kind])

    with caplog.at_level("INFO", logger="eulen.workspace.export_router"):
        response = await _export(api, "document", document_id, fmt)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    error = response.json()["error"]
    assert error["code"] == "invalid_scope"
    assert error["details"] == {"reason": "not_exportable"}
    assert detail not in response.text, "the English case is the log's, not the response's"
    [refused] = [record for record in caplog.records if record.getMessage() == "Export refused"]
    assert detail in getattr(refused, "detail", "")
    assert queue.jobs == []


async def test_another_students_subject_is_not_found_and_their_export_unreadable(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    await signed_in_fresh(api, identity, OTHER)
    created = await api.post(
        "/v1/documents",
        json={"kind": "doc", "title": "Theirs", "content": DOC},
        headers=bearer(OTHER),
    )
    theirs = created.json()["id"]
    export = await api.post(
        "/v1/exports",
        json={"subject_kind": "document", "subject_id": theirs, "format": "pdf"},
        headers=bearer(OTHER),
    )
    await signed_in_fresh(api, identity, TOKEN)

    for kind in ("document", "library_item", "card_set", "message", "council_session"):
        response = await _export(api, kind, theirs if kind == "document" else uuid.uuid4(), "pdf")
        assert response.status_code in (
            status.HTTP_404_NOT_FOUND,
            status.HTTP_422_UNPROCESSABLE_CONTENT,
        ), kind
    assert (await _export(api, "document", theirs, "pdf")).status_code == 404
    read = await api.get(f"/v1/exports/{export.json()['id']}", headers=bearer(TOKEN))
    assert read.status_code == status.HTTP_404_NOT_FOUND
    assert len(queue.jobs) == 1  # theirs, and nothing of ours


async def test_an_ordinary_chat_answer_stays_in_the_conversation(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
) -> None:
    """§16.4's table: a grounded chat answer is "— (in-conversation)"."""
    user_id = await signed_in_fresh(api, identity, TOKEN)
    message_id, _ = await _message(workspace, user_id, report=False)

    response = await _export(api, "message", message_id, "docx")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert response.json()["error"]["details"] == {"reason": "not_exportable"}


async def test_a_flood_of_export_requests_is_rate_limited_with_retry_after(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    """§6.4's workload limit over the wire, against the real limiter: the request past the
    bound is refused, and the refusal says when to come back rather than leaving a client to
    guess (which a client guesses as a tight retry loop)."""
    accounts = cast(AccountsRuntime, getattr(api_app.state, ACCOUNTS_STATE_ATTRIBUTE))
    setattr(
        api_app.state,
        ACCOUNTS_STATE_ATTRIBUTE,
        replace(
            accounts,
            settings=accounts.settings.model_copy(update={"export_rate_limit_per_hour": 1}),
        ),
    )
    await signed_in_fresh(api, identity, TOKEN)
    document_id = await _document(api, "doc", DOC)

    first = await _export(api, "document", document_id, "docx")
    second = await _export(api, "document", document_id, "docx")

    assert first.status_code == status.HTTP_202_ACCEPTED, first.text
    assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert second.json()["error"]["code"] == "rate_limited"
    assert int(second.headers["Retry-After"]) >= 1


# ------------------------------------------------------------------------- rendering ---


async def _cited_document(
    api: httpx2.AsyncClient, runtime: WorkspaceRuntime, *, owner: uuid.UUID
) -> tuple[str, uuid.UUID, uuid.UUID]:
    """A document citing one passage of a personal source, and the source's identity.

    The source is the student's own upload, so deleting it is the purge path a Library item
    takes — and `page` is on the citation as well as the chunk, so the reference line's page is
    the citation's own.
    """
    async with runtime.database.session() as session:
        source = await corpus.add_document(
            session,
            kind=DocumentKind.USER_UPLOAD,
            title="Cell Biology",
            language="en",
            licence_cleared_at=datetime.now(UTC),
            owner_user_id=owner,
        )
        chunk = await corpus.add_chunk(
            session,
            source,
            body=PASSAGE,
            order_index=0,
            # `page` and `bbox` travel together on a paginated chunk (§10.4, §32.38).
            page=41,
            bbox={"top": 0.1, "left": 0.1, "width": 0.5, "height": 0.05},
            english_configuration="english",
            arabic_configuration="arabic",
        )
        source_id, chunk_id = source.id, chunk.id
        # The Library entry that owns it, so the export test can drive the real removal path
        # (`library.remove_item`) rather than reaching past it into the corpus tables.
        session.add(
            LibraryItem(
                id=source_id,
                user_id=owner,
                kind=LibraryItemKind.UPLOAD,
                title="Cell Biology",
                mime="application/pdf",
                bytes=1024,
                sha256="a" * 64,
                ingest_status=LibraryIngestStatus.READY,
            )
        )
        await session.flush()
    document_id = await _document(
        api,
        "doc",
        {
            "blocks": [
                {
                    "type": "paragraph",
                    "runs": [
                        {
                            "text": PASSAGE,
                            "citation": {
                                "chunk_id": str(chunk_id),
                                "quote": PASSAGE,
                                "page": 41,
                            },
                        }
                    ],
                }
            ]
        },
    )
    return document_id, source_id, chunk_id


async def _remove_source(
    runtime: WorkspaceRuntime, source_id: uuid.UUID, *, owner: uuid.UUID
) -> None:
    """Remove a personal source through the real path (`library.remove_item`, §16.1).

    Which is the whole point of this test: removal hides the document and destroys nothing, so
    the citation below still exists and the bibliography has to decide what to print."""
    async with runtime.database.session() as session:
        await library.remove_item(session, owner, source_id)


@renders
async def test_a_deleted_source_is_named_and_marked_removed_never_leaked(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    """§16.2/§16.4: a citation whose source the student removed keeps its snapshot, so the
    bibliography still names the source — marked as removed, never a bare quotation, and never
    an internal id."""
    student = await signed_in_fresh(api, identity, TOKEN)
    document_id, source_id, chunk_id = await _cited_document(api, stored, owner=student)
    await _remove_source(stored, source_id, owner=student)

    export_id = (await _export(api, "document", document_id, "docx")).json()["id"]
    assert await _render(api_app, stored, export_id) == "ready"

    row = await _row(stored, export_id)
    assert row.storage_key is not None
    rendered = DocxDocument(io.BytesIO(await bucket.get(row.storage_key)))
    texts = [paragraph.text for paragraph in rendered.paragraphs]

    assert "[1] Cell Biology, p. 41 — source removed" in texts
    # Nothing internal reaches the reader: not the chunk, not the document it came from.
    assert not any(str(chunk_id) in text or str(source_id) in text for text in texts)


@renders
async def test_a_document_renders_to_a_downloadable_docx(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    await signed_in_fresh(api, identity, TOKEN)
    document_id = await _document(api, "doc", DOC)
    export_id = (await _export(api, "document", document_id, "docx")).json()["id"]

    assert await _render(api_app, stored, export_id) == "ready"

    read = (await api.get(f"/v1/exports/{export_id}", headers=bearer(TOKEN))).json()
    assert read["status"] == ExportStatus.READY.value
    assert read["url"] is not None
    row = await _row(stored, export_id)
    assert row.storage_key is not None and row.storage_key.startswith("exp/")
    rendered = DocxDocument(io.BytesIO(await bucket.get(row.storage_key)))
    texts = [paragraph.text for paragraph in rendered.paragraphs]
    assert "Introduction" in texts
    assert "An essay paragraph." in texts
    # A chart is embedded as its picture, not carried as its source (§16.4.1).
    assert len(rendered.inline_shapes) == 1
    assert not any('"kind": "bar"' in text for text in texts)
    # Rendering the same export again is a no-op, as §24.3's at-least-once delivery needs.
    assert await _render(api_app, stored, export_id) == "ready"


async def _message(
    runtime: WorkspaceRuntime, user_id: uuid.UUID, *, report: bool
) -> tuple[uuid.UUID, uuid.UUID]:
    """An assistant message, optionally a Deep Research report with one verified citation."""
    async with runtime.database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="Cell Biology",
            language="en",
            licence_cleared_at=datetime.now(UTC),
        )
        chunk = await corpus.add_chunk(
            session,
            document,
            body=PASSAGE,
            order_index=0,
            page=41,
            bbox={"top": 0.1, "left": 0.1, "width": 0.5, "height": 0.05},
            english_configuration="english",
            arabic_configuration="arabic",
        )
        thread = Thread(user_id=user_id)
        session.add(thread)
        await session.flush()
        from eulen.chat import service as chat_service

        message = await chat_service.append(
            session,
            thread,
            role=MessageRole.ASSISTANT,
            content='# Findings\n\nMitosis "separates the chromosomes" [1, p. 41].\n\n- one point',
            parent=None,
            author=user_id,
        )
        session.add(
            MessageCitation(
                message_id=message.id,
                chunk_id=chunk.id,
                quote="separates the chromosomes",
                char_start=8,
                char_end=33,
                page=41,
                verified=True,
            )
        )
        if report:
            session.add(
                DeepResearchRun(
                    user_id=user_id,
                    thread_id=thread.id,
                    status=DeepResearchStatus.COMPLETED,
                    query="How does mitosis work?",
                    message_id=message.id,
                )
            )
        await session.flush()
        return message.id, chunk.id


async def test_a_deep_research_report_renders_with_its_sources_named(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    """§16.4's report row, implemented: the run's question as the title, the report's
    structure kept, its verified citation numbered, and its source named in the reader's
    language — never a row id."""
    user_id = await signed_in_fresh(api, identity, TOKEN)
    async with stored.database.session() as session:
        user = await session.get(User, user_id)
        assert user is not None
        user.preferred_language = Language.AR
    message_id, chunk_id = await _message(stored, user_id, report=True)
    export_id = (await _export(api, "message", message_id, "docx")).json()["id"]

    assert await _render(api_app, stored, export_id) == "ready"

    row = await _row(stored, export_id)
    assert row.storage_key is not None
    texts = [
        paragraph.text
        for paragraph in DocxDocument(io.BytesIO(await bucket.get(row.storage_key))).paragraphs
    ]
    assert texts[0] == "How does mitosis work?"
    assert "Findings" in texts
    assert 'Mitosis "separates the chromosomes" [1].' in texts
    assert "one point" in texts
    assert texts[-2:] == ["المراجع", "[1] Cell Biology, ص. 41"]
    assert not any(str(chunk_id) in text for text in texts)


async def test_a_council_deliberation_exports_its_synthesis_only(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    user_id = await signed_in_fresh(api, identity, TOKEN)
    async with stored.database.session() as session:
        council = CouncilSession(
            user_id=user_id,
            question="Is dark matter a particle?",
            status=CouncilStatus.COMPLETED,
            reasoning_effort="high",
        )
        session.add(council)
        await session.flush()
        session.add_all(
            [
                CouncilTake(session_id=council.id, stage=CouncilStage.TAKE, content="a take"),
                CouncilTake(session_id=council.id, stage=CouncilStage.REVIEW, content="a review"),
                CouncilTake(
                    session_id=council.id, stage=CouncilStage.SYNTHESIS, content="The answer."
                ),
            ]
        )
        council_id = council.id
    export_id = (await _export(api, "council_session", council_id, "docx")).json()["id"]

    assert await _render(api_app, stored, export_id) == "ready"

    row = await _row(stored, export_id)
    assert row.storage_key is not None
    texts = [
        paragraph.text
        for paragraph in DocxDocument(io.BytesIO(await bucket.get(row.storage_key))).paragraphs
    ]
    assert texts == ["Is dark matter a particle?", "The answer."]


async def test_a_council_answer_in_its_thread_exports_titled_with_its_question(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    """Council in Chat (founder, 2026-12-15): the answer a session delivered into its thread is a
    report, exported from the thread like a Deep Research report, under the student's own
    question."""
    from eulen.chat import service as chat_service

    user_id = await signed_in_fresh(api, identity, TOKEN)
    async with stored.database.session() as session:
        thread = Thread(user_id=user_id)
        session.add(thread)
        await session.flush()
        message = await chat_service.append(
            session,
            thread,
            role=MessageRole.ASSISTANT,
            content="The answer.",
            parent=None,
            author=user_id,
        )
        session.add(
            CouncilSession(
                user_id=user_id,
                thread_id=thread.id,
                message_id=message.id,
                question="is dark matter a particle?",
                status=CouncilStatus.COMPLETED,
                reasoning_effort="high",
            )
        )
        message_id = message.id
    export_id = (await _export(api, "message", message_id, "docx")).json()["id"]

    assert await _render(api_app, stored, export_id) == "ready"

    row = await _row(stored, export_id)
    assert row.storage_key is not None
    texts = [
        paragraph.text
        for paragraph in DocxDocument(io.BytesIO(await bucket.get(row.storage_key))).paragraphs
    ]
    # The question as asked — a student's words, never reshaped as a task's instruction is.
    assert texts == ["is dark matter a particle?", "The answer."]


async def test_a_deliberation_with_no_synthesis_yet_is_refused(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, workspace: WorkspaceRuntime
) -> None:
    user_id = await signed_in_fresh(api, identity, TOKEN)
    async with workspace.database.session() as session:
        council = CouncilSession(
            user_id=user_id, question="Why?", status=CouncilStatus.RUNNING, reasoning_effort="high"
        )
        session.add(council)
        await session.flush()
        council_id = council.id

    response = await _export(api, "council_session", council_id, "pdf")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert response.json()["error"]["details"] == {"reason": "not_exportable"}


async def test_a_card_set_exports_as_question_answer_pairs_and_neutralises_formulas(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    """A card's text can come from a model reading retrieved pages, so a card opening with
    `=` must not become a live formula in the spreadsheet a student opens (CSV injection)."""
    await signed_in_fresh(api, identity, TOKEN)
    created = await api.post(
        "/v1/card-sets",
        json={
            "title": "Cells",
            "kind": "flashcards",
            "cards": [
                {"kind": "flashcard", "prompt": "What divides?", "answer": "The cell"},
                {"kind": "flashcard", "prompt": '=HYPERLINK("https://evil.test")', "answer": "+1"},
            ],
        },
        headers=bearer(TOKEN),
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    export_id = (await _export(api, "card_set", created.json()["id"], "csv")).json()["id"]

    assert await _render(api_app, stored, export_id) == "ready"

    row = await _row(stored, export_id)
    assert row.storage_key is not None
    payload = await bucket.get(row.storage_key)
    # A BOM, so Excel reads an Arabic quiz as UTF-8 rather than in a legacy code page.
    assert payload.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(payload.decode("utf-8-sig"))))
    assert rows == [
        ["question", "answer", "choices", "explanation", "source", "page"],
        ["What divides?", "The cell", "", "", "", ""],
        ['\'=HYPERLINK("https://evil.test")', "'+1", "", "", "", ""],
    ]


# ---------------------------------------------------------------------- failure paths ---


async def test_a_subject_deleted_after_the_request_fails_the_export_with_its_code(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
) -> None:
    await signed_in_fresh(api, identity, TOKEN)
    document_id = await _document(api, "doc", DOC)
    export_id = (await _export(api, "document", document_id, "pdf")).json()["id"]
    await api.delete(f"/v1/documents/{document_id}", headers=bearer(TOKEN))

    assert await _render(api_app, stored, export_id) == "failed"

    row = await _row(stored, export_id)
    assert row.status is ExportStatus.FAILED
    assert row.error_reason == "subject_not_found"
    read = await api.get(f"/v1/exports/{export_id}", headers=bearer(TOKEN))
    assert read.json()["error_reason"] == "subject_not_found"


async def test_a_render_that_breaks_fails_the_export_instead_of_leaving_it_processing(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
) -> None:
    """The regression: only the job's own refusal was caught. Here storage refuses the
    write — the `test` profile has no bucket — which used to escape and leave the row
    `processing` for good."""
    await signed_in_fresh(api, identity, TOKEN)
    document_id = await _document(api, "doc", DOC)
    export_id = (await _export(api, "document", document_id, "docx")).json()["id"]

    assert await _render(api_app, workspace, export_id) == "failed"

    row = await _row(workspace, export_id)
    assert row.status is ExportStatus.FAILED
    assert row.error_reason == "render_failed"
    read = await api.get(f"/v1/exports/{export_id}", headers=bearer(TOKEN))
    assert read.json()["error_reason"] == "render_failed"
    assert (
        await workspace_jobs.render_export(ctx(jobs_for(api_app, workspace)), str(uuid.uuid4()))
        == "missing"
    )


async def test_a_spreadsheet_that_cannot_be_laid_out_fails_as_layout_invalid(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    workspace: WorkspaceRuntime,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Content stored before the write gate's rules: `A1` and `a1` are one cell given twice. The
    row says `layout_invalid`; which cell, in English, is the log's alone (§22.1)."""
    user_id = await signed_in_fresh(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)
    document_id = await _document(
        api, "sheet", {"sheets": [{"name": "Sheet1", "cells": {"A1": {"value": 1}}}]}
    )
    async with workspace.database.session() as session:
        document = await session.get(Document, uuid.UUID(document_id))
        assert document is not None and document.kind is EditorKind.SHEET
        document.content = {
            "sheets": [{"name": "Sheet1", "cells": {"A1": {"value": 1}, "a1": {"value": 2}}}]
        }
    export_id = (await _export(api, "document", document_id, "csv")).json()["id"]

    with caplog.at_level("INFO", logger=workspace_jobs.__name__):
        assert await _render(api_app, workspace, export_id) == "failed"

    row = await _row(workspace, export_id)
    assert row.error_reason == "layout_invalid"
    read = await api.get(f"/v1/exports/{export_id}", headers=bearer(TOKEN))
    assert read.json()["error_reason"] == "layout_invalid"
    assert "given twice" not in read.text
    [logged] = [r for r in caplog.records if r.getMessage() == "Export not rendered"]
    assert getattr(logged, "error_reason", None) == "layout_invalid"
    assert "the cell A1 is given twice" in getattr(logged, "detail", "")


async def test_a_reason_that_is_not_a_code_is_read_as_render_failed(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
) -> None:
    """English a worker of the previous release wrote after migration 0071 ran: answered as
    `render_failed`, true of any failed export, never as a `500`."""
    await signed_in_fresh(api, identity, TOKEN)
    document_id = await _document(api, "doc", DOC)
    export_id = (await _export(api, "document", document_id, "pdf")).json()["id"]
    async with workspace.database.session() as session:
        export = await session.get(Export, uuid.UUID(export_id))
        assert export is not None
        export.status = ExportStatus.FAILED
        export.error_reason = "The export could not be rendered."

    read = await api.get(f"/v1/exports/{export_id}", headers=bearer(TOKEN))

    assert read.status_code == status.HTTP_200_OK
    assert read.json()["error_reason"] == "render_failed"


def test_the_codes_are_a_closed_set() -> None:
    """The contract a client words: exactly these four, and `ExportResponse` names the enum."""
    from eulen.workspace.export_router import ExportResponse

    assert {reason.value for reason in ExportErrorReason} == {
        "subject_not_found",
        "not_exportable",
        "layout_invalid",
        "render_failed",
    }
    schema = ExportResponse.model_json_schema()
    assert schema["$defs"]["ExportErrorReason"]["enum"] == [r.value for r in ExportErrorReason]


# ------------------------------------------------------------------------- downloading ---


@pytest.mark.parametrize(
    ("title", "fallback", "encoded"),
    [
        ("How does mitosis work?", "How does mitosis work.pdf", "How%20does%20mitosis%20work.pdf"),
        (
            "كيف يحدث الانقسام؟",
            "Eulen export.pdf",
            "%D9%83%D9%8A%D9%81%20%D9%8A%D8%AD%D8%AF%D8%AB%20"
            "%D8%A7%D9%84%D8%A7%D9%86%D9%82%D8%B3%D8%A7%D9%85%D8%9F.pdf",
        ),
        ("Café: résumé", "Cafe resume.pdf", "Caf%C3%A9%20r%C3%A9sum%C3%A9.pdf"),
        ('..\\a/b "c"\u202egpj.exe  \n', "a b c gpj.exe.pdf", "a%20b%20c%20gpj.exe.pdf"),
        (
            "Is \N{FULLWIDTH QUOTATION MARK}x\N{FULLWIDTH QUOTATION MARK} a\N{FULLWIDTH SOLIDUS}b",
            "Is x a b.pdf",
            "Is%20%EF%BC%82x%EF%BC%82%20a%EF%BC%8Fb.pdf",
        ),
        ("   ", "Eulen export.pdf", "Eulen%20export.pdf"),
        (None, "Eulen export.pdf", "Eulen%20export.pdf"),
    ],
)
def test_a_download_is_named_by_its_title_safely_in_either_language(
    title: str | None, fallback: str, encoded: str
) -> None:
    """Saved, never opened in the tab, under the subject's title (RFC 6266): the title as
    written in `filename*`, an ASCII stand-in in `filename`, and nothing that could steer a
    path, close a quote, or reorder what the student sees (a bidirectional override)."""
    assert exports.content_disposition(title, ExportFormat.PDF) == (
        f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"
    )


def test_a_long_title_is_cut_whole_never_between_a_letter_and_its_mark() -> None:
    marked = "ب" * 79 + "ت\u064e\u0651" + "more"
    assert exports.download_name("x" * 200) == "x" * exports.MAX_DOWNLOAD_NAME
    assert exports.download_name(marked) == "ب" * 79
    assert all(fmt in exports.EXTENSIONS for fmt in ExportFormat)


async def test_a_ready_export_downloads_as_an_attachment_named_by_its_title(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    """The presigned URL carries the disposition, signed, and the store answers with it — so a
    browser saves `<title>.docx` rather than the object's id, and does not open a PDF in place.
    Against the real bucket (§29.3)."""
    user_id = await signed_in_fresh(api, identity, TOKEN)
    message_id, _ = await _message(stored, user_id, report=True)
    async with stored.database.session() as session:
        research = (
            await session.execute(
                select(DeepResearchRun).where(DeepResearchRun.message_id == message_id)
            )
        ).scalar_one()
        research.query = "كيف يحدث الانقسام؟"
    export_id = (await _export(api, "message", message_id, "docx")).json()["id"]
    body = b"a rendered report"
    key = await bucket.put_named(
        StoragePrefix.EXPORT,
        exports.export_name(uuid.UUID(export_id)),
        body,
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    completed = datetime.now(UTC)
    async with stored.database.session() as session:
        export = await session.get(Export, uuid.UUID(export_id))
        assert export is not None
        export.status = ExportStatus.READY
        export.storage_key = key
        export.completed_at = completed
        export.expires_at = exports.expiry_of(completed)

    try:
        read = (await api.get(f"/v1/exports/{export_id}", headers=bearer(TOKEN))).json()
        assert read["status"] == ExportStatus.READY.value
        async with httpx2.AsyncClient() as http:
            downloaded = await http.get(read["url"])
    finally:
        await bucket.delete(key)

    assert downloaded.status_code == status.HTTP_200_OK, downloaded.text
    assert downloaded.content == body
    assert downloaded.headers["content-disposition"] == exports.content_disposition(
        "كيف يحدث الانقسام؟", ExportFormat.DOCX
    )
    assert downloaded.headers["content-disposition"].startswith(
        "attachment; filename=\"Eulen export.docx\"; filename*=UTF-8''%D9%83"
    )


async def test_an_ordinary_answer_is_kept_as_a_document_with_its_citation(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, workspace: WorkspaceRuntime
) -> None:
    """§16.2: a chat answer is not exported, and it can be kept in Writer. Its heading titles the
    document and its verified quotation is a citation there."""
    student = await signed_in_fresh(api, identity, TOKEN)
    message_id, chunk_id = await _message(workspace, student, report=False)

    saved = await api.post(
        "/v1/documents/from-message", json={"message_id": str(message_id)}, headers=bearer(TOKEN)
    )

    assert saved.status_code == status.HTTP_201_CREATED, saved.text
    body = saved.json()
    assert (body["kind"], body["title"]) == ("doc", "Findings")
    heading, paragraph, points = body["content"]["blocks"]
    assert (heading["type"], points["type"]) == ("heading", "bullet_list")
    [cited] = [run for run in paragraph["runs"] if run.get("citation")]
    assert cited["citation"]["chunk_id"] == str(chunk_id)
    listed = await api.get("/v1/documents", headers=bearer(TOKEN))
    assert [item["id"] for item in listed.json()] == [body["id"]]


async def test_an_answer_whose_source_is_gone_keeps_its_words_and_drops_the_citation(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, workspace: WorkspaceRuntime
) -> None:
    student = await signed_in_fresh(api, identity, TOKEN)
    message_id, chunk_id = await _message(workspace, student, report=False)
    async with workspace.database.session() as session:
        document_id = await session.scalar(
            select(CorpusChunk.document_id).where(CorpusChunk.id == chunk_id)
        )
        await session.execute(
            update(CorpusDocument)
            .where(CorpusDocument.id == document_id)
            .values(licence_cleared_at=None)
        )

    saved = await api.post(
        "/v1/documents/from-message", json={"message_id": str(message_id)}, headers=bearer(TOKEN)
    )

    assert saved.status_code == status.HTTP_201_CREATED, saved.text
    runs = saved.json()["content"]["blocks"][1]["runs"]
    assert "separates the chromosomes" in "".join(run["text"] for run in runs)
    assert not any(run.get("citation") for run in runs)


async def test_an_answer_someone_else_was_given_cannot_be_kept(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
) -> None:
    student = await signed_in_fresh(api, identity, TOKEN)
    message_id, _ = await _message(workspace, student, report=False)
    await signed_in_fresh(api, identity, "keeps-nothing")

    refused = await api.post(
        "/v1/documents/from-message",
        json={"message_id": str(message_id)},
        headers=bearer("keeps-nothing"),
    )

    assert refused.status_code == status.HTTP_404_NOT_FOUND
