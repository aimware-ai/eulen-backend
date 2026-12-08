"""§16.2's Writer over the wire: the document lifecycle, and the gates every write passes.

Idle gets the document canvas only; a spreadsheet or deck is Plus's, Pro's and Max's, and one
left behind by a downgrade is dormant — readable, never editable (§10.8). The size bound and
content validation apply to an edit exactly as to a creation. Against the real application
on real Postgres and Redis.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx2
import pytest
from fastapi import status

from eulen.accounts.subscriptions import Subscription, Tier
from eulen.workspace.runtime import WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import signed_in

Subscribe = Callable[..., Awaitable[Subscription]]

TOKEN = "writer-student"
OTHER = "writer-other"
DOC: dict[str, Any] = {"blocks": [{"type": "paragraph", "runs": [{"text": "First draft."}]}]}
SHEET: dict[str, Any] = {"sheets": [{"name": "Sheet1", "cells": {"A1": {"value": 1}}}]}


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
