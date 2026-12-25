"""No database connection is held while the model answers (`eulen/inference/metered.py`).

A process has ten connections and an answer takes minutes. A route that kept one for as long would
leave none for anybody else once ten students had asked for a draft, feedback or cards at once.

Against the real application on real Postgres and Redis, with one provider answered in-process.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx2
import pytest
from sqlalchemy.pool import QueuePool

from eulen.accounts.subscriptions import Subscription, Tier
from eulen.workspace.runtime import WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import Provider, answer, signed_in_fresh
from tests.eulen.workspace.test_reader import _upload

PURPOSE = "agent_task"
TOKEN = "patient-student"

CONTENT = {"blocks": [{"type": "paragraph", "runs": [{"text": "Cells divide."}]}]}
FEEDBACK = {
    "summary": "A clear start.",
    "criteria": [{"name": "Clarity", "level": "good", "reason": "Short sentences."}],
}
CARDS = {
    "title": "Cells",
    "cards": [{"kind": "flashcard", "prompt": "What divides?", "answer": "The cell"}],
}


@pytest.mark.parametrize(
    ("route", "answered"),
    [("drafts", CONTENT), ("proposals", CONTENT), ("feedback", FEEDBACK), ("cards", CARDS)],
)
async def test_no_connection_is_held_while_the_model_answers(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Callable[..., Awaitable[Subscription]],
    workspace: WorkspaceRuntime,
    answering: Provider,
    route: str,
    answered: dict[str, Any],
) -> None:
    student = await signed_in_fresh(api, identity, TOKEN)
    await subscribe(student, Tier.PLUS)
    created = await api.post(
        "/v1/documents",
        json={"kind": "doc", "title": "Essay", "content": CONTENT},
        headers=bearer(TOKEN),
    )
    document = created.json()["id"]
    sources = [str(await _upload(workspace, student))]
    path, body = {
        "drafts": (f"/v1/documents/{document}/drafts", {"instruction": "Make it clearer."}),
        "proposals": (
            f"/v1/documents/{document}/proposals",
            {"instruction": "Make it clearer.", "source_ids": sources},
        ),
        "feedback": (f"/v1/documents/{document}/feedback", {}),
        "cards": (
            "/v1/card-sets/generate",
            {"source": "document", "source_id": document, "kind": "flashcards", "count": 1},
        ),
    }[route]
    pool = workspace.database.engine.pool
    assert isinstance(pool, QueuePool)
    held: list[int] = []

    async def count() -> None:
        held.append(pool.checkedout())

    answering.before(PURPOSE, count)
    answering.say(PURPOSE, answer(json.dumps(answered)))

    response = await api.post(path, json=body, headers=bearer(TOKEN))

    assert response.is_success, response.text
    assert held == [0]
