"""§16.3's cards over the wire, for what a card rests on and what a student does with one card:
generating from chosen pages, the reason and the page each card carries, key terms, a card made
while reading, editing and removing one, renaming a set, and the cards last answered wrong."""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from fastapi import status

from eulen.accounts.subscriptions import Subscription, Tier
from eulen.knowledge.external.credibility import CredibilityStore
from eulen.workspace import cards
from eulen.workspace.runtime import WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer, catalogue_course
from tests.eulen.agent.conftest import Provider, answer, signed_in_fresh
from tests.eulen.knowledge.external.test_materialise import candidate, write_alone
from tests.eulen.workspace.test_reader import PAGE_SIX, _upload

pytestmark = pytest.mark.usefixtures("api_app")

Subscribe = Callable[..., Awaitable[Subscription]]
TOKEN = "card-evidence"
OTHER = "card-evidence-other"
AUTH = bearer(TOKEN)


@pytest.fixture
async def student(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, subscribe: Subscribe
) -> uuid.UUID:
    user_id = await signed_in_fresh(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)
    return user_id


def _generated(*cards: dict[str, Any]) -> dict[str, Any]:
    return answer(json.dumps({"title": "Proteins", "cards": list(cards)}))


UBIQUITIN = {
    "kind": "flashcard",
    "prompt": "What marks a protein for the proteasome?",
    "answer": "Ubiquitin",
    "explanation": "The proteasome recognises the tag.",
    "quote": "Ubiquitin marks a protein",
}


async def _generate(api: httpx2.AsyncClient, item: uuid.UUID, **extra: Any) -> httpx2.Response:
    return await api.post(
        "/v1/card-sets/generate",
        json={"source": "library_item", "source_id": str(item), "kind": "flashcards", "count": 5}
        | extra,
        headers=AUTH,
    )


async def _set(api: httpx2.AsyncClient, *prompts: str, **extra: Any) -> tuple[str, list[str]]:
    created = await api.post(
        "/v1/card-sets",
        json={
            "title": "Cells",
            "kind": "flashcards",
            "cards": [
                {"kind": "flashcard", "prompt": prompt, "answer": "An answer"} for prompt in prompts
            ],
        }
        | extra,
        headers=AUTH,
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    set_id = str(created.json()["id"])
    return set_id, [card["id"] for card in await _cards(api, set_id)]


async def _cards(api: httpx2.AsyncClient, set_id: str) -> list[dict[str, Any]]:
    listed = await api.get(f"/v1/card-sets/{set_id}/cards", headers=AUTH)
    assert listed.status_code == status.HTTP_200_OK, listed.text
    cards: list[dict[str, Any]] = listed.json()
    return cards


async def _answer(api: httpx2.AsyncClient, verdicts: dict[str, bool]) -> None:
    saved = await api.post(
        "/v1/card-reviews",
        json={"results": [{"card_id": card, "correct": right} for card, right in verdicts.items()]},
        headers=AUTH,
    )
    assert saved.status_code == status.HTTP_201_CREATED, saved.text


class TestGenerating:
    async def test_chosen_pages_are_all_that_is_read_and_the_set_says_which(
        self,
        api: httpx2.AsyncClient,
        workspace: WorkspaceRuntime,
        student: uuid.UUID,
        answering: Provider,
    ) -> None:
        item = await _upload(workspace, student)
        answering.say("agent_task", _generated(UBIQUITIN))

        made = await _generate(api, item, page_from=5, page_to=6)

        assert made.status_code == status.HTTP_201_CREATED, made.text
        source = made.json()["source"]
        assert (source["first_page"], source["last_page"]) == (5, 6)
        [body] = answering.bodies("agent_task")
        prompt = json.dumps(body["messages"], ensure_ascii=False)
        assert PAGE_SIX in prompt
        assert "Ribosomes" not in prompt and "Folding" not in prompt

    async def test_a_card_carries_its_reason_and_the_page_its_words_are_on(
        self,
        api: httpx2.AsyncClient,
        workspace: WorkspaceRuntime,
        student: uuid.UUID,
        answering: Provider,
    ) -> None:
        """The page is where the words were found; a quotation the file does not hold gives none."""
        item = await _upload(workspace, student)
        invented = UBIQUITIN | {"quote": "Ubiquitin marks a protein for the lysosome"}
        answering.say("agent_task", _generated(UBIQUITIN, invented))

        made = await _generate(api, item)

        first, second = await _cards(api, made.json()["id"])
        assert first["explanation"] == "The proteasome recognises the tag."
        assert first["evidence"] == {
            "quote": "Ubiquitin marks a protein",
            "page": 6,
            "title": "chapter-7.pdf",
            "file": {"kind": "library_item", "id": str(item)},
            "source_retracted": False,
        }
        assert second["evidence"] is None
        assert (made.json()["source"]["first_page"], made.json()["source"]["last_page"]) == (
            None,
            None,
        )

    async def test_a_saved_paper_retracted_since_says_so_wherever_it_is_shown(
        self,
        api: httpx2.AsyncClient,
        workspace: WorkspaceRuntime,
        student: uuid.UUID,
        answering: Provider,
    ) -> None:
        """§32.165: on the Library item, on the set made from it and on each card."""
        [paper] = await write_alone(
            workspace.database, candidate("doi:10.1/gone", text="Ubiquitin marks a protein.")
        )
        saved = await api.post(
            "/v1/library/items/bookmark",
            json={"document_id": str(paper.document_id)},
            headers=AUTH,
        )
        item = saved.json()["id"]
        answering.say("agent_task", _generated(UBIQUITIN))
        made = (await _generate(api, item)).json()

        async def said() -> list[bool]:
            listed = (await api.get("/v1/library/items", headers=AUTH)).json()
            one = (await api.get(f"/v1/library/items/{item}", headers=AUTH)).json()
            sets = (await api.get("/v1/card-sets", headers=AUTH)).json()
            [card] = await _cards(api, made["id"])
            shown = (listed[0], one, sets[0]["source"], card["evidence"])
            return [each["source_retracted"] for each in shown]

        assert await said() == [False] * 4
        async with workspace.database.session() as session:
            await CredibilityStore().set_retracted(session, ["10.1/gone"], now=datetime.now(UTC))

        assert await said() == [True] * 4

    async def test_a_removed_file_leaves_the_words_and_takes_the_link(
        self,
        api: httpx2.AsyncClient,
        workspace: WorkspaceRuntime,
        student: uuid.UUID,
        answering: Provider,
    ) -> None:
        item = await _upload(workspace, student)
        answering.say("agent_task", _generated(UBIQUITIN))
        made = await _generate(api, item)

        await api.delete(f"/v1/library/items/{item}", headers=AUTH)

        [card] = await _cards(api, made.json()["id"])
        assert card["evidence"]["page"] == 6
        assert card["evidence"]["file"] is None

    @pytest.mark.parametrize(
        "pages",
        [
            {"page_from": 3},
            {"page_to": 3},
            {"page_from": 6, "page_to": 3},
            {"page_from": 6, "page_to": 13},
            {"page_from": 8, "page_to": 9},
        ],
        ids=["no end", "no start", "backwards", "past the end", "no text there"],
    )
    async def test_pages_that_are_no_range_of_the_file_are_refused_before_a_call(
        self,
        api: httpx2.AsyncClient,
        workspace: WorkspaceRuntime,
        student: uuid.UUID,
        answering: Provider,
        pages: dict[str, int],
    ) -> None:
        item = await _upload(workspace, student)

        refused = await _generate(api, item, **pages)

        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, refused.text
        assert answering.bodies("agent_task") == []

    async def test_key_terms_are_flashcards_in_a_set_of_their_own_kind(
        self,
        api: httpx2.AsyncClient,
        workspace: WorkspaceRuntime,
        student: uuid.UUID,
        answering: Provider,
    ) -> None:
        item = await _upload(workspace, student)
        answering.say("agent_task", _generated(UBIQUITIN | {"prompt": "Ubiquitin"}))

        made = await _generate(api, item, kind="terms")

        assert made.json()["kind"] == "terms"
        [body] = answering.bodies("agent_task")
        assert "key terms as cards" in json.dumps(body["messages"])


class TestOneCard:
    async def test_a_card_made_while_reading_keeps_the_files_own_words(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        """The words are looked for in the file, and a retry under one key adds one card."""
        item = await _upload(workspace, student)
        set_id, _ = await _set(api, "What divides?")
        body = {
            "kind": "flashcard",
            "prompt": "What marks a protein?",
            "answer": "Ubiquitin",
            "passage": {
                "kind": "library_item",
                "id": str(item),
                "page": 6,
                "text": "Ubiquitin marks a protein",
            },
        }
        headers = {**AUTH, "Idempotency-Key": "reading-1"}

        first = await api.post(f"/v1/card-sets/{set_id}/cards", json=body, headers=headers)
        again = await api.post(f"/v1/card-sets/{set_id}/cards", json=body, headers=headers)

        assert first.status_code == status.HTTP_201_CREATED, first.text
        assert first.json() == again.json()
        assert first.json()["evidence"]["page"] == 6
        # The file is taken out before the retry arrives: the card was added, and is returned.
        await api.delete(f"/v1/library/items/{item}", headers=AUTH)
        late = await api.post(f"/v1/card-sets/{set_id}/cards", json=body, headers=headers)
        assert late.status_code == status.HTTP_201_CREATED, late.text
        assert late.json()["id"] == first.json()["id"]
        assert [card["prompt"] for card in await _cards(api, set_id)] == [
            "What divides?",
            "What marks a protein?",
        ]

    async def test_words_the_file_does_not_hold_make_no_card(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        item = await _upload(workspace, student)
        set_id, _ = await _set(api, "What divides?")

        refused = await api.post(
            f"/v1/card-sets/{set_id}/cards",
            json={
                "kind": "flashcard",
                "prompt": "Q",
                "answer": "A",
                "passage": {
                    "kind": "library_item",
                    "id": str(item),
                    "page": 6,
                    "text": "Words nobody wrote",
                },
            },
            headers=AUTH,
        )

        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert len(await _cards(api, set_id)) == 1

    async def test_a_page_no_file_has_is_refused_where_the_count_is_unknown(
        self,
        api: httpx2.AsyncClient,
        workspace: WorkspaceRuntime,
        student: uuid.UUID,
        answering: Provider,
    ) -> None:
        """Past the column's `integer`, for a card and for a set alike: refused, not a 500."""
        item = await _upload(workspace, student, page_count=None)
        set_id, _ = await _set(api, "What divides?")
        passage = {"kind": "library_item", "id": str(item), "page": 2**31, "text": "Ubiquitin"}

        added = await api.post(
            f"/v1/card-sets/{set_id}/cards",
            json={"kind": "flashcard", "prompt": "Q", "answer": "A", "passage": passage},
            headers=AUTH,
        )
        made = await _generate(api, item, page_from=1, page_to=2**31)

        assert added.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, added.text
        assert made.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, made.text
        assert answering.bodies("agent_task") == []

    async def test_another_students_file_is_not_a_source(
        self,
        api: httpx2.AsyncClient,
        workspace: WorkspaceRuntime,
        student: uuid.UUID,
        identity: StubIdentityProvider,
    ) -> None:
        """Its words are there, and the answer is what a file that never existed gets."""
        theirs = await _upload(workspace, await signed_in_fresh(api, identity, OTHER))
        set_id, _ = await _set(api, "What divides?")

        async def add(file: uuid.UUID) -> httpx2.Response:
            passage = {"kind": "library_item", "id": str(file), "page": 6}
            return await api.post(
                f"/v1/card-sets/{set_id}/cards",
                json={
                    "kind": "flashcard",
                    "prompt": "Q",
                    "answer": "A",
                    "passage": passage | {"text": "Ubiquitin marks a protein"},
                },
                headers=AUTH,
            )

        refused, unknown = await add(theirs), await add(uuid.uuid4())

        assert refused.status_code == status.HTTP_404_NOT_FOUND
        assert refused.json()["error"]["code"] == unknown.json()["error"]["code"]
        assert len(await _cards(api, set_id)) == 1

    async def test_a_full_set_takes_no_more(
        self, api: httpx2.AsyncClient, student: uuid.UUID
    ) -> None:
        set_id, _ = await _set(api, *(f"Question {n}?" for n in range(cards.MAX_SET_CARDS)))
        refused = await api.post(
            f"/v1/card-sets/{set_id}/cards",
            json={"kind": "flashcard", "prompt": "One more?", "answer": "No"},
            headers=AUTH,
        )
        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert len(await _cards(api, set_id)) == cards.MAX_SET_CARDS

    async def test_a_flashcard_set_takes_no_question_to_be_checked(
        self, api: httpx2.AsyncClient, student: uuid.UUID
    ) -> None:
        set_id, _ = await _set(api, "What divides?")
        refused = await api.post(
            f"/v1/card-sets/{set_id}/cards",
            json={"kind": "short_answer", "prompt": "Q", "answer": "A"},
            headers=AUTH,
        )
        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    async def test_editing_a_card_keeps_its_schedule_and_the_verdicts_given(
        self, api: httpx2.AsyncClient, student: uuid.UUID
    ) -> None:
        set_id, [card_id] = await _set(api, "What divide?")
        await _answer(api, {card_id: False})

        edited = await api.put(
            f"/v1/card-sets/{set_id}/cards/{card_id}",
            json={"prompt": "What divides?", "answer": "The cell", "explanation": "By mitosis."},
            headers=AUTH,
        )

        assert edited.status_code == status.HTTP_200_OK, edited.text
        assert (edited.json()["prompt"], edited.json()["explanation"]) == (
            "What divides?",
            "By mitosis.",
        )
        assert edited.json()["schedule"]["reps"] == 1
        [attempt] = (await api.get(f"/v1/card-sets/{set_id}/attempts", headers=AUTH)).json()
        assert (attempt["score"], attempt["total"]) == (0, 1)

    async def test_removing_a_card_keeps_past_scores_and_the_last_card(
        self, api: httpx2.AsyncClient, student: uuid.UUID
    ) -> None:
        set_id, [first, second] = await _set(api, "One?", "Two?")
        await _answer(api, {first: False, second: True})

        removed = await api.delete(f"/v1/card-sets/{set_id}/cards/{first}", headers=AUTH)
        last = await api.delete(f"/v1/card-sets/{set_id}/cards/{second}", headers=AUTH)

        assert removed.status_code == status.HTTP_204_NO_CONTENT, removed.text
        assert last.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert [card["id"] for card in await _cards(api, set_id)] == [second]
        [attempt] = (await api.get(f"/v1/card-sets/{set_id}/attempts", headers=AUTH)).json()
        assert (attempt["score"], attempt["total"]) == (1, 2)
        missed = await api.get("/v1/card-reviews/missed", headers=AUTH)
        assert missed.json() == {"cards": [], "total": 0}

    async def test_another_students_card_does_not_exist(
        self, api: httpx2.AsyncClient, identity: StubIdentityProvider, student: uuid.UUID
    ) -> None:
        await signed_in_fresh(api, identity, OTHER)
        set_id, [card_id, _] = await _set(api, "One?", "Two?")
        path = f"/v1/card-sets/{set_id}/cards"
        card = {"prompt": "Q", "answer": "A"}

        answers = [
            await api.post(path, json=card | {"kind": "flashcard"}, headers=bearer(OTHER)),
            await api.put(f"{path}/{card_id}", json=card, headers=bearer(OTHER)),
            await api.delete(f"{path}/{card_id}", headers=bearer(OTHER)),
        ]

        assert [response.status_code for response in answers] == [status.HTTP_404_NOT_FOUND] * 3
        assert len(await _cards(api, set_id)) == 2


class TestRenaming:
    async def test_a_title_and_a_course_are_changed_apart(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        course = str(await catalogue_course(workspace.database))
        set_id, _ = await _set(api, "One?", course_id=course)
        path = f"/v1/card-sets/{set_id}"

        renamed = await api.patch(path, json={"title": "Cell division"}, headers=AUTH)
        unfiled = await api.patch(path, json={"course_id": None}, headers=AUTH)
        nothing = await api.patch(path, json={}, headers=AUTH)

        assert (renamed.json()["title"], renamed.json()["course_id"]) == ("Cell division", course)
        assert (unfiled.json()["title"], unfiled.json()["course_id"]) == ("Cell division", None)
        assert nothing.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


class TestMissed:
    async def test_the_last_answer_decides_across_every_set(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        course = str(await catalogue_course(workspace.database))
        _, [kept, recovered] = await _set(api, "One?", "Two?", course_id=course)
        _, [elsewhere, right] = await _set(api, "Three?", "Four?")
        await _answer(api, {kept: False, recovered: False})
        await _answer(api, {recovered: True, elsewhere: False, right: True})

        everywhere = (await api.get("/v1/card-reviews/missed", headers=AUTH)).json()
        in_course = (
            await api.get(f"/v1/card-reviews/missed?course_id={course}", headers=AUTH)
        ).json()
        one = (await api.get("/v1/card-reviews/missed?limit=1", headers=AUTH)).json()

        assert [entry["card"]["id"] for entry in everywhere["cards"]] == [elsewhere, kept]
        assert [entry["card"]["id"] for entry in in_course["cards"]] == [kept]
        assert (len(one["cards"]), one["total"]) == (1, 2)

    async def test_a_miss_comes_with_what_was_answered_and_how_often(
        self, api: httpx2.AsyncClient, student: uuid.UUID
    ) -> None:
        made = await api.post(
            "/v1/card-sets",
            json={
                "title": "Cells",
                "kind": "quiz",
                "cards": [
                    {"kind": "short_answer", "prompt": "What divides?", "answer": "The cell"},
                    {"kind": "flashcard", "prompt": "Mitosis?", "answer": "Division"},
                ],
            },
            headers=AUTH,
        )
        assert made.status_code == status.HTTP_201_CREATED, made.text
        typed, marked = [card["id"] for card in await _cards(api, made.json()["id"])]
        for given in ("The atom", "The cell", "The nucleus"):
            saved = await api.post(
                "/v1/card-reviews",
                json={
                    "results": [
                        {"card_id": typed, "answer": given},
                        {"card_id": marked, "correct": False},
                    ]
                },
                headers=AUTH,
            )
            assert saved.status_code == status.HTTP_201_CREATED, saved.text

        missed = (await api.get("/v1/card-reviews/missed", headers=AUTH)).json()

        assert {
            entry["card"]["id"]: (entry["last_answer"], entry["times_missed"])
            for entry in missed["cards"]
        } == {typed: ("The nucleus", 2), marked: (None, 3)}
        assert all(entry["answered_at"] for entry in missed["cards"])

    async def test_a_saved_review_is_returned_again_after_one_of_its_cards_was_removed(
        self, api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
    ) -> None:
        set_id, [gone, stays] = await _set(api, "One?", "Two?")
        body = {
            "results": [{"card_id": gone, "correct": False}, {"card_id": stays, "correct": True}]
        }
        keyed = AUTH | {"Idempotency-Key": "review-then-remove"}
        first = await api.post("/v1/card-reviews", json=body, headers=keyed)
        removed = await api.delete(f"/v1/card-sets/{set_id}/cards/{gone}", headers=AUTH)
        again = await api.post("/v1/card-reviews", json=body, headers=keyed)
        unkeyed = await api.post("/v1/card-reviews", json=body, headers=AUTH)

        assert removed.status_code == status.HTTP_204_NO_CONTENT
        assert again.status_code == status.HTTP_201_CREATED, again.text
        assert [one["id"] for one in again.json()["attempts"]] == [
            one["id"] for one in first.json()["attempts"]
        ]
        assert unkeyed.status_code == status.HTTP_404_NOT_FOUND
