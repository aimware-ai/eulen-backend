"""§16.3's flashcard and quiz sets over the wire, against the real application."""

from __future__ import annotations

import uuid

import httpx2
import pytest
from fastapi import status

from eulen.workspace.runtime import WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import signed_in

TOKEN = "cards-student"
OTHER = "cards-other"


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in(api, identity, TOKEN)


async def test_a_set_is_created_listed_reviewed_and_deleted(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    identity: StubIdentityProvider,
) -> None:
    created = await api.post(
        "/v1/card-sets",
        json={
            "title": "Cell biology",
            "kind": "quiz",
            "cards": [
                {"kind": "flashcard", "prompt": "Mitosis?", "answer": "Two identical nuclei."},
                {
                    "kind": "multiple_choice",
                    "prompt": "Where is ATP made?",
                    "answer": "Mitochondrion",
                    "choices": ["Nucleus", "Mitochondrion"],
                },
            ],
        },
        headers=bearer(TOKEN),
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    card_set = created.json()
    assert (card_set["kind"], card_set["created_by"]) == ("quiz", "user")

    listed = await api.get("/v1/card-sets", headers=bearer(TOKEN))
    assert [item["id"] for item in listed.json()] == [card_set["id"]]
    reviewed = await api.get(f"/v1/card-sets/{card_set['id']}/cards", headers=bearer(TOKEN))
    assert [card["kind"] for card in reviewed.json()] == ["flashcard", "multiple_choice"]
    assert reviewed.json()[1]["choices"] == ["Nucleus", "Mitochondrion"]

    await signed_in(api, identity, OTHER)
    foreign = await api.get(f"/v1/card-sets/{card_set['id']}/cards", headers=bearer(OTHER))
    assert foreign.status_code == status.HTTP_404_NOT_FOUND
    assert (await api.get("/v1/card-sets", headers=bearer(OTHER))).json() == []

    deleted = await api.delete(f"/v1/card-sets/{card_set['id']}", headers=bearer(TOKEN))
    assert deleted.status_code == status.HTTP_204_NO_CONTENT
    assert (await api.get("/v1/card-sets", headers=bearer(TOKEN))).json() == []


async def test_a_multiple_choice_card_whose_answer_is_not_a_choice_is_refused(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    response = await api.post(
        "/v1/card-sets",
        json={
            "title": "Broken",
            "kind": "quiz",
            "cards": [
                {
                    "kind": "multiple_choice",
                    "prompt": "Pick one",
                    "answer": "C",
                    "choices": ["A", "B"],
                }
            ],
        },
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert response.json()["error"]["code"] == "invalid_scope"
    assert (await api.get("/v1/card-sets", headers=bearer(TOKEN))).json() == []
