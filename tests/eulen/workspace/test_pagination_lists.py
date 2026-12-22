"""Cursor pagination against real rows: the Library, Writer documents and card sets (§26.3).

What matters is what a pure test cannot show — that a page boundary falls *between* rows that
share a timestamp (an import writes hundreds in one transaction), that a row added while a
student scrolls neither duplicates nor hides another, and that a cursor is a position and never
a way into someone else's rows. Against the real application on real Postgres.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.services import pagination
from eulen.workspace import cards, library, writer
from eulen.workspace.models import (
    CardKind,
    CardSetKind,
    EditorKind,
    LibraryItem,
    LibraryItemKind,
)
from eulen.workspace.runtime import WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import signed_in
from tests.eulen.workspace.test_writer_content import DIAGRAM_BOUND

NOW = datetime(2026, 10, 13, 9, 0, tzinfo=UTC)


async def _user(session: AsyncSession) -> User:
    user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user


def _items(
    user: User, count: int, *, at: datetime = NOW, tags: Sequence[str] = ()
) -> list[LibraryItem]:
    """`count` Library items written in one instant, as an import writes them."""
    return [
        LibraryItem(
            id=uuid.uuid4(),
            user_id=user.id,
            kind=LibraryItemKind.UPLOAD,
            title=f"Item {index}",
            tags=list(tags),
            created_at=at,
        )
        for index in range(count)
    ]


async def _walk_library(
    session: AsyncSession, user: User, limit: int, tag: str | None = None
) -> list[list[uuid.UUID]]:
    pages: list[list[uuid.UUID]] = []
    cursor: pagination.Cursor | None = None
    while True:
        page = await library.list_items(session, user.id, limit=limit, cursor=cursor, tag=tag)
        pages.append([item.id for item in page.items])
        if page.next is None:
            return pages
        cursor = page.next
        assert len(pages) < 100, "the walk did not terminate"


@pytest.mark.usefixtures("database")
class TestLibrary:
    async def test_rows_sharing_one_instant_are_neither_skipped_nor_repeated(
        self, session: AsyncSession
    ) -> None:
        user = await _user(session)
        written = _items(user, 7)
        session.add_all(written)
        await session.flush()

        pages = await _walk_library(session, user, limit=3)

        assert [len(page) for page in pages] == [3, 3, 1]
        flat = [identifier for page in pages for identifier in page]
        assert len(flat) == len(set(flat)) == 7
        assert set(flat) == {item.id for item in written}

    async def test_a_full_last_page_is_not_followed_by_an_empty_one(
        self, session: AsyncSession
    ) -> None:
        user = await _user(session)
        session.add_all(_items(user, 6))
        await session.flush()

        pages = await _walk_library(session, user, limit=3)

        assert [len(page) for page in pages] == [3, 3]

    async def test_order_is_newest_first_with_a_stable_tie_break(
        self, session: AsyncSession
    ) -> None:
        user = await _user(session)
        older, newer = _items(user, 3, at=NOW - timedelta(hours=1)), _items(user, 3)
        session.add_all([*older, *newer])
        await session.flush()

        flat = [identifier for page in await _walk_library(session, user, 2) for identifier in page]

        assert set(flat[:3]) == {item.id for item in newer}
        assert set(flat[3:]) == {item.id for item in older}
        assert flat[:3] == sorted(flat[:3], key=lambda identifier: identifier.int, reverse=True)

    async def test_a_row_added_while_paging_does_not_disturb_the_rest(
        self, session: AsyncSession
    ) -> None:
        user = await _user(session)
        existing = _items(user, 5, at=NOW - timedelta(minutes=5))
        session.add_all(existing)
        await session.flush()

        first = await library.list_items(session, user.id, limit=2)
        arrival = _items(user, 1, at=NOW)[0]
        session.add(arrival)
        await session.flush()
        rest: list[uuid.UUID] = []
        cursor = first.next
        while cursor is not None:
            page = await library.list_items(session, user.id, limit=2, cursor=cursor)
            rest.extend(item.id for item in page.items)
            cursor = page.next

        seen = [item.id for item in first.items] + rest
        assert arrival.id not in seen  # it is at the head, which this walk already passed
        assert sorted(seen, key=str) == sorted((item.id for item in existing), key=str)

    async def test_filters_hold_on_every_page(self, session: AsyncSession) -> None:
        user = await _user(session)
        tagged, plain = _items(user, 5, tags=("exam",)), _items(user, 4)
        session.add_all([*tagged, *plain])
        await session.flush()

        pages = await _walk_library(session, user, limit=2, tag="exam")

        flat = {identifier for page in pages for identifier in page}
        assert flat == {item.id for item in tagged}

    async def test_a_cursor_never_reaches_another_students_rows(
        self, session: AsyncSession
    ) -> None:
        mine, theirs = await _user(session), await _user(session)
        session.add_all([*_items(mine, 3), *_items(theirs, 5)])
        await session.flush()
        their_page = await library.list_items(session, theirs.id, limit=2)
        assert their_page.next is not None

        borrowed = await library.list_items(session, mine.id, limit=10, cursor=their_page.next)

        assert all(item.user_id == mine.id for item in borrowed.items)


@pytest.mark.usefixtures("database")
class TestDocumentsAndCardSets:
    async def test_documents_are_paged_without_loss(self, session: AsyncSession) -> None:
        user = await _user(session)
        created = [
            await writer.create_document(
                session,
                user.id,
                kind=EditorKind.DOC,
                title=f"Essay {index}",
                content={"blocks": [{"type": "paragraph", "runs": [{"text": "x"}]}]},
                diagram_max_characters=DIAGRAM_BOUND,
                max_content_bytes=2_000_000,
            )
            for index in range(5)
        ]
        await session.flush()

        seen: list[uuid.UUID] = []
        cursor: pagination.Cursor | None = None
        while True:
            page = await writer.list_documents(session, user.id, limit=2, cursor=cursor)
            seen.extend(document.id for document in page.items)
            if page.next is None:
                break
            cursor = page.next

        assert sorted(seen, key=str) == sorted((d.id for d in created), key=str)

    async def test_a_deleted_document_is_on_no_page(self, session: AsyncSession) -> None:
        user = await _user(session)
        kept = await writer.create_document(
            session,
            user.id,
            kind=EditorKind.DOC,
            title="Kept",
            content={"blocks": [{"type": "paragraph", "runs": [{"text": "x"}]}]},
            diagram_max_characters=DIAGRAM_BOUND,
            max_content_bytes=2_000_000,
        )
        gone = await writer.create_document(
            session,
            user.id,
            kind=EditorKind.DOC,
            title="Gone",
            content={"blocks": [{"type": "paragraph", "runs": [{"text": "x"}]}]},
            diagram_max_characters=DIAGRAM_BOUND,
            max_content_bytes=2_000_000,
        )
        await writer.delete_document(session, user.id, gone.id)

        page = await writer.list_documents(session, user.id, limit=1)

        assert [document.id for document in page.items] == [kept.id]
        assert page.next is None

    async def test_card_sets_are_paged_without_loss(self, session: AsyncSession) -> None:
        user = await _user(session)
        created = [
            await cards.create_set(
                session,
                user.id,
                title=f"Set {index}",
                kind=CardSetKind.FLASHCARDS,
                cards=[cards.NewCard(CardKind.FLASHCARD, "q", "a")],
            )
            for index in range(5)
        ]

        seen: list[uuid.UUID] = []
        cursor: pagination.Cursor | None = None
        while True:
            page = await cards.list_sets(session, user.id, limit=2, cursor=cursor)
            seen.extend(card_set.id for card_set in page.items)
            if page.next is None:
                break
            cursor = page.next

        assert sorted(seen, key=str) == sorted((s.id for s in created), key=str)


TOKEN = "pager-student"
OTHER = "pager-other"


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in(api, identity, TOKEN)


async def _make_sets(api: httpx2.AsyncClient, token: str, count: int) -> list[str]:
    identifiers: list[str] = []
    for index in range(count):
        created = await api.post(
            "/v1/card-sets",
            json={
                "title": f"Set {index}",
                "kind": "flashcards",
                "cards": [{"kind": "flashcard", "prompt": "q", "answer": "a"}],
            },
            headers=bearer(token),
        )
        assert created.status_code == status.HTTP_201_CREATED, created.text
        identifiers.append(created.json()["id"])
    return identifiers


async def test_a_list_pages_by_link_header_and_keeps_its_array_body(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    made = await _make_sets(api, TOKEN, 5)

    first = await api.get("/v1/card-sets", params={"limit": 2}, headers=bearer(TOKEN))
    assert first.status_code == status.HTTP_200_OK
    assert isinstance(first.json(), list) and len(first.json()) == 2
    token = first.headers["x-next-cursor"]
    assert f"cursor={token}" in first.headers["link"]
    assert first.headers["link"].endswith('; rel="next"')

    seen = [item["id"] for item in first.json()]
    while True:
        page = await api.get(
            "/v1/card-sets", params={"limit": 2, "cursor": token}, headers=bearer(TOKEN)
        )
        seen.extend(item["id"] for item in page.json())
        if "x-next-cursor" not in page.headers:
            assert "link" not in page.headers
            break
        token = page.headers["x-next-cursor"]

    assert seen == list(reversed(made))  # newest first, nothing lost, nothing repeated


async def test_an_unpaged_request_behaves_as_it_always_did(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    await _make_sets(api, TOKEN, 3)

    listed = await api.get("/v1/card-sets", headers=bearer(TOKEN))

    assert len(listed.json()) == 3
    assert "link" not in listed.headers


async def test_a_list_longer_than_fifty_is_fully_reachable(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    """The defect this exists for: the old routes returned the newest 50 and nothing more."""
    made = await _make_sets(api, TOKEN, pagination.DEFAULT_PAGE_SIZE + 3)

    seen: list[str] = []
    params: dict[str, str | int] = {}
    while True:
        page = await api.get("/v1/card-sets", params=params, headers=bearer(TOKEN))
        seen.extend(item["id"] for item in page.json())
        if "x-next-cursor" not in page.headers:
            break
        params = {"cursor": page.headers["x-next-cursor"]}

    assert seen == list(reversed(made))


@pytest.mark.parametrize("limit", [0, -1, pagination.MAX_PAGE_SIZE + 1])
async def test_a_limit_outside_the_bounds_is_refused_not_clamped(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime, limit: int
) -> None:
    for path in ("/v1/card-sets", "/v1/documents", "/v1/library/items"):
        refused = await api.get(path, params={"limit": limit}, headers=bearer(TOKEN))
        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, path


async def test_a_malformed_cursor_is_refused_on_every_list(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    for path in ("/v1/card-sets", "/v1/documents", "/v1/library/items"):
        refused = await api.get(path, params={"cursor": "garbage"}, headers=bearer(TOKEN))
        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, path


async def test_a_cursor_taken_from_another_student_shows_none_of_their_rows(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    identity: StubIdentityProvider,
) -> None:
    await signed_in(api, identity, OTHER)
    await _make_sets(api, OTHER, 4)
    mine = await _make_sets(api, TOKEN, 2)
    theirs = await api.get("/v1/card-sets", params={"limit": 2}, headers=bearer(OTHER))

    borrowed = await api.get(
        "/v1/card-sets",
        params={"limit": 10, "cursor": theirs.headers["x-next-cursor"]},
        headers=bearer(TOKEN),
    )

    assert {item["id"] for item in borrowed.json()} <= set(mine)
