"""The reader's two backend surfaces (§16.1): saving a passage selected in the student's own file
to the Library, and the page the student was last on in each of their files.

**A saved passage is only ever words the file holds.** `POST /v1/library/items/passage` looks for
the selection in the file's stored text on the page named and the pages beside it, tolerating
exactly what a viewer's text layer differs by, and keeps the stored text it matched; anything
else is `422 passage_not_in_file` and nothing is written. Otherwise it is a pin in every respect:
the same item kind, the same copy, the same charge, the same once-per-passage rule.

**A place is last-read-wins.** `PUT .../position` stores a page only if the student was on it
later than on the page stored, so a device that syncs late never moves them back.

Against the real application on real Postgres and Redis; storage is not touched, since neither
surface reads a file's bytes.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import event, func, select, update

from eulen.accounts.ledger import ComputePurpose, ModelCall
from eulen.accounts.metering import Action, CreditLedgerEntry, LedgerStatus
from eulen.accounts.models import Role
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.chat.models import Message, MessageCitation, MessageRole, Thread
from eulen.data.objects import StoragePrefix, content_addressed_key
from eulen.knowledge import corpus
from eulen.knowledge.corpus import Embedded
from eulen.knowledge.models import CorpusChunk, CorpusDocument, DocumentKind
from eulen.workspace import library
from eulen.workspace.indexing import LibraryIndexer
from eulen.workspace.models import (
    LibraryIngestStatus,
    LibraryItem,
    LibraryItemKind,
    PageRead,
    ReadingPosition,
)
from eulen.workspace.reading import PagesRead
from eulen.workspace.runtime import STATE_ATTRIBUTE, WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer, become, catalogue_course
from tests.eulen.agent.conftest import RecordingQueue, signed_in_fresh

TOKEN = "reader-student"
OTHER = "reader-stranger"

pytestmark = pytest.mark.usefixtures("api_app")

BBOX = {"top": 0.1, "left": 0.1, "width": 0.8, "height": 0.2}

PAGE_THREE = (
    "Ribosomes translate messenger RNA into protein. The \ufb01rst step, initi-\n"
    "ation, needs the small subunit."
)
PAGE_THREE_SECOND = "Elongation then adds one amino acid at a time to the growing chain."
PAGE_FOUR = "Folding follows, often helped by chaperones."
PAGE_SIX = "Ubiquitin marks a protein for the proteasome."


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in_fresh(api, identity, TOKEN)


@pytest.fixture
async def stranger(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in_fresh(api, identity, OTHER)


async def _document(
    runtime: WorkspaceRuntime,
    document_id: uuid.UUID,
    owner: uuid.UUID | None,
    pages: Sequence[tuple[int | None, str]] = (),
    *,
    kind: DocumentKind = DocumentKind.USER_UPLOAD,
) -> None:
    """A corpus document with one chunk per `(page, text)`, in order, as ingestion writes."""
    async with runtime.database.session() as session:
        document = await corpus.add_document(
            session,
            kind=kind,
            title="Cell biology, chapter 7",
            language="en",
            licence_cleared_at=datetime.now(UTC),
            owner_user_id=owner,
            document_id=document_id,
        )
        for index, (page, body) in enumerate(pages):
            await corpus.add_chunk(
                session,
                document,
                body=body,
                order_index=index,
                page=page,
                bbox=BBOX if page is not None else None,
                english_configuration="english",
                arabic_configuration="arabic",
            )


STANDARD_PAGES: tuple[tuple[int | None, str], ...] = (
    (3, PAGE_THREE),
    (3, PAGE_THREE_SECOND),
    (4, PAGE_FOUR),
    (6, PAGE_SIX),
)


async def _upload(
    runtime: WorkspaceRuntime,
    owner: uuid.UUID,
    pages: Sequence[tuple[int | None, str]] = STANDARD_PAGES,
    *,
    status_: LibraryIngestStatus = LibraryIngestStatus.READY,
    page_count: int | None = 12,
) -> uuid.UUID:
    """A Library upload of `owner`'s and the document it was ingested into, one id for both."""
    digest = uuid.uuid4().hex * 2
    async with runtime.database.session() as session:
        item = LibraryItem(
            user_id=owner,
            kind=LibraryItemKind.UPLOAD,
            title="chapter-7.pdf",
            tags=[],
            mime="application/pdf",
            bytes=2048,
            sha256=digest,
            storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, digest),
            ingest_status=status_,
            page_count=page_count,
        )
        session.add(item)
        await session.flush()
        identifier = item.id
    await _document(runtime, identifier, owner, pages)
    return identifier


async def _attachment(
    runtime: WorkspaceRuntime,
    owner: uuid.UUID,
    *,
    status_: IngestStatus = IngestStatus.READY,
    page_count: int | None = 12,
) -> uuid.UUID:
    """A chat attachment of `owner`'s and its document, one id for both."""
    digest = uuid.uuid4().hex * 2
    async with runtime.database.session() as session:
        attachment = Attachment(
            owner_user_id=owner,
            filename="lecture-7.pdf",
            storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, digest),
            mime="application/pdf",
            bytes=2048,
            sha256=digest,
            ingest_status=status_,
            page_count=page_count,
        )
        session.add(attachment)
        await session.flush()
        identifier = attachment.id
    await _document(runtime, identifier, owner, STANDARD_PAGES)
    return identifier


def _body(file_id: uuid.UUID, text: str, *, page: int = 3, kind: str = "library_item") -> Any:
    return {"file": {"kind": kind, "id": str(file_id)}, "page": page, "text": text}


async def _save(api: httpx2.AsyncClient, body: Any, token: str = TOKEN) -> httpx2.Response:
    return await api.post("/v1/library/items/passage", json=body, headers=bearer(token))


async def _pinned(runtime: WorkspaceRuntime) -> int:
    async with runtime.database.session() as session:
        counted = await session.scalar(
            select(func.count())
            .select_from(LibraryItem)
            .where(LibraryItem.kind == LibraryItemKind.PINNED_PASSAGE)
        )
    return int(counted or 0)


async def _chunk_on(runtime: WorkspaceRuntime, document_id: uuid.UUID, text: str) -> uuid.UUID:
    async with runtime.database.session() as session:
        found = await session.scalar(
            select(CorpusChunk.id).where(
                CorpusChunk.document_id == document_id, CorpusChunk.text == text
            )
        )
    assert found is not None
    return found


# ------------------------------------------------------------------- saving a passage ---


class TestSavingAPassage:
    async def test_a_selection_is_saved_as_the_files_own_text(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        """The viewer joined the hyphenated word and expanded the ligature; the passage kept is
        what the file holds, its page is the page, and its source is the file."""
        item = await _upload(workspace, student)

        saved = await _save(
            api,
            _body(item, "The first step, initiation, needs the small subunit.")
            | {"tags": ["exam"], "note": "Start here"},
        )

        assert saved.status_code == status.HTTP_201_CREATED, saved.text
        body = saved.json()
        assert (body["kind"], body["existing"], body["tags"], body["note"]) == (
            "pinned_passage",
            False,
            ["exam"],
            "Start here",
        )
        assert body["passage"] == {
            "text": "The \ufb01rst step, initi-\nation, needs the small subunit.",
            "page": 3,
            "source_title": "Cell biology, chapter 7",
            "source_file": {"kind": "library_item", "id": str(item)},
        }
        async with workspace.database.session() as session:
            row = await session.get(LibraryItem, uuid.UUID(body["id"]))
            assert row is not None
            assert row.source_document_id == item
            assert row.source_chunk_id == await _chunk_on(workspace, item, PAGE_THREE)
            copied = await session.get(CorpusDocument, row.id)
            assert copied is not None
            assert (copied.owner_user_id, copied.kind) == (student, DocumentKind.USER_UPLOAD)

    @pytest.mark.parametrize(
        "selection",
        [
            "Ribosomes translate messenger RNA into protein.",
            "Ribosomes  translate\nmessenger RNA\ninto protein.",
            "The \ufb01rst step, initi-\nation",
            "The first step, initi- ation",
            "Elongation then adds one amino acid",
        ],
        ids=["exact", "white-space", "ligature-and-hyphen", "viewer-spacing", "second-chunk"],
    )
    async def test_what_a_text_layer_differs_by_does_not_refuse_a_true_selection(
        self,
        api: httpx2.AsyncClient,
        workspace: WorkspaceRuntime,
        student: uuid.UUID,
        selection: str,
    ) -> None:
        item = await _upload(workspace, student)

        saved = await _save(api, _body(item, selection))

        assert saved.status_code == status.HTTP_201_CREATED, saved.text

    async def test_curly_quotation_marks_in_the_file_match_straight_ones(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        item = await _upload(
            workspace, student, ((1, "The subunit\u2019s \u201ccap\u201d binds first."),)
        )

        saved = await _save(api, _body(item, 'The subunit\'s "cap" binds first.', page=1))

        assert saved.status_code == status.HTTP_201_CREATED, saved.text
        assert saved.json()["passage"]["text"] == "The subunit\u2019s \u201ccap\u201d binds first."

    async def test_a_passage_over_a_page_break_is_found_from_either_page(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        """It opens on page 3 and runs onto page 4; whichever page the client names, it is the
        same passage, and the Library shows the page it opens on."""
        item = await _upload(workspace, student)
        selection = "to the growing chain. Folding follows"

        from_three = await _save(api, _body(item, selection, page=3))
        from_four = await _save(api, _body(item, selection, page=4))

        assert from_three.status_code == status.HTTP_201_CREATED, from_three.text
        assert from_four.status_code == status.HTTP_200_OK, from_four.text
        assert from_four.json()["id"] == from_three.json()["id"]
        passage = from_three.json()["passage"]
        assert passage["page"] == 3
        assert passage["text"].startswith("to the growing chain.")
        assert passage["text"].endswith("Folding follows")

    async def test_a_passage_wholly_on_another_page_is_not_in_the_file_on_this_one(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        """Page 4 is beside page 3, but a passage that lies only on page 4 is not what the student
        was reading on page 3 — and page 6 is not beside it at all."""
        item = await _upload(workspace, student)

        neighbour = await _save(api, _body(item, "Folding follows, often helped", page=3))
        far = await _save(api, _body(item, "Ubiquitin marks a protein", page=3))
        right_page = await _save(api, _body(item, "Ubiquitin marks a protein", page=6))

        for refused in (neighbour, far):
            assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, refused.text
            assert refused.json()["error"]["code"] == "passage_not_in_file"
        assert right_page.status_code == status.HTTP_201_CREATED, right_page.text
        assert right_page.json()["passage"]["page"] == 6

    async def test_words_the_file_does_not_hold_are_refused_and_nothing_is_written(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        item = await _upload(workspace, student)

        refused = await _save(api, _body(item, "Ribosomes transcribe messenger RNA"))

        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, refused.text
        error = refused.json()["error"]
        assert error["code"] == "passage_not_in_file"
        assert error["message"]  # authored copy the student reads
        assert await _pinned(workspace) == 0

    async def test_an_arabic_refusal_is_worded_in_arabic(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        item = await _upload(workspace, student)
        preferred = await api.patch(
            "/v1/me/preferences", headers=bearer(TOKEN), json={"preferred_language": "ar"}
        )
        assert preferred.status_code == status.HTTP_200_OK, preferred.text

        refused = await _save(api, _body(item, "not in this file"))

        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, refused.text
        assert "\u0645\u0644\u0641" in refused.json()["error"]["message"]

    async def test_a_page_past_the_files_last_is_refused(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        item = await _upload(workspace, student, page_count=5)

        refused = await _save(api, _body(item, "Ubiquitin marks a protein", page=6))

        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, refused.text
        error = refused.json()["error"]
        assert (error["code"], error["details"]["code"]) == ("invalid_scope", "page_out_of_range")

    async def test_a_file_without_pages_is_searched_whole(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        """A format with no pages has no page to look on; the student's page is not a fact
        about it, and the passage carries none."""
        item = await _upload(
            workspace,
            student,
            ((None, "Notes. Mitosis makes two identical cells."),),
            page_count=None,
        )

        saved = await _save(api, _body(item, "Mitosis makes two identical cells.", page=1))

        assert saved.status_code == status.HTTP_201_CREATED, saved.text
        assert saved.json()["passage"]["page"] is None

    async def test_an_attachment_is_saved_through_its_own_door(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        attachment = await _attachment(workspace, student)

        saved = await _save(api, _body(attachment, "Folding follows", page=4, kind="attachment"))

        assert saved.status_code == status.HTTP_201_CREATED, saved.text
        assert saved.json()["passage"]["source_file"] == {
            "kind": "attachment",
            "id": str(attachment),
        }

    @pytest.mark.parametrize(
        "case",
        [
            "another_students_upload",
            "another_students_attachment",
            "removed_item",
            "pending_upload",
            "processing_attachment",
            "pinned_passage",
            "reference_import",
            "bookmark",
            "wrong_door",
            "unknown",
        ],
    )
    async def test_anything_but_the_students_own_ready_file_is_not_found(
        self,
        api: httpx2.AsyncClient,
        workspace: WorkspaceRuntime,
        student: uuid.UUID,
        stranger: uuid.UUID,
        case: str,
    ) -> None:
        """One answer for every reason, so a prober learns nothing from which they got (§21.2)."""
        kind = "library_item"
        if case == "another_students_upload":
            target = await _upload(workspace, stranger)
        elif case == "another_students_attachment":
            target, kind = await _attachment(workspace, stranger), "attachment"
        elif case == "removed_item":
            target = await _upload(workspace, student)
            removed = await api.delete(f"/v1/library/items/{target}", headers=bearer(TOKEN))
            assert removed.status_code == status.HTTP_204_NO_CONTENT
        elif case == "pending_upload":
            target = await _upload(workspace, student, status_=LibraryIngestStatus.PENDING)
        elif case == "processing_attachment":
            target = await _attachment(workspace, student, status_=IngestStatus.PROCESSING)
            kind = "attachment"
        elif case in ("pinned_passage", "reference_import"):
            target = uuid.uuid4()
            await _document(workspace, target, student, STANDARD_PAGES)
            async with workspace.database.session() as session:
                session.add(
                    LibraryItem(
                        id=target,
                        user_id=student,
                        kind=LibraryItemKind(case),
                        title="Cell biology",
                        tags=[],
                    )
                )
        elif case == "bookmark":
            book = uuid.uuid4()
            await _document(workspace, book, None, STANDARD_PAGES, kind=DocumentKind.BOOK)
            async with workspace.database.session() as session:
                bookmark = LibraryItem(
                    user_id=student,
                    kind=LibraryItemKind.BOOKMARK,
                    title="Cell biology",
                    tags=[],
                    bookmarked_document_id=book,
                )
                session.add(bookmark)
                await session.flush()
                target = bookmark.id
        elif case == "wrong_door":
            target, kind = await _upload(workspace, student), "attachment"
        else:
            target = uuid.uuid4()

        refused = await _save(api, _body(target, "Folding follows", page=4, kind=kind))

        assert refused.status_code == status.HTTP_404_NOT_FOUND, refused.text
        assert refused.json()["error"]["code"] == "not_found"

    @pytest.mark.parametrize(
        "change",
        [
            {"text": ""},
            {"text": "   \n "},
            {"text": "x" * (library.MAX_PASSAGE_CHARACTERS + 1)},
            {"page": 0},
            # Past any page a file has and past the column's `integer`: refused, not a 500.
            {"page": 100_001},
            {"page": 2**31},
            {"file": {"kind": "book", "id": str(uuid.uuid4())}},
            {"tags": [""]},
            {"unexpected": True},
        ],
    )
    async def test_a_malformed_request_is_refused_before_anything_is_read(
        self,
        api: httpx2.AsyncClient,
        workspace: WorkspaceRuntime,
        student: uuid.UUID,
        change: dict[str, Any],
    ) -> None:
        item = await _upload(workspace, student)

        refused = await _save(api, _body(item, "Folding follows", page=4) | change)

        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, refused.text

    async def test_the_longest_selection_allowed_is_accepted(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        longest = ("Mitosis divides a cell. " * 100)[: library.MAX_PASSAGE_CHARACTERS].strip()
        item = await _upload(workspace, student, ((1, longest),))

        saved = await _save(api, _body(item, f"  {longest}  ", page=1))

        assert saved.status_code == status.HTTP_201_CREATED, saved.text


# ------------------------------------------------------------------------ saving once ---


class TestSavingOnce:
    async def test_the_same_passage_is_one_item_and_a_removed_one_comes_back(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        item = await _upload(workspace, student)

        created = await _save(api, _body(item, "Folding follows, often helped", page=4))
        again = await _save(
            api, _body(item, "Folding  follows,\noften helped", page=4) | {"note": "Other"}
        )

        assert created.status_code == status.HTTP_201_CREATED, created.text
        assert again.status_code == status.HTTP_200_OK, again.text
        assert (again.json()["id"], again.json()["existing"], again.json()["note"]) == (
            created.json()["id"],
            True,
            None,
        )
        assert await _pinned(workspace) == 1

        removed = await api.delete(
            f"/v1/library/items/{created.json()['id']}", headers=bearer(TOKEN)
        )
        assert removed.status_code == status.HTTP_204_NO_CONTENT
        back = await _save(api, _body(item, "Folding follows, often helped", page=4))

        assert back.status_code == status.HTTP_200_OK, back.text
        assert (back.json()["id"], back.json()["existing"]) == (created.json()["id"], False)
        assert await _pinned(workspace) == 1

    async def test_two_passages_of_one_chunk_are_two_items(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        item = await _upload(workspace, student)

        first = await _save(api, _body(item, "Ribosomes translate messenger RNA"))
        second = await _save(api, _body(item, "needs the small subunit"))

        assert {first.status_code, second.status_code} == {status.HTTP_201_CREATED}
        assert first.json()["id"] != second.json()["id"]

    async def test_two_simultaneous_saves_are_one_item(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        item = await _upload(workspace, student)
        body = _body(item, "Folding follows", page=4)

        first, second = await asyncio.gather(_save(api, body), _save(api, body))

        assert sorted([first.status_code, second.status_code]) == [200, 201]
        assert first.json()["id"] == second.json()["id"]
        assert await _pinned(workspace) == 1

    async def test_a_pinned_citation_and_the_same_passage_from_the_reader_are_one_item(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        """A citation of the student's own file pinned whole, then the same words selected in
        the reader: the same passage of the same file."""
        item = await _upload(workspace, student)
        citation = await _citation(workspace, student, await _chunk_on(workspace, item, PAGE_FOUR))

        pinned = await api.post(
            "/v1/library/items/pin",
            json={"message_citation_id": str(citation)},
            headers=bearer(TOKEN),
        )
        selected = await _save(api, _body(item, PAGE_FOUR, page=4))

        assert pinned.status_code == status.HTTP_201_CREATED, pinned.text
        assert pinned.json()["passage"]["source_file"] == {"kind": "library_item", "id": str(item)}
        assert selected.status_code == status.HTTP_200_OK, selected.text
        assert (selected.json()["id"], selected.json()["existing"]) == (pinned.json()["id"], True)

    async def test_a_sentence_saved_from_the_reader_is_not_the_whole_chunk_a_citation_pins(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        """Pinning a citation keeps the cited chunk whole, so an earlier sentence of it saved in
        the reader is not that pin's answer."""
        item = await _upload(workspace, student)
        chunk = await _chunk_on(workspace, item, PAGE_THREE)
        sentence = await _save(api, _body(item, "Ribosomes translate messenger RNA"))
        citation = await _citation(workspace, student, chunk)

        pinned = await api.post(
            "/v1/library/items/pin",
            json={"message_citation_id": str(citation)},
            headers=bearer(TOKEN),
        )

        assert sentence.status_code == status.HTTP_201_CREATED, sentence.text
        assert pinned.status_code == status.HTTP_201_CREATED, pinned.text
        assert pinned.json()["id"] != sentence.json()["id"]
        assert pinned.json()["passage"]["text"] == PAGE_THREE


async def _citation(runtime: WorkspaceRuntime, owner: uuid.UUID, chunk_id: uuid.UUID) -> uuid.UUID:
    """A verified citation of `chunk_id` in an answer in `owner`'s own thread."""
    async with runtime.database.session() as session:
        thread = Thread(user_id=owner, title="A thread")
        session.add(thread)
        await session.flush()
        message_id = uuid.uuid4()
        session.add(
            Message(
                id=message_id,
                thread_id=thread.id,
                role=MessageRole.ASSISTANT,
                content="An answer.",
                branch_root_id=message_id,
                sequence=0,
            )
        )
        await session.flush()
        citation = MessageCitation(
            message_id=message_id,
            chunk_id=chunk_id,
            quote="Folding",
            char_start=0,
            char_end=7,
            page=4,
            verified=True,
        )
        session.add(citation)
        await session.flush()
        return citation.id


# ---------------------------------------------------------------------------- charging ---


EMBEDDING_MODEL = "qwen/qwen3-embedding-4b"


@pytest.fixture
def embedding(api_app: FastAPI, workspace: WorkspaceRuntime) -> list[tuple[str, ...]]:
    """The workspace's indexer, embedding through a recorded provider that bills each call — the
    real credit service and database behind it."""
    calls: list[tuple[str, ...]] = []

    async def embed(texts: Sequence[str]) -> Embedded:
        calls.append(tuple(texts))
        billed = ModelCall(
            purpose=ComputePurpose.EMBEDDING,
            model_requested=EMBEDDING_MODEL,
            model_served=EMBEDDING_MODEL,
            occurred_at=datetime.now(UTC),
            input_tokens=12 * len(texts),
        )
        return Embedded(vectors=tuple([0.1] * 1024 for _ in texts), calls=(billed,))

    swapped = replace(
        workspace,
        indexer=LibraryIndexer(
            credits=workspace.indexer.credits,
            database=workspace.database,
            embedding_model=EMBEDDING_MODEL,
            embed=embed,
        ),
    )
    setattr(api_app.state, STATE_ATTRIBUTE, swapped)
    return calls


async def _indexing_entries(runtime: WorkspaceRuntime) -> list[CreditLedgerEntry]:
    async with runtime.database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry).where(CreditLedgerEntry.action == Action.LIBRARY_INDEXING)
        )
        return list(found.scalars())


async def test_a_saved_passage_is_charged_as_a_pin_is_and_an_existing_one_is_not(
    api: httpx2.AsyncClient,
    workspace: WorkspaceRuntime,
    student: uuid.UUID,
    embedding: list[tuple[str, ...]],
) -> None:
    """One settled indexing action per new passage, whichever door it came through; the answer
    with the item the student already had embeds and charges nothing."""
    item = await _upload(workspace, student)
    citation = await _citation(workspace, student, await _chunk_on(workspace, item, PAGE_SIX))

    pinned = await api.post(
        "/v1/library/items/pin",
        json={"message_citation_id": str(citation)},
        headers=bearer(TOKEN),
    )
    saved = await _save(api, _body(item, "Folding follows", page=4))
    again = await _save(api, _body(item, "Folding follows", page=4))

    assert (pinned.status_code, saved.status_code, again.status_code) == (201, 201, 200)
    assert embedding == [(PAGE_SIX,), ("Folding follows",)]
    entries = await _indexing_entries(workspace)
    assert [entry.status for entry in entries] == [LedgerStatus.SETTLED, LedgerStatus.SETTLED]
    assert all((entry.charged_credits or 0) > 0 for entry in entries)
    assert {entry.user_id for entry in entries} == {student}


# ------------------------------------------------------------ the file a passage is from ---


class TestTheFileAPassageIsFrom:
    async def test_is_named_on_the_list_and_the_item_until_the_file_is_removed(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        item = await _upload(workspace, student)
        saved = await _save(api, _body(item, "Folding follows", page=4))
        passage_id = saved.json()["id"]
        named = {"kind": "library_item", "id": str(item)}

        listed = await api.get("/v1/library/items", headers=bearer(TOKEN))
        read = await api.get(f"/v1/library/items/{passage_id}", headers=bearer(TOKEN))
        assert {row["id"]: row for row in listed.json()}[passage_id]["passage"][
            "source_file"
        ] == named
        assert read.json()["passage"]["source_file"] == named

        await api.delete(f"/v1/library/items/{item}", headers=bearer(TOKEN))

        listed = await api.get("/v1/library/items", headers=bearer(TOKEN))
        read = await api.get(f"/v1/library/items/{passage_id}", headers=bearer(TOKEN))
        assert {row["id"]: row for row in listed.json()}[passage_id]["passage"][
            "source_file"
        ] is None
        assert read.json()["passage"]["source_file"] is None

    async def test_another_students_file_is_never_named(
        self,
        api: httpx2.AsyncClient,
        workspace: WorkspaceRuntime,
        student: uuid.UUID,
        stranger: uuid.UUID,
    ) -> None:
        """A passage whose recorded source is someone else's file — however it came to be — does
        not hand the student a way to that file."""
        theirs = await _upload(workspace, stranger)
        passage = uuid.uuid4()
        await _document(workspace, passage, student, ((None, PAGE_FOUR),))
        async with workspace.database.session() as session:
            session.add(
                LibraryItem(
                    id=passage,
                    user_id=student,
                    kind=LibraryItemKind.PINNED_PASSAGE,
                    title="Cell biology, chapter 7",
                    tags=[],
                    source_document_id=theirs,
                    source_chunk_id=await _chunk_on(workspace, theirs, PAGE_FOUR),
                )
            )

        read = await api.get(f"/v1/library/items/{passage}", headers=bearer(TOKEN))

        assert read.status_code == status.HTTP_200_OK, read.text
        assert read.json()["passage"]["source_file"] is None
        assert read.json()["passage"]["page"] == 4

    async def test_the_list_reads_the_files_in_a_bounded_number_of_queries(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        """Ten passages from ten files cost what one does: the lookup is by the page."""
        for _ in range(10):
            item = await _upload(workspace, student)
            saved = await _save(api, _body(item, "Folding follows", page=4))
            assert saved.status_code == status.HTTP_201_CREATED, saved.text
        async with workspace.database.session() as session:
            items = list(
                (
                    await session.execute(
                        select(LibraryItem).where(
                            LibraryItem.kind == LibraryItemKind.PINNED_PASSAGE
                        )
                    )
                ).scalars()
            )
            statements: list[str] = []
            engine = session.bind
            assert engine is not None
            sync_engine = engine.sync_engine

            def record(*args: Any) -> None:
                statements.append(str(args[2]))

            event.listen(sync_engine, "before_cursor_execute", record)
            try:
                await library.details(session, items[:1])
                for_one = len(statements)
                found = await library.details(session, items)
            finally:
                event.remove(sync_engine, "before_cursor_execute", record)

        assert all(found[row.id].passage is not None for row in items)
        assert all(
            found[row.id].passage.source_file is not None  # type: ignore[union-attr]
            for row in items
        )
        # Two of them hold the look-up of retractions apart from the page (`retraction.known`).
        assert len(statements) - for_one == for_one <= 7


# ----------------------------------------------------------------------- reading place ---


def _position_path(kind: str, file_id: uuid.UUID) -> str:
    door = "library/items" if kind == "library_item" else "attachments"
    return f"/v1/{door}/{file_id}/position"


async def _put(
    api: httpx2.AsyncClient, path: str, page: int, read_at: datetime | str, token: str = TOKEN
) -> httpx2.Response:
    stamp = read_at if isinstance(read_at, str) else read_at.isoformat()
    return await api.put(path, json={"page": page, "read_at": stamp}, headers=bearer(token))


class TestAReadingPlace:
    @pytest.mark.parametrize("kind", ["library_item", "attachment"])
    async def test_is_nowhere_then_where_the_student_was_last(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID, kind: str
    ) -> None:
        file_id = (
            await _upload(workspace, student)
            if kind == "library_item"
            else await _attachment(workspace, student)
        )
        path = _position_path(kind, file_id)

        nowhere = await api.get(path, headers=bearer(TOKEN))
        assert nowhere.status_code == status.HTTP_200_OK, nowhere.text
        assert nowhere.json() == {"page": None, "read_at": None}

        at = datetime.now(UTC) - timedelta(minutes=5)
        written = await _put(api, path, 7, at)
        assert written.status_code == status.HTTP_200_OK, written.text
        assert written.json()["page"] == 7
        assert datetime.fromisoformat(written.json()["read_at"]) == at

        later = at + timedelta(minutes=1)
        moved = await _put(api, path, 9, later)
        assert moved.json()["page"] == 9

        read = await api.get(path, headers=bearer(TOKEN))
        assert read.json()["page"] == 9
        assert datetime.fromisoformat(read.json()["read_at"]) == later

    async def test_an_older_place_from_a_late_device_does_not_move_the_student_back(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        path = _position_path("library_item", await _upload(workspace, student))
        newer = datetime.now(UTC) - timedelta(minutes=1)
        await _put(api, path, 10, newer)

        stale = await _put(api, path, 2, newer - timedelta(hours=1))
        same_instant = await _put(api, path, 3, newer)

        for answer in (stale, same_instant):
            assert answer.status_code == status.HTTP_200_OK, answer.text
            assert answer.json()["page"] == 10
            assert datetime.fromisoformat(answer.json()["read_at"]) == newer

    async def test_a_clock_in_the_future_is_taken_as_now(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        """Believed, an hour-fast clock would outrank every honest write for an hour."""
        path = _position_path("library_item", await _upload(workspace, student))
        before = datetime.now(UTC)

        fast = await _put(api, path, 4, before + timedelta(hours=1))

        stored = datetime.fromisoformat(fast.json()["read_at"])
        assert before <= stored <= datetime.now(UTC)
        honest = await _put(api, path, 5, datetime.now(UTC) + timedelta(seconds=1))
        assert honest.json()["page"] == 5

    async def test_a_clock_a_little_ahead_is_believed(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        path = _position_path("library_item", await _upload(workspace, student))
        ahead = datetime.now(UTC) + timedelta(minutes=1)

        written = await _put(api, path, 4, ahead)

        assert datetime.fromisoformat(written.json()["read_at"]) == ahead

    async def test_an_offset_other_than_utc_is_the_same_instant(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        path = _position_path("library_item", await _upload(workspace, student))
        amman = datetime.now(UTC).astimezone(ZoneInfo("Asia/Amman")) - timedelta(minutes=3)

        written = await _put(api, path, 4, amman)

        assert datetime.fromisoformat(written.json()["read_at"]) == amman

    @pytest.mark.parametrize(
        "body",
        [
            {"page": 13, "read_at": "2026-12-01T10:00:00+00:00"},
            {"page": 0, "read_at": "2026-12-01T10:00:00+00:00"},
            {"page": 100_001, "read_at": "2026-12-01T10:00:00+00:00"},
            {"page": 2**31, "read_at": "2026-12-01T10:00:00+00:00"},
            {"page": 2, "read_at": "2026-12-01T10:00:00"},
            {"page": 2, "read_at": "0001-01-01T00:00:00+14:00"},
            {"page": 2},
            {"page": 2, "read_at": "2026-12-01T10:00:00+00:00", "extra": 1},
        ],
        ids=[
            "past-last-page",
            "page-zero",
            "past-max-page",
            "past-integer",
            "no-offset",
            "before-any-clock",
            "no-time",
            "extra-field",
        ],
    )
    async def test_a_place_the_file_cannot_have_is_refused(
        self,
        api: httpx2.AsyncClient,
        workspace: WorkspaceRuntime,
        student: uuid.UUID,
        body: dict[str, Any],
    ) -> None:
        path = _position_path("library_item", await _upload(workspace, student, page_count=12))

        refused = await api.put(path, json=body, headers=bearer(TOKEN))

        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, refused.text
        if body["page"] == 13:
            assert refused.json()["error"]["details"]["code"] == "page_out_of_range"
        assert (await api.get(path, headers=bearer(TOKEN))).json()["page"] is None

    @pytest.mark.parametrize("page", [100_001, 2**31])
    async def test_a_page_past_any_file_is_refused_where_the_page_count_is_unknown(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID, page: int
    ) -> None:
        """Without a page count nothing but the request's own bound stands between the value and
        the column's `integer` — past which Postgres would refuse the write with a 500."""
        item = await _upload(workspace, student, page_count=None)

        position = await _put(api, _position_path("library_item", item), page, datetime.now(UTC))
        passage = await _save(api, _body(item, "Folding follows", page=page))

        for refused in (position, passage):
            assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, refused.text
        async with workspace.database.session() as session:
            stored = await session.scalar(select(func.count()).select_from(ReadingPosition))
        assert stored == 0

    async def test_a_file_whose_page_count_is_unknown_takes_any_page(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        path = _position_path("library_item", await _upload(workspace, student, page_count=None))

        written = await _put(api, path, 400, datetime.now(UTC))

        assert written.json()["page"] == 400

    @pytest.mark.parametrize(
        "case", ["another_students", "removed", "pending", "wrong_door", "pinned", "unknown"]
    )
    async def test_is_the_students_own_and_nobody_elses(
        self,
        api: httpx2.AsyncClient,
        workspace: WorkspaceRuntime,
        student: uuid.UUID,
        stranger: uuid.UUID,
        case: str,
    ) -> None:
        kind = "library_item"
        if case == "another_students":
            target = await _upload(workspace, stranger)
            await _put(api, _position_path(kind, target), 8, datetime.now(UTC), token=OTHER)
        elif case == "removed":
            target = await _upload(workspace, student)
            await api.delete(f"/v1/library/items/{target}", headers=bearer(TOKEN))
        elif case == "pending":
            target = await _upload(workspace, student, status_=LibraryIngestStatus.PENDING)
        elif case == "wrong_door":
            target, kind = await _upload(workspace, student), "attachment"
        elif case == "pinned":
            item = await _upload(workspace, student)
            saved = await _save(api, _body(item, "Folding follows", page=4))
            target = uuid.UUID(saved.json()["id"])
        else:
            target = uuid.uuid4()
        path = _position_path(kind, target)

        read = await api.get(path, headers=bearer(TOKEN))
        written = await _put(api, path, 2, datetime.now(UTC))

        for refused in (read, written):
            assert refused.status_code == status.HTTP_404_NOT_FOUND, refused.text
            assert refused.json()["error"]["code"] == "not_found"
        if case == "another_students":
            theirs = await api.get(path, headers=bearer(OTHER))
            assert theirs.json()["page"] == 8

    async def test_each_page_is_kept_once_on_the_servers_clock_and_counted_towards_the_streak(
        self,
        api: httpx2.AsyncClient,
        workspace: WorkspaceRuntime,
        student: uuid.UUID,
        queue: RecordingQueue,
    ) -> None:
        """§32.142. A device that reports a page from last week moves neither the place nor a day
        in the past: the page is kept as read now. A refused write keeps and queues nothing."""
        path = _position_path("library_item", await _upload(workspace, student))
        began = datetime.now(UTC)
        for page, read_at in ((2, began), (3, began), (2, began - timedelta(days=7))):
            assert (await _put(api, path, page, read_at)).status_code == status.HTTP_200_OK
        await _put(api, _position_path("library_item", uuid.uuid4()), 1, began)

        async with workspace.database.session() as session:
            kept = (await session.execute(select(PageRead).order_by(PageRead.page))).scalars().all()
            read = await PagesRead().between(
                session, student, since=began, until=datetime.now(UTC) + timedelta(seconds=1)
            )
        assert [row.page for row in kept] == [2, 3]
        assert all(row.read_at >= began for row in kept)
        assert read == 2
        counted = [arguments for name, arguments in queue.jobs if name == "record_reading"]
        assert [user for user, _ in counted] == [str(student)] * 3
        assert all(datetime.fromisoformat(at) >= began for _, at in counted)

    async def test_erasing_the_file_erases_the_place(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        """An operator's erasure destroys the file's every row (§4.6), and the student's place in
        it is one of them; the account's other places are not touched."""
        erased = await _upload(workspace, student)
        kept = await _upload(workspace, student)
        for file_id in (erased, kept):
            await _put(api, _position_path("library_item", file_id), 3, datetime.now(UTC))

        async with workspace.database.session() as session:
            await library.erase_item(session, student, erased)

        async with workspace.database.session() as session:
            remaining = (await session.execute(select(ReadingPosition.document_id))).scalars().all()
            pages = (await session.execute(select(PageRead.document_id))).scalars().all()
        assert remaining == pages == [kept]

    async def test_a_deleted_account_keeps_its_places_and_reads_none_of_them(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        """Account deletion is soft and retains the account's data (§4.6); every route then
        refuses it, these included."""
        path = _position_path("library_item", await _upload(workspace, student))
        await _put(api, path, 3, datetime.now(UTC))

        deleted = await api.delete("/v1/me", headers=bearer(TOKEN))
        assert deleted.status_code == status.HTTP_204_NO_CONTENT, deleted.text

        refused = await api.get(path, headers=bearer(TOKEN))
        assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.text
        assert refused.json()["error"]["code"] == "account_deleted"
        async with workspace.database.session() as session:
            stored = await session.scalar(select(func.count()).select_from(ReadingPosition))
        assert stored == 1


async def test_the_routes_need_a_principal(api: httpx2.AsyncClient) -> None:
    identifier = uuid.uuid4()
    for method, path in (
        ("POST", "/v1/library/items/passage"),
        ("GET", f"/v1/library/items/{identifier}/position"),
        ("PUT", f"/v1/library/items/{identifier}/position"),
        ("GET", f"/v1/attachments/{identifier}/position"),
        ("PUT", f"/v1/attachments/{identifier}/position"),
    ):
        response = await api.request(method, path, json={})
        assert response.status_code == status.HTTP_401_UNAUTHORIZED, (method, path)


# ------------------------------------------------------------- the place in a course ---


async def _filed(
    api: httpx2.AsyncClient,
    workspace: WorkspaceRuntime,
    owner: uuid.UUID,
    course: uuid.UUID | None,
    *,
    page: int,
    read_at: datetime,
    page_count: int | None = 12,
    token: str = TOKEN,
) -> uuid.UUID:
    """An upload filed under `course`, last read at `page`."""
    item = await _upload(workspace, owner, page_count=page_count)
    async with workspace.database.session() as session:
        await session.execute(
            update(LibraryItem)
            .where(LibraryItem.id == item)
            .values(course_ids=[] if course is None else [course])
        )
    await _put(api, _position_path("library_item", item), page, read_at, token=token)
    return item


async def _course_place(
    api: httpx2.AsyncClient, course: uuid.UUID, *, token: str = TOKEN
) -> httpx2.Response:
    return await api.get(f"/v1/courses/{course}/reading-position", headers=bearer(token))


async def test_a_courses_place_is_the_unfinished_file_read_last(
    api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
) -> None:
    """Latest first within the course; a file left on its last page is finished and passed over;
    a file filed elsewhere, or nowhere, is not the course's."""
    course = await catalogue_course(workspace.database)
    other = await catalogue_course(workspace.database, name_en="Optics", code="OPT 1")
    now = datetime.now(UTC)
    assert (await _course_place(api, course)).json() == {"position": None}

    await _filed(api, workspace, student, course, page=2, read_at=now - timedelta(days=3))
    latest = await _filed(api, workspace, student, course, page=5, read_at=now - timedelta(days=2))
    await _filed(api, workspace, student, course, page=12, read_at=now - timedelta(days=1))
    await _filed(api, workspace, student, other, page=3, read_at=now)
    await _filed(api, workspace, student, None, page=4, read_at=now)

    found = await _course_place(api, course)

    assert found.status_code == status.HTTP_200_OK, found.text
    position = found.json()["position"]
    assert (position["item_id"], position["page"], position["page_count"]) == (str(latest), 5, 12)
    assert position["title"]
    assert datetime.fromisoformat(position["updated_at"]) == now - timedelta(days=2)


async def test_a_file_of_unknown_length_can_be_continued_and_a_removed_one_cannot(
    api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
) -> None:
    course = await catalogue_course(workspace.database)
    item = await _filed(
        api, workspace, student, course, page=40, read_at=datetime.now(UTC), page_count=None
    )
    assert (await _course_place(api, course)).json()["position"]["item_id"] == str(item)

    removed = await api.delete(f"/v1/library/items/{item}", headers=bearer(TOKEN))
    assert removed.is_success, removed.text

    assert (await _course_place(api, course)).json() == {"position": None}


async def test_a_courses_place_is_never_another_students(
    api: httpx2.AsyncClient,
    workspace: WorkspaceRuntime,
    student: uuid.UUID,
    stranger: uuid.UUID,
) -> None:
    course = await catalogue_course(workspace.database)
    await _filed(api, workspace, stranger, course, page=5, read_at=datetime.now(UTC), token=OTHER)

    assert (await _course_place(api, course)).json() == {"position": None}
    assert (await _course_place(api, course, token=OTHER)).json()["position"]["page"] == 5


async def test_a_courses_place_is_closed_where_the_course_is(
    api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
) -> None:
    course = await catalogue_course(workspace.database)

    unknown = await _course_place(api, uuid.uuid4())
    await become(workspace.database, student, Role.RESEARCHER)
    closed = await _course_place(api, course)

    assert unknown.status_code == status.HTTP_404_NOT_FOUND
    assert closed.status_code == status.HTTP_404_NOT_FOUND
