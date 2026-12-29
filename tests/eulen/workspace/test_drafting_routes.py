"""§16.2's assistant drafting over the wire: what an edit changes, what it costs, and what a
retry does.

Everything here is about a *decision* the route makes rather than about the model: an edit is
scoped to the region it names and leaves the rest of the document alone; a draft Eulen cannot
store leaves the document untouched and the student uncharged; a retried request under one key
buys one answer; and a document too large to re-emit in one answer is refused rather than
truncated, with the targeted ask succeeding where the whole-document one does not.

Against the real application on real Postgres and Redis, with one provider answered in-process.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from fastapi import status
from sqlalchemy import select

from eulen.accounts.credits import CreditService
from eulen.accounts.entitlements import capacities_for
from eulen.accounts.metering import (
    AbsorbedCause,
    Action,
    Attribution,
    CreditLedgerEntry,
    LedgerLine,
    LedgerStatus,
    Pool,
)
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat import script_guard
from eulen.services import skills as skill_library
from eulen.workspace import drafting, writer
from eulen.workspace.models import DocumentEditRequest, EditRequestStatus
from eulen.workspace.runtime import WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import Provider, answer, signed_in_fresh

Subscribe = Callable[..., Awaitable[Subscription]]

PURPOSE = "agent_task"
TOKEN = "drafter"

THREE_BLOCKS: dict[str, Any] = {
    "blocks": [
        {"type": "heading", "level": 1, "text": "Cells"},
        {"type": "paragraph", "runs": [{"text": "Cells divide."}]},
        {"type": "paragraph", "runs": [{"text": "Mitosis has phases."}]},
    ]
}


def _drafted(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """One assistant answer in the document's own shape, as the provider would carry it."""
    return answer(json.dumps({"blocks": blocks}))


@pytest.fixture
async def student(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, subscribe: Subscribe
) -> uuid.UUID:
    """A student on a plan, because a draft is a model call and its hold is a real one: the
    request's bound includes the effort's whole output cap, which a free window does not cover."""
    user_id = await signed_in_fresh(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)
    return user_id


async def _create(
    api: httpx2.AsyncClient, *, content: dict[str, Any] = THREE_BLOCKS, token: str = TOKEN
) -> str:
    created = await api.post(
        "/v1/documents",
        json={"kind": "doc", "title": "Essay", "content": content},
        headers=bearer(token),
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    return str(created.json()["id"])


async def _draft(
    api: httpx2.AsyncClient,
    document_id: str,
    *,
    instruction: str = "Say it in one sentence.",
    target: dict[str, Any] | None = None,
    key: str | None = None,
    token: str = TOKEN,
    skills: list[str] | None = None,
) -> httpx2.Response:
    body: dict[str, Any] = {"instruction": instruction}
    if target is not None:
        body["target"] = target
    if skills is not None:
        body["skills"] = skills
    headers = bearer(token)
    if key is not None:
        headers["Idempotency-Key"] = key
    return await api.post(f"/v1/documents/{document_id}/drafts", json=body, headers=headers)


async def _revisions(api: httpx2.AsyncClient, document_id: str) -> list[dict[str, Any]]:
    listed = await api.get(f"/v1/documents/{document_id}/revisions", headers=bearer(TOKEN))
    assert listed.status_code == status.HTTP_200_OK, listed.text
    return sorted(listed.json(), key=lambda revision: revision["created_at"])


async def _actions(runtime: WorkspaceRuntime, user_id: uuid.UUID) -> list[CreditLedgerEntry]:
    async with runtime.database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry)
            .where(
                CreditLedgerEntry.user_id == user_id,
                CreditLedgerEntry.action == Action.WRITER_DRAFT,
            )
            .order_by(CreditLedgerEntry.created_at)
        )
        rows = list(found.scalars().all())
        session.expunge_all()
        return rows


async def _lines(runtime: WorkspaceRuntime, reservation_id: uuid.UUID) -> list[LedgerLine]:
    async with runtime.database.session() as session:
        found = await session.execute(
            select(LedgerLine).where(LedgerLine.reservation_id == reservation_id)
        )
        rows = list(found.scalars().all())
        session.expunge_all()
        return rows


async def _requests(runtime: WorkspaceRuntime, user_id: uuid.UUID) -> list[DocumentEditRequest]:
    async with runtime.database.session() as session:
        found = await session.execute(
            select(DocumentEditRequest)
            .where(DocumentEditRequest.user_id == user_id)
            .order_by(DocumentEditRequest.created_at)
        )
        rows = list(found.scalars().all())
        session.expunge_all()
        return rows


# ------------------------------------------------------------------------ a whole-document edit ---


async def test_a_draft_becomes_an_assistant_revision_and_is_charged_once(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([{"type": "paragraph", "runs": [{"text": "Rewritten."}]}]))

    drafted = await _draft(api, document_id)

    assert drafted.status_code == status.HTTP_200_OK, drafted.text
    [block] = drafted.json()["content"]["blocks"]
    assert block["type"] == "paragraph"
    assert [run["text"] for run in block["runs"]] == ["Rewritten."]
    # The revision is the history a student's own edit makes, with the assistant named as its
    # author — which is what makes it revertible by the same route.
    revisions = await _revisions(api, document_id)
    assert [revision["origin"] for revision in revisions] == ["user", "assistant"]

    # The request that caused it, recorded: what was asked, and which revision carried it out.
    [recorded] = await _requests(workspace, student)
    assert recorded.status is EditRequestStatus.APPLIED
    assert recorded.instruction == "Say it in one sentence."
    assert recorded.target is None
    assert str(recorded.revision_id) == revisions[-1]["id"]

    [entry] = await _actions(workspace, student)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits is not None and entry.charged_credits > 0
    lines = await _lines(workspace, entry.reservation_id)
    assert lines and all(line.attribution is Attribution.STUDENT for line in lines)


async def test_chinese_the_draft_was_not_given_is_written_again_before_it_is_stored(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """§32.154: a word the model slipped into a draft does not reach the document. The call that
    writes it again is made inside the draft's hold, and is the student's cost like the draft."""
    document_id = await _create(api)
    answering.say(
        PURPOSE,
        _drafted([{"type": "paragraph", "runs": [{"text": "Cells 所以 divide."}]}]),
        answer("therefore divide."),
    )

    drafted = await _draft(api, document_id)

    assert drafted.status_code == status.HTTP_200_OK, drafted.text
    [block] = drafted.json()["content"]["blocks"]
    assert [run["text"] for run in block["runs"]] == ["Cells therefore divide."]
    _, again = answering.bodies(PURPOSE)
    assert again["messages"][0]["content"] == script_guard.REWRITE_INSTRUCTION
    assert "Say it in one sentence." in again["messages"][1]["content"]
    [entry] = await _actions(workspace, student)
    assert entry.status is LedgerStatus.SETTLED
    lines = await _lines(workspace, entry.reservation_id)
    assert len(lines) >= 2 and all(line.attribution is Attribution.STUDENT for line in lines)


async def test_a_term_the_document_itself_holds_is_kept_in_a_draft(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    answering: Provider,
) -> None:
    content = {"blocks": [{"type": "paragraph", "runs": [{"text": "The 回潮 step follows."}]}]}
    document_id = await _create(api, content=content)
    answering.say(PURPOSE, _drafted([{"type": "paragraph", "runs": [{"text": "回潮 follows."}]}]))

    drafted = await _draft(api, document_id)

    assert drafted.status_code == status.HTTP_200_OK, drafted.text
    [block] = drafted.json()["content"]["blocks"]
    assert [run["text"] for run in block["runs"]] == ["回潮 follows."]
    assert len(answering.bodies(PURPOSE)) == 1


# ---------------------------------------------------------------------------- a targeted edit ---


async def test_a_targeted_edit_changes_its_block_and_leaves_the_rest(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([{"type": "paragraph", "runs": [{"text": "Divided."}]}]))

    drafted = await _draft(api, document_id, target={"type": "block", "index": 1}, key="edit-1")

    assert drafted.status_code == status.HTTP_200_OK, drafted.text
    blocks = drafted.json()["content"]["blocks"]
    assert [block["type"] for block in blocks] == ["heading", "paragraph", "paragraph"]
    assert blocks[0]["text"] == "Cells"
    assert blocks[1]["runs"][0]["text"] == "Divided."
    assert blocks[2]["runs"][0]["text"] == "Mitosis has phases."
    # The one block became one block: a region answer replaces its address, and nothing grew.
    assert len(blocks) == 3

    [recorded] = await _requests(workspace, student)
    assert recorded.target == {"type": "block", "index": 1}


async def test_a_targeted_prompt_carries_the_outline_and_the_region_not_the_document(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """The reason a target exists at all: the prompt is what the student pays to send, and the
    assistant is shown where the region sits rather than the rest of the document."""
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([{"type": "paragraph", "runs": [{"text": "Divided."}]}]))

    await _draft(api, document_id, target={"type": "block", "index": 1}, key="edit-1")

    [body] = answering.bodies(PURPOSE)
    prompt = json.dumps(body["messages"])
    assert "0: heading(1) 'Cells'" in prompt
    assert "1: paragraph, 1 runs" in prompt
    # The addressed region's own content is there …
    assert "Cells divide." in prompt
    # … and the *other* block's is not.
    assert "Mitosis has phases." not in prompt


async def test_a_target_the_document_does_not_have_is_refused_before_anything_is_asked(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document_id = await _create(api)

    refused = await _draft(api, document_id, target={"type": "block", "index": 9}, key="edit-1")

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert refused.json()["error"]["code"] == "invalid_scope"
    # Nothing was asked for, so nothing was held, charged or recorded.
    assert answering.bodies(PURPOSE) == []
    assert await _actions(workspace, student) == []
    assert await _requests(workspace, student) == []


# ------------------------------------------------------------------------------ the refusals ---


async def test_a_draft_that_cannot_be_stored_writes_nothing_and_is_not_charged(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """The answer is well-formed JSON and passes the response schema, and it still cannot be
    stored: it cites a passage that is not a passage the student may cite. The revision must not
    exist, and — because the write happens inside the hold — the student must not pay for an
    answer nothing came of."""
    document_id = await _create(api)
    answering.say(
        PURPOSE,
        _drafted(
            [
                {
                    "type": "paragraph",
                    "runs": [
                        {
                            "text": "Cells divide.",
                            "citation": {
                                "chunk_id": str(uuid.uuid4()),
                                "quote": "cited from nowhere",
                            },
                        }
                    ],
                }
            ]
        ),
    )

    refused = await _draft(api, document_id, key="edit-1")

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, refused.text
    assert refused.json()["error"]["code"] == "invalid_scope"
    assert len(await _revisions(api, document_id)) == 1  # the creation, and only that

    [entry] = await _actions(workspace, student)
    assert entry.status is LedgerStatus.RELEASED
    assert entry.charged_credits == 0
    assert all(
        line.attribution is Attribution.PLATFORM and line.cause is AbsorbedCause.FAILED_ACTION
        for line in await _lines(workspace, entry.reservation_id)
    )

    # The refusal is on the record, in the words the student can act on, so a retry hears it
    # rather than buying a second answer.
    [recorded] = await _requests(workspace, student)
    assert recorded.status is EditRequestStatus.REFUSED
    assert recorded.error_reason

    retry = await _draft(api, document_id, key="edit-1")
    assert retry.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert len(answering.bodies(PURPOSE)) == 1


async def test_a_document_too_large_to_re_emit_is_refused_and_a_section_of_it_is_not(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """`drafting.WHOLE_DOCUMENT_CHARACTERS`: a whole-document draft asks the assistant to write
    the document back, and its answer is capped. Past the bound the honest response is a smaller
    ask, not a longer prompt."""
    big = {"blocks": [{"type": "paragraph", "runs": [{"text": "x" * 500}]} for _ in range(100)]}
    document_id = await _create(api, content=big)
    answering.say(PURPOSE, _drafted([{"type": "paragraph", "runs": [{"text": "Small."}]}]))

    whole = await _draft(api, document_id, key="edit-1")

    assert whole.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    # `invalid_scope` puts the developer's reason in `details` and leaves `message` None
    # (§26.3: a machine code and authored bilingual copy are different things from a reason
    # about a request shape), so the reason is read where it is actually written.
    assert whole.json()["error"]["code"] == "invalid_scope"
    assert "too large" in whole.json()["error"]["details"]["reason"]
    assert answering.bodies(PURPOSE) == []

    targeted = await _draft(api, document_id, target={"type": "block", "index": 0}, key="edit-2")

    assert targeted.status_code == status.HTTP_200_OK, targeted.text
    assert targeted.json()["content"]["blocks"][0]["runs"][0]["text"] == "Small."
    assert len(targeted.json()["content"]["blocks"]) == 100


# ----------------------------------------------------------------------------- the retries ---


async def test_a_retry_under_one_key_buys_one_answer(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([{"type": "paragraph", "runs": [{"text": "Rewritten."}]}]))

    first = await _draft(api, document_id, key="edit-1")
    second = await _draft(api, document_id, key="edit-1")

    assert first.status_code == status.HTTP_200_OK and second.status_code == status.HTTP_200_OK
    assert first.json()["content"] == second.json()["content"]
    # One model call, one revision, one ledger entry, one request — a dropped connection and a
    # retry is one edit, not two.
    assert len(answering.bodies(PURPOSE)) == 1
    assert len(await _revisions(api, document_id)) == 2
    assert len(await _requests(workspace, student)) == 1
    assert len(await _actions(workspace, student)) == 1


async def test_two_retries_of_an_abandoned_draft_buy_one_answer(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """A request whose process died is taken over by the first retry, and the second is told it is
    being answered, as it would be told of any other request still running."""
    document_id = await _create(api)
    async with workspace.database.session() as session:
        session.add(
            DocumentEditRequest(
                user_id=student,
                document_id=uuid.UUID(document_id),
                instruction="Say it in one sentence.",
                status=EditRequestStatus.PENDING,
                idempotency_key="edit-1",
                created_at=datetime.now(UTC) - 2 * drafting.STALE_AFTER,
            )
        )
    answering.say(PURPOSE, _drafted([{"type": "paragraph", "runs": [{"text": "Rewritten."}]}]))
    meanwhile: list[httpx2.Response] = []

    async def retry() -> None:
        meanwhile.append(await _draft(api, document_id, key="edit-1"))

    answering.before(PURPOSE, retry)

    answered = await _draft(api, document_id, key="edit-1")

    assert answered.status_code == status.HTTP_200_OK, answered.text
    [refused] = meanwhile
    assert refused.json()["error"]["code"] == "too_many_actions"
    assert len(answering.bodies(PURPOSE)) == 1
    assert len(await _actions(workspace, student)) == 1


async def test_a_draft_that_broke_is_uncharged_and_leaves_its_key_free(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever went wrong. Left as it was, the request would be refused as still being answered
    for an hour."""
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([{"type": "paragraph", "runs": [{"text": "Rewritten."}]}]))

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("the write broke")

    with monkeypatch.context() as patched, pytest.raises(RuntimeError):
        patched.setattr(writer, "update_document", broken)
        await _draft(api, document_id, key="edit-1")

    assert await _requests(workspace, student) == []
    [entry] = await _actions(workspace, student)
    assert entry.status is LedgerStatus.RELEASED
    assert entry.charged_credits == 0
    retried = await _draft(api, document_id, key="edit-1")
    assert retried.status_code == status.HTTP_200_OK, retried.text


async def test_a_draft_written_before_its_charge_failed_is_what_a_retry_is_handed(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([{"type": "paragraph", "runs": [{"text": "Rewritten."}]}]))

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("the charge broke")

    with monkeypatch.context() as patched, pytest.raises(RuntimeError):
        patched.setattr(CreditService, "settle", broken)
        await _draft(api, document_id, key="edit-1")

    retried = await _draft(api, document_id, key="edit-1")

    assert retried.status_code == status.HTTP_200_OK, retried.text
    assert retried.json()["content"]["blocks"][0]["runs"][0]["text"] == "Rewritten."
    assert len(answering.bodies(PURPOSE)) == 1
    assert len(await _revisions(api, document_id)) == 2


async def test_two_keys_are_two_edits(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """The key is the client's, so a student who asks twice means twice. Nothing is deduplicated
    that was not claimed to be a retry."""
    document_id = await _create(api)
    answering.say(
        PURPOSE,
        _drafted([{"type": "paragraph", "runs": [{"text": "First."}]}]),
        _drafted([{"type": "paragraph", "runs": [{"text": "Second."}]}]),
    )

    await _draft(api, document_id, key="edit-1")
    await _draft(api, document_id, key="edit-2")

    assert len(answering.bodies(PURPOSE)) == 2
    assert len(await _requests(workspace, student)) == 2
    assert [revision["origin"] for revision in await _revisions(api, document_id)] == [
        "user",
        "assistant",
        "assistant",
    ]


async def test_a_blank_idempotency_key_is_not_a_key(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """Two edits under an empty key are two edits, not one answered twice.

    `(user_id, idempotency_key)` is unique and an empty string is not null, so a blank header
    stored verbatim would make the student's second edit return the first one's outcome — which
    is to say their second edit would never happen, silently, because that is exactly what a
    retry of the first looks like.
    """
    document_id = await _create(api)
    answering.say(
        PURPOSE,
        _drafted([{"type": "paragraph", "runs": [{"text": "First."}]}]),
        _drafted([{"type": "paragraph", "runs": [{"text": "Second."}]}]),
    )
    headers = {**bearer(TOKEN), "Idempotency-Key": ""}

    first = await api.post(
        f"/v1/documents/{document_id}/drafts",
        json={"instruction": "Say it in one sentence."},
        headers=headers,
    )
    second = await api.post(
        f"/v1/documents/{document_id}/drafts",
        json={"instruction": "Say it in one sentence."},
        headers=headers,
    )

    assert first.status_code == status.HTTP_200_OK, first.text
    assert second.status_code == status.HTTP_200_OK, second.text
    assert first.json()["content"] != second.json()["content"]
    assert len(answering.bodies(PURPOSE)) == 2
    assert len(await _revisions(api, document_id)) == 3


async def test_a_credit_refusal_does_not_burn_the_idempotency_key(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """A refusal about the *account's* window is not an outcome of the request, so it is not
    recorded against the key. Recording it would mean an edit whose window had since refilled
    heard the same exhaustion refusal for ever — and nothing was asked of the provider, so there
    is nothing for the retry to be idempotent about either."""
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([{"type": "paragraph", "runs": [{"text": "Rewritten."}]}]))

    # Two holds that sum to Plus's 5-hour window leave nothing a draft can hold — the same
    # real exhaustion `test_shared_threads` induces.
    holds = []
    async with workspace.database.session() as session:
        subscription = await resolve_subscription(session, student)
        window = capacities_for(
            workspace.metered.credits.settings, subscription.tier, Pool.GENERAL
        ).five_hour
        for hold in (Decimal(40), window - Decimal(40)):
            held = await workspace.metered.credits.reserve(
                subscription,
                action=Action.WRITER_DRAFT,
                now=datetime.now(UTC),
                hold=hold,
            )
            assert held.reservation is not None
            holds.append(held.reservation)

    refused = await _draft(api, document_id, key="edit-1")

    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert refused.json()["error"]["code"] == "window_exhausted"
    # No request row and no call: the key is free, and nothing was charged.
    assert await _requests(workspace, student) == []
    assert answering.bodies(PURPOSE) == []

    async with workspace.database.session() as session:
        subscription = await resolve_subscription(session, student)
        for reservation in holds:
            await workspace.metered.credits.release(
                session, subscription, reservation=reservation, at=datetime.now(UTC)
            )

    retried = await _draft(api, document_id, key="edit-1")

    assert retried.status_code == status.HTTP_200_OK, retried.text
    assert len(answering.bodies(PURPOSE)) == 1


async def test_another_students_document_is_not_draftable(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
    identity: StubIdentityProvider,
) -> None:
    document_id = await _create(api)
    await signed_in_fresh(api, identity, "intruder")

    refused = await _draft(api, document_id, key="edit-1", token="intruder")

    assert refused.status_code == status.HTTP_404_NOT_FOUND
    assert answering.bodies(PURPOSE) == []


# ------------------------------------------------------------------------------ skills ---

SELECTION = "skill_selection"


async def test_a_draft_follows_the_students_skill_and_records_what_was_asked_and_applied(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """The skill's instruction precedes the draft request as though the student had typed it
    (§15.2), with the only category filled nothing is selected, and the request row records the
    choice beside the instruction (§15.7)."""
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([{"type": "paragraph", "runs": [{"text": "Rewritten."}]}]))

    drafted = await _draft(api, document_id, key="edit-1", skills=["apa"])

    assert drafted.status_code == status.HTTP_200_OK, drafted.text
    [body] = answering.bodies(PURPOSE)
    assert body["messages"][-2]["content"].startswith(skill_library.get("apa").body)
    assert answering.bodies(SELECTION) == []
    [recorded] = await _requests(workspace, student)
    assert (recorded.skills, recorded.applied_skills) == (["apa"], ["apa"])


async def test_a_draft_with_a_free_category_lets_eulen_pick_from_the_instruction(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document_id = await _create(api)
    answering.say(SELECTION, answer(json.dumps({"skills": ["harvard"]})))
    answering.say(PURPOSE, _drafted([{"type": "paragraph", "runs": [{"text": "Rewritten."}]}]))

    drafted = await _draft(
        api, document_id, instruction="Add references in Harvard style.", key="edit-1"
    )

    assert drafted.status_code == status.HTTP_200_OK, drafted.text
    [selection] = answering.bodies(SELECTION)
    assert "Harvard style" in json.dumps(selection["messages"])
    [body] = answering.bodies(PURPOSE)
    assert body["messages"][-2]["content"].startswith(skill_library.get("harvard").body)
    [recorded] = await _requests(workspace, student)
    assert (recorded.skills, recorded.applied_skills) == ([], ["harvard"])
    [entry] = await _actions(workspace, student)
    # The selection is the draft's own call, charged with it (§18.6).
    assert sorted(line.purpose for line in await _lines(workspace, entry.reservation_id)) == [
        PURPOSE,
        SELECTION,
    ]


async def test_a_draft_naming_two_citation_styles_is_refused_before_anything_is_asked(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document_id = await _create(api)

    refused = await _draft(api, document_id, key="edit-1", skills=["apa", "ieee"])

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert refused.json()["error"]["code"] == "skill_conflict"
    assert answering.requests == []
    assert await _requests(workspace, student) == []
