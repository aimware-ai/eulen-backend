"""The Library's contract with the app (§16.1, §16.4): what an item carries, how the Library is
searched, filtered and summarised, putting back what was removed, saving a source or passage once,
renaming and clearing, the limits the routes publish, and a bibliography of several items.

Against the real application on real Postgres and Redis, and the real private bucket where a
file is signed or an export stored (§29.3).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import event, func, select
from sqlalchemy.orm import ORMExecuteState

from eulen.accounts.storage import stored_bytes
from eulen.chat.models import Message, MessageCitation, MessageRole, Thread
from eulen.data.objects import sha256_digest
from eulen.knowledge import corpus
from eulen.knowledge.models import (
    CorpusDocument,
    CorpusDocumentReferences,
    DocumentKind,
)
from eulen.workspace import exports, library
from eulen.workspace import jobs as workspace_jobs
from eulen.workspace.library_router import (
    MAX_NOTE_CHARACTERS,
    MAX_QUERY_CHARACTERS,
    MAX_TAG_CHARACTERS,
    MAX_TAGS,
    MAX_TITLE_CHARACTERS,
)
from eulen.workspace.models import (
    Export,
    ExportFormat,
    ExportSubjectKind,
    LibraryIngestStatus,
    LibraryItem,
    LibraryItemKind,
    ReferenceImportRecord,
    ReferenceManagerVendor,
)
from eulen.workspace.reference_manager import file_import
from eulen.workspace.runtime import WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import RecordingQueue, signed_in
from tests.eulen.workspace.conftest import ctx, jobs_for

TOKEN = "library-contract-student"
OTHER = "library-contract-other"


@pytest.fixture(autouse=True)
def _subjects_of_their_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fresh sign-in subjects per test: the per-subject request limit is held in Redis, which
    outlives one test, and this module makes more requests than one minute's allowance."""
    suffix = uuid.uuid4().hex[:8]
    monkeypatch.setattr(f"{__name__}.TOKEN", f"library-contract-student-{suffix}")
    monkeypatch.setattr(f"{__name__}.OTHER", f"library-contract-other-{suffix}")


NOTES = b"# Cell division\n\nMitosis separates the chromosomes into two identical sets.\n"


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in(api, identity, TOKEN)


def _upload(data: bytes, **overrides: Any) -> dict[str, object]:
    body: dict[str, object] = {
        "filename": "mitosis-notes.md",
        "mime": "text/markdown",
        "bytes": len(data),
        "sha256": sha256_digest(data),
        "tags": [],
    }
    body.update(overrides)
    return body


async def _added(
    runtime: WorkspaceRuntime,
    owner: uuid.UUID,
    *,
    filename: str = "mitosis-notes.md",
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """An upload still waiting for its file, written as the upload route writes one — directly,
    so a test that needs several does not hold one admission per file."""
    async with runtime.database.session() as session:
        item = LibraryItem(
            user_id=owner,
            kind=LibraryItemKind.UPLOAD,
            title=filename,
            tags=tags or [],
            mime="text/markdown",
            bytes=len(NOTES),
            sha256=sha256_digest(uuid.uuid4().bytes),
            ingest_status=LibraryIngestStatus.PENDING,
        )
        session.add(item)
        await session.flush()
        return {"id": str(item.id)}


PAPER_BYTES = 4096


async def _ready_upload(
    runtime: WorkspaceRuntime, owner: uuid.UUID, *, references: list[dict[str, Any]] | None
) -> uuid.UUID:
    """An ingested paper — its row `ready`, its document written, and `references` stored for it
    where given (an empty list being a reference list Grobid read as empty)."""
    identifier = uuid.uuid4()
    digest = sha256_digest(identifier.bytes)
    async with runtime.database.session() as session:
        session.add(
            LibraryItem(
                id=identifier,
                user_id=owner,
                kind=LibraryItemKind.UPLOAD,
                title="paper.pdf",
                tags=[],
                mime="application/pdf",
                bytes=PAPER_BYTES,
                sha256=digest,
                storage_key=f"att/{digest}",
                page_count=12,
                ingest_status=LibraryIngestStatus.READY,
            )
        )
        await session.flush()
        session.add(
            CorpusDocument(
                id=identifier,
                kind=DocumentKind.USER_UPLOAD,
                title="paper.pdf",
                language="en",
                owner_user_id=owner,
                born_digital=True,
            )
        )
        await session.flush()
        if references is not None:
            session.add(CorpusDocumentReferences(document_id=identifier, entries=references))
    return identifier


async def _fill(runtime: WorkspaceRuntime, owner: uuid.UUID, total: int) -> list[uuid.UUID]:
    """Files of `total` bytes together, each at most 1.9 GB: the column is 32-bit."""
    items = []
    async with runtime.database.session() as session:
        while total > 0:
            size = min(total, 1_900_000_000)
            identifier = uuid.uuid4()
            digest = sha256_digest(identifier.bytes)
            session.add(
                LibraryItem(
                    id=identifier,
                    user_id=owner,
                    kind=LibraryItemKind.UPLOAD,
                    title="stored.pdf",
                    tags=[],
                    mime="application/pdf",
                    bytes=size,
                    sha256=digest,
                    storage_key=f"att/{digest}",
                    ingest_status=LibraryIngestStatus.READY,
                )
            )
            items.append(identifier)
            total -= size
    return items


async def _citation(runtime: WorkspaceRuntime, owner: uuid.UUID, *, page: int = 12) -> uuid.UUID:
    """A verified citation, in the student's own thread, of a page of a shared book."""
    async with runtime.database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="Molecular Biology of the Cell",
            language="en",
            licence_cleared_at=datetime.now(UTC),
        )
        chunk = await corpus.add_chunk(
            session,
            document,
            body="Mitosis separates the chromosomes into two identical sets.",
            order_index=0,
            page=page,
            bbox={"top": 0.05, "left": 0.1, "width": 0.6, "height": 0.015},
            english_configuration="english",
            arabic_configuration="arabic",
        )
        return await _cite(session, owner, chunk.id)


async def _cite(session: Any, owner: uuid.UUID, chunk_id: uuid.UUID) -> uuid.UUID:
    thread = Thread(id=uuid.uuid4(), user_id=owner, title=None)
    session.add(thread)
    await session.flush()
    message_id = uuid.uuid4()
    session.add(
        Message(
            id=message_id,
            thread_id=thread.id,
            role=MessageRole.ASSISTANT,
            content='"two identical sets" [1, p. 12]',
            parent_message_id=None,
            branch_root_id=message_id,
            sequence=0,
        )
    )
    await session.flush()
    citation = MessageCitation(
        id=uuid.uuid4(),
        message_id=message_id,
        chunk_id=chunk_id,
        quote="two identical sets",
        char_start=38,
        char_end=56,
        page=12,
        verified=True,
    )
    session.add(citation)
    await session.flush()
    return citation.id


async def _book(runtime: WorkspaceRuntime) -> uuid.UUID:
    async with runtime.database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="Introduction to Algorithms",
            language="en",
            licence_cleared_at=datetime.now(UTC),
        )
        return document.id


async def _imported(runtime: WorkspaceRuntime, owner: uuid.UUID) -> uuid.UUID:
    async with runtime.database.session() as session:
        record = ReferenceImportRecord(
            user_id=owner,
            vendor=ReferenceManagerVendor.ZOTERO,
            doi="10.1000/xyz123",
            normalised_title="the structure of scientific revolutions",
            year=1962,
            title="The Structure of Scientific Revolutions",
            authors=[{"given": "Thomas S.", "family": "Kuhn"}, {"literal": "A. N. Other"}],
            venue="University of Chicago Press",
            url="https://example.org/kuhn",
            item_type="book",
        )
        session.add(record)
        await session.flush()
        item = LibraryItem(
            user_id=owner,
            kind=LibraryItemKind.REFERENCE_IMPORT,
            title=record.title,
            tags=["philosophy"],
            source_record_id=record.id,
        )
        session.add(item)
        await session.flush()
        return item.id


def _by_id(listed: httpx2.Response) -> dict[str, dict[str, Any]]:
    assert listed.status_code == status.HTTP_200_OK, listed.text
    return {item["id"]: item for item in listed.json()}


# ------------------------------------------------------------------- what an item carries ---


class TestWhatAnItemCarries:
    async def test_every_kind_carries_its_own_details_and_no_other(
        self, api: httpx2.AsyncClient, student: uuid.UUID, stored: WorkspaceRuntime
    ) -> None:
        paper = await _ready_upload(stored, student, references=[{"title": "A", "raw": "A"}])
        unread = await _ready_upload(stored, student, references=[])
        pinned = await api.post(
            "/v1/library/items/pin",
            json={"message_citation_id": str(await _citation(stored, student))},
            headers=bearer(TOKEN),
        )
        assert pinned.status_code == status.HTTP_201_CREATED, pinned.text
        imported = await _imported(stored, student)
        bookmarked = await api.post(
            "/v1/library/items/bookmark",
            json={"document_id": str(await _book(stored))},
            headers=bearer(TOKEN),
        )

        listed = _by_id(await api.get("/v1/library/items", headers=bearer(TOKEN)))

        upload = listed[str(paper)]
        assert (upload["mime"], upload["bytes"], upload["page_count"]) == (
            "application/pdf",
            4096,
            12,
        )
        assert upload["has_references"] is True
        assert (upload["passage"], upload["reference"], upload["url"]) == (None, None, None)
        assert datetime.fromisoformat(upload["created_at"]).tzinfo is not None
        assert listed[str(unread)]["has_references"] is False

        passage = listed[pinned.json()["id"]]
        assert passage["passage"] == {
            "text": "Mitosis separates the chromosomes into two identical sets.",
            "page": 12,
            "source_title": "Molecular Biology of the Cell",
            # A book is nobody's own file, so there is no file of the student's to read it in.
            "source_file": None,
        }
        assert (passage["mime"], passage["bytes"], passage["reference"]) == (None, None, None)
        assert passage == pinned.json() | {"existing": False}

        reference = listed[str(imported)]
        assert reference["reference"] == {
            "authors": ["Thomas S. Kuhn", "A. N. Other"],
            "year": 1962,
            "venue": "University of Chicago Press",
            "doi": "10.1000/xyz123",
            "url": "https://example.org/kuhn",
            "item_type": "book",
            # What the edit form opens with, blanks included.
            "fields": {
                "title": "The Structure of Scientific Revolutions",
                "kind": "book",
                "authors": [
                    {"given": "Thomas S.", "family": "Kuhn", "literal": ""},
                    {"given": "", "family": "", "literal": "A. N. Other"},
                ],
                "editors": [],
                "published_on": "1962",
                "accessed_on": None,
                "venue": "University of Chicago Press",
                "publisher": None,
                "place": None,
                "edition": None,
                "volume": None,
                "issue": None,
                "pages": None,
                "doi": "10.1000/xyz123",
                "url": "https://example.org/kuhn",
                "abstract": None,
            },
        }
        assert reference["passage"] is None

        bookmark = listed[bookmarked.json()["id"]]
        assert (bookmark["passage"], bookmark["reference"], bookmark["has_references"]) == (
            None,
            None,
            False,
        )
        assert all(item["existing"] is False for item in listed.values())

    async def test_a_page_of_details_costs_the_same_queries_whatever_its_size(
        self, student: uuid.UUID, stored: WorkspaceRuntime
    ) -> None:
        """No N+1: `library.details` reads one item and a page of six in the same statements: the
        imported records, the stored reference lists, and two for what is retracted."""
        for _ in range(3):
            await _imported(stored, student)
            await _ready_upload(stored, student, references=[{"title": "A", "raw": "A"}])
        async with stored.database.session() as session:
            page = await library.list_items(session, student)
            statements: list[object] = []

            def count(state: ORMExecuteState) -> None:
                statements.append(state.statement)

            event.listen(session.sync_session, "do_orm_execute", count)
            try:
                # An imported record, which is read by every one of them.
                [first, *_] = (item for item in page.items if item.source_record_id is not None)
                await library.details(session, (first,))
                for_one = len(statements)
                found = await library.details(session, page.items)
            finally:
                event.remove(session.sync_session, "do_orm_execute", count)
        assert len(found) == 6
        assert len(statements) - for_one == for_one <= 4

    async def test_a_ready_uploads_file_is_readable_by_its_owner_alone(
        self,
        api: httpx2.AsyncClient,
        identity: StubIdentityProvider,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
    ) -> None:
        paper = await _ready_upload(stored, student, references=None)
        pending = await _added(stored, student)

        read = await api.get(f"/v1/library/items/{paper}", headers=bearer(TOKEN))
        not_yet = await api.get(f"/v1/library/items/{pending['id']}", headers=bearer(TOKEN))
        listed = _by_id(await api.get("/v1/library/items", headers=bearer(TOKEN)))

        assert read.status_code == status.HTTP_200_OK, read.text
        url = read.json()["url"]
        assert url is not None and url.startswith("https://")
        assert not_yet.json()["url"] is None
        assert listed[str(paper)]["url"] is None  # the list never signs anything
        await signed_in(api, identity, OTHER)
        theirs = await api.get(f"/v1/library/items/{paper}", headers=bearer(OTHER))
        assert theirs.status_code == status.HTTP_404_NOT_FOUND

    async def test_without_storage_no_url_is_given(
        self, api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        paper = await _ready_upload(workspace, student, references=None)
        read = await api.get(f"/v1/library/items/{paper}", headers=bearer(TOKEN))
        assert read.json()["url"] is None


# ------------------------------------------------------------------ search and filtering ---


class TestSearchingTheLibrary:
    async def test_the_query_matches_title_note_or_a_tag_ignoring_case(
        self, api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        by_title = await _added(workspace, student, filename="Photosynthesis.md")
        by_note = await _added(workspace, student, filename="a.md")
        by_tag = await _added(workspace, student, filename="b.md", tags=["Exam-Week", "biology"])
        literal = await _added(workspace, student, filename="score 100%.md")
        await api.patch(
            f"/v1/library/items/{by_note['id']}",
            json={"note": "Revise CHLOROPLASTS before Friday"},
            headers=bearer(TOKEN),
        )

        async def found(**params: Any) -> set[str]:
            response = await api.get("/v1/library/items", params=params, headers=bearer(TOKEN))
            assert response.status_code == status.HTTP_200_OK, response.text
            return {item["id"] for item in response.json()}

        assert await found(query="photo") == {by_title["id"]}
        assert await found(query="chloroplast") == {by_note["id"]}
        assert await found(query="exam-w") == {by_tag["id"]}
        # Each tag on its own: a query spanning two tags matches neither.
        assert await found(query="week biology") == set()
        assert await found(query="week,biology") == set()
        # `%` and `_` mean themselves.
        assert await found(query="100%") == {literal["id"]}
        assert await found(query="_") == set()

    async def test_kinds_narrow_the_list_and_survive_paging(
        self, api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        uploads = [await _added(workspace, student) for _ in range(3)]
        imported = await _imported(workspace, student)
        bookmarked = await api.post(
            "/v1/library/items/bookmark",
            json={"document_id": str(await _book(workspace))},
            headers=bearer(TOKEN),
        )

        both = await api.get(
            "/v1/library/items",
            params=[("kind", "reference_import"), ("kind", "bookmark")],
            headers=bearer(TOKEN),
        )
        assert set(_by_id(both)) == {str(imported), bookmarked.json()["id"]}

        first = await api.get(
            "/v1/library/items", params={"kind": "upload", "limit": 2}, headers=bearer(TOKEN)
        )
        assert len(first.json()) == 2
        following = urlsplit(first.headers["link"].split(";")[0].strip("<>"))
        assert parse_qs(following.query)["kind"] == ["upload"]
        rest = await api.get(
            "/v1/library/items",
            params={"kind": "upload", "limit": 2, "cursor": first.headers["x-next-cursor"]},
            headers=bearer(TOKEN),
        )
        assert {item["id"] for item in [*first.json(), *rest.json()]} == {
            item["id"] for item in uploads
        }

    @pytest.mark.parametrize(
        "params",
        [
            {"kind": "folder"},
            {"query": "x" * (MAX_QUERY_CHARACTERS + 1)},
            {"tag": "x" * (MAX_TAG_CHARACTERS + 1)},
        ],
        ids=["unknown-kind", "long-query", "long-tag"],
    )
    async def test_a_filter_out_of_bounds_is_a_validation_error(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        params: dict[str, str],
    ) -> None:
        response = await api.get("/v1/library/items", params=params, headers=bearer(TOKEN))
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        at_the_bound = await api.get(
            "/v1/library/items",
            params={"query": "x" * MAX_QUERY_CHARACTERS},
            headers=bearer(TOKEN),
        )
        assert at_the_bound.status_code == status.HTTP_200_OK

    async def test_the_tags_are_counted_over_the_students_live_items(
        self,
        api: httpx2.AsyncClient,
        identity: StubIdentityProvider,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
    ) -> None:
        await _added(workspace, student, tags=["exam", "biology"])
        await _added(workspace, student, tags=["exam", "algebra"])
        await _added(workspace, student, tags=["exam"])
        removed = await _added(workspace, student, tags=["exam", "gone"])
        await api.delete(f"/v1/library/items/{removed['id']}", headers=bearer(TOKEN))
        other = await signed_in(api, identity, OTHER)
        await _added(workspace, other, tags=["theirs"])

        tags = await api.get("/v1/library/tags", headers=bearer(TOKEN))

        assert tags.status_code == status.HTTP_200_OK, tags.text
        assert tags.json() == {
            "tags": [
                {"name": "exam", "count": 3},
                {"name": "algebra", "count": 1},
                {"name": "biology", "count": 1},
            ]
        }

    async def test_the_tag_list_is_bounded(
        self, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        async with workspace.database.session() as session:
            for index in range(library.MAX_LISTED_TAGS // MAX_TAGS + 1):
                session.add(
                    LibraryItem(
                        user_id=student,
                        kind=LibraryItemKind.PINNED_PASSAGE,
                        title="t",
                        tags=[f"tag-{index:03d}-{n:02d}" for n in range(MAX_TAGS)],
                    )
                )
        async with workspace.database.session() as session:
            assert len(await library.tag_counts(session, student)) == library.MAX_LISTED_TAGS


# -------------------------------------------------------------------- putting it back ---


class TestRestoring:
    async def test_undo_puts_the_item_back_everywhere_and_is_idempotent(
        self,
        api: httpx2.AsyncClient,
        identity: StubIdentityProvider,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
    ) -> None:
        paper = await _ready_upload(stored, student, references=None)
        await api.delete(f"/v1/library/items/{paper}", headers=bearer(TOKEN))
        assert (
            await api.get(f"/v1/library/items/{paper}", headers=bearer(TOKEN))
        ).status_code == 404

        await signed_in(api, identity, OTHER)
        theirs = await api.post(f"/v1/library/items/{paper}/restore", headers=bearer(OTHER))
        assert theirs.status_code == status.HTTP_404_NOT_FOUND

        restored = await api.post(f"/v1/library/items/{paper}/restore", headers=bearer(TOKEN))
        again = await api.post(f"/v1/library/items/{paper}/restore", headers=bearer(TOKEN))

        assert restored.status_code == status.HTTP_200_OK, restored.text
        assert restored.json()["id"] == str(paper)
        assert again.json() == restored.json()
        assert str(paper) in _by_id(await api.get("/v1/library/items", headers=bearer(TOKEN)))
        async with stored.database.session() as session:
            document = await session.get(CorpusDocument, paper)
            assert document is not None and document.deleted_at is None  # back in retrieval

    async def test_a_removed_file_makes_room_and_comes_back_only_where_it_fits(
        self, api: httpx2.AsyncClient, student: uuid.UUID, stored: WorkspaceRuntime
    ) -> None:
        """Removing a file is how a student makes room (founder, 2026-12-25), so it counts for
        nothing until it is brought back, by undo or by the same bytes sent again, and either way
        there has to be room for it."""

        async def storage() -> dict[str, int]:
            published = await api.get("/v1/capabilities/library", headers=bearer(TOKEN))
            use: dict[str, int] = published.json()["storage"]
            return use

        paper = await _ready_upload(stored, student, references=None)
        assert (await storage())["used_bytes"] == PAPER_BYTES
        await api.delete(f"/v1/library/items/{paper}", headers=bearer(TOKEN))
        assert (await storage())["used_bytes"] == 0

        allowance = (await storage())["allowance_bytes"]
        others = await _fill(stored, student, allowance - PAPER_BYTES + 1)
        undone = await api.post(f"/v1/library/items/{paper}/restore", headers=bearer(TOKEN))
        sent_again = await api.post(
            "/v1/library/items/upload",
            json=_upload(paper.bytes, mime="application/pdf"),
            headers=bearer(TOKEN),
        )

        for refused in (undone, sent_again):
            assert refused.status_code == status.HTTP_413_CONTENT_TOO_LARGE, refused.text
            assert refused.json()["error"]["code"] == "storage_full"
            assert refused.json()["error"]["details"] == {
                "allowance_bytes": allowance,
                "stored_bytes": allowance - PAPER_BYTES + 1,
            }
        assert str(paper) not in _by_id(await api.get("/v1/library/items", headers=bearer(TOKEN)))

        await api.delete(f"/v1/library/items/{others[0]}", headers=bearer(TOKEN))
        restored = await api.post(f"/v1/library/items/{paper}/restore", headers=bearer(TOKEN))
        assert restored.status_code == status.HTTP_200_OK, restored.text

    async def test_a_bookmark_comes_back_without_touching_the_shared_document(
        self, api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        book = await _book(workspace)
        item = (
            await api.post(
                "/v1/library/items/bookmark",
                json={"document_id": str(book)},
                headers=bearer(TOKEN),
            )
        ).json()
        await api.delete(f"/v1/library/items/{item['id']}", headers=bearer(TOKEN))

        restored = await api.post(f"/v1/library/items/{item['id']}/restore", headers=bearer(TOKEN))

        assert restored.json()["bookmarked_document_id"] == str(book)

    async def test_an_erased_or_unknown_item_is_not_found(
        self, api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        item = await _added(workspace, student)
        async with workspace.database.session() as session:
            await library.erase_item(session, student, uuid.UUID(item["id"]))

        for identifier in (item["id"], str(uuid.uuid4())):
            response = await api.post(
                f"/v1/library/items/{identifier}/restore", headers=bearer(TOKEN)
            )
            assert response.status_code == status.HTTP_404_NOT_FOUND


# ------------------------------------------------------------------------ saved once ---


async def _items(runtime: WorkspaceRuntime, kind: LibraryItemKind) -> int:
    async with runtime.database.session() as session:
        counted = await session.scalar(
            select(func.count()).select_from(LibraryItem).where(LibraryItem.kind == kind)
        )
        return int(counted or 0)


class TestSavingOnce:
    async def test_a_passage_is_pinned_once_and_a_removed_pin_comes_back(
        self, api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        first_citation = await _citation(workspace, student)
        async with workspace.database.session() as session:
            cited = await session.get(MessageCitation, first_citation)
            assert cited is not None
            # A second answer quoting the very same passage.
            second_citation = await _cite(session, student, cited.chunk_id)

        created = await api.post(
            "/v1/library/items/pin",
            json={"message_citation_id": str(first_citation), "note": "Key"},
            headers=bearer(TOKEN),
        )
        again = await api.post(
            "/v1/library/items/pin",
            json={"message_citation_id": str(second_citation), "note": "Other"},
            headers=bearer(TOKEN),
        )

        assert created.status_code == status.HTTP_201_CREATED
        assert created.json()["existing"] is False
        assert again.status_code == status.HTTP_200_OK
        assert again.json()["id"] == created.json()["id"]
        assert (again.json()["existing"], again.json()["note"]) == (True, "Key")
        assert await _items(workspace, LibraryItemKind.PINNED_PASSAGE) == 1

        await api.delete(f"/v1/library/items/{created.json()['id']}", headers=bearer(TOKEN))
        back = await api.post(
            "/v1/library/items/pin",
            json={"message_citation_id": str(first_citation)},
            headers=bearer(TOKEN),
        )
        assert back.status_code == status.HTTP_200_OK
        assert (back.json()["id"], back.json()["existing"]) == (created.json()["id"], False)
        assert created.json()["id"] in _by_id(
            await api.get("/v1/library/items", headers=bearer(TOKEN))
        )
        async with workspace.database.session() as session:
            documents = await session.scalar(
                select(func.count())
                .select_from(CorpusDocument)
                .where(CorpusDocument.owner_user_id == student)
            )
        assert documents == 1  # one copy of the passage, never a second

    async def test_two_simultaneous_pins_of_one_passage_are_one_item(
        self, api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        citation = await _citation(workspace, student)
        body = {"message_citation_id": str(citation)}

        first, second = await asyncio.gather(
            api.post("/v1/library/items/pin", json=body, headers=bearer(TOKEN)),
            api.post("/v1/library/items/pin", json=body, headers=bearer(TOKEN)),
        )

        assert sorted([first.status_code, second.status_code]) == [200, 201]
        assert first.json()["id"] == second.json()["id"]
        assert await _items(workspace, LibraryItemKind.PINNED_PASSAGE) == 1

    async def test_a_document_is_bookmarked_once_even_at_once(
        self, api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        book = await _book(workspace)
        body = {"document_id": str(book), "tags": ["reading"]}

        first, second = await asyncio.gather(
            api.post("/v1/library/items/bookmark", json=body, headers=bearer(TOKEN)),
            api.post("/v1/library/items/bookmark", json=body, headers=bearer(TOKEN)),
        )
        assert sorted([first.status_code, second.status_code]) == [200, 201]
        assert first.json()["id"] == second.json()["id"]
        assert {first.json()["existing"], second.json()["existing"]} == {True, False}

        await api.delete(f"/v1/library/items/{first.json()['id']}", headers=bearer(TOKEN))
        back = await api.post("/v1/library/items/bookmark", json=body, headers=bearer(TOKEN))
        assert (back.status_code, back.json()["id"], back.json()["existing"]) == (
            200,
            first.json()["id"],
            False,
        )
        assert back.json()["tags"] == ["reading"]
        assert await _items(workspace, LibraryItemKind.BOOKMARK) == 1

    async def test_one_students_save_is_never_another_students_item(
        self,
        api: httpx2.AsyncClient,
        identity: StubIdentityProvider,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
    ) -> None:
        book = await _book(workspace)
        mine = await api.post(
            "/v1/library/items/bookmark", json={"document_id": str(book)}, headers=bearer(TOKEN)
        )
        await signed_in(api, identity, OTHER)
        theirs = await api.post(
            "/v1/library/items/bookmark", json={"document_id": str(book)}, headers=bearer(OTHER)
        )
        assert theirs.status_code == status.HTTP_201_CREATED
        assert theirs.json()["id"] != mine.json()["id"]

    async def test_uploading_a_file_already_in_the_library_says_so(
        self, api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        data = NOTES + uuid.uuid4().hex.encode()

        created = await api.post(
            "/v1/library/items/upload", json=_upload(data), headers=bearer(TOKEN)
        )
        again = await api.post(
            "/v1/library/items/upload", json=_upload(data), headers=bearer(TOKEN)
        )
        await api.delete(f"/v1/library/items/{created.json()['id']}", headers=bearer(TOKEN))
        restored = await api.post(
            "/v1/library/items/upload", json=_upload(data), headers=bearer(TOKEN)
        )

        assert created.json()["existing"] is False
        assert (again.json()["id"], again.json()["existing"]) == (created.json()["id"], True)
        assert (restored.json()["id"], restored.json()["existing"]) == (
            created.json()["id"],
            False,
        )
        # The status code is as it was: the body is what a client reads.
        assert {created.status_code, again.status_code, restored.status_code} == {201}


# -------------------------------------------------------------------------- editing ---


class TestEditing:
    async def test_a_title_is_renamed_and_a_note_cleared_or_kept(
        self, api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        item = await _added(workspace, student)
        path = f"/v1/library/items/{item['id']}"
        await api.patch(path, json={"note": "Revise"}, headers=bearer(TOKEN))

        renamed = await api.patch(path, json={"title": "  Week 3 notes  "}, headers=bearer(TOKEN))
        assert (renamed.json()["title"], renamed.json()["note"]) == ("Week 3 notes", "Revise")
        cleared = await api.patch(path, json={"note": None}, headers=bearer(TOKEN))
        assert (cleared.json()["note"], cleared.json()["title"]) == (None, "Week 3 notes")
        await api.patch(path, json={"note": "Again"}, headers=bearer(TOKEN))
        emptied = await api.patch(path, json={"note": ""}, headers=bearer(TOKEN))
        assert emptied.json()["note"] is None
        untouched = await api.patch(path, json={"tags": ["x"]}, headers=bearer(TOKEN))
        assert (untouched.json()["note"], untouched.json()["title"]) == (None, "Week 3 notes")

        found = await api.get(
            "/v1/library/items", params={"query": "week 3"}, headers=bearer(TOKEN)
        )
        assert [entry["id"] for entry in found.json()] == [item["id"]]

    @pytest.mark.parametrize(
        "payload",
        [
            {"title": ""},
            {"title": "   "},
            {"title": "x" * (MAX_TITLE_CHARACTERS + 1)},
            {"note": "x" * (MAX_NOTE_CHARACTERS + 1)},
            {"owner": "someone"},
        ],
        ids=["empty", "blank", "long-title", "long-note", "unknown-field"],
    )
    async def test_an_edit_out_of_bounds_is_refused(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        payload: dict[str, str],
    ) -> None:
        item = await _added(workspace, student)
        refused = await api.patch(
            f"/v1/library/items/{item['id']}", json=payload, headers=bearer(TOKEN)
        )
        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# ---------------------------------------------------------------------- what is accepted ---


async def test_the_library_publishes_the_limits_its_routes_enforce(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    await _ready_upload(workspace, student, references=None)

    published = await api.get("/v1/capabilities/library", headers=bearer(TOKEN))

    assert published.status_code == status.HTTP_200_OK, published.text
    async with workspace.database.session() as session:
        used = sum((await stored_bytes(session, student)).values())
    assert used == PAPER_BYTES
    body = published.json()
    allowance = body["storage"].pop("allowance_bytes")
    assert allowance > 0
    assert body == {
        "max_tags": MAX_TAGS,
        "max_tag_length": MAX_TAG_CHARACTERS,
        "max_note_length": MAX_NOTE_CHARACTERS,
        "max_title_length": MAX_TITLE_CHARACTERS,
        "max_query_length": MAX_QUERY_CHARACTERS,
        "max_passage_length": library.MAX_PASSAGE_CHARACTERS,
        "endnote": {
            "max_bytes": file_import.MAX_FILE_BYTES,
            "extensions": [".ris", ".bib", ".xml"],
        },
        "storage": {"used_bytes": used},
    }


# ---------------------------------------------------------------------------- exports ---


async def _export(api: httpx2.AsyncClient, body: dict[str, Any]) -> httpx2.Response:
    return await api.post("/v1/exports", json=body, headers=bearer(TOKEN))


class TestExportingLibraryItems:
    async def test_a_removed_item_is_not_exported(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        imported = await _imported(workspace, student)
        await api.delete(f"/v1/library/items/{imported}", headers=bearer(TOKEN))

        one = await _export(
            api, {"subject_kind": "library_item", "subject_id": str(imported), "format": "ris"}
        )
        several = await _export(
            api, {"subject_kind": "library_items", "subject_ids": [str(imported)], "format": "ris"}
        )

        assert one.status_code == status.HTTP_404_NOT_FOUND
        assert several.status_code == status.HTTP_404_NOT_FOUND
        assert queue.jobs == []

    async def test_several_items_render_as_one_bibliography_in_the_order_asked(
        self,
        api: httpx2.AsyncClient,
        api_app: FastAPI,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        imported = await _imported(stored, student)
        upload = await _ready_upload(stored, student, references=None)

        accepted = await _export(
            api,
            {
                "subject_kind": "library_items",
                "subject_ids": [str(upload), str(imported), str(upload)],
                "format": "bibtex",
            },
        )

        assert accepted.status_code == status.HTTP_202_ACCEPTED, accepted.text
        export_id = accepted.json()["id"]
        async with stored.database.session() as session:
            row = await session.get(Export, uuid.UUID(export_id))
            assert row is not None
            assert (row.subject_id, row.subject_ids) == (None, [upload, imported])
        assert (
            await workspace_jobs.render_export(ctx(jobs_for(api_app, stored)), export_id) == "ready"
        )
        read = await api.get(f"/v1/exports/{export_id}", headers=bearer(TOKEN))
        assert read.json()["status"] == "ready"
        async with stored.database.session() as session:
            row = await session.get(Export, uuid.UUID(export_id))
            assert row is not None and row.storage_key is not None
            key = row.storage_key
        text = (await stored.storage.get(key)).decode("utf-8")
        assert text.count("@") == 2
        assert text.index("paper.pdf") < text.index("Structure of Scientific Revolutions")
        assert "Kuhn" in text

    async def test_a_bibliography_downloads_under_its_one_items_title_or_the_fallback(
        self, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        """A list of one item is called what the item is; several have no one title, so the
        download is `DOWNLOAD_FALLBACK` (§16.4)."""
        imported = await _imported(workspace, student)
        upload = await _ready_upload(workspace, student, references=None)

        async with workspace.database.session() as session:
            one = await exports.title_of(
                session,
                owner_id=student,
                subject_kind=ExportSubjectKind.LIBRARY_ITEMS,
                subject_id=None,
                subject_ids=[imported],
            )
            several = await exports.title_of(
                session,
                owner_id=student,
                subject_kind=ExportSubjectKind.LIBRARY_ITEMS,
                subject_id=None,
                subject_ids=[upload, imported],
            )
            someone_elses = await exports.title_of(
                session,
                owner_id=uuid.uuid4(),
                subject_kind=ExportSubjectKind.LIBRARY_ITEMS,
                subject_id=None,
                subject_ids=[imported],
            )

        assert one == "The Structure of Scientific Revolutions"
        assert several is None
        assert someone_elses is None
        assert exports.content_disposition(several, ExportFormat.BIBTEX).startswith(
            'attachment; filename="Eulen export.bib"'
        )

    async def test_an_item_removed_before_the_render_fails_it_as_not_found(
        self,
        api: httpx2.AsyncClient,
        api_app: FastAPI,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        """The render refuses before it writes anything, so no bucket is needed; the failure is
        recorded as the stable code, never as English (§16.4)."""
        imported = await _imported(workspace, student)
        kept = await _ready_upload(workspace, student, references=None)
        accepted = await _export(
            api,
            {
                "subject_kind": "library_items",
                "subject_ids": [str(kept), str(imported)],
                "format": "ris",
            },
        )
        assert accepted.status_code == status.HTTP_202_ACCEPTED, accepted.text
        export_id = accepted.json()["id"]
        await api.delete(f"/v1/library/items/{imported}", headers=bearer(TOKEN))

        assert (
            await workspace_jobs.render_export(ctx(jobs_for(api_app, workspace)), export_id)
            == "failed"
        )
        read = await api.get(f"/v1/exports/{export_id}", headers=bearer(TOKEN))
        assert read.json()["status"] == "failed"
        assert read.json()["error_reason"] == exports.ExportErrorReason.SUBJECT_NOT_FOUND
        async with workspace.database.session() as session:
            row = await session.get(Export, uuid.UUID(export_id))
            assert row is not None
            assert row.error_reason == "subject_not_found"

    async def test_a_format_a_bibliography_does_not_come_in_is_refused_by_its_code(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        imported = await _imported(workspace, student)

        refused = await _export(
            api, {"subject_kind": "library_items", "subject_ids": [str(imported)], "format": "pdf"}
        )

        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert refused.json()["error"]["details"] == {"reason": "not_exportable"}
        assert queue.jobs == []

    @pytest.mark.parametrize(
        "body",
        [
            {"subject_kind": "library_items", "format": "ris"},
            {"subject_kind": "library_items", "subject_ids": [], "format": "ris"},
            {
                "subject_kind": "library_items",
                "subject_ids": [str(uuid.uuid4())],
                "subject_id": str(uuid.uuid4()),
                "format": "ris",
            },
            {
                "subject_kind": "library_item",
                "subject_ids": [str(uuid.uuid4())],
                "format": "ris",
            },
            {
                "subject_kind": "library_items",
                "subject_ids": [str(uuid.uuid4()) for _ in range(exports.MAX_EXPORT_ITEMS + 1)],
                "format": "ris",
            },
        ],
        ids=["no-ids", "empty-ids", "both", "ids-for-one", "too-many"],
    )
    async def test_a_subject_named_the_wrong_way_is_a_validation_error(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        body: dict[str, Any],
    ) -> None:
        response = await _export(api, body)
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    async def test_another_students_item_in_the_list_is_not_found(
        self,
        api: httpx2.AsyncClient,
        identity: StubIdentityProvider,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        mine = await _imported(workspace, student)
        other = await signed_in(api, identity, OTHER)
        theirs = await _imported(workspace, other)

        response = await _export(
            api,
            {
                "subject_kind": "library_items",
                "subject_ids": [str(mine), str(theirs)],
                "format": "bibtex",
            },
        )
        unsupported = await _export(
            api, {"subject_kind": "library_items", "subject_ids": [str(mine)], "format": "pdf"}
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert unsupported.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert queue.jobs == []
