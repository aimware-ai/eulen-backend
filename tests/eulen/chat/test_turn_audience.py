"""What each role's turn is told about who it is for (§8.3.1), through the whole turn.

`tests/eulen/inference/test_audience.py` holds the wording and the choice of it. This holds that a
turn actually carries it, in the right place and for the right person: one message about an exam,
sent word for word by a student, a lecturer, a researcher and an account with no role.
"""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status

from eulen.accounts.models import Role
from eulen.inference import audience
from eulen.inference.audience import Purpose
from tests.conftest import bearer, become
from tests.eulen.chat.conftest import install
from tests.eulen.chat.test_turn_attachments import _Recorder
from tests.eulen.chat.test_turn_queue import TOKEN, _thread, student

__all__ = ["student"]  # the fixture this module requests

pytestmark = pytest.mark.usefixtures("api_app")

ASKED = "Help me with the exam on sorting algorithms"


def _texts(body: str) -> list[str]:
    """Every message of one streamed request, as text."""
    messages: list[dict[str, Any]] = json.loads(body)["messages"]
    return [
        content if isinstance(content := message["content"], str) else json.dumps(content)
        for message in messages
    ]


@pytest.mark.parametrize("role", list(Role))
async def test_the_same_request_reaches_the_model_as_each_role_means_it(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str, role: Role
) -> None:
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    await become(runtime.database, student, role)
    thread_id = await _thread(api)

    response = await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": ASKED}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_200_OK, response.text
    *before, guidance, question = _texts(recorder.streamed()[-1])
    assert ASKED in question
    assert audience.GUIDANCE[role, Purpose.EXAM] in guidance
    assert any(audience.STANCES[role] in text for text in before[1:])
    # The system prompt is everyone's, and nobody else's stance or guidance is anywhere.
    everything = "\n".join((*before, guidance, question))
    assert audience.STANCES[role] not in before[0]
    for other in set(Role) - {role}:
        assert audience.STANCES[other] not in everything
        assert audience.GUIDANCE[other, Purpose.EXAM] not in everything


async def test_nothing_is_assumed_of_an_account_with_no_role(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    recorder = _Recorder()
    install(api_app, recorder)
    thread_id = await _thread(api)

    response = await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": ASKED}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_200_OK, response.text
    everything = "\n".join(_texts(recorder.streamed()[-1]))
    assert audience.GUIDANCE_OPEN not in everything
    assert not any(stance in everything for stance in audience.STANCES.values())
