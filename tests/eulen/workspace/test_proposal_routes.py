"""§16.2's drafting as a proposal over the wire: Eulen's change, reviewed before it lands.

What a proposal must never do is change the document before the student decides: no content, no
version, no revision. What accepting it must never do is write into a document that moved on since
the proposal was made, or write under Eulen's name anything Eulen did not propose and the student
had not saved. Between the two: a proposal is charged once, when its call is made; a retry under
its key is the same proposal; accepting and discarding are idempotent; and a reload finds the
proposals still waiting. A draft written straight into the document is held to the first of those
too: one made from a version the student has since saved over is refused, not written over them.

Against the real application on real Postgres and Redis, with one provider answered in-process.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx2
import pytest
from fastapi import status
from sqlalchemy import select

from eulen.accounts.errors import ApiError, ErrorCode
from eulen.accounts.metering import Action, CreditLedgerEntry, LedgerStatus
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.workspace.models import DocumentEditRequest, EditRequestStatus
from eulen.workspace.runtime import WorkspaceRuntime
from eulen.workspace.writer_router import _expected_version
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import Provider, answer, signed_in_fresh

Subscribe = Callable[..., Awaitable[Subscription]]

PURPOSE = "agent_task"
TOKEN = "proposer"

INTRO = {"type": "heading", "level": 1, "text": "Cells"}
DIVIDE = {"type": "paragraph", "runs": [{"text": "Cells divide."}]}
PHASES = {"type": "paragraph", "runs": [{"text": "Mitosis has phases."}]}
DOCUMENT: dict[str, Any] = {"blocks": [INTRO, DIVIDE, PHASES]}

REWRITTEN = {"type": "paragraph", "runs": [{"text": "Cells divide in two."}]}
ADDED = {"type": "paragraph", "runs": [{"text": "Each phase has a name."}]}


def _drafted(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """One assistant answer in the document's own shape, as the provider would carry it."""
    return answer(json.dumps({"blocks": blocks}))


@pytest.mark.parametrize(
    ("sent", "version"), [(None, None), ("*", None), ("", None), ("7", 7), (' "7" ', 7)]
)
def test_the_version_a_write_expects_is_read_from_its_header(
    sent: str | None, version: int | None
) -> None:
    assert _expected_version(sent) == version


@pytest.mark.parametrize("sent", ["seven", 'W/"7"', "\u00b2", "9" * 5_000])
def test_a_header_that_names_no_version_is_refused(sent: str) -> None:
    with pytest.raises(ApiError) as refused:
        _expected_version(sent)
    assert refused.value.code is ErrorCode.INVALID_SCOPE


@pytest.fixture
async def student(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, subscribe: Subscribe
) -> uuid.UUID:
    """A student on a plan: a proposal is a draft's model call, and drafting is a paid plan's."""
    user_id = await signed_in_fresh(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)
    return user_id


async def _create(
    api: httpx2.AsyncClient,
    *,
    kind: str = "doc",
    content: dict[str, Any] = DOCUMENT,
    token: str = TOKEN,
) -> str:
    created = await api.post(
        "/v1/documents",
        json={"kind": kind, "title": "Essay", "content": content},
        headers=bearer(token),
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    return str(created.json()["id"])


async def _propose(
    api: httpx2.AsyncClient,
    document_id: str,
    *,
    instruction: str = "Make it clearer.",
    target: dict[str, Any] | None = None,
    key: str | None = None,
    token: str = TOKEN,
) -> httpx2.Response:
    body: dict[str, Any] = {"instruction": instruction}
    if target is not None:
        body["target"] = target
    headers = bearer(token)
    if key is not None:
        headers["Idempotency-Key"] = key
    return await api.post(f"/v1/documents/{document_id}/proposals", json=body, headers=headers)


async def _proposed(api: httpx2.AsyncClient, document_id: str, **kwargs: Any) -> dict[str, Any]:
    proposed = await _propose(api, document_id, **kwargs)
    assert proposed.status_code == status.HTTP_201_CREATED, proposed.text
    body: dict[str, Any] = proposed.json()
    return body


async def _accept(
    api: httpx2.AsyncClient,
    document_id: str,
    proposal_id: str,
    *,
    content: dict[str, Any] | None = None,
    if_match: str | None = None,
) -> httpx2.Response:
    headers = bearer(TOKEN)
    if if_match is not None:
        headers["If-Match"] = if_match
    return await api.post(
        f"/v1/documents/{document_id}/proposals/{proposal_id}/accept",
        json={} if content is None else {"content": content},
        headers=headers,
    )


async def _discard(api: httpx2.AsyncClient, document_id: str, proposal_id: str) -> httpx2.Response:
    return await api.post(
        f"/v1/documents/{document_id}/proposals/{proposal_id}/discard", headers=bearer(TOKEN)
    )


async def _document(api: httpx2.AsyncClient, document_id: str) -> dict[str, Any]:
    read = await api.get(f"/v1/documents/{document_id}", headers=bearer(TOKEN))
    assert read.status_code == status.HTTP_200_OK, read.text
    body: dict[str, Any] = read.json()
    return body


async def _revisions(api: httpx2.AsyncClient, document_id: str) -> list[dict[str, Any]]:
    listed = await api.get(f"/v1/documents/{document_id}/revisions", headers=bearer(TOKEN))
    assert listed.status_code == status.HTTP_200_OK, listed.text
    revisions: list[dict[str, Any]] = listed.json()
    return revisions


async def _open(api: httpx2.AsyncClient, document_id: str) -> list[dict[str, Any]]:
    listed = await api.get(f"/v1/documents/{document_id}/proposals", headers=bearer(TOKEN))
    assert listed.status_code == status.HTTP_200_OK, listed.text
    proposals: list[dict[str, Any]] = listed.json()
    return proposals


async def _charges(runtime: WorkspaceRuntime, user_id: uuid.UUID) -> list[CreditLedgerEntry]:
    async with runtime.database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry).where(
                CreditLedgerEntry.user_id == user_id,
                CreditLedgerEntry.action == Action.WRITER_DRAFT,
            )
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


# ------------------------------------------------------------------------ making a proposal ---


async def test_a_proposal_leaves_the_document_alone_and_is_charged_once(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document_id = await _create(api)
    before = await _document(api, document_id)
    answering.say(PURPOSE, _drafted([INTRO, REWRITTEN, PHASES]))

    proposal = await _proposed(api, document_id, key="ask-1")

    assert proposal["status"] == "proposed"
    assert proposal["document_id"] == document_id
    assert proposal["instruction"] == "Make it clearer."
    assert proposal["target"] is None
    assert proposal["base_version"] == before["version"]
    assert proposal["content"]["blocks"][1] == REWRITTEN
    assert proposal["applied_skills"] == []
    # Nothing about the document moved: not its content, not its version, not its history.
    after = await _document(api, document_id)
    assert (after["content"], after["version"]) == (before["content"], before["version"])
    assert [revision["origin"] for revision in await _revisions(api, document_id)] == ["user"]

    [charge] = await _charges(workspace, student)
    assert charge.status is LedgerStatus.SETTLED
    assert charge.charged_credits is not None and charge.charged_credits > 0
    [recorded] = await _requests(workspace, student)
    assert recorded.status is EditRequestStatus.PROPOSED
    assert recorded.base_version == before["version"]
    assert recorded.revision_id is None

    # A retry under the key is the same proposal: one call, one charge, one request.
    retried = await _propose(api, document_id, key="ask-1")
    assert retried.status_code == status.HTTP_201_CREATED, retried.text
    assert retried.json() == proposal
    assert len(answering.bodies(PURPOSE)) == 1
    assert len(await _charges(workspace, student)) == 1
    assert len(await _requests(workspace, student)) == 1


async def test_a_targeted_proposal_is_the_whole_document_with_its_region_changed(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([REWRITTEN]))

    proposal = await _proposed(api, document_id, target={"type": "block", "index": 1})

    assert proposal["target"] == {"type": "block", "index": 1}
    assert proposal["content"]["blocks"] == [INTRO, REWRITTEN, PHASES]


async def test_a_proposal_that_could_not_be_written_is_refused_uncharged(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """Held to the write's own checks before it is kept: a citation of a passage that does not
    exist would be refused at accept, so it is refused now, and not charged."""
    document_id = await _create(api)
    cited = {
        "type": "paragraph",
        "runs": [
            {"text": "Cells divide.", "citation": {"chunk_id": str(uuid.uuid4()), "quote": "x"}}
        ],
    }
    answering.say(PURPOSE, _drafted([INTRO, cited]))

    refused = await _propose(api, document_id, key="ask-1")

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, refused.text
    assert refused.json()["error"]["code"] == "invalid_scope"
    [charge] = await _charges(workspace, student)
    assert charge.status is LedgerStatus.RELEASED
    assert await _open(api, document_id) == []
    [recorded] = await _requests(workspace, student)
    assert recorded.status is EditRequestStatus.REFUSED


async def test_idle_may_not_ask_for_a_proposal(
    api: httpx2.AsyncClient,
    workspace: WorkspaceRuntime,
    answering: Provider,
    identity: StubIdentityProvider,
) -> None:
    """Idle has the canvas, not drafting (§32.110) — the tier gate, not a usage block, and what
    `capabilities.writer_drafting` publishes."""
    idle = await signed_in_fresh(api, identity, "idle-writer")
    document_id = await _create(api, token="idle-writer")

    refused = await _propose(api, document_id, token="idle-writer")

    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.text
    assert refused.json()["error"]["code"] == "not_entitled"
    assert answering.bodies(PURPOSE) == []
    assert await _requests(workspace, idle) == []


async def test_a_key_names_one_ask(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """A key that named a written draft does not also name a proposal, nor a proposal about
    another document: either would hand the client another request's outcome."""
    document_id = await _create(api)
    other_id = await _create(api)
    answering.say(PURPOSE, _drafted([INTRO, REWRITTEN, PHASES]))
    drafted = await api.post(
        f"/v1/documents/{document_id}/drafts",
        json={"instruction": "Make it clearer."},
        headers={**bearer(TOKEN), "Idempotency-Key": "ask-1"},
    )
    assert drafted.status_code == status.HTTP_200_OK, drafted.text
    await _proposed(api, document_id, key="ask-2")

    for refused in (
        await _propose(api, document_id, key="ask-1"),
        await _propose(api, other_id, key="ask-2"),
        await api.post(
            f"/v1/documents/{document_id}/drafts",
            json={"instruction": "Make it clearer."},
            headers={**bearer(TOKEN), "Idempotency-Key": "ask-2"},
        ),
    ):
        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, refused.text
        assert refused.json()["error"]["details"]["code"] == "idempotency_key_reused"
    assert len(answering.bodies(PURPOSE)) == 2


# ------------------------------------------------------------------------------ accepting ---


async def test_accepting_writes_one_assistant_revision_and_is_idempotent(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([INTRO, REWRITTEN, PHASES]))
    proposal = await _proposed(api, document_id)

    accepted = await _accept(
        api, document_id, proposal["id"], if_match=str(proposal["base_version"])
    )

    assert accepted.status_code == status.HTTP_200_OK, accepted.text
    assert accepted.json()["content"] == proposal["content"]
    assert accepted.json()["version"] == proposal["base_version"] + 1
    newest, created = await _revisions(api, document_id)
    assert (newest["origin"], newest["instruction"]) == ("assistant", "Make it clearer.")
    assert (created["origin"], created["instruction"]) == ("user", None)
    [recorded] = await _requests(workspace, student)
    assert recorded.status is EditRequestStatus.APPLIED
    assert str(recorded.revision_id) == newest["id"]
    assert await _open(api, document_id) == []

    # Again: the document as it is, and nothing written twice — nor charged at all.
    again = await _accept(api, document_id, proposal["id"])
    assert again.status_code == status.HTTP_200_OK, again.text
    assert again.json() == accepted.json()
    assert len(await _revisions(api, document_id)) == 2
    assert len(await _charges(workspace, student)) == 1


async def test_part_of_a_proposal_may_be_accepted(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """The student kept their own second paragraph and took Eulen's new one: every block is one
    the document held or the proposal held, so it is written as Eulen's revision."""
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([INTRO, REWRITTEN, PHASES, ADDED]))
    proposal = await _proposed(api, document_id)
    chosen = {"blocks": [INTRO, DIVIDE, PHASES, ADDED]}

    accepted = await _accept(api, document_id, proposal["id"], content=chosen)

    assert accepted.status_code == status.HTTP_200_OK, accepted.text
    assert accepted.json()["content"] == chosen
    assert [revision["origin"] for revision in await _revisions(api, document_id)] == [
        "assistant",
        "user",
    ]


async def test_a_spreadsheets_whole_numbers_come_back_as_the_same_cells(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """A cell saved and a cell proposed as `5.0` and `2.0` are kept that way in the store, and a
    browser sends them back as `5` and `2`: the same cells, so the student's choice is accepted."""
    sheet = {"sheets": [{"name": "Data", "cells": {"A1": {"value": 5.0}, "B1": {"value": 1}}}]}
    document_id = await _create(api, kind="sheet", content=sheet)
    answering.say(PURPOSE, answer(json.dumps({"cells": {"B1": {"value": 2.0}}})))
    proposal = await _proposed(
        api, document_id, target={"type": "sheet_range", "tab": "Data", "range": "B1"}
    )
    stored_cells = (await _document(api, document_id))["content"]["sheets"][0]["cells"]
    assert repr(stored_cells["A1"]["value"]) == "5.0"
    assert repr(proposal["content"]["sheets"][0]["cells"]["B1"]["value"]) == "2.0"
    chosen = {"sheets": [{"name": "Data", "cells": {"A1": {"value": 5}, "B1": {"value": 2}}}]}

    accepted = await _accept(api, document_id, proposal["id"], content=chosen)

    assert accepted.status_code == status.HTTP_200_OK, accepted.text
    assert accepted.json()["content"]["sheets"][0]["cells"] == {
        "A1": {"value": 5},
        "B1": {"value": 2},
    }


async def test_an_accept_carrying_what_neither_side_holds_is_refused(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """A block the student wrote into the review and never saved is theirs, not Eulen's: it may
    not enter the history under `origin=assistant`."""
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([INTRO, REWRITTEN, PHASES]))
    proposal = await _proposed(api, document_id)
    foreign = {"type": "paragraph", "runs": [{"text": "Written during the review."}]}

    refused = await _accept(
        api, document_id, proposal["id"], content={"blocks": [INTRO, REWRITTEN, foreign]}
    )

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, refused.text
    error = refused.json()["error"]
    assert error["details"]["code"] == "content_not_proposed"
    assert "block 3" in error["details"]["reason"]
    assert (await _document(api, document_id))["content"] == DOCUMENT
    assert [proposal["id"] for proposal in await _open(api, document_id)] == [proposal["id"]]


async def test_a_proposal_cannot_be_accepted_into_a_document_that_moved_on(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([INTRO, REWRITTEN, PHASES]))
    proposal = await _proposed(api, document_id)

    # An `If-Match` the document is not at is refused before anything else is looked at.
    stale_header = await _accept(api, document_id, proposal["id"], if_match="99")
    assert stale_header.status_code == status.HTTP_409_CONFLICT

    saved = {"blocks": [INTRO, DIVIDE]}
    patched = await api.patch(
        f"/v1/documents/{document_id}", json={"content": saved}, headers=bearer(TOKEN)
    )
    assert patched.status_code == status.HTTP_200_OK, patched.text

    refused = await _accept(
        api, document_id, proposal["id"], if_match=str(patched.json()["version"])
    )

    assert refused.status_code == status.HTTP_409_CONFLICT, refused.text
    assert refused.json()["error"]["code"] == "version_conflict"
    assert (await _document(api, document_id))["content"] == saved
    # Still open, and listed so the client can say it is out of date and offer to discard it.
    [listed] = await _open(api, document_id)
    assert listed["base_version"] < patched.json()["version"]


async def test_a_dormant_spreadsheet_does_not_accept_a_proposal(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
    subscribe: Subscribe,
) -> None:
    """Accepting is an edit, gated as `PATCH` is (§10.8); discarding writes nothing and is not."""
    sheet = {"sheets": [{"name": "Data", "cells": {"A1": {"value": 1}}}]}
    document_id = await _create(api, kind="sheet", content=sheet)
    answering.say(PURPOSE, answer(json.dumps({"cells": {"A1": {"value": 2}}})))
    proposal = await _proposed(
        api, document_id, target={"type": "sheet_range", "tab": "Data", "range": "A1"}
    )
    assert proposal["content"]["sheets"][0]["cells"] == {"A1": {"value": 2}}
    await subscribe(student, Tier.IDLE)

    refused = await _accept(api, document_id, proposal["id"])

    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.text
    assert refused.json()["error"]["code"] == "not_entitled"
    assert (await _discard(api, document_id, proposal["id"])).status_code == (
        status.HTTP_204_NO_CONTENT
    )


# ----------------------------------------------------------------------------- discarding ---


async def test_discarding_is_idempotent_and_final(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([INTRO, REWRITTEN, PHASES]))
    proposal = await _proposed(api, document_id, key="ask-1")

    first = await _discard(api, document_id, proposal["id"])
    second = await _discard(api, document_id, proposal["id"])

    assert (first.status_code, second.status_code) == (
        status.HTTP_204_NO_CONTENT,
        status.HTTP_204_NO_CONTENT,
    )
    assert await _open(api, document_id) == []
    assert (await _document(api, document_id))["content"] == DOCUMENT
    refused = await _accept(api, document_id, proposal["id"])
    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert refused.json()["error"]["details"]["code"] == "proposal_discarded"
    # The retry of the ask is told what became of it, not asked again.
    retried = await _propose(api, document_id, key="ask-1")
    assert retried.json()["status"] == "discarded"
    assert len(answering.bodies(PURPOSE)) == 1


async def test_an_accepted_proposal_cannot_be_discarded(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([INTRO, REWRITTEN, PHASES]))
    proposal = await _proposed(api, document_id)
    assert (await _accept(api, document_id, proposal["id"])).status_code == status.HTTP_200_OK

    refused = await _discard(api, document_id, proposal["id"])

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert refused.json()["error"]["details"]["code"] == "proposal_applied"


# ------------------------------------------------------------------------- what is waiting ---


async def test_the_open_proposals_are_the_waiting_ones_of_a_live_document(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
    identity: StubIdentityProvider,
) -> None:
    document_id = await _create(api)
    answering.say(PURPOSE, _drafted([INTRO, REWRITTEN, PHASES]))
    accepted = await _proposed(api, document_id, instruction="First.")
    discarded = await _proposed(api, document_id, instruction="Second.")
    waiting = await _proposed(api, document_id, instruction="Third.")
    newest = await _proposed(api, document_id, instruction="Fourth.")
    await _discard(api, document_id, discarded["id"])
    assert (await _accept(api, document_id, accepted["id"])).status_code == status.HTTP_200_OK

    listed = await _open(api, document_id)

    # Newest first, and neither the accepted nor the discarded one.
    assert [proposal["id"] for proposal in listed] == [newest["id"], waiting["id"]]

    await signed_in_fresh(api, identity, "someone-else")
    foreign = await api.get(
        f"/v1/documents/{document_id}/proposals", headers=bearer("someone-else")
    )
    assert foreign.status_code == status.HTTP_404_NOT_FOUND
    other = await api.post(
        f"/v1/documents/{document_id}/proposals/{waiting['id']}/discard",
        headers=bearer("someone-else"),
    )
    assert other.status_code == status.HTTP_404_NOT_FOUND

    deleted = await api.delete(f"/v1/documents/{document_id}", headers=bearer(TOKEN))
    assert deleted.status_code == status.HTTP_204_NO_CONTENT
    gone = await api.get(f"/v1/documents/{document_id}/proposals", headers=bearer(TOKEN))
    assert gone.status_code == status.HTTP_404_NOT_FOUND
    assert (await _accept(api, document_id, waiting["id"])).status_code == (
        status.HTTP_404_NOT_FOUND
    )


async def test_a_proposal_of_another_document_is_not_this_ones(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document_id = await _create(api)
    other_id = await _create(api)
    answering.say(PURPOSE, _drafted([INTRO, REWRITTEN, PHASES]))
    proposal = await _proposed(api, document_id)

    refused = await _accept(api, other_id, proposal["id"])

    assert refused.status_code == status.HTTP_404_NOT_FOUND
    assert (await _document(api, other_id))["content"] == DOCUMENT


# --------------------------------------------------------- a draft written straight in ---


async def test_a_draft_made_from_a_version_the_student_saved_over_is_refused(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """The student saves while Eulen is answering. The answer was made from what the document
    held before that save, so writing it would silently replace the save: it is refused, and the
    student is not charged for it."""
    document_id = await _create(api)
    saved = {"blocks": [INTRO, DIVIDE, ADDED]}

    async def student_saves() -> None:
        patched = await api.patch(
            f"/v1/documents/{document_id}", json={"content": saved}, headers=bearer(TOKEN)
        )
        assert patched.status_code == status.HTTP_200_OK, patched.text

    answering.before(PURPOSE, student_saves)
    answering.say(PURPOSE, _drafted([INTRO, REWRITTEN, PHASES]))

    refused = await api.post(
        f"/v1/documents/{document_id}/drafts",
        json={"instruction": "Make it clearer."},
        headers=bearer(TOKEN),
    )

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, refused.text
    assert "changed" in refused.json()["error"]["details"]["reason"]
    assert (await _document(api, document_id))["content"] == saved
    [charge] = await _charges(workspace, student)
    assert charge.status is LedgerStatus.RELEASED
