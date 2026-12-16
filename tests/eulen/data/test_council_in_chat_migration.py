"""Migration 0088 makes Council a mode of Chat without stranding a past deliberation.

Every completed session posed before it gets a thread of its own, owned by its student and titled
with its question; its synthesis becomes that thread's answer, named on the session; it gets the
trail its stored calls describe, with no sentence invented for any step; and its "your session is
ready" leads to the answer. A session with no answer gets no thread, so no blank conversation.
The rollback drops what 0088 added and keeps the threads and messages, which are the students'
conversations now; upgrading again links the same rows rather than making second ones.

Against a database of its own, staged at 0087, for the reason `test_migrations.py` gives: a
downgrade drops what every other test depends on.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from alembic import command
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import create_async_engine

from config import get_settings
from tests.conftest import REPOSITORY_ROOT
from tests.eulen.data.test_migrations import (
    _columns,
    _config,
    _old_schema_user,
    _run,
    _tables,
    unmigrated_url,
)

__all__ = ["unmigrated_url"]  # the fixture this module requests

POSED = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
LABELS = ("precision", "lateral", "practical", "skeptic")
LONG_QUESTION = "Why " + "does the expansion of the universe accelerate " * 4 + "?"
NAMES = ("completed", "running", "queued", "failed", "small", "spoofed")


def _session(
    connection: Connection,
    user_id: uuid.UUID,
    *,
    question: str,
    status: str,
    takes: int = 0,
    reviews: int = 0,
    synthesis: str | None = None,
) -> uuid.UUID:
    identifier = uuid.uuid4()
    connection.execute(
        text(
            "INSERT INTO council_sessions"
            " (id, user_id, question, status, reasoning_effort, skills, applied_skills,"
            "  created_at, finished_at)"
            " VALUES (:id, :user_id, :question, :status, 'high', '{}', :applied, :posed, :ended)"
        ),
        {
            "id": identifier,
            "user_id": user_id,
            "question": question,
            "status": status,
            "applied": ["apa"] if synthesis is not None else None,
            "posed": POSED,
            "ended": POSED + timedelta(minutes=3) if status != "running" else None,
        },
    )
    rows = [("take", position) for position in range(takes)]
    rows += [("review", position) for position in range(reviews)]
    rows += [("synthesis", 0)] if synthesis is not None else []
    for stage, position in rows:
        connection.execute(
            text(
                "INSERT INTO council_takes (id, session_id, stage, position, agent_role, content)"
                " VALUES (:id, :session_id, :stage, :position, :role, :content)"
            ),
            {
                "id": uuid.uuid4(),
                "session_id": identifier,
                "stage": stage,
                "position": position,
                "role": LABELS[position] if stage != "synthesis" else None,
                "content": synthesis if stage == "synthesis" else f"{stage} {position}",
            },
        )
    return identifier


def _stage(connection: Connection) -> dict[str, Any]:
    """Four past deliberations of one student, and the notice the completed one raised, at 0087."""
    user = _old_schema_user(connection)
    sessions = {
        "completed": _session(
            connection,
            user.id,
            question="  Is dark matter\n a particle?  ",
            status="completed",
            takes=4,
            reviews=4,
            synthesis="Probably, though the evidence is indirect.",
        ),
        "running": _session(
            connection, user.id, question="Is P equal to NP?", status="running", takes=2
        ),
        "queued": _session(connection, user.id, question="And then?", status="queued"),
        "failed": _session(
            connection, user.id, question="Why?", status="failed", takes=4, reviews=2
        ),
        # A deployment with a smaller panel: its ended sessions show the panel they had.
        "small": _session(
            connection,
            user.id,
            question=LONG_QUESTION,
            status="completed",
            takes=2,
            reviews=2,
            synthesis="It is constant.",
        ),
        # A question carrying a bidi override, a control and an isolate: its title, like any
        # title `chat.titles.safe` writes, carries none of them.
        "spoofed": _session(
            connection,
            user.id,
            question="‮Is it real?⁦",
            status="completed",
            takes=1,
            reviews=1,
            synthesis="Yes.",
        ),
    }
    connection.execute(
        text(
            "INSERT INTO notifications (id, user_id, category, payload)"
            " VALUES (:id, :user_id, 'council_ready', CAST(:payload AS jsonb))"
        ),
        {
            "id": uuid.uuid4(),
            "user_id": user.id,
            "payload": json.dumps({"council_session_id": str(sessions["completed"])}),
        },
    )
    return {"user": user.id, **sessions}


def _sessions(connection: Connection) -> dict[uuid.UUID, dict[str, Any]]:
    rows = connection.execute(
        text("SELECT id, thread_id, message_id, trail_seq FROM council_sessions")
    ).mappings()
    return {row["id"]: dict(row) for row in rows}


def _threads(connection: Connection, user_id: uuid.UUID) -> dict[uuid.UUID, dict[str, Any]]:
    rows = connection.execute(
        text(
            "SELECT id, title, title_generated, created_at, last_activity_at FROM threads"
            " WHERE user_id = :user_id"
        ),
        {"user_id": user_id},
    ).mappings()
    return {row["id"]: dict(row) for row in rows}


def _messages(connection: Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        text(
            "SELECT id, thread_id, parent_message_id, role::text AS role, author_user_id,"
            " content, branch_root_id, sequence, skills FROM messages"
        )
    ).mappings()
    return [dict(row) for row in rows]


def _trail(connection: Connection, session_id: uuid.UUID) -> list[tuple[int, str, Any, Any]]:
    rows = connection.execute(
        text(
            "SELECT seq, kind, perspective, data FROM council_trail_items"
            " WHERE session_id = :id ORDER BY seq"
        ),
        {"id": session_id},
    )
    return [(row[0], row[1], row[2], row[3]) for row in rows]


def _panel(size: int) -> dict[str, Any]:
    return {
        "perspectives": [
            {"id": str(position), "label": LABELS[position % 4]} for position in range(size)
        ]
    }


async def test_every_past_deliberation_lands_in_a_thread_of_its_own_and_survives_a_rollback(
    unmigrated_url: str,
) -> None:
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0087")
            staged = await connection.run_sync(_stage)

            await connection.run_sync(_run, "0088")
            sessions = await connection.run_sync(_sessions)
            threads = await connection.run_sync(_threads, staged["user"])
            messages = await connection.run_sync(_messages)
            trails = {name: await connection.run_sync(_trail, staged[name]) for name in NAMES}
            notice = (
                await connection.execute(text("SELECT payload FROM notifications"))
            ).scalar_one()

            await connection.run_sync(_run, "0087", downgrade=True)
            tables_after = await connection.run_sync(_tables)
            columns_after = await connection.run_sync(_columns, "council_sessions")
            threads_after = await connection.run_sync(_threads, staged["user"])
            messages_after = await connection.run_sync(_messages)

            await connection.run_sync(_run, "0088")
            sessions_again = await connection.run_sync(_sessions)
            threads_again = await connection.run_sync(_threads, staged["user"])
            messages_again = await connection.run_sync(_messages)
            trails_again = {name: await connection.run_sync(_trail, staged[name]) for name in NAMES}
            notice_again = (
                await connection.execute(text("SELECT payload FROM notifications"))
            ).scalar_one()
    finally:
        await engine.dispose()

    # A thread of its own for every completed session, its student's, titled with its question on
    # one line — and none for a session with no answer: no blank conversation in the list.
    answered = ("completed", "small", "spoofed")
    assert len(threads) == 3
    assert {sessions[staged[name]]["thread_id"] for name in answered} == set(threads)
    assert threads[sessions[staged["spoofed"]]["thread_id"]]["title"] == "Is it real?"
    assert all(
        sessions[staged[name]]["thread_id"] is None for name in ("running", "queued", "failed")
    )
    completed_thread = threads[sessions[staged["completed"]]["thread_id"]]
    assert completed_thread["title"] == "Is dark matter a particle?"
    assert completed_thread["title_generated"] is True
    assert completed_thread["created_at"] == POSED
    assert completed_thread["last_activity_at"] == POSED + timedelta(minutes=3)
    long_title = threads[sessions[staged["small"]]["thread_id"]]["title"]
    assert len(long_title) == 80 and long_title.endswith("…")
    assert long_title[:-1] == " ".join(LONG_QUESTION.split())[:79]

    # A completed session's synthesis is its thread's one message, an answer by its student.
    [message] = [found for found in messages if found["content"].startswith("Probably")]
    assert len(messages) == 3
    assert message["id"] == sessions[staged["completed"]]["message_id"]
    assert message["thread_id"] == sessions[staged["completed"]]["thread_id"]
    assert message["role"] == "assistant"
    assert message["author_user_id"] == staged["user"]
    assert message["content"] == "Probably, though the evidence is indirect."
    assert message["parent_message_id"] is None
    assert (message["branch_root_id"], message["sequence"]) == (message["id"], 0)
    assert message["skills"] == ["apa"]
    assert all(
        sessions[staged[name]]["message_id"] is None for name in ("running", "queued", "failed")
    )
    assert trails["small"][0][3] == _panel(2)
    assert [kind for _, kind, _, _ in trails["small"]] == (
        ["convened"] + ["take"] * 2 + ["review"] * 2 + ["writing"]
    )

    # The trail its stored work describes, contiguous from 1, with no sentence invented.
    completed = trails["completed"]
    assert [seq for seq, *_ in completed] == list(range(1, 11))
    assert [(kind, perspective) for _, kind, perspective, _ in completed] == (
        [("convened", None)]
        + [("take", position) for position in range(4)]
        + [("review", position) for position in range(4)]
        + [("writing", None)]
    )
    assert completed[0][3] == _panel(4)
    assert all(data == {"conclusion": None} for _, kind, _, data in completed if kind == "take")
    assert all(data == {"note": None} for _, kind, _, data in completed if kind == "review")
    assert completed[-1][3] == {}
    assert sessions[staged["completed"]]["trail_seq"] == 10
    # Every other session is left as the application will find it: no trail rebuilt.
    for name in ("running", "queued", "failed"):
        assert trails[name] == [] and sessions[staged[name]]["trail_seq"] == 0, name

    # A past "your session is ready" leads to the answer.
    assert notice == {
        "council_session_id": str(staged["completed"]),
        "message_id": str(message["id"]),
    }

    # The rollback drops what 0088 added and keeps the students' conversations.
    assert "council_trail_items" not in tables_after
    assert not {"thread_id", "message_id", "trail_seq"} & columns_after
    assert threads_after == threads
    assert messages_after == messages

    # Upgrading again links the same rows: nothing made twice.
    assert threads_again == threads
    assert messages_again == messages
    assert sessions_again == sessions
    assert trails_again == trails
    assert notice_again == notice


def test_the_migration_and_its_offline_sql_are_ascii(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No invisible or bidirectional character hides in what an operator reviews: the source and
    the SQL `alembic upgrade 0087:0088 --sql` renders are plain ASCII, so a console in any code
    page shows exactly what runs (the characters a title must lose are written as escapes)."""
    source = REPOSITORY_ROOT / "eulen/data/migrations/versions/0088_council_in_chat.py"
    assert source.read_text(encoding="utf-8").isascii()
    monkeypatch.setenv("DATABASE_URL", "postgresql://eulen:secret@unreachable.invalid/eulen")
    get_settings.cache_clear()
    try:
        command.upgrade(_config(), "0087:0088", sql=True)
    finally:
        get_settings.cache_clear()

    emitted = capsys.readouterr().out
    assert "council_trail_items" in emitted
    assert "ix_council_sessions_undelivered" in emitted
    assert emitted.isascii()
