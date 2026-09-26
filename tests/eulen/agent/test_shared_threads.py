"""§16.5's shared thread, end to end: sharing, reading, posting, moderating (§32.55).

**The real application answers every request.** Turns go through `chat/router.py` and the
real `TurnRunner` with a provider answered in-process (`tests/eulen/chat/conftest.py`), and
Deep Research through its real route and worker job (`tests/eulen/agent/conftest.py`), so
what is proved is the wiring a student's request actually takes.

The assertions are §16.5's table and the decisions around it:

- **Invite-only, owner/contributor/reader.** Every member reads; a contributor or the owner
  posts; a reader is told their role rather than their plan.
- **No pooling.** A participant's turn is metered against their own window and authored by
  them, in someone else's thread.
- **The acting participant's entitlements govern, live** (§32.58). A member who drops to
  Idle is suspended and restored on re-upgrade with nothing stored or lost.
- **Report → owner removal.** A report is the owner's to read and resolve; removing the
  reported member closes it, and takes that member's shared threads out of the group.
- **Nothing private reaches the group** (founder decision, 2026-09-26): a turn or a Deep
  Research run in a shared thread injects no memory and does not read the student's own
  uploads unless they explicitly scope to one.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.agent import jobs as agent_jobs
from eulen.agent.models import DeepResearchRun, DeepResearchStatus, GroupRole
from eulen.agent.runtime import AgentRuntime
from eulen.chat import jobs as chat_jobs
from eulen.chat.models import Generation, Message, MessageRole, Thread
from eulen.chat.runtime import ChatRuntime
from eulen.knowledge import corpus
from eulen.knowledge.models import (
    CapabilityState,
    DocumentKind,
    NotCheckedReason,
    RetrievalEvent,
)
from eulen.knowledge.routing import RoutingDecision
from eulen.knowledge.sources import SourceKind
from eulen.memory.lifecycle import MemoryAction
from eulen.memory.models import MemoryCategory, MemoryStatus, UserMemory
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import Provider, RecordingQueue, answer, signed_in_fresh, tool_call
from tests.eulen.agent.conftest import install as install_agent
from tests.eulen.chat.conftest import install as install_chat
from tests.eulen.inference.conftest import (
    chunk_payload,
    completion_payload,
    stream_response,
    usage_payload,
)

Subscribe = Callable[..., Awaitable[Subscription]]

OWNER = "circle-owner"
MEMBER = "circle-member"
READER = "circle-reader"
STRANGER = "circle-stranger"

PASSAGE = (
    "Mitosis is the process by which a eukaryotic cell separates the chromosomes in its "
    "nucleus into two identical sets in two nuclei."
)
PRIVATE_NOTE = "Private revision note on mitosis chromosomes nucleus separation for Lina only."
PRIVATE_FACT = "Preparing privately for the organic chemistry resit exam"


# ---------------------------------------------------------------------- the provider ---


def provider_for(
    *,
    non_streamed: str = "an auxiliary answer",
    routing: RoutingDecision | None = None,
    bodies: list[dict[str, Any]] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """A provider that streams a turn's answer and answers every non-streamed call.

    A structured call (the router's) gets `routing`, where one is given; any other
    non-streamed call — the memory judge, the titler — gets `non_streamed`. Every request
    body is kept in `bodies`, so a test can say what the model was, and was not, shown.
    """

    def respond(request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = json.loads(request.content)
        if bodies is not None:
            bodies.append(body)
        if not body.get("stream"):
            if routing is not None and body.get("response_format") is not None:
                return httpx.Response(
                    200, json=completion_payload(content=routing.model_dump_json())
                )
            return httpx.Response(200, json=completion_payload(content=non_streamed))
        return stream_response(
            [
                chunk_payload(delta={"content": "An answer for the group."}),
                chunk_payload(delta={}, finish_reason="stop"),
                chunk_payload(usage=usage_payload(prompt_tokens=120, completion_tokens=9)),
            ]
        )

    return respond


@pytest.fixture
def chatting(api_app: FastAPI, agent: AgentRuntime) -> ChatRuntime:
    """Both runtimes answered in-process: turns through the chat one, groups and Deep
    Research through the agent one."""
    return install_chat(api_app, provider_for())


# ------------------------------------------------------------------------ the circle ---


@dataclass(frozen=True, slots=True)
class Circle:
    """A group with one of each role: its Escape owner, a Mach contributor, a Mach reader."""

    group_id: str
    owner_id: uuid.UUID
    member_id: uuid.UUID
    reader_id: uuid.UUID


async def _on(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    token: str,
    tier: Tier,
) -> uuid.UUID:
    user_id = await signed_in_fresh(api, identity, token)
    if tier is not Tier.IDLE:
        await subscribe(user_id, tier)
    return user_id


async def _join(api: httpx2.AsyncClient, group_id: str, token: str, role: GroupRole) -> None:
    invite = await api.post(
        f"/v1/study-groups/{group_id}/invites", json={"role": role.value}, headers=bearer(OWNER)
    )
    assert invite.status_code == status.HTTP_200_OK, invite.text
    joined = await api.post(
        "/v1/study-groups/join", json={"token": invite.json()["token"]}, headers=bearer(token)
    )
    assert joined.status_code == status.HTTP_200_OK, joined.text


async def _circle(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    *,
    member_tier: Tier = Tier.MACH,
) -> Circle:
    owner_id = await _on(api, identity, subscribe, OWNER, Tier.ESCAPE)
    created = await api.post(
        "/v1/study-groups", json={"name": "Cell biology"}, headers=bearer(OWNER)
    )
    assert created.status_code == status.HTTP_200_OK, created.text
    group_id = str(created.json()["id"])
    member_id = await _on(api, identity, subscribe, MEMBER, member_tier)
    reader_id = await _on(api, identity, subscribe, READER, Tier.MACH)
    await _join(api, group_id, MEMBER, GroupRole.CONTRIBUTOR)
    await _join(api, group_id, READER, GroupRole.READER)
    return Circle(group_id, owner_id, member_id, reader_id)


async def _thread(api: httpx2.AsyncClient, token: str) -> str:
    created = await api.post("/v1/threads", headers=bearer(token))
    assert created.status_code == status.HTTP_201_CREATED, created.text
    return str(created.json()["id"])


async def _share(
    api: httpx2.AsyncClient, group_id: str, thread_id: str, token: str
) -> httpx2.Response:
    return await api.put(f"/v1/study-groups/{group_id}/threads/{thread_id}", headers=bearer(token))


async def _shared_thread(api: httpx2.AsyncClient, circle: Circle, token: str = OWNER) -> str:
    thread_id = await _thread(api, token)
    shared = await _share(api, circle.group_id, thread_id, token)
    assert shared.status_code == status.HTTP_200_OK, shared.text
    return thread_id


async def _send(
    api: httpx2.AsyncClient, thread_id: str, token: str, content: str = "How does mitosis work?"
) -> httpx2.Response:
    return await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": content}, headers=bearer(token)
    )


async def _read(api: httpx2.AsyncClient, thread_id: str, token: str) -> httpx2.Response:
    return await api.get(f"/v1/threads/{thread_id}", headers=bearer(token))


async def _messages(api: httpx2.AsyncClient, thread_id: str, token: str) -> list[dict[str, Any]]:
    read = await _read(api, thread_id, token)
    assert read.status_code == status.HTTP_200_OK, read.text
    messages: list[dict[str, Any]] = read.json()["messages"]
    return messages


def _code(response: httpx2.Response) -> str:
    code: str = response.json()["error"]["code"]
    return code


async def _remaining(api: httpx2.AsyncClient, token: str) -> Decimal:
    usage = (await api.get("/v1/usage", headers=bearer(token))).json()
    return Decimal(str(usage["general"]["remaining_5h"]))


# --------------------------------------------------------------- sharing and reading ---


async def test_a_shared_thread_is_read_by_every_member_and_by_nobody_else(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """Sharing publishes what is already in the thread to the whole group, readers
    included; to anyone outside it the thread does not exist (§21.2)."""
    circle = await _circle(api, identity, subscribe)
    await _on(api, identity, subscribe, STRANGER, Tier.ESCAPE)
    thread_id = await _thread(api, OWNER)
    assert (await _send(api, thread_id, OWNER)).status_code == status.HTTP_200_OK

    shared = await _share(api, circle.group_id, thread_id, OWNER)

    assert shared.status_code == status.HTTP_200_OK
    assert shared.json()["study_group_id"] == circle.group_id
    assert shared.json()["creator_user_id"] == str(circle.owner_id)
    for token in (MEMBER, READER):
        messages = await _messages(api, thread_id, token)
        assert [message["author_user_id"] for message in messages] == [str(circle.owner_id)] * 2
    assert (await _read(api, thread_id, STRANGER)).status_code == status.HTTP_404_NOT_FOUND
    listed = await api.get(f"/v1/study-groups/{circle.group_id}/threads", headers=bearer(READER))
    assert [thread["id"] for thread in listed.json()["threads"]] == [thread_id]
    assert listed.json()["next_cursor"] is None


async def test_a_contributors_turn_is_theirs_and_draws_on_their_own_window(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """§16.5's no-pooling rule: the member's turn in the owner's thread is authored by the
    member, charged to the member, and leaves the owner's window exactly where it was."""
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    owner_before = await _remaining(api, OWNER)
    member_before = await _remaining(api, MEMBER)

    sent = await _send(api, thread_id, MEMBER)

    assert sent.status_code == status.HTTP_200_OK, sent.text
    assert "event: done" in sent.text
    messages = await _messages(api, thread_id, OWNER)
    assert [(message["role"], message["author_user_id"]) for message in messages] == [
        (MessageRole.USER.value, str(circle.member_id)),
        (MessageRole.ASSISTANT.value, str(circle.member_id)),
    ]
    assert await _remaining(api, OWNER) == owner_before
    assert await _remaining(api, MEMBER) < member_before
    async with chatting.database.session() as session:
        payers = (await session.execute(select(Generation.user_id))).scalars().all()
    assert payers == [circle.member_id]


async def test_turns_from_different_members_extend_one_conversation(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """Each new turn attaches at the tip as it stands when the turn is written, so the
    group reads one line of conversation, whoever spoke."""
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)

    for token in (OWNER, MEMBER, OWNER):
        assert (await _send(api, thread_id, token)).status_code == status.HTTP_200_OK

    messages = await _messages(api, thread_id, READER)
    owner, member = str(circle.owner_id), str(circle.member_id)
    assert [message["author_user_id"] for message in messages] == [
        owner,
        owner,
        member,
        member,
        owner,
        owner,
    ]
    assert all(message["branch_total"] == 1 for message in messages)


async def test_a_reader_is_told_their_role_rather_than_their_plan(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)

    sent = await _send(api, thread_id, READER)
    research = await api.post(
        f"/v1/threads/{thread_id}/deep-research",
        json={"query": "mitosis", "confirmed": True},
        headers=bearer(READER),
    )

    assert sent.status_code == research.status_code == status.HTTP_403_FORBIDDEN
    assert _code(sent) == _code(research) == "read_only"


async def test_a_suspended_participant_is_refused_and_restored_on_return(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """§16.5: a participant who drops to Idle is suspended from the group and restored on
    re-upgrade — computed from the live plan, with nothing about them stored (§32.58)."""
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)

    await subscribe(circle.member_id, Tier.MACH, SubscriptionStatus.PAUSED)
    read = await _read(api, thread_id, MEMBER)
    sent = await _send(api, thread_id, MEMBER)
    assert read.status_code == sent.status_code == status.HTTP_403_FORBIDDEN
    assert _code(read) == _code(sent) == "not_entitled"

    await subscribe(circle.member_id, Tier.MACH)
    assert (await _read(api, thread_id, MEMBER)).status_code == status.HTTP_200_OK
    assert (await _send(api, thread_id, MEMBER)).status_code == status.HTTP_200_OK


async def test_a_suspended_creator_reads_their_thread_but_posts_to_the_group_on_return(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)

    await subscribe(circle.owner_id, Tier.ESCAPE, SubscriptionStatus.PAUSED)

    assert (await _read(api, thread_id, OWNER)).status_code == status.HTTP_200_OK
    sent = await _send(api, thread_id, OWNER)
    assert sent.status_code == status.HTTP_403_FORBIDDEN
    assert _code(sent) == "not_entitled"


# ------------------------------------------------------------------ one's own words ---


async def test_only_a_messages_author_edits_or_re_asks_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """Edit and regenerate both send a student's words again as a new turn; anyone else
    doing it would put words in their mouth — even the thread's own creator."""
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    assert (await _send(api, thread_id, MEMBER, "What is a spindle?")).status_code == 200
    [asked, _] = await _messages(api, thread_id, OWNER)

    edited_by_owner = await api.patch(
        f"/v1/messages/{asked['id']}", json={"content": "Rewritten"}, headers=bearer(OWNER)
    )
    regenerated_by_owner = await api.post(
        f"/v1/messages/{asked['id']}/regenerate", headers=bearer(OWNER)
    )
    edited_by_author = await api.patch(
        f"/v1/messages/{asked['id']}",
        json={"content": "What is a mitotic spindle?"},
        headers=bearer(MEMBER),
    )

    assert edited_by_owner.status_code == regenerated_by_owner.status_code == 409
    assert _code(edited_by_owner) == _code(regenerated_by_owner) == "not_editable"
    assert edited_by_author.status_code == status.HTTP_200_OK, edited_by_author.text
    [rewritten, _] = await _messages(api, thread_id, READER)
    assert rewritten["content"] == "What is a mitotic spindle?"
    assert rewritten["author_user_id"] == str(circle.member_id)
    assert rewritten["branch_total"] == 2


async def test_a_message_is_hidden_by_its_author_its_threads_creator_or_the_owner(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """§16.5's moderation reaches content, not only membership: the owner may hide a
    message in any thread shared into their group. Anyone else is told it is not theirs."""
    circle = await _circle(api, identity, subscribe)
    owners = await _shared_thread(api, circle)
    members = await _shared_thread(api, circle, MEMBER)
    for thread_id, token in ((owners, MEMBER), (owners, MEMBER), (members, MEMBER)):
        assert (await _send(api, thread_id, token)).status_code == status.HTTP_200_OK
    in_owners = [message["id"] for message in await _messages(api, owners, READER)]
    [in_members, _] = [message["id"] for message in await _messages(api, members, READER)]

    by_reader = await api.delete(f"/v1/messages/{in_owners[0]}", headers=bearer(READER))
    by_author = await api.delete(f"/v1/messages/{in_owners[0]}", headers=bearer(MEMBER))
    by_creator = await api.delete(f"/v1/messages/{in_owners[2]}", headers=bearer(OWNER))
    by_group_owner = await api.delete(f"/v1/messages/{in_members}", headers=bearer(OWNER))

    assert by_reader.status_code == status.HTTP_409_CONFLICT
    assert _code(by_reader) == "not_editable"
    assert by_author.status_code == by_creator.status_code == by_group_owner.status_code == 204
    remaining = [message["id"] for message in await _messages(api, owners, READER)]
    assert in_owners[0] not in remaining and in_owners[2] not in remaining
    assert in_members not in [message["id"] for message in await _messages(api, members, OWNER)]


# ------------------------------------------------------------ sharing and unsharing ---


async def test_who_may_share_what(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """Only a thread's creator shares it, only as a contributor or the owner, only into a
    group they are in, and only into one group at a time. A repeat is the same share."""
    circle = await _circle(api, identity, subscribe)
    await _on(api, identity, subscribe, STRANGER, Tier.ESCAPE)
    owners = await _thread(api, OWNER)
    readers = await _thread(api, READER)
    strangers = await _thread(api, STRANGER)
    elsewhere = await api.post("/v1/study-groups", json={"name": "Other"}, headers=bearer(OWNER))
    other_group = elsewhere.json()["id"]

    by_reader = await _share(api, circle.group_id, readers, READER)
    by_stranger = await _share(api, circle.group_id, strangers, STRANGER)
    someone_elses = await _share(api, circle.group_id, owners, MEMBER)
    first = await _share(api, circle.group_id, owners, OWNER)
    again = await _share(api, circle.group_id, owners, OWNER)
    into_another = await _share(api, other_group, owners, OWNER)

    assert by_reader.status_code == status.HTTP_403_FORBIDDEN and _code(by_reader) == "read_only"
    assert by_stranger.status_code == someone_elses.status_code == status.HTTP_404_NOT_FOUND
    assert first.status_code == again.status_code == status.HTTP_200_OK
    assert first.json() == again.json()
    assert into_another.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert _code(into_another) == "invalid_scope"


async def test_a_thread_is_unshared_by_its_creator_or_the_owner_and_by_nobody_else(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    circle = await _circle(api, identity, subscribe)
    owners = await _shared_thread(api, circle)
    members = await _shared_thread(api, circle, MEMBER)

    by_member = await api.delete(
        f"/v1/study-groups/{circle.group_id}/threads/{owners}", headers=bearer(MEMBER)
    )
    by_owner = await api.delete(
        f"/v1/study-groups/{circle.group_id}/threads/{members}", headers=bearer(OWNER)
    )

    assert by_member.status_code == status.HTTP_403_FORBIDDEN
    assert _code(by_member) == "not_group_owner"
    assert by_owner.status_code == status.HTTP_204_NO_CONTENT
    assert (await _read(api, members, READER)).status_code == status.HTTP_404_NOT_FOUND
    mine = await _read(api, members, MEMBER)
    assert mine.status_code == status.HTTP_200_OK
    assert mine.json()["thread"]["study_group_id"] is None

    by_creator = await api.delete(
        f"/v1/study-groups/{circle.group_id}/threads/{owners}", headers=bearer(OWNER)
    )
    assert by_creator.status_code == status.HTTP_204_NO_CONTENT
    assert (await _read(api, owners, MEMBER)).status_code == status.HTTP_404_NOT_FOUND


async def test_a_removed_member_takes_their_threads_and_loses_everyone_elses(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """A creator can always post in their own thread, so a removed member whose thread
    stayed shared would keep speaking to the group. Their words in other threads stay, as
    theirs."""
    circle = await _circle(api, identity, subscribe)
    owners = await _shared_thread(api, circle)
    members = await _shared_thread(api, circle, MEMBER)
    assert (await _send(api, owners, MEMBER)).status_code == status.HTTP_200_OK

    removed = await api.delete(
        f"/v1/study-groups/{circle.group_id}/members/{circle.member_id}", headers=bearer(OWNER)
    )

    assert removed.status_code == status.HTTP_204_NO_CONTENT
    assert (await _read(api, members, READER)).status_code == status.HTTP_404_NOT_FOUND
    assert (await _read(api, members, MEMBER)).status_code == status.HTTP_200_OK
    assert (await _read(api, owners, MEMBER)).status_code == status.HTTP_404_NOT_FOUND
    kept = await _messages(api, owners, READER)
    assert {message["author_user_id"] for message in kept} == {str(circle.member_id)}


async def test_deleting_the_group_makes_every_shared_thread_private_again(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    circle = await _circle(api, identity, subscribe)
    owners = await _shared_thread(api, circle)
    members = await _shared_thread(api, circle, MEMBER)

    deleted = await api.delete(f"/v1/study-groups/{circle.group_id}", headers=bearer(OWNER))

    assert deleted.status_code == status.HTTP_204_NO_CONTENT
    assert (await _read(api, owners, MEMBER)).status_code == status.HTTP_404_NOT_FOUND
    assert (await _read(api, members, OWNER)).status_code == status.HTTP_404_NOT_FOUND
    for thread_id, creator in ((owners, OWNER), (members, MEMBER)):
        own = await _read(api, thread_id, creator)
        assert own.status_code == status.HTTP_200_OK
        assert own.json()["thread"]["study_group_id"] is None


# ------------------------------------------------------------------------- reports ---


async def _report(
    api: httpx2.AsyncClient, group_id: str, message_id: str, token: str, note: str | None = None
) -> httpx2.Response:
    return await api.post(
        f"/v1/study-groups/{group_id}/reports",
        json={"message_id": message_id, "note": note},
        headers=bearer(token),
    )


async def _open_reports(api: httpx2.AsyncClient, token: str) -> int | None:
    [group] = (await api.get("/v1/study-groups", headers=bearer(token))).json()
    count: int | None = group["open_reports"]
    return count


async def test_a_report_reaches_the_owner_and_removing_the_member_resolves_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """§16.5's report → owner removal, in full: filed once however often it is pressed,
    read by the owner alone, and closed by the remedy it asks for."""
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    assert (await _send(api, thread_id, MEMBER, "something unkind")).status_code == 200
    [unkind, _] = await _messages(api, thread_id, READER)

    filed = await _report(api, circle.group_id, unkind["id"], READER, "This is hurtful.")
    again = await _report(api, circle.group_id, unkind["id"], READER)
    own = await _report(api, circle.group_id, unkind["id"], MEMBER)

    assert filed.status_code == status.HTTP_200_OK, filed.text
    assert again.json()["id"] == filed.json()["id"]
    assert filed.json()["reported_user_id"] == str(circle.member_id)
    assert filed.json()["thread_id"] == thread_id
    assert filed.json()["note"] == "This is hurtful."
    assert own.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert await _open_reports(api, OWNER) == 1
    assert await _open_reports(api, READER) is None
    by_member = await api.get(f"/v1/study-groups/{circle.group_id}/reports", headers=bearer(MEMBER))
    assert by_member.status_code == status.HTTP_403_FORBIDDEN
    assert _code(by_member) == "not_group_owner"
    listed = await api.get(f"/v1/study-groups/{circle.group_id}/reports", headers=bearer(OWNER))
    assert [report["id"] for report in listed.json()] == [filed.json()["id"]]

    removed = await api.delete(
        f"/v1/study-groups/{circle.group_id}/members/{circle.member_id}", headers=bearer(OWNER)
    )

    assert removed.status_code == status.HTTP_204_NO_CONTENT
    [closed] = (
        await api.get(f"/v1/study-groups/{circle.group_id}/reports", headers=bearer(OWNER))
    ).json()
    assert closed["resolution"] == "member_removed"
    assert closed["resolved_at"] is not None
    assert await _open_reports(api, OWNER) == 0


async def test_the_owner_may_dismiss_a_report_and_a_second_dismissal_changes_nothing(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    assert (await _send(api, thread_id, MEMBER)).status_code == status.HTTP_200_OK
    [asked, _] = await _messages(api, thread_id, READER)
    report_id = (await _report(api, circle.group_id, asked["id"], READER)).json()["id"]
    path = f"/v1/study-groups/{circle.group_id}/reports/{report_id}/dismiss"

    by_member = await api.post(path, headers=bearer(MEMBER))
    first = await api.post(path, headers=bearer(OWNER))
    second = await api.post(path, headers=bearer(OWNER))

    assert by_member.status_code == status.HTTP_403_FORBIDDEN
    assert first.status_code == second.status_code == status.HTTP_200_OK
    assert first.json()["resolution"] == "dismissed"
    assert second.json() == first.json()
    assert await _open_reports(api, OWNER) == 0


async def test_only_a_visible_message_in_this_groups_threads_can_be_reported(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    circle = await _circle(api, identity, subscribe)
    private = await _thread(api, OWNER)
    shared = await _shared_thread(api, circle)
    assert (await _send(api, private, OWNER)).status_code == status.HTTP_200_OK
    assert (await _send(api, shared, OWNER)).status_code == status.HTTP_200_OK
    [private_message, _] = await _messages(api, private, OWNER)
    [hidden, _] = await _messages(api, shared, OWNER)
    assert (
        await api.delete(f"/v1/messages/{hidden['id']}", headers=bearer(OWNER))
    ).status_code == 204

    of_private = await _report(api, circle.group_id, private_message["id"], MEMBER)
    of_deleted = await _report(api, circle.group_id, hidden["id"], MEMBER)

    assert of_private.status_code == of_deleted.status_code == status.HTTP_404_NOT_FOUND


# --------------------------------------------------------- nothing private reaches it ---


async def _remember(chatting: ChatRuntime, user_id: uuid.UUID) -> None:
    async with chatting.database.session() as session:
        session.add(
            UserMemory(
                user_id=user_id,
                content=PRIVATE_FACT,
                category=MemoryCategory.PROFILE_FACT,
                status=MemoryStatus.ACTIVE,
            )
        )


async def _own_upload(runtime: ChatRuntime | AgentRuntime, owner: uuid.UUID) -> None:
    async with runtime.database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.USER_UPLOAD,
            title="My private notes",
            language="en",
            licence_cleared_at=datetime.now(UTC),
            owner_user_id=owner,
        )
        await corpus.add_chunk(
            session,
            document,
            body=PRIVATE_NOTE,
            order_index=0,
            english_configuration="english",
            arabic_configuration="arabic",
        )


async def test_a_turn_in_a_shared_thread_is_shown_none_of_the_students_memory(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The answer is read by the whole group, so what Eulen remembers about the student
    asking stays out of it. The same student's private thread shows it is otherwise there."""
    bodies: list[dict[str, Any]] = []
    runtime = install_chat(
        api_app, provider_for(routing=RoutingDecision(needs_retrieval=False), bodies=bodies)
    )
    circle = await _circle(api, identity, subscribe)
    await _remember(runtime, circle.member_id)
    shared = await _shared_thread(api, circle)
    private = await _thread(api, MEMBER)

    assert (await _send(api, shared, MEMBER, "organic chemistry resit")).status_code == 200
    shown_in_group = json.dumps(bodies, ensure_ascii=False)
    bodies.clear()
    assert (await _send(api, private, MEMBER, "organic chemistry resit")).status_code == 200
    shown_in_private = json.dumps(bodies, ensure_ascii=False)

    assert PRIVATE_FACT not in shown_in_group
    assert PRIVATE_FACT in shown_in_private


async def test_a_turn_in_a_shared_thread_leaves_the_students_uploads_unread(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Recorded as its own reason on the turn's retrieval record (§10.1.1) — and the same
    student's private turn reads the same upload, so the difference is the thread."""
    runtime = install_chat(
        api_app, provider_for(routing=RoutingDecision(needs_retrieval=True, detected_language="en"))
    )
    circle = await _circle(api, identity, subscribe)
    await _own_upload(runtime, circle.member_id)
    shared = await _shared_thread(api, circle)
    private = await _thread(api, MEMBER)

    for thread_id in (shared, private):
        sent = await _send(api, thread_id, MEMBER, "mitosis chromosomes nucleus separation")
        assert sent.status_code == status.HTTP_200_OK, sent.text

    async with runtime.database.session() as session:
        found = await session.execute(
            select(Message.thread_id, RetrievalEvent.state, RetrievalEvent.not_checked_reason)
            .join(Generation, Generation.id == RetrievalEvent.generation_id)
            .join(Message, Message.id == Generation.message_id)
            .where(RetrievalEvent.source == SourceKind.PERSONAL_MATERIAL.value)
        )
        personal = {str(thread_id): (state, reason) for thread_id, state, reason in found.all()}
    assert personal[shared] == (CapabilityState.NOT_CHECKED, NotCheckedReason.SHARED_THREAD)
    assert personal[private] == (CapabilityState.OK, None)


# --------------------------------------------------------------- post-turn attribution ---


async def test_a_members_fact_is_remembered_for_them_not_for_the_threads_creator(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§11.3 in a shared thread: filing one student's words in another's memory would be a
    poisoning path between students."""
    judgement = json.dumps({"action": MemoryAction.ADD.value, "content": "Studies biology"})
    runtime = install_chat(api_app, provider_for(non_streamed=judgement))
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    assert (await _send(api, thread_id, MEMBER, "I study biology")).status_code == 200
    [asked, _] = await _messages(api, thread_id, OWNER)

    outcome = await chat_jobs.extract_memory({chat_jobs.STATE_KEY: runtime}, asked["id"])

    assert outcome == MemoryAction.ADD.value
    async with runtime.database.session() as session:
        stored = (await session.execute(select(UserMemory.user_id, UserMemory.content))).all()
    assert [(row.user_id, row.content) for row in stored] == [(circle.member_id, "Studies biology")]


async def test_a_title_is_paid_for_by_the_member_whose_turn_caused_it(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`w_aux` was folded into the member's reservation, so the titling call is recorded
    against the member and that reservation — never the creator's plan with the member's
    reservation, which is what reading the thread's owner would do."""
    runtime = install_chat(api_app, provider_for(non_streamed="Mitosis basics"))
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    assert (await _send(api, thread_id, MEMBER)).status_code == status.HTTP_200_OK
    recorded: list[dict[str, Any]] = []
    original = runtime.metered.credits.record_attributed_call

    async def capture(**call: Any) -> None:
        recorded.append(call)
        await original(**call)

    monkeypatch.setattr(runtime.metered.credits, "record_attributed_call", capture)

    outcome = await chat_jobs.generate_title({chat_jobs.STATE_KEY: runtime}, thread_id)

    assert outcome == "titled"
    async with runtime.database.session() as session:
        reservation = (await session.execute(select(Generation.reservation_id))).scalar_one()
        stored = await session.get(Thread, uuid.UUID(thread_id))
        assert stored is not None and stored.title == "Mitosis basics"
    assert [(call["user_id"], call["reservation_id"]) for call in recorded] == [
        (circle.member_id, reservation)
    ]


# ------------------------------------------------------------------- Deep Research ---


@pytest.fixture
def researching(api_app: FastAPI, provider: Provider, queue: RecordingQueue) -> AgentRuntime:
    """The agent runtime with a run bounded to two batches, as `test_research_jobs` runs."""
    runtime = install_agent(api_app, provider, queue=queue)
    settings = runtime.settings.model_copy(update={"deep_research_batch_ceiling": 2})
    return install_agent(api_app, provider, queue=queue, settings=settings)


async def _book(runtime: AgentRuntime) -> None:
    async with runtime.database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="Introduction to Cell Biology",
            language="en",
            licence_cleared_at=datetime.now(UTC),
        )
        await corpus.add_chunk(
            session,
            document,
            body=PASSAGE,
            order_index=0,
            page=41,
            english_configuration="english",
            arabic_configuration="arabic",
        )


async def _research(
    api: httpx2.AsyncClient,
    runtime: AgentRuntime,
    provider: Provider,
    thread_id: str,
    token: str,
) -> DeepResearchRun:
    provider.answers.clear()
    provider.requests.clear()
    provider.say(
        "deep_research_plan",
        answer(json.dumps({"angles": ["mitosis"]})),
        tool_call("mitosis chromosomes nucleus separation"),
        answer("Enough gathered."),
    )
    provider.say("deep_research_synthesis", answer("A report for the group."))
    started = await api.post(
        f"/v1/threads/{thread_id}/deep-research",
        json={"query": "How does mitosis separate chromosomes?", "confirmed": True},
        headers=bearer(token),
    )
    assert started.status_code == status.HTTP_200_OK, started.text
    run_id = started.json()["id"]
    assert await agent_jobs.run_deep_research({agent_jobs.CONTEXT_AGENT: runtime}, run_id) == "done"
    async with runtime.database.session() as session:
        run = await session.get(DeepResearchRun, uuid.UUID(run_id))
        assert run is not None
        session.expunge(run)
        return run


async def test_a_members_deep_research_lands_in_the_shared_thread_as_theirs(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    researching: AgentRuntime,
    provider: Provider,
) -> None:
    """The run is the acting member's — gated and reserved against their plan — and its
    report is the thread's next message, after the conversation rather than a new root
    that would hide it. Its searches leave the member's own uploads unread; the same run
    in their private thread reads them, so the difference is the thread."""
    install_chat(api_app, provider_for())
    circle = await _circle(api, identity, subscribe, member_tier=Tier.ESCAPE)
    await _book(researching)
    await _own_upload(researching, circle.member_id)
    shared = await _shared_thread(api, circle)
    private = await _thread(api, MEMBER)
    assert (await _send(api, shared, OWNER)).status_code == status.HTTP_200_OK

    run = await _research(api, researching, provider, shared, MEMBER)
    shown_to_group = json.dumps(provider.bodies("deep_research_synthesis"), ensure_ascii=False)
    await _research(api, researching, provider, private, MEMBER)
    shown_privately = json.dumps(provider.bodies("deep_research_synthesis"), ensure_ascii=False)

    assert run.user_id == circle.member_id
    assert run.status is DeepResearchStatus.COMPLETED
    messages = await _messages(api, shared, READER)
    assert [(message["role"], message["author_user_id"]) for message in messages] == [
        (MessageRole.USER.value, str(circle.owner_id)),
        (MessageRole.ASSISTANT.value, str(circle.owner_id)),
        (MessageRole.ASSISTANT.value, str(circle.member_id)),
    ]
    assert messages[-1]["id"] == str(run.message_id)
    assert messages[-1]["parent_message_id"] == messages[1]["id"]
    assert PASSAGE in shown_to_group
    assert PRIVATE_NOTE not in shown_to_group
    assert PRIVATE_NOTE in shown_privately
