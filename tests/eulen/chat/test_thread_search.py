"""Finding a conversation: the archived list and search (`eulen/chat/search.py`).

Against the real application and a real Postgres, since the match is Postgres's own
`translate(lower(...))` and the excerpt is Python's `fold`: the two must agree on what matched.
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status

from eulen.chat import search
from eulen.chat.models import Message, MessageRole, Thread
from eulen.chat.runtime import ChatRuntime
from tests.conftest import StubIdentityProvider, bearer

TOKEN = "search-student"
OTHER = "search-other"

pytestmark = pytest.mark.usefixtures("answering_api")


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    identity.issue(TOKEN, subject=f"{TOKEN}-{uuid.uuid4().hex}")
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK
    return uuid.UUID(response.json()["id"])


@pytest.fixture
async def other(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    identity.issue(OTHER, subject=f"{OTHER}-{uuid.uuid4().hex}")
    response = await api.get("/v1/me", headers=bearer(OTHER))
    assert response.status_code == status.HTTP_200_OK
    return uuid.UUID(response.json()["id"])


async def _thread(api: httpx2.AsyncClient, title: str | None = None, token: str = TOKEN) -> str:
    response = await api.post("/v1/threads", headers=bearer(token))
    assert response.status_code == status.HTTP_201_CREATED
    thread_id: str = response.json()["id"]
    if title is not None:
        renamed = await api.patch(
            f"/v1/threads/{thread_id}", json={"title": title}, headers=bearer(token)
        )
        assert renamed.status_code == status.HTTP_200_OK
    return thread_id


async def _messages(api_app: FastAPI, thread_id: str, *contents: str) -> list[uuid.UUID]:
    """Write a conversation's messages directly through the one writer of a message
    (`service.append`), which also moves the thread's last activity, as a turn does."""
    from eulen.chat import service

    runtime: ChatRuntime = api_app.state.chat
    written: list[uuid.UUID] = []
    async with runtime.database.session() as session:
        thread = await session.get(Thread, uuid.UUID(thread_id))
        assert thread is not None
        parent: Message | None = None
        for index, content in enumerate(contents):
            role = MessageRole.USER if index % 2 == 0 else MessageRole.ASSISTANT
            parent = await service.append(
                session, thread, role=role, content=content, parent=parent, author=thread.user_id
            )
            written.append(parent.id)
    return written


async def _search(api: httpx2.AsyncClient, q: str, token: str = TOKEN, **params: Any) -> Any:
    response = await api.get("/v1/threads/search", params={"q": q, **params}, headers=bearer(token))
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()


# ------------------------------------------------------------------ the archive ---


async def test_the_archived_list_holds_only_archived_threads_and_restore_returns_one(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    kept = await _thread(api)
    first, second, third = [await _thread(api) for _ in range(3)]
    for thread_id in (first, second, third):
        archived = await api.delete(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
        assert archived.status_code == status.HTTP_204_NO_CONTENT

    page = (await api.get("/v1/threads?archived=true&limit=2", headers=bearer(TOKEN))).json()
    rest = (
        await api.get(
            "/v1/threads",
            params={"archived": "true", "limit": 2, "cursor": page["next_cursor"]},
            headers=bearer(TOKEN),
        )
    ).json()

    assert [thread["id"] for thread in page["threads"]] == [third, second]
    assert [thread["id"] for thread in rest["threads"]] == [first]
    assert rest["next_cursor"] is None
    assert all(thread["archived_at"] is not None for thread in page["threads"] + rest["threads"])
    listed = (await api.get("/v1/threads", headers=bearer(TOKEN))).json()
    assert [thread["id"] for thread in listed["threads"]] == [kept]

    restored = await api.post(f"/v1/threads/{second}/restore", headers=bearer(TOKEN))
    assert restored.status_code == status.HTTP_200_OK
    archive = (await api.get("/v1/threads?archived=true", headers=bearer(TOKEN))).json()
    assert [thread["id"] for thread in archive["threads"]] == [third, first]


async def test_the_archived_list_is_the_students_own(
    api: httpx2.AsyncClient, student: uuid.UUID, other: uuid.UUID
) -> None:
    mine = await _thread(api)
    theirs = await _thread(api, token=OTHER)
    for thread_id, token in ((mine, TOKEN), (theirs, OTHER)):
        await api.delete(f"/v1/threads/{thread_id}", headers=bearer(token))

    archive = (await api.get("/v1/threads?archived=true", headers=bearer(TOKEN))).json()

    assert [thread["id"] for thread in archive["threads"]] == [mine]


# --------------------------------------------------------------------- search ---


async def test_search_finds_a_title_and_marks_where(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    found = await _thread(api, "Mitosis revision")
    await _thread(api, "Organic chemistry")

    body = await _search(api, "MITO")

    assert [result["thread"]["id"] for result in body["results"]] == [found]
    result = body["results"][0]
    assert result["title_highlights"] == [{"start": 0, "end": 4}]
    assert result["message"] is None
    assert body["next_cursor"] is None


async def test_search_finds_the_latest_message_holding_every_word(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    thread_id = await _thread(api)
    ids = await _messages(
        api_app,
        thread_id,
        "How does the Krebs cycle make energy?",
        "The Krebs cycle oxidises acetyl-CoA, and the cycle's energy is stored as NADH.",
        "And where does glycolysis happen?",
        "Glycolysis happens in the cytoplasm.",
    )

    body = await _search(api, "krebs energy")

    assert len(body["results"]) == 1
    match = body["results"][0]["message"]
    assert match["message_id"] == str(ids[1]), "the latest message holding both words"
    excerpt = match["excerpt"]
    assert [excerpt[span["start"] : span["end"]] for span in match["highlights"]] == [
        "Krebs",
        "energy",
    ]
    assert body["results"][0]["title_highlights"] == []
    # One word in one message and the other in another is not a match.
    assert (await _search(api, "glycolysis acetyl"))["results"] == []


async def test_search_folds_arabic_spellings_and_marks_the_original_text(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """Teh marbuta, the alef forms and the short vowels fold on both sides; the highlight is
    placed on the text as written, in UTF-16 units."""
    thread_id = await _thread(api)
    await _messages(api_app, thread_id, "ما هي أهمية الإحصاءِ في البحث العلمي؟ \U0001f9ea")

    by_heh = await _search(api, "اهميه")
    by_bare_alef = await _search(api, "الاحصاء")

    for body in (by_heh, by_bare_alef):
        assert len(body["results"]) == 1
    excerpt = by_bare_alef["results"][0]["message"]["excerpt"]
    (span,) = by_bare_alef["results"][0]["message"]["highlights"]
    assert excerpt[span["start"] : span["end"]] == "الإحصاءِ"
    (heh,) = by_heh["results"][0]["message"]["highlights"]
    assert excerpt[heh["start"] : heh["end"]] == "أهمية"


def test_case_is_folded_as_postgres_folds_it() -> None:
    """Postgres lower-cases İ to "i" (the simple mapping); Python's full mapping gives two
    characters. `fold` agrees with Postgres, so a match on İ is found and highlighted."""
    assert search.fold("İstanbul") == "istanbul"
    assert search.terms("İSTANBUL") == ("istanbul",)
    (span,) = search.highlights("İstanbul notes", ("istanbul",))
    assert (span.start, span.end) == (0, 8)


async def test_search_matches_a_capital_dotted_i_as_postgres_lowers_it(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    found = await _thread(api, "İstanbul trip notes")

    body = await _search(api, "istanbul")

    assert [result["thread"]["id"] for result in body["results"]] == [found]
    assert body["results"][0]["title_highlights"] == [{"start": 0, "end": 8}]


def test_highlights_are_counted_in_utf16_units() -> None:
    """A character outside the Basic Multilingual Plane is two units in a browser's string."""
    (span,) = search.highlights("\U0001f9ea Krebs", ("krebs",))

    assert (span.start, span.end) == (3, 8)


async def test_search_reaches_archived_threads_and_never_hidden_messages(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    archived = await _thread(api)
    await _messages(api_app, archived, "photosynthesis notes")
    await api.delete(f"/v1/threads/{archived}", headers=bearer(TOKEN))
    hidden = await _thread(api)
    (message_id,) = await _messages(api_app, hidden, "photosynthesis is secret")
    runtime: ChatRuntime = api_app.state.chat
    async with runtime.database.session() as session:
        message = await session.get(Message, message_id)
        assert message is not None
        message.deleted_at = datetime.now(UTC)

    body = await _search(api, "photosynthesis")

    assert [result["thread"]["id"] for result in body["results"]] == [archived]
    assert body["results"][0]["thread"]["archived_at"] is not None


async def test_search_is_the_students_own(
    api: httpx2.AsyncClient, student: uuid.UUID, other: uuid.UUID
) -> None:
    await _thread(api, "Thermodynamics", token=OTHER)

    assert (await _search(api, "thermo"))["results"] == []


async def test_search_wildcards_are_literal(api: httpx2.AsyncClient, student: uuid.UUID) -> None:
    await _thread(api, "Grades 100% sure")
    await _thread(api, "Grades almost")

    body = await _search(api, "100%")

    assert len(body["results"]) == 1
    assert (await _search(api, "_"))["results"] == []


async def test_search_is_cursor_paginated(api: httpx2.AsyncClient, student: uuid.UUID) -> None:
    older, newer, newest = [await _thread(api, f"Statistics {index}") for index in range(3)]

    first = await _search(api, "statistics", limit=2)
    second = await _search(api, "statistics", limit=2, cursor=first["next_cursor"])

    assert [result["thread"]["id"] for result in first["results"]] == [newest, newer]
    assert [result["thread"]["id"] for result in second["results"]] == [older]
    assert second["next_cursor"] is None


@pytest.mark.parametrize("q", ["   ", " ".join(f"w{index}" for index in range(9)), "x" * 201])
async def test_a_search_with_no_words_or_too_many_is_refused(
    api: httpx2.AsyncClient, student: uuid.UUID, q: str
) -> None:
    response = await api.get("/v1/threads/search", params={"q": q}, headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_search_needs_a_query_and_a_cursor_of_its_own_kind(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    missing = await api.get("/v1/threads/search", headers=bearer(TOKEN))
    forged = await api.get(
        "/v1/threads/search", params={"q": "a", "cursor": "nonsense"}, headers=bearer(TOKEN)
    )

    assert missing.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert forged.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_searching_a_large_history_stays_fast(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """The measurement behind "no index" (`eulen/chat/search.py`): 200 threads of 40 messages of
    about 300 characters, 8,000 messages, searched for a word in one of them."""
    runtime: ChatRuntime = api_app.state.chat
    filler = "Cells divide by mitosis and meiosis; each phase has its own checkpoints. " * 4
    async with runtime.database.session() as session:
        for index in range(200):
            thread = Thread(user_id=student, title=f"Biology {index}")
            session.add(thread)
            await session.flush()
            parent: Message | None = None
            for depth in range(40):
                identifier = uuid.uuid4()
                message = Message(
                    id=identifier,
                    thread_id=thread.id,
                    parent_message_id=None if parent is None else parent.id,
                    role=MessageRole.USER if depth % 2 == 0 else MessageRole.ASSISTANT,
                    content=filler + ("needle" if (index, depth) == (7, 21) else ""),
                    branch_root_id=identifier,
                    sequence=depth,
                )
                session.add(message)
                parent = message
            await session.flush()

    started = time.perf_counter()
    body = await _search(api, "needle")
    elapsed = time.perf_counter() - started

    assert len(body["results"]) == 1
    logging.getLogger(__name__).info("searched 8,000 messages in %.0f ms", elapsed * 1000)
    # Generous for a shared CI runner under coverage; a developer machine measures about 0.25 s.
    assert elapsed < 5.0
