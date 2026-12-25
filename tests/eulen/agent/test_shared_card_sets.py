"""Card sets shared with a study group (§16.5.2, §32.143): who may share, what the group sees, and
the copy each member studies.

The group and its three roles are `test_shared_threads.py`'s, because the rules are the shared
thread's: a contributor or the owner shares, every member reads, whoever leaves takes what they
shared with them, and a suspended plan pauses all of it but the taking away.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from fastapi import status
from sqlalchemy import select, update

from eulen.accounts.subscriptions import SubscriptionStatus, Tier
from eulen.agent.models import StudyGroupCardSet, StudyGroupEvent, StudyGroupEventKind
from eulen.agent.runtime import AgentRuntime
from eulen.workspace.models import Card, CardSet
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.test_shared_threads import (
    MEMBER,
    OWNER,
    READER,
    STRANGER,
    Circle,
    Subscribe,
    _circle,
    _on,
)

QUOTE = "Mitosis separates the chromosomes into two identical sets."


@pytest.fixture
async def circle(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> Circle:
    return await _circle(api, identity, subscribe)


async def _set(api: httpx2.AsyncClient, token: str, title: str = "Cell division") -> str:
    created = await api.post(
        "/v1/card-sets",
        json={
            "title": title,
            "kind": "quiz",
            "cards": [
                {
                    "kind": "multiple_choice",
                    "prompt": "What does mitosis make?",
                    "answer": "Two cells",
                    "choices": ["Two cells", "Four cells"],
                    "explanation": "One division, two daughters.",
                },
                {"kind": "short_answer", "prompt": "First phase?", "answer": "Prophase"},
            ],
        },
        headers=bearer(token),
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    return str(created.json()["id"])


async def _share(
    api: httpx2.AsyncClient, circle: Circle, card_set: str, token: str
) -> httpx2.Response:
    return await api.put(
        f"/v1/study-groups/{circle.group_id}/card-sets/{card_set}", headers=bearer(token)
    )


async def _unshare(
    api: httpx2.AsyncClient, circle: Circle, card_set: str, token: str
) -> httpx2.Response:
    return await api.delete(
        f"/v1/study-groups/{circle.group_id}/card-sets/{card_set}", headers=bearer(token)
    )


async def _listed(api: httpx2.AsyncClient, circle: Circle, token: str = OWNER) -> list[Any]:
    response = await api.get(f"/v1/study-groups/{circle.group_id}/card-sets", headers=bearer(token))
    assert response.status_code == status.HTTP_200_OK, response.text
    return list(response.json()["card_sets"])


async def _copy(
    api: httpx2.AsyncClient, circle: Circle, card_set: str, token: str, key: str | None = None
) -> httpx2.Response:
    return await api.post(
        f"/v1/study-groups/{circle.group_id}/card-sets/{card_set}/copy",
        headers={**bearer(token), **({} if key is None else {"Idempotency-Key": key})},
    )


async def test_a_contributor_shares_a_set_once_and_every_member_reads_it(
    api: httpx2.AsyncClient, circle: Circle, agent: AgentRuntime
) -> None:
    card_set = await _set(api, MEMBER)

    first = await _share(api, circle, card_set, MEMBER)
    again = await _share(api, circle, card_set, MEMBER)

    assert first.status_code == again.status_code == status.HTTP_200_OK, first.text
    assert first.json() == again.json()
    [entry] = await _listed(api, circle, READER)
    assert entry == first.json()
    assert (entry["title"], entry["kind"], entry["card_count"]) == ("Cell division", "quiz", 2)
    assert entry["shared_by_user_id"] == str(circle.member_id)
    where = await api.get(f"/v1/card-sets/{card_set}/study-groups", headers=bearer(MEMBER))
    assert where.json() == [circle.group_id]
    assert (
        await api.get(f"/v1/card-sets/{card_set}/study-groups", headers=bearer(OWNER))
    ).json() == []
    async with agent.database.session() as session:
        events = await session.execute(
            select(StudyGroupEvent.kind, StudyGroupEvent.actor_user_id).where(
                StudyGroupEvent.card_set_id == uuid.UUID(card_set)
            )
        )
        assert events.tuples().all() == [(StudyGroupEventKind.CARD_SET_SHARED, circle.member_id)]


async def test_a_reader_a_stranger_and_someone_elses_set_are_refused(
    api: httpx2.AsyncClient, circle: Circle, identity: StubIdentityProvider, subscribe: Subscribe
) -> None:
    await _on(api, identity, subscribe, STRANGER, Tier.PLUS)
    mine, readers = await _set(api, MEMBER), await _set(api, READER)

    assert (await _share(api, circle, readers, READER)).json()["error"]["code"] == "read_only"
    not_found = status.HTTP_404_NOT_FOUND
    assert (await _share(api, circle, mine, OWNER)).status_code == not_found
    assert (await _share(api, circle, mine, STRANGER)).status_code == not_found
    # Not shared, so its cards are not the group's to read or copy, whoever asks.
    base = f"/v1/study-groups/{circle.group_id}/card-sets/{mine}"
    assert (await api.get(f"{base}/cards", headers=bearer(OWNER))).status_code == not_found
    assert (await _copy(api, circle, mine, OWNER)).status_code == not_found

    assert (await _share(api, circle, mine, MEMBER)).status_code == status.HTTP_200_OK
    assert (await api.get(f"{base}/cards", headers=bearer(STRANGER))).status_code == not_found
    assert (await _copy(api, circle, mine, STRANGER)).status_code == not_found


async def test_a_reader_studies_a_copy_that_carries_nothing_private_and_follows_nothing(
    api: httpx2.AsyncClient, circle: Circle, agent: AgentRuntime
) -> None:
    card_set = await _set(api, MEMBER)
    async with agent.database.session() as session:
        await session.execute(
            update(Card)
            .where(Card.card_set_id == uuid.UUID(card_set))
            .values(source_quote=QUOTE, source_page=4, source_title="My private notes")
        )
    await _share(api, circle, card_set, MEMBER)

    shown = await api.get(
        f"/v1/study-groups/{circle.group_id}/card-sets/{card_set}/cards", headers=bearer(READER)
    )
    copied = await _copy(api, circle, card_set, READER, "copy-1")
    repeated = await _copy(api, circle, card_set, READER, "copy-1")

    assert [card["prompt"] for card in shown.json()] == ["What does mitosis make?", "First phase?"]
    assert shown.json()[0]["choices"] == ["Two cells", "Four cells"]
    assert "private" not in shown.text
    assert QUOTE not in shown.text
    assert copied.status_code == status.HTTP_201_CREATED, copied.text
    assert repeated.json() == copied.json()
    copy = copied.json()["card_set_id"]
    assert copy != card_set
    assert (await _unshare(api, circle, card_set, MEMBER)).status_code == 204
    deleted = await api.delete(f"/v1/card-sets/{card_set}", headers=bearer(MEMBER))
    assert deleted.status_code == status.HTTP_204_NO_CONTENT
    own = await api.get(f"/v1/card-sets/{copy}", headers=bearer(READER))
    assert (own.json()["title"], own.json()["new_count"], own.json()["source"]) == (
        "Cell division",
        2,
        None,
    )
    cards = (await api.get(f"/v1/card-sets/{copy}/cards", headers=bearer(READER))).json()
    assert [card["evidence"] for card in cards] == [None, None]
    assert cards[0]["explanation"] == "One division, two daughters."


async def test_the_sharer_and_the_owner_take_a_set_back_and_nobody_else(
    api: httpx2.AsyncClient, circle: Circle, agent: AgentRuntime
) -> None:
    card_set = await _set(api, MEMBER)
    for remover in (MEMBER, OWNER):
        await _share(api, circle, card_set, MEMBER)
        refused = await _unshare(api, circle, card_set, READER)
        assert refused.status_code == status.HTTP_403_FORBIDDEN
        assert (await _unshare(api, circle, card_set, remover)).status_code == 204
        assert await _listed(api, circle) == []
    assert (await _unshare(api, circle, card_set, OWNER)).status_code == 404
    async with agent.database.session() as session:
        assert await session.get(CardSet, uuid.UUID(card_set)) is not None


async def test_what_a_member_shared_leaves_with_them_and_a_deleted_set_leaves_too(
    api: httpx2.AsyncClient, circle: Circle, agent: AgentRuntime
) -> None:
    members, owners, doomed = (
        await _set(api, MEMBER, "Theirs"),
        await _set(api, OWNER, "The owner's"),
        await _set(api, OWNER, "Deleted"),
    )
    await _share(api, circle, members, MEMBER)
    await _share(api, circle, owners, OWNER)
    await _share(api, circle, doomed, OWNER)
    assert [entry["title"] for entry in await _listed(api, circle)] == [
        "Deleted",
        "The owner's",
        "Theirs",
    ]

    await api.delete(f"/v1/card-sets/{doomed}", headers=bearer(OWNER))
    await api.delete(
        f"/v1/study-groups/{circle.group_id}/members/{circle.member_id}", headers=bearer(OWNER)
    )

    assert [entry["title"] for entry in await _listed(api, circle)] == ["The owner's"]
    await api.delete(f"/v1/study-groups/{circle.group_id}", headers=bearer(OWNER))
    async with agent.database.session() as session:
        assert (await session.execute(select(StudyGroupCardSet))).all() == []
    kept = await api.get(f"/v1/card-sets/{members}", headers=bearer(MEMBER))
    assert kept.status_code == status.HTTP_200_OK


async def test_a_member_whose_plan_lapsed_may_only_take_their_set_back(
    api: httpx2.AsyncClient, circle: Circle, subscribe: Subscribe
) -> None:
    card_set = await _set(api, MEMBER)
    await _share(api, circle, card_set, MEMBER)
    await subscribe(circle.member_id, Tier.PLUS, SubscriptionStatus.PAUSED)

    base = f"/v1/study-groups/{circle.group_id}/card-sets"
    refused = (
        await api.get(base, headers=bearer(MEMBER)),
        await api.get(f"{base}/{card_set}/cards", headers=bearer(MEMBER)),
        await _share(api, circle, card_set, MEMBER),
        await _copy(api, circle, card_set, MEMBER),
    )

    assert [response.status_code for response in refused] == [status.HTTP_403_FORBIDDEN] * 4
    assert (await _unshare(api, circle, card_set, MEMBER)).status_code == 204


async def test_the_list_is_read_a_page_at_a_time(api: httpx2.AsyncClient, circle: Circle) -> None:
    for title in ("One", "Two", "Three"):
        await _share(api, circle, await _set(api, OWNER, title), OWNER)
    path = f"/v1/study-groups/{circle.group_id}/card-sets"

    first = (await api.get(path, params={"limit": 2}, headers=bearer(READER))).json()
    rest = (
        await api.get(
            path, params={"limit": 2, "cursor": first["next_cursor"]}, headers=bearer(READER)
        )
    ).json()

    assert [entry["title"] for entry in first["card_sets"]] == ["Three", "Two"]
    assert [entry["title"] for entry in rest["card_sets"]] == ["One"]
    assert rest["next_cursor"] is None


async def test_sets_shared_at_one_instant_are_each_listed_once(
    api: httpx2.AsyncClient, circle: Circle, agent: AgentRuntime
) -> None:
    for title in ("One", "Two", "Three", "Four"):
        await _share(api, circle, await _set(api, OWNER, title), OWNER)
    async with agent.database.session() as session:
        await session.execute(
            update(StudyGroupCardSet).values(created_at=datetime(2026, 12, 1, tzinfo=UTC))
        )
    path = f"/v1/study-groups/{circle.group_id}/card-sets"

    first = (await api.get(path, params={"limit": 2}, headers=bearer(READER))).json()
    rest = (
        await api.get(
            path, params={"limit": 2, "cursor": first["next_cursor"]}, headers=bearer(READER)
        )
    ).json()

    listed = [entry["title"] for page in (first, rest) for entry in page["card_sets"]]
    assert sorted(listed) == ["Four", "One", "Three", "Two"]
    assert rest["next_cursor"] is None  # a full last page is not followed by an empty one
