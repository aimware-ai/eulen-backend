"""What a program asked for with a key never appears in the app, and nothing is learnt from it
(§16.7).

**Every route is asked, not a list of them.** The sweeps below take their routes from the
application, as `test_authorization` does, so a route added later that reads conversations is
covered the day it is mounted. What is looked for is a word that is only in the Kit's work, and the
ids of that work. The control puts the same word in a conversation held in the app, and requires the
sweep to find it on every surface that reads one: a reader that forgot `chat.service.in_app` would
find the Kit's the same way.

What no route shows is asked directly: the streak, the weekly recap, the jobs that follow an answer,
the account's own stream, and what a later turn of the app's is given.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

import httpx2
import pytest
from sqlalchemy import select, update

from eulen.accounts.models import Language, Role
from eulen.agent.models import CouncilSession, DeepResearchRun
from eulen.chat import jobs as chat_jobs
from eulen.chat import service
from eulen.chat.attachments import Attachment
from eulen.chat.models import Generation, Message, MessageCitation, MessageRole, Thread, TurnRequest
from eulen.knowledge.models import CorpusDocument
from eulen.memory.models import UserMemory
from eulen.retention import recap, streak
from eulen.services.models import Notification
from eulen.workspace.models import Card, CardSet, Document, DocumentRevision
from tests.conftest import bearer, become, catalogue_course
from tests.eulen.accounts.test_authorization import MOUNTED, MountedRoute
from tests.eulen.agent.conftest import runtime_of
from tests.eulen.chat.conftest import InlineQueue, recorded
from tests.eulen.kit.conftest import TOKEN, Kit, add_paper
from tests.eulen.kit.test_answers import (
    CITED,
    script_cards,
    script_council,
    script_draft,
    script_research,
    through_chat,
)
from tests.eulen.kit.test_knows_me import Listening

KitFor = Callable[..., Awaitable[Kit]]

MARK: Final = "Kitmarkword"
QUESTION: Final = f"{MARK}: how does a cell divide?"

READERS: Final = [
    route for route in MOUNTED if route.path.startswith("/v1/") and "GET" in route.methods
]
NAMED: Final = [route for route in MOUNTED if route.path.startswith("/v1/") and "{" in route.path]
LISTS: Final = [
    route
    for route in READERS
    if "{" not in route.path
    and not route.path.endswith("/stream")
    and route.path not in ("/v1/events", "/v1/kit/keys", "/v1/kit/usage")
]
"""Every list and page of the app, without the streams, which are read as streams below."""

SHOWING: Final = frozenset(
    {"/v1/threads", "/v1/threads/search", "/v1/dashboard", "/v1/course-activity"}
)
"""Where a conversation of the app's is listed."""


@pytest.fixture
def model() -> Listening:
    return Listening()


async def everything(kit: Kit) -> None:
    """Ask for every experience once, all about the word."""
    await add_paper(kit)
    await through_chat(kit, "eulen", QUESTION)
    script_research(kit, CITED)
    await through_chat(kit, "eulen-deep-research", QUESTION)
    kit.model.answers.clear()
    script_council(kit, f"{MARK} divides.")
    await through_chat(kit, "eulen-council", QUESTION)
    kit.model.answers.clear()
    script_draft(kit, MARK, "It divides.")
    await through_chat(kit, "eulen-writer", QUESTION)
    kit.model.answers.clear()
    script_cards(kit, "flashcards")
    await through_chat(kit, "eulen-flashcards", f"{MARK}: one cell becomes two when it divides.")
    await kit.openai.files.create(
        file=(f"{MARK}.txt", f"{MARK} divides.".encode(), "text/plain"), purpose="user_data"
    )
    await InlineQueue.settle()


async def dress(kit: Kit, course_id: uuid.UUID) -> None:
    """Give the account's conversations what a reader might look for before it shows one: a title,
    a course, a date. The Kit gives its own none of these, and a reader that only looked for a
    title would otherwise pass without knowing what the conversation is."""
    async with kit.runtime.database.session() as session:
        await session.execute(
            update(Thread)
            .where(Thread.user_id == kit.user_id)
            .values(title=f"{MARK} title", course_id=course_id)
        )


async def shown(api: httpx2.AsyncClient, course_id: uuid.UUID) -> dict[str, str]:
    """Every list and page of the app, as its owner reads it."""
    found = {}
    for route in LISTS:
        response = await api.get(
            route.path,
            params={"q": MARK, "query": MARK, "course_id": str(course_id)},
            headers=bearer(TOKEN),
        )
        found[route.path] = response.text
    return found


async def test_no_list_or_page_of_the_app_shows_the_kits_work(
    kit: Kit, api: httpx2.AsyncClient
) -> None:
    course_id = await catalogue_course(kit.runtime.database)
    await become(kit.runtime.database, kit.user_id, Role.STUDENT)
    await everything(kit)
    await dress(kit, course_id)

    found = await shown(api, course_id)

    assert [path for path, text in found.items() if MARK in text or str(course_id) in text] == []


async def test_the_same_lists_do_show_the_apps_own(kit: Kit, api: httpx2.AsyncClient) -> None:
    """The control."""
    course_id = await catalogue_course(kit.runtime.database)
    await become(kit.runtime.database, kit.user_id, Role.STUDENT)
    await ask_in_the_app(kit, api, QUESTION)
    await dress(kit, course_id)

    found = await shown(api, course_id)

    showing = {path for path, text in found.items() if MARK in text or str(course_id) in text}
    assert showing >= SHOWING


async def ask_in_the_app(kit: Kit, api: httpx2.AsyncClient, question: str) -> uuid.UUID:
    opened = await api.post("/v1/threads", headers=bearer(TOKEN))
    thread = opened.json()["id"]
    answered = await api.post(
        f"/v1/threads/{thread}/messages", json={"content": question}, headers=bearer(TOKEN)
    )
    assert answered.status_code < 300, answered.text
    await InlineQueue.settle()
    return uuid.UUID(thread)


async def ids_of(kit: Kit) -> dict[str, str]:
    """An id of each thing the Kit's work made."""
    async with kit.runtime.database.session() as session:
        made = {
            "thread_id": select(Thread.id).join(DeepResearchRun),
            "message_id": select(Message.id).where(Message.role == MessageRole.ASSISTANT),
            "request_id": select(TurnRequest.id),
            "generation_id": select(Generation.id),
            "run_id": select(DeepResearchRun.id),
            "session_id": select(CouncilSession.id),
            "attachment_id": select(Attachment.id),
            "citation_id": select(MessageCitation.id),
        }
        return {name: str(await session.scalar(query.limit(1))) for name, query in made.items()}


async def test_nothing_of_the_kits_work_can_be_opened_by_its_id(
    kit: Kit, api: httpx2.AsyncClient
) -> None:
    """Every route that names one thing, asked for the Kit's: absent, whatever the method."""
    await everything(kit)
    made = await ids_of(kit)
    assert "None" not in made.values()

    asked, opened = 0, []
    for route in NAMED:
        names = [name for name in route.route.param_convertors if name in made]
        if not names or route.path.startswith("/v1/kit/"):
            continue
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            response = await api.request(
                method, _filled(route, made), json=_body(method, route), headers=bearer(TOKEN)
            )
            asked += 1
            if response.status_code != 404 or MARK in response.text:
                opened.append(f"{method} {route.path}: {response.status_code} {response.text}")
    assert "\n".join(opened) == ""
    assert asked > 20


def _filled(route: MountedRoute, made: dict[str, str]) -> str:
    path = route.path
    for name in route.route.param_convertors:
        path = path.replace(f"{{{name}}}", made.get(name, str(uuid.uuid4())))
    return path


def _body(method: str, route: MountedRoute) -> dict[str, Any] | None:
    """A body the route takes, so that what it answers is about the id."""
    return BODIES.get((method, route.path), {} if route.route.body_field is not None else None)


BODIES: Final[dict[tuple[str, str], dict[str, Any]]] = {
    ("PATCH", "/v1/threads/{thread_id}"): {"title": "Mine"},
    ("POST", "/v1/threads/{thread_id}/messages"): {"content": "And then?"},
    ("PATCH", "/v1/messages/{message_id}"): {"content": "And then?"},
    ("PUT", "/v1/messages/{message_id}/feedback"): {"rating": "helpful"},
    ("PUT", "/v1/attachments/{attachment_id}/position"): {
        "page": 1,
        "read_at": "2026-12-01T00:00:00Z",
    },
    ("PATCH", "/v1/turn-requests/{request_id}"): {"content": "And then?"},
    ("POST", "/v1/threads/{thread_id}/deep-research"): {"query": "Cells", "confirmed": True},
    ("POST", "/v1/threads/{thread_id}/council"): {"question": "Cells"},
    ("POST", "/v1/threads/{thread_id}/missed"): {
        "reviewed_through": str(uuid.uuid4()),
        "missed": [{"said": "Three", "prompt": "What divides?", "answer": "A cell"}],
    },
}
"""What the routes that read a body need in one. A route added here later answers `422` until it
is given its own, and the test says so."""


def _naming(made: dict[str, str]) -> list[tuple[str, dict[str, Any]]]:
    """Every request of the app that names a conversation, its work or a file in its body, made to
    name the Kit's."""
    file, message, council = made["attachment_id"], made["message_id"], made["session_id"]
    passage = {"kind": "attachment", "id": file}
    card = {"kind": "flashcard", "prompt": "What divides?", "answer": "A cell"}
    words = {"page": 1, "text": f"{MARK} divides."}
    asked = f"/v1/threads/{made['own_thread']}/messages"
    return [
        *(
            ("/v1/exports", {"subject_kind": kind, "subject_id": named, "format": written})
            for kind, named, written in (
                ("council_session", council, "docx"),
                ("message", message, "docx"),
                ("document", file, "docx"),
                ("library_item", file, "bibtex"),
            )
        ),
        (asked, {"content": "Hm?", "attachment_ids": [file]}),
        (asked, {"content": "Hm?", "scope": {"kind": "attachment", "ids": [file]}}),
        (asked, {"content": "Hm?", "scope": {"kind": "document", "ids": [file]}}),
        ("/v1/library/items/bookmark", {"document_id": file}),
        ("/v1/library/items/passage", {"file": passage, **words}),
        ("/v1/documents/from-message", {"message_id": message}),
        *(
            ("/v1/card-sets/generate", {"source": source, "source_id": named, "kind": "flashcards"})
            for source, named in (("message", message), ("library_item", file))
        ),
        (
            "/v1/card-sets",
            {
                "title": "Cells",
                "kind": "flashcards",
                "cards": [card | {"passage": passage | words}],
            },
        ),
    ]


async def test_nor_named_in_a_request(kit: Kit, api: httpx2.AsyncClient) -> None:
    await everything(kit)
    made = await ids_of(kit)
    made["own_thread"] = str(await ask_in_the_app(kit, api, "How are you?"))
    opened = []
    for path, body in _naming(made):
        response = await api.post(path, json=body, headers=bearer(TOKEN))
        code = response.json().get("error", {}).get("code")
        if code not in ("not_found", "scope_unavailable") or MARK in response.text:
            opened.append(f"{path} {body}: {response.status_code} {response.text}")
    assert "\n".join(opened) == ""


async def test_a_draft_and_cards_are_handed_over_and_kept_nowhere(kit: Kit) -> None:
    """Writing for a program puts nothing in the person's Writer or among their cards."""
    await everything(kit)

    async with kit.runtime.database.session() as session:
        for stored in (Document, DocumentRevision, CardSet, Card):
            assert (await session.scalars(select(stored.id))).all() == []


class TestWhatIsCounted:
    async def test_neither_a_streak_nor_a_recap(self, kit: Kit) -> None:
        course_id = await catalogue_course(kit.runtime.database)
        await everything(kit)
        await dress(kit, course_id)
        now = datetime.now(UTC)
        today = date(now.year, now.month, now.day)

        async with kit.runtime.database.session() as session:
            turns = await streak.qualifying_turns(
                session, kit.user_id, since=now - timedelta(days=1), until=now + timedelta(days=1)
            )
            current = await streak.current(session, kit.user_id, at=now, timezone_name=None)
            days = await streak.active_days(
                session, kit.user_id, since=today - timedelta(days=2), until=today
            )
        assert turns == 0
        assert current.days == 0
        assert days == ()

    async def test_an_active_week_names_only_the_apps_conversations(
        self, kit: Kit, api: httpx2.AsyncClient
    ) -> None:
        """A recap exists, for a week with an answer in the app, and tells nothing of the Kit's."""
        ours = await catalogue_course(kit.runtime.database, name_en="Apps Course", code="APP 1")
        theirs = await catalogue_course(kit.runtime.database, name_en="Kits Course", code="KIT 1")
        await through_chat(kit, "eulen", QUESTION)
        mine = await ask_in_the_app(kit, api, "What is osmosis?")
        async with kit.runtime.database.session() as session:
            await session.execute(
                update(Thread)
                .where(Thread.user_id == kit.user_id)
                .values(title=MARK, course_id=theirs)
            )
            await session.execute(
                update(Thread).where(Thread.id == mine).values(title="Osmosis", course_id=ours)
            )
        today = datetime.now(UTC).date()
        async with kit.runtime.database.session() as session:
            await streak.record_turn(session, kit.user_id, at=datetime.now(UTC), timezone_name=None)
            facts = await recap.collect(
                session,
                kit.user_id,
                week_start=today - timedelta(days=6),
                week_end=today,
                include_tasks=False,
                language=Language.EN,
            )
        assert facts is not None
        told = repr(facts)
        assert "Osmosis" in told
        assert "Apps Course" in told
        assert MARK not in told
        assert "Kits Course" not in told


class TestWhatFollowsAnAnswer:
    async def test_no_job_is_queued_for_one(self, kit: Kit) -> None:
        queue: Any = kit.runtime.queue
        assert isinstance(queue, InlineQueue)

        await through_chat(kit, "eulen", QUESTION)
        await InlineQueue.settle()

        following = {name for name, _arguments, _queue in queue.jobs if name in AFTER}
        assert following == set()

    async def test_and_one_that_was_does_nothing(self, kit_for: KitFor) -> None:
        """Even for a key that knows its owner: knowing is not learning."""
        kit = await kit_for(knows_me=True)
        await through_chat(kit, "eulen", f"{MARK}: remember that I study biology.")
        await InlineQueue.settle()
        async with kit.runtime.database.session() as session:
            asked = await session.scalar(select(Message.id).where(Message.role == MessageRole.USER))
            said = await session.scalar(
                select(Message.id).where(Message.role == MessageRole.ASSISTANT)
            )
        assert isinstance(kit.model, Listening)
        kit.model.heard.clear()
        ctx = {chat_jobs.STATE_KEY: kit.runtime}

        outcomes = [
            await chat_jobs.extract_memory(ctx, str(asked)),
            await chat_jobs.maintain_work_record(ctx, str(said)),
            await chat_jobs.generate_title(ctx, str(said)),
            await chat_jobs.generate_follow_ups(ctx, str(said)),
        ]

        assert set(outcomes) <= {"not_a_candidate", "skipped"}
        assert kit.model.heard == []
        async with kit.runtime.database.session() as session:
            assert (await session.scalars(select(UserMemory))).all() == []
            assert await session.scalar(select(Thread.title)) is None

    async def test_nobody_is_notified(self, kit: Kit) -> None:
        await everything(kit)

        async with kit.runtime.database.session() as session:
            assert (await session.scalars(select(Notification))).all() == []
        notifications = runtime_of(kit.app).notifications
        assert await recorded(notifications, str(kit.user_id)) == []


AFTER: Final = frozenset(
    {
        chat_jobs.extract_memory.__qualname__,
        chat_jobs.maintain_work_record.__qualname__,
        chat_jobs.generate_title.__qualname__,
        chat_jobs.generate_follow_ups.__qualname__,
        "record_study_activity",
    }
)


class TestWhatTheAppIsToldLater:
    async def test_not_what_was_said_to_a_program(self, kit: Kit, api: httpx2.AsyncClient) -> None:
        """A turn is given what bears on it from the person's earlier conversations."""
        await through_chat(kit, "eulen", QUESTION)
        assert isinstance(kit.model, Listening)
        kit.model.heard.clear()
        await ask_in_the_app(kit, api, "How does a cell divide?")
        assert MARK not in kit.model.said()

        # The control: the same words, said in the app.
        await ask_in_the_app(kit, api, QUESTION)
        kit.model.heard.clear()
        await ask_in_the_app(kit, api, "How does a cell divide?")
        assert MARK in kit.model.said()

    async def test_nor_what_is_in_a_file_a_program_brought(
        self, kit: Kit, api: httpx2.AsyncClient
    ) -> None:
        """Until the person brings that file themselves."""
        text = f"How does a cell divide? One cell becomes two, says {MARK}.".encode()
        brought = await kit.openai.files.create(file=("cells.txt", text), purpose="user_data")
        assert brought.id
        await InlineQueue.settle()
        async with kit.runtime.database.session() as session:
            await session.execute(
                update(CorpusDocument).values(licence_cleared_at=datetime.now(UTC))
            )
            assert await session.scalar(select(Attachment.kit_key_id)) == kit.key_id
        assert isinstance(kit.model, Listening)
        kit.model.heard.clear()
        await ask_in_the_app(kit, api, "How does a cell divide?")
        assert MARK not in kit.model.said()

        async with kit.runtime.database.session() as session:
            row = (await session.scalars(select(Attachment))).one()
            body = {
                "filename": row.filename,
                "mime": row.mime,
                "bytes": row.bytes,
                "sha256": row.sha256,
            }
        again = await api.post("/v1/attachments", json=body, headers=bearer(TOKEN))
        assert again.status_code < 300, again.text
        assert again.json()["id"] != str(row.id)
        await InlineQueue.settle()
        async with kit.runtime.database.session() as session:
            await session.execute(
                update(CorpusDocument).values(licence_cleared_at=datetime.now(UTC))
            )
        kit.model.heard.clear()
        await ask_in_the_app(kit, api, "How does a cell divide?")
        assert MARK in kit.model.said()


async def test_the_reads_other_blocks_make_leave_it_out(kit: Kit) -> None:
    """The reads a notification, a task and a card go through, which have no route of their own."""
    await through_chat(kit, "eulen", QUESTION)
    async with kit.runtime.database.session() as session:
        said = (await session.scalars(select(Message.id))).all()
        assert said
        assert await service.readable_messages(session, said, kit.user_id, entitled=True) == {}
        assert await service.openable_threads(session, said, kit.user_id, entitled=True) == {}
