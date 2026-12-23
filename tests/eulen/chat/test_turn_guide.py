"""What a turn carries of how Eulen is used (§8.3.3), through the whole turn.

`tests/eulen/inference/test_guide.py` holds which messages ask and what each is told.
"""

from __future__ import annotations

import uuid

import httpx2
import pytest
from fastapi import FastAPI, status

from eulen.accounts.models import Language, User
from eulen.inference import guide
from tests.conftest import bearer
from tests.eulen.chat.conftest import install
from tests.eulen.chat.test_turn_attachments import _Recorder
from tests.eulen.chat.test_turn_audience import _texts
from tests.eulen.chat.test_turn_queue import TOKEN, _thread, student

__all__ = ["student"]  # the fixture this module requests

pytestmark = pytest.mark.usefixtures("api_app")


@pytest.mark.parametrize(
    ("asked", "place"),
    [
        # Written in English on an Arabic screen: the place is named as that screen shows it.
        ("How do I delete my account?", "الإعدادات > الحساب > حذف الحساب"),
        ("Explain how mitosis separates chromosomes", None),
    ],
)
async def test_a_turn_names_the_place_as_their_own_screen_does(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str, asked: str, place: str | None
) -> None:
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    async with runtime.database.session() as session:
        user = await session.get(User, uuid.UUID(student))
        assert user is not None
        user.preferred_language = Language.AR
    thread_id = await _thread(api)

    response = await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": asked}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_200_OK, response.text
    system, *rest = _texts(recorder.streamed()[-1])
    assert guide.OPEN not in system
    blocks = [text for text in rest if guide.OPEN in text]
    if place is None:
        assert blocks == []
        return
    assert len(blocks) == 1
    assert place in blocks[0]
    # Beside the question: nothing of the conversation or the person comes after it.
    assert rest.index(blocks[0]) >= len(rest) - 2
