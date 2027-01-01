"""Whether a source was retracted is said beside what a page shows, and never decides whether the
page answers (§32.166): a look-up that fails or hangs costs the mark alone."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from sqlalchemy import text, update

from eulen.knowledge import retraction
from eulen.knowledge.external.credibility import CredibilityStore
from eulen.workspace import jobs as workspace_jobs
from eulen.workspace.models import Card, CardSet, CardSetSourceKind, Document
from eulen.workspace.runtime import WorkspaceRuntime
from eulen.workspace.writer_content import DocContent
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import signed_in
from tests.eulen.knowledge.external.test_materialise import candidate, write_alone

TOKEN = "retraction-unreadable"
WITHIN = 15


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in(api, identity, TOKEN)


@pytest.fixture(params=["select 1 / 0", "select pg_sleep(60)"], ids=["fails", "hangs"])
def unreadable(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(session: Any, *_: object, **__: object) -> None:
        await session.execute(text(request.param))

    monkeypatch.setattr(retraction, "look_up", broken)


async def _paper(workspace: WorkspaceRuntime) -> tuple[uuid.UUID, uuid.UUID]:
    """A stored paper known to be retracted: its document and the passage a document cites."""
    [paper] = await write_alone(
        workspace.database, candidate("doi:10.1/gone", title="Gone", text="Cells divide.")
    )
    async with workspace.database.session() as session:
        await CredibilityStore().set_retracted(session, ["10.1/gone"], now=datetime.now(UTC))
    return paper.document_id, paper.chunk_id


def _citing(chunk_id: uuid.UUID, words: str = "They divide.") -> dict[str, Any]:
    citation = {"chunk_id": str(chunk_id), "quote": "Cells divide."}
    run = {"text": words, "citation": citation}
    return {"blocks": [{"type": "paragraph", "runs": [run]}]}


async def _ask(api: httpx2.AsyncClient, method: str, path: str, body: Any = None) -> Any:
    async with asyncio.timeout(WITHIN):
        response = await api.request(method, f"/v1{path}", json=body, headers=bearer(TOKEN))
    assert response.is_success, response.text
    return response.json()


@pytest.mark.usefixtures("student", "unreadable")
async def test_the_library_and_the_cards_answer_and_what_they_were_asked_to_write_is_written(
    api: httpx2.AsyncClient, workspace: WorkspaceRuntime
) -> None:
    document_id, _ = await _paper(workspace)

    item = await _ask(api, "POST", "/library/items/bookmark", {"document_id": str(document_id)})
    await _ask(api, "PATCH", f"/library/items/{item['id']}", {"note": "Kept"})
    [listed] = await _ask(api, "GET", "/library/items")
    made = await _ask(
        api,
        "POST",
        "/card-sets",
        {
            "title": "Cells",
            "kind": "flashcards",
            "cards": [{"kind": "flashcard", "prompt": "ATP?", "answer": "Energy"}],
        },
    )
    async with workspace.database.session() as session:
        source = {"source_kind": CardSetSourceKind.LIBRARY_ITEM, "source_id": uuid.UUID(item["id"])}
        await session.execute(update(CardSet).values(**source))
        words = {"source_document_id": document_id, "source_quote": "Cells divide."}
        await session.execute(update(Card).values(**words))
    [card_set] = await _ask(api, "GET", "/card-sets")
    [card] = await _ask(api, "GET", f"/card-sets/{made['id']}/cards")

    assert (listed["note"], listed["source_retracted"]) == ("Kept", False)
    assert card_set["source"]["source_retracted"] is False
    assert card["evidence"]["source_retracted"] is False


@pytest.mark.usefixtures("student", "unreadable")
async def test_a_save_that_was_written_answers_the_version_it_wrote(
    api: httpx2.AsyncClient, workspace: WorkspaceRuntime
) -> None:
    _, chunk_id = await _paper(workspace)
    created = await _ask(
        api, "POST", "/documents", {"kind": "doc", "title": "Essay", "content": _citing(chunk_id)}
    )
    path = f"/documents/{created['id']}"
    saved = await _ask(
        api, "PATCH", path, {"title": "Essay two", "content": _citing(chunk_id, "They split.")}
    )
    read = await _ask(api, "GET", path)

    assert saved["version"] == read["version"] == created["version"] + 1
    assert read["title"] == "Essay two"
    assert read["retracted_sources"] == []


@pytest.mark.usefixtures("student")
async def test_a_document_whose_content_no_longer_reads_is_still_answered(
    api: httpx2.AsyncClient, workspace: WorkspaceRuntime
) -> None:
    created = await _ask(
        api,
        "POST",
        "/documents",
        {"kind": "doc", "title": "Essay", "content": {"blocks": []}},
    )
    async with workspace.database.session() as session:
        await session.execute(update(Document).values(content={"blocks": [{"type": "gone"}]}))

    read = await _ask(api, "GET", f"/documents/{created['id']}")

    assert read["content"] == {"blocks": [{"type": "gone"}]}
    assert read["retracted_sources"] == []


@pytest.mark.usefixtures("student", "unreadable")
async def test_an_export_that_cannot_tell_fails_rather_than_leaving_the_mark_off(
    workspace: WorkspaceRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file is kept and sent on, so the job is tried again, and never waits without end."""
    _, chunk_id = await _paper(workspace)
    monkeypatch.setattr(workspace_jobs, "RETRACTION_SECONDS", 0.2)

    async with asyncio.timeout(WITHIN):
        with pytest.raises(Exception, match=r"^$|division by zero"):
            async with workspace.database.session() as session:
                await workspace_jobs._sources(
                    session, DocContent.model_validate(_citing(chunk_id)), owner_id=None
                )
