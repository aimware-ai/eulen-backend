"""Writer beside the rest of a student's work, over the wire (§16.2): a document filed under a
course, found by its words, copied, deleted and brought back; references cited in a style; a draft
written from the student's own files; and feedback, which says things about a document and never
changes it.

Against the real application on real Postgres and Redis, with one provider answered in-process.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx2
import pytest
from fastapi import status
from sqlalchemy import select

from eulen.accounts.credits import CreditService
from eulen.accounts.metering import Action, CreditLedgerEntry
from eulen.accounts.models import Role
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.knowledge.models import CorpusChunk
from eulen.workspace import filed_work
from eulen.workspace.models import DocumentFeedback, LibraryItem
from eulen.workspace.runtime import WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer, become, catalogue_course
from tests.eulen.agent.conftest import Provider, answer, signed_in_fresh
from tests.eulen.workspace.test_reader import PAGE_SIX, _upload

pytestmark = pytest.mark.usefixtures("api_app")

Subscribe = Callable[..., Awaitable[Subscription]]
PURPOSE = "agent_task"
TOKEN, OTHER = "writer-study", "writer-study-other"
AUTH = bearer(TOKEN)


@pytest.fixture
async def student(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, subscribe: Subscribe
) -> uuid.UUID:
    user_id = await signed_in_fresh(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)
    return user_id


def _doc(*texts: str) -> dict[str, Any]:
    return {"blocks": [{"type": "paragraph", "runs": [{"text": text}]} for text in texts]}


async def _create(
    api: httpx2.AsyncClient,
    title: str = "Essay",
    content: dict[str, Any] | None = None,
    kind: str = "doc",
    **extra: Any,
) -> dict[str, Any]:
    made = await api.post(
        "/v1/documents",
        json={"kind": kind, "title": title, "content": content or _doc("Cells divide.")} | extra,
        headers=AUTH,
    )
    assert made.status_code == status.HTTP_201_CREATED, made.text
    document: dict[str, Any] = made.json()
    return document


async def _titles(api: httpx2.AsyncClient, **params: Any) -> list[str]:
    listed = await api.get("/v1/documents", params=params, headers=AUTH)
    assert listed.status_code == status.HTTP_200_OK, listed.text
    return [document["title"] for document in listed.json()]


# ------------------------------------------------------------------------------ courses ---


async def test_a_document_is_filed_under_a_course_listed_by_it_and_taken_out(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    course = str(await catalogue_course(workspace.database))
    filed = await _create(api, "Filed", course_id=course)
    loose = await _create(api, "Loose")
    assert (filed["course_id"], loose["course_id"]) == (course, None)
    assert await _titles(api, course_id=course) == ["Filed"]
    async with workspace.database.session() as session:
        assert set(await filed_work.latest_by_course(session, student)) == {uuid.UUID(course)}

    renamed = await api.patch(
        f"/v1/documents/{filed['id']}", json={"title": "Renamed"}, headers=AUTH
    )
    assert renamed.json()["course_id"] == course
    out = await api.patch(f"/v1/documents/{filed['id']}", json={"course_id": None}, headers=AUTH)
    # Filing is not an edit of the document.
    assert (out.json()["course_id"], out.json()["version"]) == (None, filed["version"])
    assert await _titles(api, course_id=course) == []


async def test_an_unknown_course_and_a_researcher_file_nothing(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    document = await _create(api)
    course = str(await catalogue_course(workspace.database))
    path = f"/v1/documents/{document['id']}"
    unknown = await api.patch(path, json={"course_id": str(uuid.uuid4())}, headers=AUTH)
    assert unknown.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    await become(workspace.database, student, Role.RESEARCHER)
    refused = await api.patch(path, json={"course_id": course}, headers=AUTH)
    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# ---------------------------------------------------------- finding, copying, restoring ---


async def test_documents_of_every_kind_are_found_by_their_words(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    split = {
        "blocks": [
            {
                "type": "paragraph",
                "runs": [
                    {"text": "The proteo", "bold": True},
                    {"text": "some takes 50% of it."},
                ],
            },
            {"type": "table", "header": True, "rows": [[[{"text": "الخلية"}]]]},
        ]
    }
    await _create(api, "Prose", split)
    await _create(
        api, "Deck", {"slides": [{"title": "Osmosis", "bullets": ["Diffusion"]}]}, kind="slides"
    )
    await _create(
        api,
        "Sheet",
        {"sheets": [{"name": "Lab", "cells": {"A1": {"value": "Titration"}}}]},
        kind="sheet",
    )

    assert await _titles(api, query="PROTEOSOME") == ["Prose"]
    assert await _titles(api, query="الخلية") == ["Prose"]
    assert await _titles(api, query="50%") == ["Prose"]
    assert await _titles(api, query="diffusion") == ["Deck"]
    assert await _titles(api, query="titration") == ["Sheet"]
    assert await _titles(api, query="sheet") == ["Sheet"]
    # A wildcard is a character, and the names of the content's own fields are not its words.
    assert await _titles(api, query="p%some") == []
    assert await _titles(api, query="paragraph") == []


async def test_a_copy_holds_the_content_and_course_and_starts_its_own_history(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    course = str(await catalogue_course(workspace.database))
    original = await _create(api, course_id=course)
    edited = await api.patch(
        f"/v1/documents/{original['id']}", json={"content": _doc("Edited.")}, headers=AUTH
    )
    assert edited.json()["version"] == 2

    copied = await api.post(
        f"/v1/documents/{original['id']}/copy", json={"title": "Essay (copy)"}, headers=AUTH
    )

    assert copied.status_code == status.HTTP_201_CREATED, copied.text
    body = copied.json()
    assert body["id"] != original["id"]
    assert (body["title"], body["content"]) == ("Essay (copy)", _doc("Edited."))
    assert (body["version"], body["course_id"]) == (1, course)


async def test_deleted_documents_and_removed_items_are_listed_until_brought_back(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
) -> None:
    document = await _create(api, "Gone")
    item = await _upload(workspace, student)
    assert (await api.get("/v1/documents/removed", headers=AUTH)).json() == []
    await api.delete(f"/v1/documents/{document['id']}", headers=AUTH)
    await api.delete(f"/v1/library/items/{item}", headers=AUTH)

    [removed] = (await api.get("/v1/documents/removed", headers=AUTH)).json()
    [put_away] = (await api.get("/v1/library/removed", headers=AUTH)).json()
    assert (removed["id"], removed["title"]) == (document["id"], "Gone")
    assert removed["deleted_at"] is not None
    assert (put_away["id"], put_away["title"]) == (str(item), "chapter-7.pdf")
    await signed_in_fresh(api, identity, OTHER)
    for path in ("/v1/documents/removed", "/v1/library/removed"):
        assert (await api.get(path, headers=bearer(OTHER))).json() == []

    await api.post(f"/v1/documents/{document['id']}/restore", headers=AUTH)
    await api.post(f"/v1/library/items/{item}/restore", headers=AUTH)
    assert (await api.get("/v1/documents/removed", headers=AUTH)).json() == []
    assert (await api.get("/v1/library/removed", headers=AUTH)).json() == []


async def test_only_recordings_are_kept_by_the_recordings_filter(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    lecture = await _upload(workspace, student)
    await _upload(workspace, student)
    async with workspace.database.session() as session:
        (await session.get_one(LibraryItem, lecture)).mime = "audio/mpeg"

    every = await api.get("/v1/library/items", headers=AUTH)
    recordings = await api.get("/v1/library/items", params={"recordings": True}, headers=AUTH)

    assert len(every.json()) == 2
    assert [item["id"] for item in recordings.json()] == [str(lecture)]


async def test_a_recording_says_what_is_said_and_when(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
) -> None:
    lecture = await _upload(workspace, student, ((None, "Good morning."), (None, "ng. Cells.")))
    book = await _upload(workspace, student)
    async with workspace.database.session() as session:
        (await session.get_one(LibraryItem, lecture)).mime = "audio/mpeg"
        [_, second] = await session.scalars(
            select(CorpusChunk)
            .where(CorpusChunk.document_id == lecture)
            .order_by(CorpusChunk.order_index)
        )
        second.starts_at_seconds, second.carried_characters = 75, 3

    said = await api.get(f"/v1/library/items/{lecture}/transcript", headers=AUTH)

    assert said.json() == {
        "passages": [
            {"starts_at_seconds": None, "text": "Good morning."},
            {"starts_at_seconds": 75, "text": "Cells."},
        ]
    }
    written = await api.get(f"/v1/library/items/{book}/transcript", headers=AUTH)
    assert written.json() == {"passages": []}
    await signed_in_fresh(api, identity, OTHER)
    refused = await api.get(f"/v1/library/items/{lecture}/transcript", headers=bearer(OTHER))
    assert refused.status_code == status.HTTP_404_NOT_FOUND


async def test_card_sets_are_found_by_their_title_and_their_cards(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    for title, prompt in (("Unit 1", "What marks a protein?"), ("Proteins", "100% of what?")):
        made = await api.post(
            "/v1/card-sets",
            json={
                "title": title,
                "kind": "flashcards",
                "cards": [{"kind": "flashcard", "prompt": prompt, "answer": "Ubiquitin"}],
            },
            headers=AUTH,
        )
        assert made.status_code == status.HTTP_201_CREATED, made.text

    async def titles(query: str) -> list[str]:
        listed = await api.get("/v1/card-sets", params={"query": query}, headers=AUTH)
        return [card_set["title"] for card_set in listed.json()]

    assert await titles("protein") == ["Proteins", "Unit 1"]
    assert await titles("UBIQUITIN") == ["Proteins", "Unit 1"]
    assert await titles("100%") == ["Proteins"]
    assert await titles("%what") == []


# --------------------------------------------------------------------------- references ---


async def _reference(api: httpx2.AsyncClient, title: str) -> str:
    made = await api.post(
        "/v1/library/items/reference",
        json={
            "kind": "book",
            "title": title,
            "authors": [{"family": "Haddad", "given": "Lina"}],
            "published_on": "2024",
        },
        headers=AUTH,
    )
    assert made.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), made.text
    return str(made.json()["id"])


async def test_references_are_cited_in_the_style_asked_for(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, student: uuid.UUID
) -> None:
    item = await _reference(api, "Cell Biology")
    body = {"item_ids": [item, str(uuid.uuid4())], "style": "apa", "language": "en"}

    [apa] = (await api.post("/v1/references/citations", json=body, headers=AUTH)).json()[
        "citations"
    ]
    [ieee] = (
        await api.post("/v1/references/citations", json=body | {"style": "ieee"}, headers=AUTH)
    ).json()["citations"]

    assert apa["item_id"] == item
    assert "".join(span["text"] for span in apa["in_text"]) == "(Haddad, 2024)"
    assert [span["text"] for span in apa["entry"] if span["italic"]] == ["Cell Biology"]
    assert (apa["number"], ieee["number"]) == (None, 1)
    await signed_in_fresh(api, identity, OTHER)
    strangers = await api.post("/v1/references/citations", json=body, headers=bearer(OTHER))
    assert strangers.json() == {"citations": []}


async def test_a_document_cites_only_what_is_in_the_library_and_keeps_what_was(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    item = await _reference(api, "Cell Biology")

    def citing(reference: str, text: str = "(Haddad, 2024)") -> dict[str, Any]:
        runs = [{"text": text, "reference": reference}]
        return {"citation_style": "apa", "blocks": [{"type": "paragraph", "runs": runs}]}

    document = await _create(api, content=citing(item))
    path = f"/v1/documents/{document['id']}"
    invented = await api.patch(path, json={"content": citing(str(uuid.uuid4()))}, headers=AUTH)
    assert invented.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    await api.delete(f"/v1/library/items/{item}", headers=AUTH)
    still = await api.patch(path, json={"content": citing(item, "(Haddad)")}, headers=AUTH)
    assert still.status_code == status.HTTP_200_OK, still.text


# ------------------------------------------------------------- drafting from one's files ---


async def test_a_draft_cites_the_students_own_file_and_drops_what_it_does_not_say(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    item = await _upload(workspace, student)
    document = await _create(api)
    numbers = [str(uuid.UUID(int=number)) for number in range(1, 9)]
    runs = [
        {"text": f"Claim {index}.", "citation": {"chunk_id": number, "quote": PAGE_SIX}}
        for index, number in enumerate(numbers)
    ]
    answering.say(PURPOSE, answer(json.dumps({"blocks": [{"type": "paragraph", "runs": runs}]})))

    proposed = await api.post(
        f"/v1/documents/{document['id']}/proposals",
        json={"instruction": "Explain what ubiquitin marks.", "source_ids": [str(item)]},
        headers=AUTH,
    )

    assert proposed.status_code == status.HTTP_201_CREATED, proposed.text
    written = proposed.json()["content"]["blocks"][0]["runs"]
    assert [run["text"] for run in written] == [run["text"] for run in runs]
    # Whichever number the passage was shown under, that citation alone names it, with its page.
    [kept] = [run["citation"] for run in written if run["citation"] is not None]
    assert (kept["quote"], kept["page"]) == (PAGE_SIX, 6)
    assert kept["chunk_id"] not in numbers
    [body] = answering.bodies(PURPOSE)
    assert PAGE_SIX in json.dumps(body["messages"], ensure_ascii=False)


async def test_a_draft_is_not_written_from_another_students_file(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    theirs = await _upload(workspace, await signed_in_fresh(api, identity, OTHER))
    document = await _create(api)

    refused = await api.post(
        f"/v1/documents/{document['id']}/proposals",
        json={"instruction": "Explain it.", "source_ids": [str(theirs)]},
        headers=AUTH,
    )

    assert refused.status_code == status.HTTP_404_NOT_FOUND
    assert answering.bodies(PURPOSE) == []


async def test_a_draft_that_got_no_answer_can_be_asked_for_again_under_its_key(
    api: httpx2.AsyncClient, student: uuid.UUID, answering: Provider
) -> None:
    document = await _create(api)
    ask: dict[str, Any] = {
        "url": f"/v1/documents/{document['id']}/proposals",
        "json": {"instruction": "Make it clearer."},
        "headers": AUTH | {"Idempotency-Key": "again"},
    }
    answering.fail(PURPOSE)
    failed = await api.post(**ask)
    assert failed.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, failed.text
    assert failed.json()["error"]["code"] == "provider_unavailable"

    answering.failing.clear()
    answering.say(PURPOSE, answer(json.dumps(_doc("Cells divide in two."))))
    retried = await api.post(**ask)
    assert retried.status_code == status.HTTP_201_CREATED, retried.text


# ----------------------------------------------------------------------------- feedback ---


def _reading(
    level: str = "developing", quote: str = "Cells divide.", summary: str = "A clear start."
) -> dict[str, Any]:
    return answer(
        json.dumps(
            {
                "summary": summary,
                "criteria": [
                    {
                        "name": "Clarity",
                        "level": level,
                        "reason": "Short sentences.",
                        "points": [
                            {"comment": "Say how.", "quote": quote},
                            {"comment": "Not there.", "quote": "Cells explode at once."},
                        ],
                        "next_step": "Name the phases.",
                        "progress": "Nothing changed.",
                    }
                ],
            }
        )
    )


async def _ask(
    api: httpx2.AsyncClient, document_id: str, key: str | None = None, **body: Any
) -> httpx2.Response:
    headers = AUTH | ({"Idempotency-Key": key} if key is not None else {})
    return await api.post(f"/v1/documents/{document_id}/feedback", json=body, headers=headers)


async def test_feedback_quotes_the_document_and_leaves_it_as_it_was(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document = await _create(api)
    answering.say(PURPOSE, _reading())

    given = await _ask(api, document["id"], key="one", instructions="Explain mitosis.")

    assert given.status_code == status.HTTP_201_CREATED, given.text
    body = given.json()
    [criterion] = body["criteria"]
    assert [point["quote"] for point in criterion["points"]] == ["Cells divide.", None]
    assert (criterion["level"], criterion["earlier_level"]) == ("developing", None)
    assert criterion["progress"] is None
    assert (body["version"], body["instructions"]) == (1, "Explain mitosis.")
    after = await api.get(f"/v1/documents/{document['id']}", headers=AUTH)
    assert after.json() == document
    revisions = await api.get(f"/v1/documents/{document['id']}/revisions", headers=AUTH)
    assert [revision["id"] for revision in revisions.json()] == [body["revision_id"]]

    # A retry is the same feedback: one call and one charge.
    assert (await _ask(api, document["id"], key="one")).json() == body
    assert len(answering.bodies(PURPOSE)) == 1
    async with workspace.database.session() as session:
        charges = await session.scalars(
            select(CreditLedgerEntry).where(
                CreditLedgerEntry.user_id == student,
                CreditLedgerEntry.action == Action.WRITER_DRAFT,
            )
        )
        assert len(charges.all()) == 1


async def test_a_later_version_is_compared_with_the_one_before(
    api: httpx2.AsyncClient, student: uuid.UUID, answering: Provider
) -> None:
    document = await _create(api)
    answering.say(
        PURPOSE, _reading(), _reading("good", "Cells divide in two."), _reading("strong", "Cells")
    )
    first = (await _ask(api, document["id"])).json()
    await api.patch(
        f"/v1/documents/{document['id']}",
        json={"content": _doc("Cells divide in two.")},
        headers=AUTH,
    )

    second = (await _ask(api, document["id"])).json()
    other = (await _ask(api, document["id"], instructions="Another assignment.")).json()

    assert (second["compared_with_id"], second["version"]) == (first["id"], 2)
    assert second["criteria"][0]["earlier_level"] == "developing"
    assert second["criteria"][0]["progress"] == "Nothing changed."
    assert "Clarity: developing" in json.dumps(answering.bodies(PURPOSE)[1]["messages"])
    # Asked against something else, there is nothing to compare it with.
    assert (other["compared_with_id"], other["criteria"][0]["earlier_level"]) == (None, None)
    listed = await api.get(f"/v1/documents/{document['id']}/feedback", headers=AUTH)
    assert [entry["id"] for entry in listed.json()] == [other["id"], second["id"], first["id"]]


async def test_feedback_is_asked_for_in_the_display_language_and_compared_only_within_it(
    api: httpx2.AsyncClient, student: uuid.UUID, answering: Provider
) -> None:
    """The document is English throughout: what decides is the language the account reads in. The
    reading given in English is not compared with one asked for in Arabic, whose own is."""
    arabic = "بداية واضحة."
    answering.say(
        PURPOSE,
        _reading(),
        _reading("good", summary=arabic),
        _reading("strong", summary=arabic),
        _reading("strong"),
    )
    document = await _create(api)

    async def read_again(text: str, language: str) -> dict[str, Any]:
        changed = await api.patch(
            f"/v1/documents/{document['id']}", json={"content": _doc(text)}, headers=AUTH
        )
        assert changed.status_code == status.HTTP_200_OK, changed.text
        chosen = await api.patch(
            "/v1/me/preferences", json={"preferred_language": language}, headers=AUTH
        )
        assert chosen.status_code == status.HTTP_200_OK, chosen.text
        given = await _ask(api, document["id"])
        assert given.status_code == status.HTTP_201_CREATED, given.text
        body: dict[str, Any] = given.json()
        return body

    in_english = (await _ask(api, document["id"])).json()
    in_arabic = await read_again("Cells divide in two.", "ar")
    again = await read_again("Cells divide in two phases.", "ar")
    back = await read_again("Cells divide in four phases.", "en")

    asked = [json.dumps(body["messages"], ensure_ascii=False) for body in answering.bodies(PURPOSE)]
    assert ["They read Eulen in Arabic," in ask for ask in asked] == [False, True, True, False]
    assert ["You read an earlier version." in ask for ask in asked] == [False, False, True, True]
    assert (in_arabic["compared_with_id"], in_arabic["criteria"][0]["progress"]) == (None, None)
    assert again["compared_with_id"] == in_arabic["id"]
    assert back["compared_with_id"] == in_english["id"]


async def test_a_rubric_is_read_from_the_library(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    rubric = await _upload(workspace, student)
    deck = await _create(
        api, "Deck", {"slides": [{"title": "Cells divide.", "bullets": []}]}, kind="slides"
    )
    answering.say(PURPOSE, _reading())

    given = await _ask(api, deck["id"], rubric_item_id=str(rubric))

    assert given.status_code == status.HTTP_201_CREATED, given.text
    assert given.json()["rubric_title"] == "chapter-7.pdf"
    [body] = answering.bodies(PURPOSE)
    assert PAGE_SIX in json.dumps(body["messages"], ensure_ascii=False)


async def test_feedback_that_never_came_leaves_nothing_and_can_be_asked_again(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document = await _create(api)
    answering.fail(PURPOSE)
    failed = await _ask(api, document["id"], key="k")
    assert failed.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, failed.text
    assert failed.json()["error"]["code"] == "provider_unavailable"
    async with workspace.database.session() as session:
        assert (await session.scalars(select(DocumentFeedback))).all() == []

    answering.failing.clear()
    answering.say(PURPOSE, _reading())
    assert (await _ask(api, document["id"], key="k")).status_code == status.HTTP_201_CREATED


async def test_feedback_kept_before_its_charge_failed_is_what_a_retry_is_handed(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    answering: Provider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = await _create(api)
    answering.say(PURPOSE, _reading())

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("the charge broke")

    with monkeypatch.context() as patched, pytest.raises(RuntimeError):
        patched.setattr(CreditService, "settle", broken)
        await _ask(api, document["id"], key="k")

    retried = await _ask(api, document["id"], key="k")

    assert retried.status_code == status.HTTP_201_CREATED, retried.text
    assert retried.json()["summary"] == "A clear start."
    assert len(answering.bodies(PURPOSE)) == 1


async def test_nothing_is_said_of_an_empty_document_or_to_a_stranger(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    student: uuid.UUID,
    answering: Provider,
) -> None:
    empty = await _create(api, content={"blocks": []})
    assert (await _ask(api, empty["id"])).status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert answering.bodies(PURPOSE) == []

    await signed_in_fresh(api, identity, OTHER)
    listed = await api.get(f"/v1/documents/{empty['id']}/feedback", headers=bearer(OTHER))
    assert listed.status_code == status.HTTP_404_NOT_FOUND
