"""A browser on another origin can follow every paged list to its end (§21.7, §26.3, BLK-8).

The Library, Writer documents, card sets, Council sessions and standing tasks answer with a bare
array and put the next page only on `Link` and `X-Next-Cursor` (`services.pagination.announce`).
A cross-origin response shows a script only the safelisted headers and the ones CORS exposes, so
with those two unexposed a browser client saw every list end at its first page. These run the
real application, with an allowed origin configured, over the real routes.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.agent.models import (
    CouncilSession,
    CouncilStatus,
    ScheduledTask,
    ScheduleKind,
    TaskKind,
    TaskStatus,
)
from eulen.data.engine import Database
from eulen.security.headers import EXPOSED_HEADERS
from eulen.services.pagination import NEXT_CURSOR_HEADER
from eulen.workspace import cards, writer
from eulen.workspace.models import CardKind, CardSetKind, EditorKind, LibraryItem, LibraryItemKind
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import signed_in
from tests.eulen.workspace.test_writer_content import DIAGRAM_BOUND

ORIGIN = "https://eulen.ai"
TOKEN = "cross-origin-pager"

SAFELISTED = frozenset(
    {"cache-control", "content-language", "content-length", "content-type", "expires"}
    | {"last-modified", "pragma"}
)
"""The Fetch standard's CORS-safelisted response headers: what a script reads unexposed."""


@pytest.fixture
def api_settings(api_settings: AppSettings) -> AppSettings:
    """The suite's settings with one client origin allowed, as every deployment configures."""
    return api_settings.model_copy(update={"cors_allowed_origins": (ORIGIN,)})


@pytest.fixture
async def store(api_settings: AppSettings) -> AsyncIterator[Database]:
    database = Database(api_settings)
    try:
        yield database
    finally:
        await database.dispose()


async def _library(session: AsyncSession, user_id: uuid.UUID) -> None:
    session.add_all(
        LibraryItem(user_id=user_id, kind=LibraryItemKind.UPLOAD, title=f"Item {index}", tags=[])
        for index in range(2)
    )


async def _documents(session: AsyncSession, user_id: uuid.UUID) -> None:
    for index in range(2):
        await writer.create_document(
            session,
            user_id,
            kind=EditorKind.DOC,
            title=f"Essay {index}",
            content={"blocks": [{"type": "paragraph", "runs": [{"text": "x"}]}]},
            diagram_max_characters=DIAGRAM_BOUND,
            max_content_bytes=2_000_000,
        )


async def _card_sets(session: AsyncSession, user_id: uuid.UUID) -> None:
    for index in range(2):
        await cards.create_set(
            session,
            user_id,
            title=f"Set {index}",
            kind=CardSetKind.FLASHCARDS,
            cards=[(CardKind.FLASHCARD, "q", "a", None)],
        )


async def _council_sessions(session: AsyncSession, user_id: uuid.UUID) -> None:
    session.add_all(
        CouncilSession(
            user_id=user_id,
            question=f"Question {index}",
            status=CouncilStatus.COMPLETED,
            reasoning_effort="high",
        )
        for index in range(2)
    )


async def _tasks(session: AsyncSession, user_id: uuid.UUID) -> None:
    session.add_all(
        ScheduledTask(
            user_id=user_id,
            kind=TaskKind.DEADLINE_PREP,
            instruction=f"Prepare {index}",
            schedule_kind=ScheduleKind.DEADLINE,
            timezone="Asia/Amman",
            next_run_at=datetime.now(UTC) + timedelta(days=1),
            deadline_at=datetime.now(UTC) + timedelta(days=2),
            status=TaskStatus.ACTIVE,
        )
        for index in range(2)
    )


Seed = Callable[[AsyncSession, uuid.UUID], Coroutine[Any, Any, None]]


@pytest.mark.parametrize(
    ("path", "seed"),
    [
        ("/v1/library/items", _library),
        ("/v1/documents", _documents),
        ("/v1/card-sets", _card_sets),
        ("/v1/council/sessions", _council_sessions),
        ("/v1/tasks", _tasks),
    ],
)
async def test_a_cross_origin_client_can_read_the_next_page(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    store: Database,
    path: str,
    seed: Seed,
) -> None:
    user_id = await signed_in(api, identity, TOKEN)
    async with store.session() as session:
        await seed(session, user_id)
        await session.flush()

    response = await api.get(path, params={"limit": 1}, headers={**bearer(TOKEN), "Origin": ORIGIN})

    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.headers["access-control-allow-origin"] == ORIGIN
    exposed = {
        name.strip().lower()
        for name in response.headers["access-control-expose-headers"].split(",")
    }
    readable = {
        name.lower(): value
        for name, value in response.headers.items()
        if name.lower() in exposed | SAFELISTED
    }
    cursor = readable[NEXT_CURSOR_HEADER.lower()]
    assert f"cursor={cursor}" in readable["link"]
    assert readable["link"].endswith('; rel="next"')
    # The headers the policy already exposed are still exposed.
    assert {"x-correlation-id", "retry-after", "content-language"} <= exposed
    assert exposed == {name.lower() for name in EXPOSED_HEADERS}

    following = await api.get(
        path,
        params={"limit": 1, "cursor": cursor},
        headers={**bearer(TOKEN), "Origin": ORIGIN},
    )
    assert following.status_code == status.HTTP_200_OK
    assert len(following.json()) == 1
    assert NEXT_CURSOR_HEADER.lower() not in following.headers
