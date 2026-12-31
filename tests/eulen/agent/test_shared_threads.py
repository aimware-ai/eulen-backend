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

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import func, select, update

from eulen.accounts.metering import CreditLedgerEntry, LedgerLine
from eulen.accounts.models import Language, User
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.agent import jobs as agent_jobs
from eulen.agent.models import DeepResearchRun, DeepResearchStatus, GroupRole
from eulen.agent.runtime import AgentRuntime
from eulen.chat import conductor
from eulen.chat import jobs as chat_jobs
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.chat.models import (
    Generation,
    Message,
    MessageRole,
    Thread,
    TurnRequest,
    TurnRequestStatus,
)
from eulen.chat.runtime import ChatRuntime
from eulen.chat.streaming import EventKind
from eulen.inference import context as assembly
from eulen.knowledge import corpus
from eulen.knowledge.models import (
    CapabilityState,
    DocumentKind,
    NotCheckedReason,
    RetrievalEvent,
)
from eulen.knowledge.routing import RoutingDecision
from eulen.knowledge.sources import ALWAYS_CONSULTED, SourceKind, SourceOutcome, SourceRequest
from eulen.memory.lifecycle import MemoryAction
from eulen.memory.models import MemoryCategory, MemoryStatus, UserMemory
from eulen.services import skills as skill_library
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import Provider, RecordingQueue, answer, signed_in_fresh, tool_call
from tests.eulen.agent.conftest import install as install_agent
from tests.eulen.chat import windows
from tests.eulen.chat.conftest import ANSWER, answering, frames, paused, recorded
from tests.eulen.chat.conftest import install as install_chat
from tests.eulen.chat.test_turn_attachments import _file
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
) -> Callable[[httpx2.Request], httpx2.Response]:
    """A provider that streams a turn's answer and answers every non-streamed call.

    A structured call (the router's) gets `routing`, where one is given; any other
    non-streamed call — the memory judge, the titler — gets `non_streamed`. Every request
    body is kept in `bodies`, so a test can say what the model was, and was not, shown.
    """

    def respond(request: httpx2.Request) -> httpx2.Response:
        body: dict[str, Any] = json.loads(request.content)
        if bodies is not None:
            bodies.append(body)
        if not body.get("stream"):
            if routing is not None and body.get("response_format") is not None:
                return httpx2.Response(
                    200, json=completion_payload(content=routing.model_dump_json())
                )
            return httpx2.Response(200, json=completion_payload(content=non_streamed))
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
    """A group with one of each role: its Max owner, a Plus contributor, a Plus reader."""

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
    member_tier: Tier = Tier.PLUS,
) -> Circle:
    owner_id = await _on(api, identity, subscribe, OWNER, Tier.MAX)
    created = await api.post(
        "/v1/study-groups", json={"name": "Cell biology"}, headers=bearer(OWNER)
    )
    assert created.status_code == status.HTTP_200_OK, created.text
    group_id = str(created.json()["id"])
    member_id = await _on(api, identity, subscribe, MEMBER, member_tier)
    reader_id = await _on(api, identity, subscribe, READER, Tier.PLUS)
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
    await _on(api, identity, subscribe, STRANGER, Tier.MAX)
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


async def test_a_groups_threads_are_read_a_page_at_a_time_and_none_is_skipped(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """Threads opened at one instant are still a total order, so a page boundary among them loses
    none; and only a cursor this list issued is read."""
    circle = await _circle(api, identity, subscribe)
    threads = [await _shared_thread(api, circle) for _ in range(3)]
    async with chatting.database.session() as session:
        await session.execute(update(Thread).values(created_at=datetime(2026, 12, 1, tzinfo=UTC)))
    path = f"/v1/study-groups/{circle.group_id}/threads"

    async def page(**params: Any) -> httpx2.Response:
        return await api.get(path, params={"limit": 2, **params}, headers=bearer(READER))

    first = (await page()).json()
    rest = (await page(cursor=first["next_cursor"])).json()

    assert [len(read["threads"]) for read in (first, rest)] == [2, 1]
    seen = [thread["id"] for read in (first, rest) for thread in read["threads"]]
    assert sorted(seen) == sorted(threads)
    assert rest["next_cursor"] is None
    refused = await page(cursor="2026-12-01T00:00:00+00:00")
    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_every_member_may_rate_an_answer_and_reads_back_only_their_own(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """§7.10 (founder decision, 2026-12-14): a rating is per answer and per account. A reader may
    rate as well as a contributor, each reads back their own and nobody else's, and to anyone
    outside the group the answer does not exist."""
    circle = await _circle(api, identity, subscribe)
    await _on(api, identity, subscribe, STRANGER, Tier.MAX)
    thread_id = await _shared_thread(api, circle)
    assert (await _send(api, thread_id, OWNER)).status_code == status.HTTP_200_OK
    [_, answer] = await _messages(api, thread_id, OWNER)
    path = f"/v1/messages/{answer['id']}/feedback"

    owner = await api.put(path, json={"rating": "helpful"}, headers=bearer(OWNER))
    reader = await api.put(
        path,
        json={"rating": "not_helpful", "reasons": ["hard_to_follow"], "note": "Too dense."},
        headers=bearer(READER),
    )
    stranger = await api.put(path, json={"rating": "helpful"}, headers=bearer(STRANGER))

    assert owner.status_code == status.HTTP_200_OK, owner.text
    assert reader.status_code == status.HTTP_200_OK, reader.text
    assert stranger.status_code == status.HTTP_404_NOT_FOUND
    assert _code(stranger) == "not_found"
    [_, as_owner] = await _messages(api, thread_id, OWNER)
    [_, as_reader] = await _messages(api, thread_id, READER)
    [_, as_member] = await _messages(api, thread_id, MEMBER)
    assert as_owner["feedback"]["rating"] == "helpful"
    assert as_owner["feedback"]["note"] is None
    assert as_reader["feedback"]["rating"] == "not_helpful"
    assert as_reader["feedback"]["reasons"] == ["hard_to_follow"]
    assert as_reader["feedback"]["note"] == "Too dense."
    assert as_member["feedback"] is None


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


async def test_every_cost_of_a_shared_turn_lands_on_the_participant_who_asked(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """A4's ratified rule, proved on the ledger rather than on a balance: the hold, the
    charge and every line the turn's calls priced — the answer and the title it caused —
    belong to the one who asked. Nothing is booked to the thread's creator, the group's
    owner or a reader, in either ledger table."""
    runtime = install_chat(api_app, provider_for(non_streamed="Mitosis basics"))
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)

    assert (await _send(api, thread_id, MEMBER)).status_code == status.HTTP_200_OK
    [_, answer] = await _messages(api, thread_id, MEMBER)
    outcome = await chat_jobs.generate_title({chat_jobs.STATE_KEY: runtime}, answer["id"])

    assert outcome == "titled"
    async with runtime.database.session() as session:
        entries = (await session.execute(select(CreditLedgerEntry.user_id))).scalars().all()
        lines = (await session.execute(select(LedgerLine.user_id))).scalars().all()
    assert entries and set(entries) == {circle.member_id}
    assert lines and set(lines) == {circle.member_id}


async def _spend_window(chatting: ChatRuntime, user_id: uuid.UUID) -> None:
    """Leave a student's 5-hour window in deficit: nothing of theirs starts until the refill
    has covered it (§18.5)."""
    await windows.overdraw(chatting.database, chatting.metered.credits, user_id)


async def test_a_members_exhausted_window_blocks_them_alone(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """No pooling means no cross-subsidy in either direction. A member whose window is spent
    is refused by their own window — a typed block naming it — and the owner's turn in the
    same thread is unaffected; the refusal drew nothing from the owner or the group.

    The member has turned auto-resume off, so the block is a refusal; with it on, their message
    waits for their own window instead (`test_a_members_spent_window_holds_back_their_message_
    alone`)."""
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    turned = await api.patch(
        "/v1/me/preferences", json={"auto_resume": False}, headers=bearer(MEMBER)
    )
    assert turned.status_code == status.HTTP_200_OK, turned.text
    owner_before = await _remaining(api, OWNER)
    await _spend_window(chatting, circle.member_id)

    blocked = await _send(api, thread_id, MEMBER)
    owner_turn = await _send(api, thread_id, OWNER)

    assert blocked.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert _code(blocked) == "window_exhausted"
    assert Decimal(blocked.json()["error"]["details"]["remaining_5h"]) < Decimal(1)
    assert owner_turn.status_code == status.HTTP_200_OK
    assert await _remaining(api, OWNER) < owner_before
    messages = await _messages(api, thread_id, READER)
    assert {message["author_user_id"] for message in messages} == {str(circle.owner_id)}


async def test_a_members_spent_window_holds_back_their_message_alone(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """Auto-resume, on by default: a member's message sent while their own window has nothing
    left waits for that window, and the owner's turn sent after it is answered ahead of it — one
    student's window never stalls a group's thread, and never draws on anyone else's."""
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    await _spend_window(chatting, circle.member_id)

    waiting = asyncio.create_task(_send(api, thread_id, MEMBER))

    async def parked() -> TurnRequest | None:
        async with chatting.database.session() as session:
            found = (
                await session.execute(
                    select(TurnRequest).where(
                        TurnRequest.author_user_id == circle.member_id,
                        TurnRequest.resume_at.is_not(None),
                    )
                )
            ).scalar_one_or_none()
            if found is not None:
                session.expunge(found)
            return found

    for _ in range(500):
        request = await parked()
        if request is not None:
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("the member's message never waited for their window")
    owner_turn = await _send(api, thread_id, OWNER)

    assert request.status is TurnRequestStatus.PENDING
    assert owner_turn.status_code == status.HTTP_200_OK
    messages = await _messages(api, thread_id, READER)
    assert {message["author_user_id"] for message in messages} == {str(circle.owner_id)}
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)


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

    await subscribe(circle.member_id, Tier.PLUS, SubscriptionStatus.PAUSED)
    read = await _read(api, thread_id, MEMBER)
    sent = await _send(api, thread_id, MEMBER)
    assert read.status_code == sent.status_code == status.HTTP_403_FORBIDDEN
    assert _code(read) == _code(sent) == "not_entitled"

    await subscribe(circle.member_id, Tier.PLUS)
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

    await subscribe(circle.owner_id, Tier.MAX, SubscriptionStatus.PAUSED)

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


async def test_an_exchange_is_deleted_and_restored_by_its_author_its_creator_or_the_owner(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """§7.4's exchange delete and its undo, under §16.5's moderation: the question's author, the
    thread's creator and the group's owner may each delete a question with its answer and
    restore it; any other member is told it is not theirs, and an outsider that it does not
    exist. Every participant sees the exchange leave and come back."""
    circle = await _circle(api, identity, subscribe)
    await _on(api, identity, subscribe, STRANGER, Tier.PLUS)
    owners = await _shared_thread(api, circle)
    members = await _shared_thread(api, circle, MEMBER)
    for thread_id, token in ((owners, MEMBER), (owners, MEMBER), (members, OWNER)):
        assert (await _send(api, thread_id, token)).status_code == status.HTTP_200_OK
    by_member = [message["id"] for message in await _messages(api, owners, READER)]
    [by_owner, owners_answer] = [message["id"] for message in await _messages(api, members, READER)]

    def ids(messages: list[dict[str, Any]]) -> list[str]:
        return [message["id"] for message in messages]

    for path in (f"/v1/messages/{by_member[0]}", f"/v1/messages/{by_member[0]}/restore"):
        method = api.delete if not path.endswith("restore") else api.post
        refused = await method(path, headers=bearer(READER))
        assert refused.status_code == status.HTTP_409_CONFLICT
        assert _code(refused) == "not_editable"
        hidden_from = await method(path, headers=bearer(STRANGER))
        assert hidden_from.status_code == status.HTTP_404_NOT_FOUND
        assert _code(hidden_from) == "not_found"

    # Its author, then the thread's creator (who is also the group's owner).
    for token, question in ((MEMBER, by_member[0]), (OWNER, by_member[2])):
        deleted = await api.delete(f"/v1/messages/{question}", headers=bearer(token))
        assert deleted.status_code == status.HTTP_204_NO_CONTENT, deleted.text
        assert question not in ids(await _messages(api, owners, READER))
        restored = await api.post(f"/v1/messages/{question}/restore", headers=bearer(token))
        assert restored.status_code == status.HTTP_204_NO_CONTENT, restored.text
        assert ids(await _messages(api, owners, READER)) == by_member

    # In the member's thread: its creator, on the owner's question; then the group's owner.
    for token in (MEMBER, OWNER):
        deleted = await api.delete(f"/v1/messages/{by_owner}", headers=bearer(token))
        assert deleted.status_code == status.HTTP_204_NO_CONTENT, deleted.text
        assert await _messages(api, members, READER) == []
        restored = await api.post(f"/v1/messages/{by_owner}/restore", headers=bearer(token))
        assert restored.status_code == status.HTTP_204_NO_CONTENT, restored.text
        assert ids(await _messages(api, members, READER)) == [by_owner, owners_answer]


async def test_reading_another_branch_is_one_readers_view_and_continuing_it_is_everyones(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """§7.3 in a group: a member reading an older branch moves nobody else's view — it is a
    read, and nothing is stored. A member who *continues* it writes the thread's newest
    message, so that branch is the present for every participant, as an edit's would be. A
    reader may read any branch and continue none (`read_only`)."""
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    assert (await _send(api, thread_id, OWNER, "What is a spindle?")).status_code == 200
    [asked, answered] = await _messages(api, thread_id, OWNER)
    edited = await api.patch(
        f"/v1/messages/{asked['id']}",
        json={"content": "What is a centrosome?"},
        headers=bearer(OWNER),
    )
    assert edited.status_code == status.HTTP_200_OK, edited.text
    [rewritten, _] = await _messages(api, thread_id, OWNER)

    older = await api.get(
        f"/v1/threads/{thread_id}",
        params={"through_message_id": rewritten["branch_previous_id"]},
        headers=bearer(READER),
    )
    assert older.status_code == status.HTTP_200_OK, older.text
    assert [message["id"] for message in older.json()["messages"]] == [asked["id"], answered["id"]]
    for token in (OWNER, MEMBER):
        assert (await _messages(api, thread_id, token))[0]["id"] == rewritten["id"]
    by_reader = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "And the spindle?", "through_message_id": answered["id"]},
        headers=bearer(READER),
    )
    assert by_reader.status_code == status.HTTP_403_FORBIDDEN
    assert _code(by_reader) == "read_only"

    continued = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "And the spindle?", "through_message_id": answered["id"]},
        headers=bearer(MEMBER),
    )

    assert continued.status_code == status.HTTP_200_OK, continued.text
    for token in (OWNER, READER):
        present = await _messages(api, thread_id, token)
        assert [message["content"] for message in present][:3] == [
            "What is a spindle?",
            answered["content"],
            "And the spindle?",
        ]
        assert present[2]["author_user_id"] == str(circle.member_id)
        assert present[0]["branch_next_id"] == rewritten["id"]


async def test_every_participant_sees_what_a_file_is_and_only_its_owner_can_open_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """§16.5.1: a file a member attaches is something they brought to the group, so everyone
    who reads the message sees its name, type and state — and the file stays theirs. Opening it
    is the owner's alone (`not_found` to anyone else, §21.2), and why it failed, which can be
    about the owner's account, is shown to the owner alone."""
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    failed = await _file(
        chatting.database, circle.member_id, IngestStatus.FAILED, filename="notes.pdf"
    )
    async with chatting.database.session() as session:
        stored = await session.get(Attachment, failed)
        assert stored is not None
        stored.error_reason = "insufficient_credits"

    sent = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "Here are my notes", "attachment_ids": [str(failed)]},
        headers=bearer(MEMBER),
    )
    assert sent.status_code == status.HTTP_200_OK, sent.text

    [own, _] = await _messages(api, thread_id, MEMBER)
    for token in (OWNER, READER):
        [theirs, _] = await _messages(api, thread_id, token)
        assert theirs["attachments"] == [{**own["attachments"][0], "error_reason": None}]
        opened = await api.get(f"/v1/attachments/{failed}", headers=bearer(token))
        assert opened.status_code == status.HTTP_404_NOT_FOUND
    assert own["attachments"][0]["filename"] == "notes.pdf"
    assert own["attachments"][0]["ingest_status"] == "failed"
    assert own["attachments"][0]["error_reason"] == "insufficient_credits"
    assert (await api.get(f"/v1/attachments/{failed}", headers=bearer(MEMBER))).status_code == 200

    # Their departure copy still shows the file on the message that carried it.
    removed = await api.delete(
        f"/v1/study-groups/{circle.group_id}/members/{circle.member_id}", headers=bearer(OWNER)
    )
    assert removed.status_code == status.HTTP_204_NO_CONTENT, removed.text
    listed = (await api.get("/v1/threads", headers=bearer(MEMBER))).json()["threads"]
    [copy] = [thread for thread in listed if thread["snapshot_of_thread_id"] == thread_id]
    [kept, _] = await _messages(api, copy["id"], MEMBER)
    assert kept["attachments"] == own["attachments"]


async def test_a_members_message_moves_the_shared_thread_up_its_creators_list(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """A shared thread is one conversation (§16.5.1): whoever speaks in it, it was just active,
    so it rises in the list it appears in — its creator's. A member's own list is the threads
    *they* opened, and is not changed by speaking in someone else's."""
    circle = await _circle(api, identity, subscribe)
    shared = await _shared_thread(api, circle)
    later = await _thread(api, OWNER)
    members_own = await _thread(api, MEMBER)

    sent = await _send(api, shared, MEMBER)
    assert sent.status_code == status.HTTP_200_OK, sent.text

    owners = (await api.get("/v1/threads", headers=bearer(OWNER))).json()["threads"]
    members = (await api.get("/v1/threads", headers=bearer(MEMBER))).json()["threads"]
    assert [thread["id"] for thread in owners] == [shared, later]
    assert [thread["id"] for thread in members] == [members_own]


async def test_only_a_shared_threads_creator_restores_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """Archiving and its undo are the creator's (§16.5): to a member, the restore route answers
    as for a thread that does not exist."""
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    assert (await api.delete(f"/v1/threads/{thread_id}", headers=bearer(OWNER))).status_code == 204

    by_member = await api.post(f"/v1/threads/{thread_id}/restore", headers=bearer(MEMBER))
    by_creator = await api.post(f"/v1/threads/{thread_id}/restore", headers=bearer(OWNER))

    assert by_member.status_code == status.HTTP_404_NOT_FOUND
    assert by_creator.status_code == status.HTTP_200_OK, by_creator.text
    assert by_creator.json()["archived_at"] is None
    assert by_creator.json()["study_group_id"] == circle.group_id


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
    await _on(api, identity, subscribe, STRANGER, Tier.MAX)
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


async def test_a_report_shows_the_owner_the_words_they_are_asked_to_judge(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """The owner judges a report where they read it: the message's words as written and the
    thread it is in — and the reporter's own answer carries the same. Hidden afterwards
    (§7.4), the words are gone from the report as they are from the thread; the thread is
    still the owner's to read, so its title stays."""
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    assert (await _send(api, thread_id, MEMBER, "something unkind")).status_code == 200
    renamed = await api.patch(
        f"/v1/threads/{thread_id}", json={"title": "Mitosis revision"}, headers=bearer(OWNER)
    )
    assert renamed.status_code == status.HTTP_200_OK, renamed.text
    [unkind, _] = await _messages(api, thread_id, READER)

    filed = await _report(api, circle.group_id, unkind["id"], READER, "This is hurtful.")
    [listed] = (
        await api.get(f"/v1/study-groups/{circle.group_id}/reports", headers=bearer(OWNER))
    ).json()

    for seen in (filed.json(), listed):
        assert seen["message_text"] == unkind["content"] == "something unkind"
        assert seen["thread_title"] == "Mitosis revision"

    hidden = await api.delete(f"/v1/messages/{unkind['id']}", headers=bearer(MEMBER))
    assert hidden.status_code == status.HTTP_204_NO_CONTENT
    [after] = (
        await api.get(f"/v1/study-groups/{circle.group_id}/reports", headers=bearer(OWNER))
    ).json()
    dismissed = await api.post(
        f"/v1/study-groups/{circle.group_id}/reports/{after['id']}/dismiss", headers=bearer(OWNER)
    )

    for seen in (after, dismissed.json()):
        assert seen["message_text"] is None
        assert seen["thread_title"] == "Mitosis revision"
        assert seen["message_id"] == unkind["id"] and seen["thread_id"] == thread_id


async def test_a_report_shows_the_owner_nothing_the_thread_read_would_not(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    chatting: ChatRuntime,
) -> None:
    """A report is no side door into a thread. Suspended, the owner still moderates (§16.5),
    and is shown the words of a member's shared thread exactly when the thread read would show
    them; once its creator unshares it, the owner can read neither its words nor its title,
    and the report says only where the message was."""
    circle = await _circle(api, identity, subscribe)
    members = await _shared_thread(api, circle, MEMBER)
    assert (await _send(api, members, MEMBER, "something unkind")).status_code == 200
    [unkind, _] = await _messages(api, members, READER)
    filed = await _report(api, circle.group_id, unkind["id"], READER)
    assert filed.json()["message_text"] == "something unkind"
    reports = f"/v1/study-groups/{circle.group_id}/reports"

    await subscribe(circle.owner_id, Tier.MAX, SubscriptionStatus.PAUSED)
    [suspended] = (await api.get(reports, headers=bearer(OWNER))).json()
    assert _code(await _read(api, members, OWNER)) == "not_entitled"
    await subscribe(circle.owner_id, Tier.MAX)
    [restored] = (await api.get(reports, headers=bearer(OWNER))).json()
    unshared = await api.delete(
        f"/v1/study-groups/{circle.group_id}/threads/{members}", headers=bearer(MEMBER)
    )
    assert unshared.status_code == status.HTTP_204_NO_CONTENT
    [gone] = (await api.get(reports, headers=bearer(OWNER))).json()

    assert (suspended["message_text"], suspended["thread_title"]) == (None, None)
    assert restored["message_text"] == "something unkind"
    assert (await _read(api, members, OWNER)).status_code == status.HTTP_404_NOT_FOUND
    assert (gone["message_text"], gone["thread_title"]) == (None, None)
    assert (gone["message_id"], gone["thread_id"]) == (unkind["id"], members)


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


async def test_a_skill_attached_in_a_shared_thread_shapes_the_answer_the_group_reads(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Eulen's skills are everyone's (§32.112): there are no private skills to keep out of a group,
    so a skill a participant attaches applies in a shared thread exactly as in a private one — its
    instruction reaches the answer's own call, and the answer every participant reads records it
    (§15.6)."""
    bodies: list[dict[str, Any]] = []
    install_chat(
        api_app, provider_for(routing=RoutingDecision(needs_retrieval=False), bodies=bodies)
    )
    circle = await _circle(api, identity, subscribe)
    shared = await _shared_thread(api, circle)

    sent = await api.post(
        f"/v1/threads/{shared}/messages",
        json={"content": "organic chemistry resit", "skills": ["apa"]},
        headers=bearer(MEMBER),
    )

    assert sent.status_code == status.HTTP_200_OK, sent.text
    [streamed] = [body for body in bodies if body.get("stream")]
    assert streamed["messages"][-1]["content"].startswith(skill_library.get("apa").body)
    messages = await _messages(api, shared, OWNER)
    assert [message["skills"] for message in messages[-2:]] == [["apa"], ["apa"]]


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


@pytest.mark.parametrize(
    ("name", "typed", "hint", "terms", "searched"),
    [
        (
            "Sara Ahmad",
            "How does mitosis work?",
            "mitosis notes for Sara Ahmad",
            ["mitosis", "Sara Ahmad"],
            "mitosis notes for",
        ),
        (
            "سارة أحمد",
            "كيف يحدث الانقسام المتساوي؟",
            "ملخص الانقسام المتساوي لسارة أحمد",
            ["mitosis", "Sarah Ahmed"],
            "ملخص الانقسام المتساوي",
        ),
        # The mark is in another script than the message.
        (
            "Sara Ahmad",
            "ما وظيفة الغشاء في الخلية؟",
            "الخلية Sara Ahmad",
            ["mitosis", "Ahmad, Sara"],
            "الخلية",
        ),
    ],
)
async def test_no_outside_search_is_told_who_asks_in_a_shared_thread(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    typed: str,
    hint: str,
    terms: list[str],
    searched: str,
) -> None:
    """A shared thread's message reaches the model marked with who sent it. That mark is not what
    they typed: no source is asked it, and the name in it does not count as one they wrote."""
    bodies: list[dict[str, Any]] = []
    decision = RoutingDecision(needs_retrieval=True, scope_hint=hint, retrieval_terms=terms)
    runtime = install_chat(api_app, provider_for(routing=decision, bodies=bodies))
    circle = await _circle(api, identity, subscribe)
    await _name(runtime, circle.member_id, name)
    thread_id = await _shared_thread(api, circle)
    asked: dict[SourceKind, list[SourceRequest]] = {}
    outside = set(SourceKind) - ALWAYS_CONSULTED

    def answering_nothing(kind: SourceKind) -> SimpleNamespace:
        async def search(request: SourceRequest) -> SourceOutcome:
            asked.setdefault(kind, []).append(request)
            return SourceOutcome(source=kind, rung=0, state=CapabilityState.EMPTY)

        return SimpleNamespace(kind=kind, search=search, available=lambda: True)

    for each in runtime.knowledge.registry.ordered():
        if each.kind in outside:
            monkeypatch.setattr(each.source, "_source", answering_nothing(each.kind))

    sent = await _send(api, thread_id, MEMBER, typed)

    assert sent.status_code == status.HTTP_200_OK, sent.text
    assert asked.keys() == outside
    for kind, (first, *again) in asked.items():
        assert (first.query, first.hint) == (typed, searched)
        assert first.translated_terms == ("mitosis",)
        assert first.language == ("en" if typed.isascii() else "ar")
        # The second attempt is in the terms alone (§32.161), and they held the name too. A paper
        # source was asked them already where the question is in Arabic.
        assert len(again) == (typed.isascii() or kind is SourceKind.WEB_SEARCH)
        assert all((each.query.strip(" ,"), each.hint) == ("mitosis", None) for each in again)
    # The model is still told who is speaking.
    assert f"[from {name}]\n{typed}" in _shown([body for body in bodies if body.get("stream")][-1])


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
    judgement = json.dumps(
        {"operations": [{"action": MemoryAction.ADD.value, "content": "Studies biology"}]}
    )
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
    """The title is post-turn work of the member's turn, so it is charged to the member's
    reservation — never to the creator's plan, which is what reading the thread's owner
    would do (§11.3, §18.6)."""
    runtime = install_chat(api_app, provider_for(non_streamed="Mitosis basics"))
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    assert (await _send(api, thread_id, MEMBER)).status_code == status.HTTP_200_OK
    [_, answer] = await _messages(api, thread_id, MEMBER)
    outcome = await chat_jobs.generate_title({chat_jobs.STATE_KEY: runtime}, answer["id"])

    assert outcome == "titled"
    async with runtime.database.session() as session:
        reservation = (await session.execute(select(Generation.reservation_id))).scalar_one()
        stored = await session.get(Thread, uuid.UUID(thread_id))
        assert stored is not None and stored.title == "Mitosis basics"
        titles = (
            (await session.execute(select(LedgerLine).where(LedgerLine.purpose == "title")))
            .scalars()
            .all()
        )
    assert [(line.user_id, line.reservation_id) for line in titles] == [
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
    provider.say("deep_research_plan", answer(json.dumps({"angles": ["mitosis"]})))
    provider.say(
        "deep_research_round",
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
    assert (
        await agent_jobs.run_deep_research({agent_jobs.CONTEXT_AGENT: runtime}, run_id)
        == "completed"
    )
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
    circle = await _circle(api, identity, subscribe, member_tier=Tier.MAX)
    await _book(researching)
    await _own_upload(researching, circle.member_id)
    shared = await _shared_thread(api, circle)
    private = await _thread(api, MEMBER)
    assert (await _send(api, shared, OWNER)).status_code == status.HTTP_200_OK

    run = await _research(api, researching, provider, shared, MEMBER)
    shown_to_group = json.dumps(provider.bodies("deep_research_synthesis"), ensure_ascii=False)
    private_run = await _research(api, researching, provider, private, MEMBER)
    shown_privately = json.dumps(provider.bodies("deep_research_synthesis"), ensure_ascii=False)

    # The trail names exactly what the report could cite: in the shared thread the book and
    # never the member's own notes; in their private thread, their notes too. Each trail is the
    # member's alone to read.
    def read_sources(trail: httpx2.Response) -> set[str]:
        assert trail.status_code == status.HTTP_200_OK, trail.text
        return {item["title"] for item in trail.json()["items"] if item["kind"] == "source"}

    in_group = await api.get(f"/v1/deep-research/{run.id}/trail", headers=bearer(MEMBER))
    in_private = await api.get(f"/v1/deep-research/{private_run.id}/trail", headers=bearer(MEMBER))
    assert read_sources(in_group) == {"Introduction to Cell Biology"}
    assert "My private notes" in read_sources(in_private)
    for token in (OWNER, READER):
        for run_id in (run.id, private_run.id):
            read = await api.get(f"/v1/deep-research/{run_id}/trail", headers=bearer(token))
            assert read.status_code == status.HTTP_404_NOT_FOUND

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
    for token in (MEMBER, OWNER, READER):
        exported = await api.post(
            "/v1/exports",
            json={"subject_kind": "message", "subject_id": str(run.message_id), "format": "docx"},
            headers=bearer(token),
        )
        assert exported.status_code == status.HTTP_202_ACCEPTED, (token, exported.text)


async def test_a_plus_members_allowance_is_theirs_in_a_max_owners_thread(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    researching: AgentRuntime,
    provider: Provider,
) -> None:
    """The acting participant's entitlements govern, never the thread's owner's. Plus's one
    Deep Research run per rolling five days is the member's in the owner's Max thread —
    a second is refused — while the owner, on Max's full allowance, is not limited by it."""
    install_chat(api_app, provider_for())
    circle = await _circle(api, identity, subscribe)
    await _book(researching)
    shared = await _shared_thread(api, circle)

    first = await _research(api, researching, provider, shared, MEMBER)
    second = await api.post(
        f"/v1/threads/{shared}/deep-research",
        json={"query": "How does mitosis separate chromosomes?", "confirmed": True},
        headers=bearer(MEMBER),
    )
    owners = await _research(api, researching, provider, shared, OWNER)

    assert first.status is DeepResearchStatus.COMPLETED
    assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert _code(second) == "deep_research_allowance_exhausted"
    assert owners.status is DeepResearchStatus.COMPLETED
    assert (first.user_id, owners.user_id) == (circle.member_id, circle.owner_id)


async def test_every_participant_reads_a_members_working_run_and_only_its_student_acts_on_it(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    researching: AgentRuntime,
) -> None:
    """A member's run working in the shared thread is on the thread's read for every
    participant, as its progress already is on the thread's activity stream, and names whose
    it is. Reading, cancelling and following it by id stay its student's alone (§16.5), and to
    anyone outside the group the thread, and so the run, does not exist (§21.2)."""
    install_chat(api_app, provider_for())
    circle = await _circle(api, identity, subscribe, member_tier=Tier.MAX)
    await _on(api, identity, subscribe, STRANGER, Tier.MAX)
    shared = await _shared_thread(api, circle)
    started = await api.post(
        f"/v1/threads/{shared}/deep-research",
        json={"query": "How does mitosis separate chromosomes?", "confirmed": True},
        headers=bearer(MEMBER),
    )
    assert started.status_code == status.HTTP_200_OK, started.text
    run = started.json()

    for token in (OWNER, MEMBER, READER):
        read = await _read(api, shared, token)
        assert read.status_code == status.HTTP_200_OK, read.text
        assert read.json()["research_runs"] == [run], token
    assert run["user_id"] == str(circle.member_id)
    assert run["status"] == DeepResearchStatus.QUEUED.value
    assert (await _read(api, shared, STRANGER)).status_code == status.HTTP_404_NOT_FOUND
    for token in (OWNER, READER, STRANGER):
        for request in (
            api.get(f"/v1/deep-research/{run['id']}", headers=bearer(token)),
            api.post(f"/v1/deep-research/{run['id']}/cancel", headers=bearer(token)),
            api.get(f"/v1/deep-research/{run['id']}/stream", headers=bearer(token)),
            api.get(f"/v1/deep-research/{run['id']}/trail", headers=bearer(token)),
        ):
            assert (await request).status_code == status.HTTP_404_NOT_FOUND, token
    trail = await api.get(f"/v1/deep-research/{run['id']}/trail", headers=bearer(MEMBER))
    assert trail.status_code == status.HTTP_200_OK, trail.text
    assert trail.json()["run_id"] == run["id"]


# --------------------------------------------------------- whose conversation it is ---


async def _name(runtime: ChatRuntime, user_id: uuid.UUID, name: str, **fields: Any) -> None:
    async with runtime.database.session() as session:
        user = await session.get(User, user_id)
        assert user is not None
        user.display_name = name
        for field_name, value in fields.items():
            setattr(user, field_name, value)


def _shown(body: dict[str, Any]) -> str:
    """Everything one request put in front of the model, as text."""
    return "\n".join(str(message.get("content")) for message in body["messages"])


async def test_the_model_knows_whose_conversation_it_is_and_keeps_the_asker_private(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§16.5.1: the group, who is in it at which role, who started the conversation, who
    is asking now, and who said each earlier thing — all of which the group itself can
    see. The asker's own profile is still used, in a block marked private to them, with
    the instruction to keep it so."""
    bodies: list[dict[str, Any]] = []
    runtime = install_chat(
        api_app, provider_for(routing=RoutingDecision(needs_retrieval=False), bodies=bodies)
    )
    circle = await _circle(api, identity, subscribe)
    await _name(runtime, circle.owner_id, "Omar")
    await _name(runtime, circle.member_id, "Lina", residence="Irbid")
    thread_id = await _shared_thread(api, circle)
    assert (await _send(api, thread_id, OWNER, "How does mitosis work?")).status_code == 200
    owners_turn = _shown([body for body in bodies if body.get("stream")][-1])

    assert (await _send(api, thread_id, MEMBER, "And meiosis?")).status_code == 200
    members_turn = _shown([body for body in bodies if body.get("stream")][-1])

    assert assembly.SHARED_OPEN in members_turn
    assert 'shared with the study group "Cell biology"' in members_turn
    assert "- Omar (owner; started this conversation)" in members_turn
    assert "- Lina (contributor; asking now)" in members_turn
    assert "- member 1 (no name set) (reader)" in members_turn
    assert "[from Omar]\nHow does mitosis work?" in members_turn
    assert "[from Lina]\nAnd meiosis?" in members_turn
    private = members_turn.index(assembly.PRIVATE_OPEN.format(name="Lina"))
    assert members_turn.index("They are based in Irbid.") > private
    assert members_turn.index(assembly.PRIVACY_INSTRUCTION) > private
    assert "- Omar (owner; started this conversation; asking now)" in owners_turn
    assert "Irbid" not in owners_turn


async def test_only_a_turns_author_sees_its_reasoning_in_a_shared_thread(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """A trace is where the model restates its context, and the asker's context includes
    what is private to them (§16.5.1): the group reads the answer, not the thinking."""
    runtime = install_chat(api_app, answering(reasoning=["weighing ", "the question"]))
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    sent = await _send(api, thread_id, MEMBER)
    assert "event: reasoning" in sent.text
    async with runtime.database.session() as session:
        generation_id = (await session.execute(select(Generation.id))).scalar_one()

    traces = {
        token: [message["reasoning_content"] for message in await _messages(api, thread_id, token)]
        for token in (MEMBER, OWNER, READER)
    }
    followed = {
        token: (
            await api.get(f"/v1/generations/{generation_id}/stream", headers=bearer(token))
        ).text
        for token in (MEMBER, OWNER)
    }

    assert traces[MEMBER] == [None, "weighing the question"]
    assert traces[OWNER] == traces[READER] == [None, None]
    assert "event: reasoning" in followed[MEMBER]
    assert "event: reasoning" not in followed[OWNER]
    assert "event: delta" in followed[OWNER]


async def test_only_a_turns_author_sees_the_budget_it_left_in_a_shared_thread(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§18.8 returns the remaining budget on every generation response, and it is the asker's
    own account: the group watching a member's answer arrive reads the answer, not how much
    that member has left to spend."""
    runtime = install_chat(api_app, answering())
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    sent = await _send(api, thread_id, MEMBER)
    assert "event: budget" in sent.text
    async with runtime.database.session() as session:
        generation_id = (await session.execute(select(Generation.id))).scalar_one()

    followed = {
        token: (
            await api.get(f"/v1/generations/{generation_id}/stream", headers=bearer(token))
        ).text
        for token in (MEMBER, OWNER)
    }

    assert "event: budget" in followed[MEMBER]
    assert "event: budget" not in followed[OWNER]
    assert "event: done" in followed[OWNER]


# ------------------------------------------------------------ Queue, Steer, Stop ---


async def _answer_begun(runtime: ChatRuntime, author: uuid.UUID) -> uuid.UUID:
    """`author`'s running turn, once its first words have streamed."""
    for _ in range(500):
        async with runtime.database.session() as session:
            found = (
                await session.execute(
                    select(TurnRequest.generation_id).where(
                        TurnRequest.author_user_id == author,
                        TurnRequest.status == TurnRequestStatus.RUNNING,
                    )
                )
            ).scalar_one_or_none()
        if found is not None and any(
            event.kind is EventKind.DELTA for event in await recorded(runtime.stream, str(found))
        ):
            return found
        await asyncio.sleep(0.02)
    raise AssertionError("the answer never began")


async def _pending_of(runtime: ChatRuntime, author: uuid.UUID) -> uuid.UUID:
    for _ in range(500):
        async with runtime.database.session() as session:
            found = (
                await session.execute(
                    select(TurnRequest.id).where(
                        TurnRequest.author_user_id == author,
                        TurnRequest.status == TurnRequestStatus.PENDING,
                    )
                )
            ).scalar_one_or_none()
        if found is not None:
            return found
        await asyncio.sleep(0.02)
    raise AssertionError("nothing was ever queued")


def _sending(
    api: httpx2.AsyncClient, thread_id: str, token: str, content: str, mode: str = "queue"
) -> asyncio.Task[httpx2.Response]:
    return asyncio.create_task(
        api.post(
            f"/v1/threads/{thread_id}/messages",
            json={"content": content, "mode": mode},
            headers=bearer(token),
        )
    )


def _last(response: httpx2.Response) -> tuple[str, dict[str, Any]]:
    """A stream's final event and its data, whatever other fields its frame carries."""
    last: tuple[str, dict[str, Any]] = ("", {})
    for frame in response.text.split("\n\n"):
        kind, payload = "", None
        for line in frame.splitlines():
            if line.startswith("event: "):
                kind = line.removeprefix("event: ")
            elif line.startswith("data: "):
                payload = line.removeprefix("data: ")
        if kind and payload is not None:
            last = (kind, json.loads(payload))
    return last


async def test_another_members_answer_is_theirs_unless_the_owner_allows_otherwise(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§7.9: a running answer is work its author asked for and is paying for. Stopping or
    steering it is refused to everyone else — the owner included — until the owner allows
    it for the group; queueing behind it never is. A reader still cannot post at all."""
    gate = asyncio.Event()
    runtime = install_chat(api_app, paused(gate, ["Half "]))
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    members = _sending(api, thread_id, MEMBER, "Explain mitosis")
    generation_id = await _answer_begun(runtime, circle.member_id)

    stop = await api.post(f"/v1/generations/{generation_id}/cancel", headers=bearer(OWNER))
    steer = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "Meiosis instead", "mode": "steer"},
        headers=bearer(OWNER),
    )
    assert stop.status_code == steer.status_code == status.HTTP_403_FORBIDDEN
    assert _code(stop) == _code(steer) == "steer_not_permitted"
    async with runtime.database.session() as session:
        assert await session.scalar(select(func.count()).select_from(TurnRequest)) == 1

    allowed = await api.patch(
        f"/v1/study-groups/{circle.group_id}",
        json={"members_may_steer_others": True},
        headers=bearer(OWNER),
    )
    assert allowed.status_code == status.HTTP_200_OK
    by_reader = await api.post(f"/v1/generations/{generation_id}/cancel", headers=bearer(READER))
    steered = await _sending(api, thread_id, OWNER, "Meiosis instead", mode="steer")
    interrupted = await members

    assert by_reader.status_code == status.HTTP_403_FORBIDDEN and _code(by_reader) == "read_only"
    kind, stopped = _last(interrupted)
    assert (kind, stopped["by"]) == ("stopped", str(circle.owner_id))
    assert _last(steered)[0] == "done"
    messages = await _messages(api, thread_id, READER)
    assert [(message["content"], message["stopped_by_user_id"]) for message in messages] == [
        ("Explain mitosis", None),
        ("Half ", str(circle.owner_id)),
        ("Meiosis instead", None),
        (ANSWER, None),
    ]


async def test_what_waits_is_seen_by_the_group_and_withdrawn_by_its_moderators(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """A queued message is visible to everyone in the thread, so it is moderated like one
    already sent: the thread's creator or the group's owner may withdraw it; a reader may
    not."""
    gate = asyncio.Event()
    runtime = install_chat(api_app, paused(gate, ["Half "]))
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    owners = _sending(api, thread_id, OWNER, "Explain mitosis")
    await _answer_begun(runtime, circle.owner_id)
    members = _sending(api, thread_id, MEMBER, "Something off-topic")
    request_id = await _pending_of(runtime, circle.member_id)

    seen = (await _read(api, thread_id, READER)).json()["turns"]
    by_reader = await api.delete(f"/v1/turn-requests/{request_id}", headers=bearer(READER))
    by_owner = await api.delete(f"/v1/turn-requests/{request_id}", headers=bearer(OWNER))
    withdrawn = await members
    gate.set()
    await owners

    assert seen["running"]["author_user_id"] == str(circle.owner_id)
    assert [(item["content"], item["author_user_id"]) for item in seen["queue"]] == [
        ("Something off-topic", str(circle.member_id))
    ]
    assert by_reader.status_code == status.HTTP_409_CONFLICT and _code(by_reader) == "not_editable"
    assert by_owner.status_code == status.HTTP_204_NO_CONTENT
    assert _last(withdrawn) == ("withdrawn", {"code": conductor.WITHDRAWN_BY_MODERATOR})
    assert [message["content"] for message in await _messages(api, thread_id, READER)] == [
        "Explain mitosis",
        "Half ",
    ]


# -------------------------------------------------------------------- departures ---


async def _copies(runtime: ChatRuntime, of: str, user_id: uuid.UUID) -> list[Thread]:
    async with runtime.database.session() as session:
        found = await session.execute(
            select(Thread).where(
                Thread.snapshot_of_thread_id == uuid.UUID(of), Thread.user_id == user_id
            )
        )
        rows = list(found.scalars().all())
        session.expunge_all()
    return rows


async def test_a_removed_members_answer_still_arrives_in_their_copy(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Removal is never held up by a member's running turn, and never takes their paid
    work from them: the answer finishes into the copy their removal left them. What they
    still had waiting is withdrawn — it can no longer be answered where they can read it."""
    gate = asyncio.Event()
    runtime = install_chat(api_app, paused(gate, ["Half an answer"]))
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)
    first = _sending(api, thread_id, MEMBER, "Explain mitosis")
    await _answer_begun(runtime, circle.member_id)
    second = _sending(api, thread_id, MEMBER, "And meiosis?")
    await _pending_of(runtime, circle.member_id)

    removed = await api.delete(
        f"/v1/study-groups/{circle.group_id}/members/{circle.member_id}", headers=bearer(OWNER)
    )
    [copy] = await _copies(runtime, thread_id, circle.member_id)
    during = await _messages(api, str(copy.id), MEMBER)
    withdrawn = await second
    gate.set()
    finished = await first

    assert removed.status_code == status.HTTP_204_NO_CONTENT
    assert _last(withdrawn) == ("withdrawn", {"code": conductor.ACCESS_ENDED})
    assert _last(finished)[0] == "done"
    assert [message["content"] for message in during] == ["Explain mitosis", ""]
    after = await _messages(api, str(copy.id), MEMBER)
    assert [(message["content"], message["author_user_id"]) for message in after] == [
        ("Explain mitosis", str(circle.member_id)),
        ("Half an answer", str(circle.member_id)),
    ]
    read = (await _read(api, str(copy.id), MEMBER)).json()["thread"]
    assert read["snapshot_of_thread_id"] == thread_id
    assert read["snapshot_at"] is not None
    assert (await _read(api, thread_id, MEMBER)).status_code == status.HTTP_404_NOT_FOUND
    assert await _copies(runtime, thread_id, circle.reader_id) == []


async def test_a_removed_members_own_stream_names_no_message_of_the_thread(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """A member follows their own turn after they are removed, by sending it again under its key;
    the messages it wrote are in a thread they can no longer read, so it names neither. The
    group, who can, are told both."""
    install_chat(api_app, answering())
    circle = await _circle(api, identity, subscribe)
    thread_id = await _shared_thread(api, circle)

    async def send() -> dict[str, Any]:
        sent = await api.post(
            f"/v1/threads/{thread_id}/messages",
            json={"content": "Explain mitosis"},
            headers=bearer(MEMBER) | {"Idempotency-Key": "asked-once"},
        )
        assert sent.status_code == status.HTTP_200_OK, sent.text
        [first, *_] = frames(sent.text)
        assert first[0] == "accepted"
        request: dict[str, Any] = first[1]["request"]
        return request

    def exchange(described: dict[str, Any]) -> tuple[str | None, str | None]:
        return described["question_message_id"], described["answer_message_id"]

    before = await send()
    ids = tuple(message["id"] for message in await _messages(api, thread_id, OWNER))
    removed = await api.delete(
        f"/v1/study-groups/{circle.group_id}/members/{circle.member_id}", headers=bearer(OWNER)
    )
    after = await send()
    by_reader = await api.get(f"/v1/turn-requests/{before['id']}", headers=bearer(READER))
    by_member = await api.get(f"/v1/turn-requests/{before['id']}", headers=bearer(MEMBER))

    assert removed.status_code == status.HTTP_204_NO_CONTENT
    assert exchange(before) == ids
    assert after["id"] == before["id"]
    assert exchange(after) == (None, None)
    assert exchange(by_reader.json()) == ids
    assert by_member.status_code == status.HTTP_404_NOT_FOUND


async def test_a_departed_members_deep_research_lands_in_their_copy(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    researching: AgentRuntime,
    provider: Provider,
) -> None:
    """Minutes of paid work, finished after its payer left: it lands where they can read
    it — their copy of the thread — and not in front of the group they left. They can find
    it from the run, and export it from there."""
    runtime = install_chat(api_app, provider_for())
    circle = await _circle(api, identity, subscribe, member_tier=Tier.MAX)
    await _book(researching)
    thread_id = await _shared_thread(api, circle)
    assert (await _send(api, thread_id, OWNER)).status_code == status.HTTP_200_OK
    provider.say("deep_research_plan", answer(json.dumps({"angles": ["mitosis"]})))
    provider.say(
        "deep_research_round",
        tool_call("mitosis chromosomes nucleus separation"),
        answer("Enough gathered."),
    )
    provider.say("deep_research_synthesis", answer("A report for the member."))
    started = await api.post(
        f"/v1/threads/{thread_id}/deep-research",
        json={"query": "How does mitosis separate chromosomes?", "confirmed": True},
        headers=bearer(MEMBER),
    )
    run_id = started.json()["id"]

    removed = await api.delete(
        f"/v1/study-groups/{circle.group_id}/members/{circle.member_id}", headers=bearer(OWNER)
    )
    outcome = await agent_jobs.run_deep_research({agent_jobs.CONTEXT_AGENT: researching}, run_id)

    assert removed.status_code == status.HTTP_204_NO_CONTENT
    assert outcome == "completed"
    [copy] = await _copies(runtime, thread_id, circle.member_id)
    found = (await api.get(f"/v1/deep-research/{run_id}", headers=bearer(MEMBER))).json()
    assert found["thread_id"] == str(copy.id)
    in_copy = await _messages(api, str(copy.id), MEMBER)
    assert in_copy[-1]["content"] == "A report for the member."
    assert in_copy[-1]["author_user_id"] == str(circle.member_id)
    group_sees = await _messages(api, thread_id, READER)
    assert "A report for the member." not in [message["content"] for message in group_sees]
    exported = await api.post(
        "/v1/exports",
        json={"subject_kind": "message", "subject_id": in_copy[-1]["id"], "format": "docx"},
        headers=bearer(MEMBER),
    )
    assert exported.status_code == status.HTTP_202_ACCEPTED, exported.text


async def _export_title(runtime: AgentRuntime, reader: uuid.UUID, message_id: str) -> str:
    """The title an export of this message by `reader` is rendered under (`exports.report`)."""
    from eulen.workspace import exports
    from eulen.workspace.models import ExportSubjectKind

    async with runtime.database.session() as session:
        rendered = await exports.report(
            session,
            owner_id=reader,
            subject_kind=ExportSubjectKind.MESSAGE,
            subject_id=uuid.UUID(message_id),
        )
    return rendered.title


async def _neutral_title(api: httpx2.AsyncClient, thread_id: str, token: str) -> str:
    """What a participant who is not the work's student sees the work under: the thread's own
    title, or the export's neutral fallback where the thread has none."""
    from eulen.accounts.copy import EXPORT_NEUTRAL_TITLE

    title = (await _read(api, thread_id, token)).json()["thread"]["title"]
    return title if title is not None else EXPORT_NEUTRAL_TITLE.resolve(Language.EN)


async def test_a_members_report_names_its_run_to_them_alone_and_on_their_copy(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    researching: AgentRuntime,
    provider: Provider,
) -> None:
    """A finished run leaves `research_runs`, so its report is what leads its student back to
    its trail: the report names the run and its question to them, and to nobody else — the trail
    is theirs alone (§12.3). The copy their departure leaves them still names both."""
    runtime = install_chat(api_app, provider_for())
    circle = await _circle(api, identity, subscribe, member_tier=Tier.MAX)
    await _book(researching)
    thread_id = await _shared_thread(api, circle)
    assert (await _send(api, thread_id, OWNER)).status_code == status.HTTP_200_OK
    provider.say("deep_research_plan", answer(json.dumps({"angles": ["mitosis"]})))
    provider.say(
        "deep_research_round",
        tool_call("mitosis chromosomes nucleus separation"),
        answer("Enough gathered."),
    )
    provider.say("deep_research_synthesis", answer("A report for the member."))
    question = "How does mitosis separate chromosomes?"
    started = await api.post(
        f"/v1/threads/{thread_id}/deep-research",
        json={"query": question, "confirmed": True},
        headers=bearer(MEMBER),
    )
    run_id = started.json()["id"]
    outcome = await agent_jobs.run_deep_research({agent_jobs.CONTEXT_AGENT: researching}, run_id)
    assert outcome == "completed"

    for token, expected, asked in (
        (MEMBER, run_id, question),
        (OWNER, None, None),
        (READER, None, None),
    ):
        read = (await _read(api, thread_id, token)).json()
        assert read["research_runs"] == [], token
        *conversation, report = read["messages"]
        assert report["content"] == "A report for the member.", token
        assert report["report"] == "deep_research", token
        assert report["research_run_id"] == expected, token
        assert report["research_query"] == asked, token
        assert [message["research_run_id"] for message in conversation] == [None] * 2, token
        assert [message["research_query"] for message in conversation] == [None] * 2, token
    trail = await api.get(f"/v1/deep-research/{run_id}/trail", headers=bearer(MEMBER))
    assert trail.status_code == status.HTTP_200_OK, trail.text
    assert trail.json()["status"] == DeepResearchStatus.COMPLETED.value
    # An export follows the same rule: titled with the question for its student alone; another
    # participant's is titled as they see the work, and never carries the hidden question.
    report_id = (await _read(api, thread_id, MEMBER)).json()["messages"][-1]["id"]
    assert await _export_title(researching, circle.member_id, report_id) == question
    for other in ((circle.owner_id, OWNER), (circle.reader_id, READER)):
        title = await _export_title(researching, other[0], report_id)
        assert question not in title
        assert title == await _neutral_title(api, thread_id, other[1])

    removed = await api.delete(
        f"/v1/study-groups/{circle.group_id}/members/{circle.member_id}", headers=bearer(OWNER)
    )
    assert removed.status_code == status.HTTP_204_NO_CONTENT, removed.text
    [copy] = await _copies(runtime, thread_id, circle.member_id)
    kept = (await _messages(api, str(copy.id), MEMBER))[-1]
    assert kept["content"] == "A report for the member."
    assert kept["research_run_id"] == run_id
    assert kept["research_query"] == question


async def test_a_members_council_answer_names_its_session_to_them_alone_and_on_their_copy(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    researching: AgentRuntime,
    provider: Provider,
) -> None:
    """Council in a shared thread (founder, 2026-12-15), by the Deep Research report's rule: the
    answer is delivered into the thread for everyone who reads it, and names its session and
    question to its student alone — the trail and the perspectives behind it are theirs (§13.2).
    No message is posted for the question. The copy their departure leaves them still names
    both."""
    runtime = install_chat(api_app, provider_for())
    circle = await _circle(api, identity, subscribe, member_tier=Tier.MAX)
    thread_id = await _shared_thread(api, circle)
    assert (await _send(api, thread_id, OWNER)).status_code == status.HTTP_200_OK
    panel = researching.settings.council_panelist_count
    provider.say("council_take", *(answer(f"take {index}") for index in range(panel)))
    provider.say("council_review", answer("a review"))
    provider.say("council_synthesis", answer("An answer for the member."))
    question = "Is dark matter a particle?"
    started = await api.post(
        f"/v1/threads/{thread_id}/council", json={"question": question}, headers=bearer(MEMBER)
    )
    assert started.status_code == status.HTTP_200_OK, started.text
    session_id = started.json()["id"]
    working = (await _read(api, thread_id, OWNER)).json()["council_sessions"]
    assert [(entry["id"], entry["user_id"]) for entry in working] == [
        (session_id, str(circle.member_id))
    ]
    outcome = await agent_jobs.run_council({agent_jobs.CONTEXT_AGENT: researching}, session_id)
    assert outcome == "completed"

    for token, expected, asked in (
        (MEMBER, session_id, question),
        (OWNER, None, None),
        (READER, None, None),
    ):
        read = (await _read(api, thread_id, token)).json()
        assert read["council_sessions"] == [], token
        *conversation, answered = read["messages"]
        assert len(conversation) == 2, token  # the owner's turn and its answer, nothing else
        assert answered["content"] == "An answer for the member.", token
        assert answered["role"] == "assistant", token
        assert answered["author_user_id"] == str(circle.member_id), token
        assert answered["report"] == "council", token
        assert answered["council_session_id"] == expected, token
        assert answered["council_question"] == asked, token
        assert answered["research_run_id"] is None, token
        assert [message["council_session_id"] for message in conversation] == [None] * 2, token
    trail = await api.get(f"/v1/council/sessions/{session_id}/trail", headers=bearer(MEMBER))
    assert trail.status_code == status.HTTP_200_OK, trail.text
    assert trail.json()["status"] == "completed"
    theirs = await api.get(f"/v1/council/sessions/{session_id}/trail", headers=bearer(OWNER))
    assert theirs.status_code == status.HTTP_404_NOT_FOUND
    answer_id = (await _read(api, thread_id, MEMBER)).json()["messages"][-1]["id"]
    assert await _export_title(researching, circle.member_id, answer_id) == question
    for other in ((circle.owner_id, OWNER), (circle.reader_id, READER)):
        title = await _export_title(researching, other[0], answer_id)
        assert question not in title
        assert title == await _neutral_title(api, thread_id, other[1])
    # Where the thread has no title, the neutral one is in the exporter's own language (§22.1).
    async with researching.database.session() as session:
        shared = await session.get(Thread, uuid.UUID(thread_id))
        reader = await session.get(User, circle.reader_id)
        assert shared is not None and reader is not None
        shared.title = None
        reader.preferred_language = Language.AR
    assert await _export_title(researching, circle.owner_id, answer_id) == "Eulen export"
    assert await _export_title(researching, circle.reader_id, answer_id) == "تصدير من Eulen"

    removed = await api.delete(
        f"/v1/study-groups/{circle.group_id}/members/{circle.member_id}", headers=bearer(OWNER)
    )
    assert removed.status_code == status.HTTP_204_NO_CONTENT, removed.text
    [copy] = await _copies(runtime, thread_id, circle.member_id)
    kept = (await _messages(api, str(copy.id), MEMBER))[-1]
    assert kept["content"] == "An answer for the member."
    assert kept["council_session_id"] == session_id
    assert kept["council_question"] == question


async def test_a_member_who_leaves_while_council_deliberates_gets_the_answer_in_their_copy(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    researching: AgentRuntime,
    provider: Provider,
) -> None:
    """§16.5.1 for Council: a deliberation in flight is taking part in the thread for whoever is
    paying for it, so its student keeps a copy on leaving — and the answer lands there, never in
    front of the group they left."""
    runtime = install_chat(api_app, provider_for())
    circle = await _circle(api, identity, subscribe, member_tier=Tier.MAX)
    thread_id = await _shared_thread(api, circle)
    assert (await _send(api, thread_id, OWNER)).status_code == status.HTTP_200_OK
    panel = researching.settings.council_panelist_count
    provider.say("council_take", *(answer(f"take {index}") for index in range(panel)))
    provider.say("council_review", answer("a review"))
    provider.say("council_synthesis", answer("An answer for the member."))
    started = await api.post(
        f"/v1/threads/{thread_id}/council",
        json={"question": "Is dark matter a particle?"},
        headers=bearer(MEMBER),
    )
    session_id = started.json()["id"]
    removed = await api.delete(
        f"/v1/study-groups/{circle.group_id}/members/{circle.member_id}", headers=bearer(OWNER)
    )
    assert removed.status_code == status.HTTP_204_NO_CONTENT, removed.text

    outcome = await agent_jobs.run_council({agent_jobs.CONTEXT_AGENT: researching}, session_id)

    assert outcome == "completed"
    [copy] = await _copies(runtime, thread_id, circle.member_id)
    assert (await _messages(api, str(copy.id), MEMBER))[-1]["content"] == (
        "An answer for the member."
    )
    shared = (await _read(api, thread_id, OWNER)).json()["messages"]
    assert all(message["content"] != "An answer for the member." for message in shared)
    read = await api.get(f"/v1/council/sessions/{session_id}", headers=bearer(MEMBER))
    assert read.json()["thread_id"] == str(copy.id)
