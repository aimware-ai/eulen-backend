"""What a turn carries of the person's university (§8.3.2), through the whole turn.

`tests/eulen/inference/test_campus.py` holds which messages ask and what is chosen. This holds that
the turn delivers it: from the asker's own university or the one they name, beside the question,
and nowhere it was not asked for.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status

from eulen.accounts.models import Role, University, User
from eulen.accounts.reference import normalise
from eulen.data.engine import Database
from eulen.inference import campus
from tests.conftest import bearer, become
from tests.eulen.accounts.test_handbook import _book
from tests.eulen.chat.conftest import install
from tests.eulen.chat.test_turn_attachments import _Recorder
from tests.eulen.chat.test_turn_audience import _texts
from tests.eulen.chat.test_turn_queue import TOKEN, _thread, student

__all__ = ["student"]  # the fixture this module requests

pytestmark = pytest.mark.usefixtures("api_app")

RULES = {"Northfield University": "15%", "Southvale University": "20%"}


async def _attends_northfield(database: Database, user_id: str) -> None:
    async with database.session() as session:
        for name, limit in RULES.items():
            book = _book()
            said = f"Missing over {limit} of a course's hours bars you from its final."
            fact: dict[str, Any] = {**book["facts"][0], "says": said}
            row = University(
                match_key=normalise(name),
                canonical_name_en=name,
                curated=True,
                handbook={**book, "facts": [fact]},
            )
            session.add(row)
            await session.flush()
            if name == "Northfield University":
                user = await session.get(User, uuid.UUID(user_id))
                assert user is not None
                user.university_id = row.id


@pytest.mark.parametrize(
    ("asked", "told", "untold"),
    [
        ("How many absences are allowed before I'm barred?", "15%", "20%"),
        ("كم نسبة الغياب المسموحة بالمادة؟", "15%", "20%"),
        ("What is the absence limit at Southvale University?", "20%", "15%"),
        ("Explain how mitosis separates chromosomes", None, "%"),
    ],
)
async def test_a_turn_is_told_the_rule_of_the_university_it_asks_about(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: str,
    asked: str,
    told: str | None,
    untold: str,
) -> None:
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    await become(runtime.database, student, Role.STUDENT)
    await _attends_northfield(runtime.database, student)
    thread_id = await _thread(api)

    response = await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": asked}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_200_OK, response.text
    system, *rest = _texts(recorder.streamed()[-1])
    marker = campus.OPEN.rsplit("}", maxsplit=1)[1]
    blocks = [text for text in rest if marker in text]
    assert marker not in system
    if told is None:
        assert blocks == []
        return
    assert len(blocks) == 1
    assert f"Missing over {told}" in blocks[0]
    assert f"Missing over {untold}" not in "\n".join(rest)
    assert "لا يسمح للطالب" not in blocks[0]
    # Beside the question: nothing of the conversation or the person comes after it.
    assert rest.index(blocks[0]) >= len(rest) - 3
