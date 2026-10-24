"""Skills over the wire: authoring, review, the community library, adoption and dormancy
(§15, §32.50–§32.52).

The properties worth pinning are the ones a route could quietly lose: **who may do what on
which tier**, that **a private skill is never readable by another student**, that **adoption
copies rather than references**, that **a downgraded student's skills go dormant rather than
away** (§15.5), and that **a skill anyone depends on can still be deleted**.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastapi import status
from sqlalchemy import select

from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.agent.models import (
    ScheduledTask,
    ScheduleKind,
    Skill,
    SkillProvenance,
    SkillPublication,
    SkillPublicationStatus,
    SkillStatus,
    TaskKind,
)
from eulen.agent.runtime import AgentRuntime
from tests.conftest import (
    ADMIN_API_SECRET,
    SKILL_REVIEW_API_SECRET,
    StubIdentityProvider,
    admin_signature,
    bearer,
)
from tests.eulen.agent.conftest import open_thread, signed_in

Subscribe = Callable[..., Awaitable[Subscription]]

AUTHOR = "author"
ADOPTER = "adopter"
REVIEW = "/internal/v1/agent/skill-publications"


async def _on(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    token: str,
    tier: Tier,
) -> uuid.UUID:
    user_id = await signed_in(api, identity, token)
    if tier is not Tier.IDLE:
        await subscribe(user_id, tier)
    return user_id


async def _author(api: httpx2.AsyncClient, name: str = "Exam Cram") -> dict[str, Any]:
    response = await api.post(
        "/v1/skills",
        json={
            "name": name,
            "description": "Short, dense revision notes before an exam.",
            "body": "Summarise the material as a one-page revision sheet.",
        },
        headers=bearer(AUTHOR),
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    body: dict[str, Any] = response.json()
    return body


def _signed(
    method: str, target: str, body: dict[str, Any] | None = None
) -> tuple[bytes, dict[str, str]]:
    payload = json.dumps(body).encode("utf-8") if body is not None else b""
    # Signed with the review surface's own secret, not the seat-provisioning one (§15.4):
    # the two are distinct authorities, and signing with the wrong one must fail here. The
    # method and target are signed too (`eulen.security.signed_requests`).
    headers = {
        "X-Eulen-Admin-Signature": admin_signature(
            payload, method=method, target=target, secret=SKILL_REVIEW_API_SECRET
        )
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    return payload, headers


async def _publish_and_list(api: httpx2.AsyncClient, skill_id: str) -> str:
    """Submit a skill and approve it through the signed internal surface (§15.4)."""
    published = await api.post(f"/v1/skills/{skill_id}/publish", headers=bearer(AUTHOR))
    assert published.status_code == status.HTTP_200_OK
    assert published.json()["status"] == "pending"
    publication_id = str(published.json()["publication_id"])

    _, headers = _signed("GET", REVIEW)
    pending = await api.get(REVIEW, headers=headers)
    assert pending.status_code == status.HTTP_200_OK
    assert {"id": publication_id, "skill_id": skill_id} in pending.json()

    decide = f"{REVIEW}/{publication_id}/decide"
    payload, headers = _signed("POST", decide, {"listed": True, "note": "reviewed by the founders"})
    decided = await api.post(decide, content=payload, headers=headers)
    assert decided.status_code == status.HTTP_200_OK
    assert decided.json() == {"status": "listed"}
    return publication_id


async def _catalog(api: httpx2.AsyncClient, token: str) -> list[str]:
    response = await api.get("/v1/skills", headers=bearer(token))
    assert response.status_code == status.HTTP_200_OK
    return [entry["name"] for entry in response.json()]


# -------------------------------------------------------------------------- authoring ---


async def test_an_escape_student_authors_edits_and_sees_their_skill(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _on(api, identity, subscribe, AUTHOR, Tier.ESCAPE)

    created = await _author(api)
    assert created["provenance"] == SkillProvenance.USER_CREATED.value
    assert created["owned_by_me"] is True
    assert await _catalog(api, AUTHOR) == ["Exam Cram"]

    patched = await api.patch(
        f"/v1/skills/{created['id']}", json={"name": "Night Before"}, headers=bearer(AUTHOR)
    )
    assert patched.status_code == status.HTTP_200_OK
    assert patched.json()["name"] == "Night Before"
    assert await _catalog(api, AUTHOR) == ["Night Before"]


@pytest.mark.parametrize("tier", [Tier.IDLE, Tier.MACH])
async def test_authoring_a_skill_from_scratch_is_escape_only(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    tier: Tier,
) -> None:
    """§15.1: user-created skills are the Escape rung of the ladder."""
    await _on(api, identity, subscribe, AUTHOR, tier)

    response = await api.post(
        "/v1/skills",
        json={"name": "Mine", "description": "d", "body": "b"},
        headers=bearer(AUTHOR),
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["error"]["code"] == "not_entitled"


async def test_another_students_skill_cannot_be_edited_deleted_or_published(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _on(api, identity, subscribe, AUTHOR, Tier.ESCAPE)
    skill = await _author(api)
    await _on(api, identity, subscribe, ADOPTER, Tier.ESCAPE)
    path = f"/v1/skills/{skill['id']}"

    edit = await api.patch(path, json={"body": "mine now"}, headers=bearer(ADOPTER))
    delete = await api.delete(path, headers=bearer(ADOPTER))
    publish = await api.post(f"{path}/publish", headers=bearer(ADOPTER))

    assert edit.status_code == status.HTTP_404_NOT_FOUND
    assert delete.status_code == status.HTTP_404_NOT_FOUND
    assert publish.status_code == status.HTTP_404_NOT_FOUND
    assert await _catalog(api, ADOPTER) == []


# ---------------------------------------------------------- review and the library ---


async def test_the_review_surface_admits_nothing_unsigned(
    api: httpx2.AsyncClient, agent: AgentRuntime
) -> None:
    """§32.52: staff tooling only, authenticated by signature rather than by a student.

    Every route of the surface, including the read that returns a publication's body: it is a
    `PUBLIC_PATH` (no principal — its caller is an operator's tooling, not a student), so the
    authorization sweep's static half does not reach it, and this is what holds it closed.
    """
    listed = await api.get(REVIEW)
    read = await api.get(f"{REVIEW}/{uuid.uuid4()}")
    decided = await api.post(f"{REVIEW}/{uuid.uuid4()}/decide", json={"listed": True})

    assert listed.status_code == status.HTTP_401_UNAUTHORIZED
    assert read.status_code == status.HTTP_401_UNAUTHORIZED
    assert decided.status_code == status.HTTP_401_UNAUTHORIZED


async def test_the_review_surface_refuses_the_seat_provisioning_secret(
    api: httpx2.AsyncClient, agent: AgentRuntime
) -> None:
    """§15.4: the review surface is its own authority. A signature made with the institution
    seat-minting secret must not open it, or the two powers are really one."""
    forged = {
        "X-Eulen-Admin-Signature": admin_signature(
            b"", method="GET", target=REVIEW, secret=ADMIN_API_SECRET
        )
    }

    assert (await api.get(REVIEW, headers=forged)).status_code == status.HTTP_401_UNAUTHORIZED


async def test_editing_a_listed_skill_withdraws_it_until_it_is_reviewed_again(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§15.4: the listed body is the reviewed body. An edit makes the listing stale, so the
    skill leaves the library until a reviewer lists the new text."""
    await _on(api, identity, subscribe, AUTHOR, Tier.ESCAPE)
    skill = await _author(api)
    await _publish_and_list(api, skill["id"])

    edited = await api.patch(
        f"/v1/skills/{skill['id']}",
        json={"body": "Something else entirely."},
        headers=bearer(AUTHOR),
    )
    assert edited.status_code == status.HTTP_200_OK

    library = await api.get("/v1/skills/community", headers=bearer(AUTHOR))
    assert library.json() == []


async def test_the_owner_can_read_a_skills_body_and_a_stranger_cannot(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§15.3: a skill's body is visible to the student who owns it and to no one else."""
    await _on(api, identity, subscribe, AUTHOR, Tier.ESCAPE)
    skill = await _author(api)

    mine = await api.get(f"/v1/skills/{skill['id']}", headers=bearer(AUTHOR))
    assert mine.status_code == status.HTTP_200_OK
    assert mine.json()["body"] == "Summarise the material as a one-page revision sheet."

    await _on(api, identity, subscribe, ADOPTER, Tier.ESCAPE)
    theirs = await api.get(f"/v1/skills/{skill['id']}", headers=bearer(ADOPTER))
    assert theirs.status_code == status.HTTP_404_NOT_FOUND


async def test_deciding_an_unknown_publication_is_not_found(
    api: httpx2.AsyncClient, agent: AgentRuntime
) -> None:
    missing = f"{REVIEW}/{uuid.uuid4()}/decide"
    payload, headers = _signed("POST", missing, {"listed": False})

    response = await api.post(missing, content=payload, headers=headers)

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_a_decision_note_beyond_its_ceiling_is_refused(api: httpx2.AsyncClient) -> None:
    """The note beside a decision is one sentence of context, held to the same 1,000
    characters as a study-group report note (`agent.schemas.MAX_NOTE_CHARACTERS`) — one number
    for both, because both are the same kind of field. Body validation, so the refusal needs
    no publication to exist."""
    oversized = f"{REVIEW}/{uuid.uuid4()}/decide"
    payload, headers = _signed("POST", oversized, {"listed": True, "note": "x" * 1_001})

    refused = await api.post(oversized, content=payload, headers=headers)

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_a_rejected_skill_never_reaches_the_library(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _on(api, identity, subscribe, AUTHOR, Tier.ESCAPE)
    skill = await _author(api)
    publication = (
        await api.post(f"/v1/skills/{skill['id']}/publish", headers=bearer(AUTHOR))
    ).json()["publication_id"]
    payload, headers = _signed(
        "POST", f"{REVIEW}/{publication}/decide", {"listed": False, "note": "not appropriate"}
    )

    decided = await api.post(f"{REVIEW}/{publication}/decide", content=payload, headers=headers)
    library = await api.get("/v1/skills/community", headers=bearer(AUTHOR))
    adopt = await api.post(f"/v1/skills/{skill['id']}/adopt", headers=bearer(AUTHOR))

    assert decided.json() == {"status": "rejected"}
    assert library.json() == []
    assert adopt.status_code == status.HTTP_404_NOT_FOUND


async def test_adoption_copies_the_body_so_the_authors_later_edits_never_reach_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§15.4: the copy, not a reference."""
    await _on(api, identity, subscribe, AUTHOR, Tier.ESCAPE)
    skill = await _author(api)
    await _publish_and_list(api, skill["id"])
    await _on(api, identity, subscribe, ADOPTER, Tier.ESCAPE)

    library = await api.get("/v1/skills/community", headers=bearer(ADOPTER))
    assert [entry["id"] for entry in library.json()] == [skill["id"]]
    assert library.json()[0]["owned_by_me"] is False

    adopted = await api.post(f"/v1/skills/{skill['id']}/adopt", headers=bearer(ADOPTER))
    assert adopted.status_code == status.HTTP_200_OK
    copy_id = uuid.UUID(adopted.json()["id"])
    assert adopted.json()["owned_by_me"] is True

    await api.patch(
        f"/v1/skills/{skill['id']}",
        json={"body": "Something else entirely."},
        headers=bearer(AUTHOR),
    )
    async with agent.database.session() as session:
        copy = await session.get(Skill, copy_id)
        assert copy is not None
        assert copy.body == "Summarise the material as a one-page revision sheet."
        assert copy.adopted_from_skill_id == uuid.UUID(skill["id"])


@pytest.mark.parametrize("tier", [Tier.IDLE, Tier.MACH])
async def test_adoption_is_escape_only(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    tier: Tier,
) -> None:
    """(founder, 2026-09-24) An adopted copy is user-created, and user-created skills are
    dormant below Escape (§15.5) — so adopting on a lower tier would hand a student a skill
    that is unusable on arrival. It is refused with the entitlement error instead."""
    await _on(api, identity, subscribe, AUTHOR, Tier.ESCAPE)
    skill = await _author(api)
    await _publish_and_list(api, skill["id"])
    await _on(api, identity, subscribe, ADOPTER, tier)

    response = await api.post(f"/v1/skills/{skill['id']}/adopt", headers=bearer(ADOPTER))

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["error"]["code"] == "not_entitled"


async def test_adopting_a_skill_that_does_not_exist_is_not_found(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _on(api, identity, subscribe, ADOPTER, Tier.ESCAPE)

    response = await api.post(f"/v1/skills/{uuid.uuid4()}/adopt", headers=bearer(ADOPTER))

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_the_library_is_newest_first_and_cursor_paginated(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _on(api, identity, subscribe, AUTHOR, Tier.ESCAPE)
    older = await _author(api, "Older")
    newer = await _author(api, "Newer")
    for skill in (older, newer):
        await _publish_and_list(api, skill["id"])
    async with agent.database.session() as session:
        row = await session.get(Skill, uuid.UUID(older["id"]))
        assert row is not None
        row.created_at = datetime.now(UTC) - timedelta(days=1)

    first = await api.get("/v1/skills/community", params={"limit": 1}, headers=bearer(AUTHOR))
    assert [entry["name"] for entry in first.json()] == ["Newer"]

    cursor = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    second = await api.get(
        "/v1/skills/community", params={"before": cursor, "limit": 500}, headers=bearer(AUTHOR)
    )
    assert [entry["name"] for entry in second.json()] == ["Older"]


@pytest.mark.parametrize("limit", [0, -1])
async def test_a_non_positive_page_size_is_refused_rather_than_a_500(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    limit: int,
) -> None:
    """The regression: the value went straight into `LIMIT`, and Postgres rejects a
    negative one — an unvalidated query parameter was a `500`."""
    await _on(api, identity, subscribe, AUTHOR, Tier.ESCAPE)

    response = await api.get(
        "/v1/skills/community", params={"limit": limit}, headers=bearer(AUTHOR)
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# --------------------------------------------------------------------------- deletion ---


async def test_a_skill_others_depend_on_can_still_be_deleted(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The regression: published, adopted and attached to a task, the delete failed on the
    foreign keys each of those holds — a skill anyone used could never be removed.

    Each dependent is let go the way §15 relates it to the original: the adopted copy keeps
    everything (§15.4), the publication goes with its skill, and the task runs on its own
    instruction."""
    await _on(api, identity, subscribe, AUTHOR, Tier.ESCAPE)
    skill = await _author(api)
    skill_id = uuid.UUID(skill["id"])
    await _publish_and_list(api, skill["id"])
    thread_id = await open_thread(api, AUTHOR)
    task = await api.post(
        "/v1/tasks",
        json={
            "thread_id": str(thread_id),
            "kind": TaskKind.DEADLINE_PREP.value,
            "instruction": "My statistics final",
            "schedule_kind": ScheduleKind.DEADLINE.value,
            "timezone": "Asia/Amman",
            "deadline_at": (datetime.now(UTC) + timedelta(days=10)).isoformat(),
            "skill_id": skill["id"],
        },
        headers=bearer(AUTHOR),
    )
    assert task.status_code == status.HTTP_200_OK, task.text
    await _on(api, identity, subscribe, ADOPTER, Tier.ESCAPE)
    copy_id = uuid.UUID(
        (await api.post(f"/v1/skills/{skill['id']}/adopt", headers=bearer(ADOPTER))).json()["id"]
    )

    deleted = await api.delete(f"/v1/skills/{skill['id']}", headers=bearer(AUTHOR))

    assert deleted.status_code == status.HTTP_204_NO_CONTENT
    async with agent.database.session() as session:
        assert await session.get(Skill, skill_id) is None
        copy = await session.get(Skill, copy_id)
        assert copy is not None
        assert copy.adopted_from_skill_id is None
        assert copy.body == "Summarise the material as a one-page revision sheet."
        publications = await session.execute(
            select(SkillPublication).where(SkillPublication.skill_id == skill_id)
        )
        assert publications.scalars().all() == []
        standing = await session.get(ScheduledTask, uuid.UUID(task.json()["id"]))
        assert standing is not None
        assert standing.skill_id is None
    assert (await api.get("/v1/skills/community", headers=bearer(ADOPTER))).json() == []


# --------------------------------------------------------------------------- dormancy ---


async def test_a_downgraded_students_skills_go_dormant_and_return_intact(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§15.5 [DECIDED]: dormant, not deleted — invisible in the catalog on the lower tier,
    and back exactly as it was on re-upgrade. Computed at the point of use (§32.58), so the
    row never changes: nothing about it was written on the way down or on the way up."""
    user_id = await _on(api, identity, subscribe, AUTHOR, Tier.ESCAPE)
    skill = await _author(api)
    async with agent.database.session() as session:
        session.add(
            Skill(
                owner_user_id=user_id,
                provenance=SkillProvenance.AGENT_CREATED,
                name="Suggested",
                description="Eulen noticed a pattern.",
                body="Always end with three practice questions.",
                status=SkillStatus.ACTIVE,
            )
        )
    assert await _catalog(api, AUTHOR) == ["Exam Cram", "Suggested"]

    await subscribe(user_id, Tier.MACH)
    assert await _catalog(api, AUTHOR) == ["Suggested"]

    await subscribe(user_id, Tier.ESCAPE, status=SubscriptionStatus.PAUSED)
    assert await _catalog(api, AUTHOR) == []

    await subscribe(user_id, Tier.ESCAPE)
    assert await _catalog(api, AUTHOR) == ["Exam Cram", "Suggested"]
    async with agent.database.session() as session:
        row = await session.get(Skill, uuid.UUID(skill["id"]))
        assert row is not None
        assert row.status is SkillStatus.ACTIVE


async def test_a_dormant_skill_cannot_be_invoked_in_a_turn(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Un-invokable, not merely hidden (§15.5): an explicit invocation of a dormant skill is
    refused before the turn is taken, exactly as one of another student's is (§21.2)."""
    user_id = await _on(api, identity, subscribe, AUTHOR, Tier.ESCAPE)
    skill = await _author(api)
    thread_id = await open_thread(api, AUTHOR)
    await subscribe(user_id, Tier.MACH)

    response = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "Help me revise", "skill_id": skill["id"]},
        headers=bearer(AUTHOR),
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_switching_a_listed_skill_off_withdraws_its_listing(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§15.5 (founder, 2026-10-13): "off" means off everywhere. The on/off switch withdraws a
    listing exactly as an edit does, so a skill its author has closed is not offered in the
    community library — and switching it back on leaves it pending, so a reviewer lists the
    text again before anyone is offered it."""
    await _on(api, identity, subscribe, AUTHOR, Tier.ESCAPE)
    skill = await _author(api)
    publication_id = await _publish_and_list(api, skill["id"])

    switched_off = await api.patch(
        f"/v1/skills/{skill['id']}",
        json={"status": SkillStatus.DORMANT.value},
        headers=bearer(AUTHOR),
    )
    assert switched_off.status_code == status.HTTP_200_OK
    assert switched_off.json()["status"] == SkillStatus.DORMANT.value
    assert (await api.get("/v1/skills/community", headers=bearer(AUTHOR))).json() == []

    async with agent.database.session() as session:
        publication = await session.get(SkillPublication, uuid.UUID(publication_id))
        assert publication is not None
        assert publication.status is SkillPublicationStatus.PENDING

    switched_on = await api.patch(
        f"/v1/skills/{skill['id']}",
        json={"status": SkillStatus.ACTIVE.value},
        headers=bearer(AUTHOR),
    )
    assert switched_on.json()["status"] == SkillStatus.ACTIVE.value
    # Still withdrawn: it is reviewed again before it is offered to anyone.
    assert (await api.get("/v1/skills/community", headers=bearer(AUTHOR))).json() == []


async def test_the_review_surface_returns_the_skill_under_review_in_full(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§15.4: a reviewer decides on content, so the review surface returns it — an id-only
    listing made a real review a direct database read."""
    await _on(api, identity, subscribe, AUTHOR, Tier.ESCAPE)
    skill = await _author(api)
    published = await api.post(f"/v1/skills/{skill['id']}/publish", headers=bearer(AUTHOR))
    publication_id = published.json()["publication_id"]

    _, headers = _signed("GET", f"{REVIEW}/{publication_id}")
    detail = await api.get(f"{REVIEW}/{publication_id}", headers=headers)

    assert detail.status_code == status.HTTP_200_OK
    assert detail.json()["name"] == "Exam Cram"
    assert detail.json()["body"] == "Summarise the material as a one-page revision sheet."
    assert detail.json()["status"] == SkillPublicationStatus.PENDING.value
