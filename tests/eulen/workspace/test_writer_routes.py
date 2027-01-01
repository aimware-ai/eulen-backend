"""§16.2's Writer over the wire: the document lifecycle, and the gates every write passes.

Idle gets the document canvas only; a spreadsheet or deck is Plus's, Pro's and Max's, and one
left behind by a downgrade is dormant — readable, never editable (§10.8). The size bound and
content validation apply to an edit exactly as to a creation. Against the real application
on real Postgres and Redis.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from fastapi import status
from pydantic import BaseModel, ValidationError
from sqlalchemy import update

from eulen.accounts.models import Language
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.knowledge.external.credibility import CredibilityStore
from eulen.knowledge.models import CorpusDocument
from eulen.workspace import cards_router, writer_router
from eulen.workspace import jobs as workspace_jobs
from eulen.workspace.export import references
from eulen.workspace.runtime import WorkspaceRuntime
from eulen.workspace.writer_content import DocContent
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import signed_in
from tests.eulen.knowledge.external.test_materialise import candidate, write_alone
from tests.eulen.knowledge.external.test_retracted_notice import _reference

Subscribe = Callable[..., Awaitable[Subscription]]

TOKEN = "writer-student"
OTHER = "writer-other"
DOC: dict[str, Any] = {"blocks": [{"type": "paragraph", "runs": [{"text": "First draft."}]}]}
SHEET: dict[str, Any] = {"sheets": [{"name": "Sheet1", "cells": {"A1": {"value": 1}}}]}
CARD: dict[str, Any] = {"kind": "flashcard", "prompt": "ATP?", "answer": "Energy"}


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in(api, identity, TOKEN)


async def _create(
    api: httpx2.AsyncClient, kind: str = "doc", content: dict[str, Any] = DOC
) -> httpx2.Response:
    return await api.post(
        "/v1/documents",
        json={"kind": kind, "title": "Essay", "content": content},
        headers=bearer(TOKEN),
    )


def _text(content: dict[str, Any]) -> str:
    """A `doc`'s first paragraph as text.

    Content is stored **normalised** — the schema's own dump, with every field the client
    omitted — so a round trip is asserted on what the student wrote, not on the exact dict
    they sent.
    """
    return str(content["blocks"][0]["runs"][0]["text"])


@pytest.mark.parametrize(
    ("model", "field", "rest"),
    [
        (writer_router.CreateDocumentRequest, "title", {"kind": "doc", "content": DOC}),
        (writer_router.CopyDocumentRequest, "title", {}),
        (writer_router.UpdateDocumentRequest, "title", {}),
        (writer_router.DraftRequest, "instruction", {}),
        (cards_router.CreateCardSetRequest, "title", {"kind": "flashcards", "cards": [CARD]}),
        (
            cards_router.GenerateCardsRequest,
            "title",
            {"source": "document", "source_id": str(uuid.uuid4()), "kind": "flashcards"},
        ),
        (cards_router.CardSetUpdate, "title", {}),
    ],
)
def test_a_name_or_an_instruction_is_trimmed_and_never_blank(
    model: type[BaseModel], field: str, rest: dict[str, Any]
) -> None:
    """A set nobody can find by its name, or a draft paid for on an empty instruction."""
    kept = model.model_validate({**rest, field: "  Cell biology "})
    assert getattr(kept, field) == "Cell biology"
    with pytest.raises(ValidationError, match=field):
        model.model_validate({**rest, field: "   "})


async def test_a_document_is_created_listed_edited_revised_reverted_and_deleted(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    created = await _create(api)
    assert created.status_code == status.HTTP_201_CREATED, created.text
    document_id = created.json()["id"]

    listed = await api.get("/v1/documents", headers=bearer(TOKEN))
    assert [item["id"] for item in listed.json()] == [document_id]

    second = {"blocks": [{"type": "paragraph", "runs": [{"text": "Second draft."}]}]}
    edited = await api.patch(
        f"/v1/documents/{document_id}",
        json={"title": "Final essay", "content": second},
        headers=bearer(TOKEN),
    )
    assert (edited.json()["title"], _text(edited.json()["content"])) == (
        "Final essay",
        "Second draft.",
    )

    revisions = (
        await api.get(f"/v1/documents/{document_id}/revisions", headers=bearer(TOKEN))
    ).json()
    assert len(revisions) == 2
    # Newest first, so the last entry is the revision the document was created at.
    first_revision = revisions[-1]

    reverted = await api.post(
        f"/v1/documents/{document_id}/revisions/{first_revision['id']}/revert",
        headers=bearer(TOKEN),
    )
    assert _text(reverted.json()["content"]) == "First draft."
    history = await api.get(f"/v1/documents/{document_id}/revisions", headers=bearer(TOKEN))
    assert len(history.json()) == 3

    read = await api.get(f"/v1/documents/{document_id}", headers=bearer(TOKEN))
    assert _text(read.json()["content"]) == "First draft."

    deleted = await api.delete(f"/v1/documents/{document_id}", headers=bearer(TOKEN))
    assert deleted.status_code == status.HTTP_204_NO_CONTENT
    gone = await api.get(f"/v1/documents/{document_id}", headers=bearer(TOKEN))
    assert gone.status_code == status.HTTP_404_NOT_FOUND


async def test_another_students_document_does_not_exist_for_them(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    identity: StubIdentityProvider,
) -> None:
    document_id = (await _create(api)).json()["id"]
    await signed_in(api, identity, OTHER)

    for method, extra in (("get", {}), ("patch", {"json": {"title": "x"}}), ("delete", {})):
        response = await getattr(api, method)(
            f"/v1/documents/{document_id}", headers=bearer(OTHER), **extra
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_idle_gets_the_document_canvas_only(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    refused = await _create(api, "sheet", SHEET)
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert refused.json()["error"]["code"] == "not_entitled"


async def test_a_sheet_left_by_a_downgrade_is_readable_but_not_editable(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    subscribe: Subscribe,
) -> None:
    await subscribe(student, Tier.PLUS)
    created = await _create(api, "sheet", SHEET)
    assert created.status_code == status.HTTP_201_CREATED, created.text
    document_id = created.json()["id"]
    await subscribe(student, Tier.IDLE)

    read = await api.get(f"/v1/documents/{document_id}", headers=bearer(TOKEN))
    edit = await api.patch(
        f"/v1/documents/{document_id}", json={"title": "Budget"}, headers=bearer(TOKEN)
    )
    revisions = (
        await api.get(f"/v1/documents/{document_id}/revisions", headers=bearer(TOKEN))
    ).json()
    revert = await api.post(
        f"/v1/documents/{document_id}/revisions/{revisions[0]['id']}/revert",
        headers=bearer(TOKEN),
    )

    assert read.status_code == status.HTTP_200_OK
    assert edit.status_code == status.HTTP_403_FORBIDDEN
    assert revert.status_code == status.HTTP_403_FORBIDDEN


async def test_content_that_is_too_large_or_invalid_is_refused_on_create_and_edit(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    huge = {
        "blocks": [
            {
                "type": "paragraph",
                "runs": [{"text": "x" * (workspace.document_content_max_bytes + 1)}],
            }
        ]
    }
    invalid = {"blocks": [{"type": "no-such-block"}]}
    document_id = (await _create(api)).json()["id"]

    assert (await _create(api, content=huge)).json()["error"]["code"] == "context_too_large"
    assert (await _create(api, content=invalid)).status_code == 422
    patched_huge = await api.patch(
        f"/v1/documents/{document_id}", json={"content": huge}, headers=bearer(TOKEN)
    )
    patched_invalid = await api.patch(
        f"/v1/documents/{document_id}", json={"content": invalid}, headers=bearer(TOKEN)
    )

    assert patched_huge.json()["error"]["code"] == "context_too_large"
    assert patched_invalid.status_code == 422
    unchanged = await api.get(f"/v1/documents/{document_id}", headers=bearer(TOKEN))
    assert _text(unchanged.json()["content"]) == "First draft."


async def test_a_formula_the_lexer_cannot_read_is_refused_not_a_server_error(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    subscribe: Subscribe,
) -> None:
    """A mistyped formula with one closing parenthesis too many is the student's input to fix,
    answered `422` with the cell named; never a `500` the client would retry as an outage."""
    await subscribe(student, Tier.PLUS)
    document_id = (await _create(api, "sheet", SHEET)).json()["id"]

    for formula in ("A1)", "SUM(A1))"):
        mistyped = {"sheets": [{"name": "Sheet1", "cells": {"A1": {"formula": formula}}}]}
        patched = await api.patch(
            f"/v1/documents/{document_id}", json={"content": mistyped}, headers=bearer(TOKEN)
        )
        assert patched.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, patched.text
        assert "could not be parsed" in patched.text

    unchanged = await api.get(f"/v1/documents/{document_id}", headers=bearer(TOKEN))
    assert unchanged.json()["content"]["sheets"][0]["cells"]["A1"] == {"value": 1}


# ---------------------------------------------------------------------- undoing a delete ---


async def test_a_deleted_document_is_restored_exactly_as_it_was(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    identity: StubIdentityProvider,
) -> None:
    document_id = (await _create(api)).json()["id"]
    edited = await api.patch(
        f"/v1/documents/{document_id}",
        json={"content": {"blocks": [{"type": "paragraph", "runs": [{"text": "Edited."}]}]}},
        headers=bearer(TOKEN),
    )
    assert edited.status_code == status.HTTP_200_OK, edited.text
    assert (
        await api.delete(f"/v1/documents/{document_id}", headers=bearer(TOKEN))
    ).status_code == (status.HTTP_204_NO_CONTENT)

    restored = await api.post(f"/v1/documents/{document_id}/restore", headers=bearer(TOKEN))

    assert restored.status_code == status.HTTP_200_OK, restored.text
    assert (restored.json()["content"], restored.json()["version"]) == (
        edited.json()["content"],
        edited.json()["version"],
    )
    read = await api.get(f"/v1/documents/{document_id}", headers=bearer(TOKEN))
    assert read.status_code == status.HTTP_200_OK
    listed = await api.get("/v1/documents", headers=bearer(TOKEN))
    assert [item["id"] for item in listed.json()] == [document_id]
    history = await api.get(f"/v1/documents/{document_id}/revisions", headers=bearer(TOKEN))
    assert len(history.json()) == 2

    # A document that is not deleted is itself: a retried undo is answered, not refused.
    again = await api.post(f"/v1/documents/{document_id}/restore", headers=bearer(TOKEN))
    assert again.status_code == status.HTTP_200_OK
    assert again.json()["version"] == edited.json()["version"]

    await signed_in(api, identity, OTHER)
    for token, target in ((OTHER, document_id), (TOKEN, str(uuid.uuid4()))):
        refused = await api.post(f"/v1/documents/{target}/restore", headers=bearer(token))
        assert refused.status_code == status.HTTP_404_NOT_FOUND


# ------------------------------------------------------------------------ the history ---


async def test_the_history_is_paged_newest_first_and_says_what_each_revision_was(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    document_id = (await _create(api)).json()["id"]
    for text in ("Two.", "Three.", "Four."):
        edited = await api.patch(
            f"/v1/documents/{document_id}",
            json={"content": {"blocks": [{"type": "paragraph", "runs": [{"text": text}]}]}},
            headers=bearer(TOKEN),
        )
        assert edited.status_code == status.HTTP_200_OK, edited.text
    first_id = (
        await api.get(f"/v1/documents/{document_id}/revisions?limit=100", headers=bearer(TOKEN))
    ).json()[-1]["id"]
    reverted = await api.post(
        f"/v1/documents/{document_id}/revisions/{first_id}/revert", headers=bearer(TOKEN)
    )
    assert reverted.status_code == status.HTTP_200_OK, reverted.text

    pages: list[list[dict[str, Any]]] = []
    url = f"/v1/documents/{document_id}/revisions?limit=2"
    while True:
        page = await api.get(url, headers=bearer(TOKEN))
        assert page.status_code == status.HTTP_200_OK, page.text
        pages.append(page.json())
        cursor = page.headers.get("X-Next-Cursor")
        if cursor is None:
            assert "Link" not in page.headers
            break
        assert 'rel="next"' in page.headers["Link"]
        url = f"/v1/documents/{document_id}/revisions?limit=2&cursor={cursor}"

    assert [len(page) for page in pages] == [2, 2, 1]
    history = [revision for page in pages for revision in page]
    assert [revision["sequence"] for revision in history] == [5, 4, 3, 2, 1]
    newest = history[0]
    assert (newest["origin"], newest["restored_from"], newest["instruction"]) == (
        "user",
        first_id,
        None,
    )
    assert all(revision["restored_from"] is None for revision in history[1:])

    detail = await api.get(
        f"/v1/documents/{document_id}/revisions/{newest['id']}", headers=bearer(TOKEN)
    )
    assert detail.status_code == status.HTTP_200_OK, detail.text
    assert {key: detail.json()[key] for key in newest} == newest
    assert _text(detail.json()["content"]) == "First draft."


async def test_a_cursor_from_another_list_is_refused(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    """The history pages on its own counter; the document list's cursor names an instant, and a
    cursor that means something else is refused rather than read as the start of the list."""
    for _ in range(2):
        assert (await _create(api)).status_code == status.HTTP_201_CREATED
    listed = await api.get("/v1/documents?limit=1", headers=bearer(TOKEN))
    document_id = listed.json()[0]["id"]
    foreign = listed.headers["X-Next-Cursor"]

    for cursor in (foreign, "not-a-cursor"):
        refused = await api.get(
            f"/v1/documents/{document_id}/revisions?cursor={cursor}", headers=bearer(TOKEN)
        )
        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, refused.text


async def test_a_document_says_which_of_its_sources_were_retracted_and_can_still_be_edited(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    """§32.166. Worked out at each read, so a document from before the retraction says it, and so
    does a file exported from it, also once the source is gone."""
    [paper] = await write_alone(
        workspace.database, candidate("doi:10.1/gone", title="Gone", text="Cells divide.")
    )
    [sound] = await write_alone(
        workspace.database, candidate("doi:10.1/sound", title="Sound", text="Cells rest.")
    )
    reference = await _reference(workspace.database, student, doi="10.1/gone")
    content = {
        "blocks": [
            {
                "type": "paragraph",
                "runs": [
                    {
                        "text": "They divide.",
                        "citation": {"chunk_id": str(paper.chunk_id), "quote": "Cells divide."},
                    },
                    {
                        "text": "They rest.",
                        "citation": {"chunk_id": str(sound.chunk_id), "quote": "Cells rest."},
                    },
                    {"text": "(Gone)", "reference": str(reference)},
                ],
            }
        ]
    }
    created = await _create(api, content=content)
    assert created.json()["retracted_sources"] == []
    address = f"/v1/documents/{created.json()['id']}"

    async with workspace.database.session() as session:
        await CredibilityStore().set_retracted(session, ["10.1/gone"], now=datetime.now(UTC))

    read = await api.get(address, headers=bearer(TOKEN))
    assert set(read.json()["retracted_sources"]) == {str(paper.chunk_id), str(reference)}
    edited = await api.patch(
        address, json={"title": "Essay two", "content": content}, headers=bearer(TOKEN)
    )
    assert edited.status_code == status.HTTP_200_OK
    assert set(edited.json()["retracted_sources"]) == {str(paper.chunk_id), str(reference)}

    async def exported() -> tuple[str, ...]:
        async with workspace.database.session() as session:
            parsed = DocContent.model_validate(content)
            sources = await workspace_jobs._sources(
                session, parsed, owner_id=student, document_id=uuid.UUID(created.json()["id"])
            )
        return references.collect(parsed, sources=sources, language=Language.EN).lines

    assert await exported() == ("[1] Gone — the paper in this source was retracted", "[2] Sound")
    async with workspace.database.session() as session:
        await session.execute(
            update(CorpusDocument)
            .where(CorpusDocument.id == paper.document_id)
            .values(deleted_at=datetime.now(UTC))
        )
    assert await exported() == (
        "[1] Gone — the paper in this source was retracted — source removed",
        "[2] Sound",
    )
