"""What a turn reads of the student's own work: a Writer document named as its source (§10.6), and
what they recently got wrong on the course (§16.3)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx2
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.accounts.errors import ErrorCode
from eulen.accounts.models import Role, User
from eulen.chat import workspace_reads
from eulen.chat.workspace_reads import Miss, WrittenDocument
from eulen.data.engine import Database
from eulen.inference.wire import AttachmentState
from eulen.workspace import cards
from eulen.workspace.models import Card, CardKind, CardSetKind, Document, EditorKind
from tests.conftest import bearer, become, catalogue_course
from tests.eulen.chat.conftest import install
from tests.eulen.chat.test_turn_attachments import _Recorder
from tests.eulen.chat.test_turn_queue import TOKEN, _thread, student

__all__ = ["student"]  # the fixture this module requests

PRACTICE = "Can you quiz me for the exam?"
ESSAY = "Osmosis moves water across a membrane."


# --------------------------------------------------------------------------- the block ---


def test_the_block_says_what_was_missed_with_both_answers() -> None:
    block = workspace_reads.practice_block(
        [
            Miss(prompt="What moves in\n osmosis?", answer="Water", given="Salt"),
            Miss(prompt="Define a node", answer="A point of no movement", given=None),
        ]
    )

    assert block is not None
    assert "- What moves in osmosis? Right answer: Water. They answered: Salt." in block
    assert "- Define a node Right answer: A point of no movement." in block
    assert block.count("They answered") == 1
    assert block.startswith(workspace_reads.PRACTICE_OPEN)
    assert block.endswith(workspace_reads.PRACTICE_CLOSE)


def test_nothing_missed_writes_nothing() -> None:
    assert workspace_reads.practice_block([]) is None


def test_a_long_question_or_answer_is_cut_to_its_bound() -> None:
    block = workspace_reads.practice_block(
        [Miss(prompt="p" * 900, answer="a" * 900, given="g" * 900)]
    )

    assert block is not None
    assert max(block.count(letter * 60) for letter in "pag") == 2
    assert len(block) < 700


def test_a_named_document_is_attached_and_a_deleted_one_is_said_to_be_missing() -> None:
    kept, gone = uuid.uuid4(), uuid.uuid4()

    found = workspace_reads.attached(
        (gone, kept), [WrittenDocument(id=kept, title="Essay", text=ESSAY)]
    )

    assert [(file.id, file.state) for file in found] == [
        (str(gone), AttachmentState.UNREADABLE),
        (str(kept), AttachmentState.INCLUDED),
    ]
    assert (found[1].label, found[1].text) == ("Essay", ESSAY)


# --------------------------------------------------------------------------- the turn ---


async def _document(database: Database, owner: uuid.UUID) -> uuid.UUID:
    async with database.session() as session:
        document = Document(
            user_id=owner,
            kind=EditorKind.DOC,
            title="Membranes essay",
            content={"blocks": [{"type": "paragraph", "runs": [{"text": ESSAY}]}]},
        )
        session.add(document)
        await session.flush()
        return document.id


async def _send(
    api: httpx2.AsyncClient, thread_id: str, content: str, scope: dict[str, Any] | None = None
) -> httpx2.Response:
    body: dict[str, Any] = {"content": content}
    if scope is not None:
        body["scope"] = scope
    return await api.post(f"/v1/threads/{thread_id}/messages", json=body, headers=bearer(TOKEN))


def _named(document_id: uuid.UUID) -> dict[str, Any]:
    return {"kind": "document", "ids": [str(document_id)]}


async def test_a_turn_from_a_writer_document_carries_its_text(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """On the turn that names it, beside the question; the next turn names nothing and has none."""
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    document_id = await _document(runtime.database, uuid.UUID(student))
    thread_id = await _thread(api)

    response = await _send(api, thread_id, "Is this right?", _named(document_id))
    assert response.status_code == status.HTTP_200_OK, response.text
    later = await _send(api, thread_id, "Thanks")
    assert later.status_code == status.HTTP_200_OK, later.text

    first, second = recorder.streamed()
    asked = json.loads(first)["messages"][-1]["content"]
    assert "Is this right?" in asked
    assert "Membranes essay" in asked
    assert ESSAY in asked
    assert ESSAY not in second


async def test_a_document_that_is_not_the_students_is_refused(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    async with runtime.database.session() as session:
        stranger = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(stranger)
        await session.flush()
        stranger_id = stranger.id
    theirs = await _document(runtime.database, stranger_id)

    response = await _send(api, await _thread(api), "Is this right?", _named(theirs))

    assert response.json()["error"]["code"] == ErrorCode.SCOPE_UNAVAILABLE
    assert recorder.streamed() == []


async def _practised(database: Database, owner: uuid.UUID, course_id: uuid.UUID) -> None:
    """Two questions answered twice: one wrong then right, one wrong both times."""
    async with database.session() as session:
        made = await cards.create_set(
            session,
            owner,
            title="Waves",
            kind=CardSetKind.QUIZ,
            course_id=course_id,
            cards=[
                cards.NewCard(CardKind.SHORT_ANSWER, "What is a crest?", "The highest point"),
                cards.NewCard(CardKind.SHORT_ANSWER, "What is a node?", "A still point"),
            ],
        )
        set_id = made.id
        crest, node = await session.scalars(
            select(Card.id).where(Card.card_set_id == set_id).order_by(Card.order_index)
        )
    for answer in ("The lowest point", "The highest point"):
        async with database.session() as session:
            await cards.record_attempt(
                session,
                owner,
                set_id,
                {
                    crest: cards.Submitted(answer=answer),
                    node: cards.Submitted(answer="A moving point"),
                },
            )


async def test_an_exam_turn_about_a_course_is_told_what_was_last_missed_there(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """Only what is still wrong, only on a message about an exam, and only for that course."""
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    await become(runtime.database, student, Role.STUDENT)
    course_id = await catalogue_course(runtime.database)
    other = await catalogue_course(runtime.database, name_en="Optics", name_ar="البصريات")
    await _practised(runtime.database, uuid.UUID(student), course_id)

    for course, content in (
        (course_id, PRACTICE),
        (course_id, "What is a standing wave?"),
        (other, PRACTICE),
    ):
        thread_id = await _thread(api)
        scope = {"kind": "course", "ids": [str(course)]}
        sent = await _send(api, thread_id, content, scope)
        assert sent.status_code == status.HTTP_200_OK, sent.text

    practice, ordinary, elsewhere = recorder.streamed()
    assert "What is a node?" in practice
    assert "They answered: A moving point." in practice
    assert "What is a crest?" not in practice
    assert workspace_reads.PRACTICE_OPEN not in ordinary
    assert workspace_reads.PRACTICE_OPEN not in elsewhere


async def test_a_lecturer_is_not_told_of_practice(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """They examine others on the course. A researcher can't ask about one at all
    (`test_turn_course_scope`)."""
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    await become(runtime.database, student, Role.LECTURER)
    course_id = await catalogue_course(runtime.database)
    await _practised(runtime.database, uuid.UUID(student), course_id)

    scope = {"kind": "course", "ids": [str(course_id)]}
    sent = await _send(api, await _thread(api), PRACTICE, scope)
    assert sent.status_code == status.HTTP_200_OK, sent.text

    [asked] = recorder.streamed()
    assert workspace_reads.PRACTICE_OPEN not in asked
