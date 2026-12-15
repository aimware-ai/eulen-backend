"""Council in Chat: a session's thread, its answer's message and its activity trail

Revision ID: 0088
Revises: 0087
Created: 2026-12-15

Council stops being a surface of its own and becomes a mode of Chat, as Deep Research is
(founder, 2026-12-15): a session is asked in a thread, shows its work there as an activity trail,
and delivers its answer into the thread as an assistant message (`eulen/agent/council.py`,
`eulen/agent/council_trail.py`).

- **`council_sessions.thread_id`** (nullable, a foreign key to `threads`): where the session was
  asked and its answer goes. **`council_sessions.message_id`** (nullable, no foreign key, for
  `deep_research_runs.message_id`'s reason): the answer's message. **`council_sessions.trail_seq`**
  (integer, not null, default 0): the last trail position handed out. Indexed by
  `(thread_id, status)` -- a thread's read and a departure's payers ask for its open sessions -- and
  by `message_id` -- a thread's read asks which of its messages are answers -- and, partially, by
  the completed sessions with no message, which the recovery sweep looks for each minute.
- **`council_trail_items`**: one row per step, `(session_id, seq)` unique; `kind` text, `data`
  jsonb, `perspective` nullable; the foreign key to `council_sessions` cascades.

**Every past answer is kept, in Chat** (founder, 2026-12-15). A session posed before this
revision had no thread. Each **completed** one is given one of its own, owned by its student,
titled with its question (one line, at most 80 characters, cut with an ellipsis), dated when it
was posed and last active when it ended; its synthesis becomes that thread's one message -- an
assistant message authored by its student, carrying the skills the deliberation followed -- and
the session names it (`message_id`). It gets the trail its stored calls describe, as the
application writes it: `convened` (the panel its stored calls name, labelled as
`council.PANELIST_LABELS` labels them), a `take` per stored take and a `review` per stored review
by position, with `conclusion` and `note` null (no sentence for the student was ever written), and
`writing`. Its `council_ready` notification gains the `message_id`, so it leads to the thread
(`GET /v1/notifications`' `thread_id`). **No other session gets a thread here**: one that failed
or was cancelled has no answer, and a thread of its own would be a blank conversation in the
student's list, so it keeps `thread_id` null and its read says so; one still queued or running
gets its thread when the application first starts it (`council._own_thread`), and one the
previous release completes after this ran is delivered by the recovery sweep
(`council.deliver_undelivered`).

**Idempotent.** The thread, message and trail rows have identifiers derived from the session's
(`md5` of a fixed prefix and the session id), every insert skips a row that is already there, and
the trail is reconstructed only for a session with none. Upgrading, downgrading and upgrading
again links the same thread and message to every session this revision found, rather than making
second ones. A session the new release ran between a downgrade and the upgrade after it is not one
of those: its link to the thread it was asked in is what the downgrade dropped, so the upgrade
after it gives it a thread of its own as it does any session without one, and a completed one's
answer is then in both threads. A rollback is a development operation here (OPERATIONS.md
section 8).

**Expand-only** (section 30.4). `thread_id` stays nullable, so the previous application version
-- which knows nothing of it -- still opens sessions after this has run, during the release step
or after a rollback. The application gives such a session a thread of its own when it first
starts it (`council._own_thread`), by the rule this revision applies; a later contract revision
may make the column not null once no version that leaves it empty can run.

**Renderable offline.** DDL and set-based `INSERT ... SELECT` and `UPDATE` statements; `alembic
upgrade --sql` shows them.

**Rollback.** The downgrade drops the trail table, the three columns and their indexes and
constraint. The threads and messages written here stay: they are the students' conversations
now, which they may have continued, and the previous release reads them as ordinary threads beside
the deliberations it still lists. A notification's added `message_id` stays too; the previous
release reads only `council_session_id`.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0088"
down_revision: str | None = "0087"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_THREAD = "md5('council-thread:' || {session}::text)::uuid"
_MESSAGE = "md5('council-message:' || {session}::text)::uuid"
_LABELS = "(ARRAY['precision', 'lateral', 'practical', 'skeptic'])"
"""`council.PANELIST_LABELS`, which a position cycles through (`council._panelist_label`)."""

_INVISIBLE = (
    r"[\u0001-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f\u00ad\u180e\u200b"
    r"\u202a-\u202e\u2060-\u2064\u2066-\u206f\ufeff\ufff9-\ufffb]"
)
"""What `chat.titles.safe` removes from a title before whitespace is collapsed, as an ASCII
Postgres regular expression: the C0 and C1 controls but the whitespace ones, and the format
characters a question can carry -- the soft hyphen, zero-width padding, the bidirectional
embeddings, overrides and isolates, the invisible operators and the byte-order mark. Like `safe`,
it keeps the orthographic marks Arabic needs (`knowledge.external.sanitize.
ORTHOGRAPHIC_CHARACTERS`: U+200C, U+200D, U+200E, U+200F, U+061C)."""

TITLE_CHARACTERS = 80
"""`chat.titles.MAX_TITLE_LENGTH`, as `chat.service.question_title` keeps it."""


def upgrade() -> None:
    op.add_column(
        "council_sessions", sa.Column("thread_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.add_column(
        "council_sessions", sa.Column("message_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.add_column(
        "council_sessions",
        sa.Column("trail_seq", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.create_table(
        "council_trail_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("perspective", sa.Integer(), nullable=True),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_council_trail_items"),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["council_sessions.id"],
            name="fk_council_trail_items_session_id_council_sessions",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("session_id", "seq", name="uq_council_trail_items_session_id_seq"),
    )

    thread = _THREAD.format(session="session.id")
    message = _MESSAGE.format(session="session.id")
    # A thread of its own for every completed session, titled with its question on one line.
    op.execute(
        f"""
        INSERT INTO threads
            (id, user_id, title, title_generated, created_at, last_activity_at)
        SELECT {thread}, session.user_id,
               CASE WHEN char_length(asked.line) > {TITLE_CHARACTERS}
                    THEN left(asked.line, {TITLE_CHARACTERS - 1}) || chr(8230)
                    ELSE asked.line END,
               true, session.created_at, coalesce(session.finished_at, session.created_at)
        FROM council_sessions AS session
        CROSS JOIN LATERAL (
            SELECT nullif(
                btrim(
                    regexp_replace(
                        regexp_replace(session.question, '{_INVISIBLE}', '', 'g'),
                        '\\s+', ' ', 'g'
                    )
                ),
                ''
            ) AS line
        ) AS asked
        WHERE session.thread_id IS NULL AND session.status = 'completed'
        ON CONFLICT (id) DO NOTHING
        """
    )
    op.execute(
        f"UPDATE council_sessions AS session SET thread_id = {thread}"
        " WHERE thread_id IS NULL AND status = 'completed'"
    )
    # A completed session's synthesis, as its thread's one message.
    op.execute(
        f"""
        INSERT INTO messages
            (id, thread_id, parent_message_id, role, author_user_id, content, branch_root_id,
             sequence, skills, created_at)
        SELECT {message}, session.thread_id, NULL, 'assistant', session.user_id, synthesis.content,
               {message}, 0, coalesce(session.applied_skills, session.skills),
               coalesce(session.finished_at, synthesis.created_at)
        FROM council_sessions AS session
        JOIN council_takes AS synthesis
          ON synthesis.session_id = session.id AND synthesis.stage = 'synthesis'
        WHERE session.status = 'completed' AND session.message_id IS NULL
        ON CONFLICT (id) DO NOTHING
        """
    )
    op.execute(
        f"""
        UPDATE council_sessions AS session SET message_id = {message}
        WHERE session.message_id IS NULL
          AND EXISTS (SELECT 1 FROM messages WHERE messages.id = {message})
        """
    )
    # The trail the stored takes and reviews describe, for a session that has none.
    op.execute(
        f"""
        INSERT INTO council_trail_items (id, session_id, seq, kind, perspective, data, created_at)
        SELECT md5('council-trail:' || step.session_id::text || ':' || step.kind || ':'
                   || coalesce(step.position::text, ''))::uuid,
               step.session_id,
               row_number() OVER (
                   PARTITION BY step.session_id ORDER BY step.stage_order, step.position
               ),
               step.kind, step.position, step.data, step.at
        FROM (
            SELECT session.id AS session_id, 0 AS stage_order, NULL::integer AS position,
                   'convened' AS kind,
                   jsonb_build_object('perspectives', (
                       SELECT jsonb_agg(
                           jsonb_build_object(
                               'id', panel.position::text,
                               'label', {_LABELS}[panel.position % 4 + 1]
                           ) ORDER BY panel.position
                       )
                       FROM generate_series(
                           0,
                           panelists.last
                       ) AS panel(position)
                   )) AS data,
                   session.created_at AS at
            FROM council_sessions AS session
            CROSS JOIN LATERAL (
                SELECT max(take.position) AS last FROM council_takes AS take
                WHERE take.session_id = session.id AND take.stage <> 'synthesis'
            ) AS panelists
            WHERE panelists.last IS NOT NULL AND session.status = 'completed'
            UNION ALL
            SELECT take.session_id,
                   CASE take.stage WHEN 'take' THEN 1 WHEN 'review' THEN 2 ELSE 3 END,
                   CASE WHEN take.stage = 'synthesis' THEN NULL ELSE take.position END,
                   CASE take.stage WHEN 'take' THEN 'take' WHEN 'review' THEN 'review'
                                   ELSE 'writing' END,
                   CASE take.stage WHEN 'take' THEN jsonb_build_object('conclusion', NULL)
                                   WHEN 'review' THEN jsonb_build_object('note', NULL)
                                   ELSE '{{}}'::jsonb END,
                   take.created_at
            FROM council_takes AS take
            JOIN council_sessions AS asked
              ON asked.id = take.session_id AND asked.status = 'completed'
        ) AS step
        WHERE NOT EXISTS (SELECT 1 FROM council_trail_items AS item
                          WHERE item.session_id = step.session_id)
        """
    )
    op.execute(
        """
        UPDATE council_sessions AS session
        SET trail_seq = (SELECT max(item.seq) FROM council_trail_items AS item
                         WHERE item.session_id = session.id)
        WHERE session.trail_seq = 0
          AND EXISTS (SELECT 1 FROM council_trail_items AS item
                      WHERE item.session_id = session.id)
        """
    )
    # A past "your session is ready" leads to the answer's thread.
    op.execute(
        """
        UPDATE notifications AS notice
        SET payload = notice.payload || jsonb_build_object('message_id', session.message_id::text)
        FROM council_sessions AS session
        WHERE notice.category = 'council_ready'
          AND notice.payload ->> 'council_session_id' = session.id::text
          AND session.message_id IS NOT NULL
          AND NOT notice.payload ? 'message_id'
        """
    )

    op.create_foreign_key(
        "fk_council_sessions_thread_id_threads",
        "council_sessions",
        "threads",
        ["thread_id"],
        ["id"],
    )
    op.create_index(
        "ix_council_sessions_thread_id_status", "council_sessions", ["thread_id", "status"]
    )
    op.create_index("ix_council_sessions_message_id", "council_sessions", ["message_id"])
    op.create_index(
        "ix_council_sessions_undelivered",
        "council_sessions",
        ["id"],
        postgresql_where=sa.text("status = 'completed' AND message_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_council_sessions_undelivered", table_name="council_sessions")
    op.drop_index("ix_council_sessions_message_id", table_name="council_sessions")
    op.drop_index("ix_council_sessions_thread_id_status", table_name="council_sessions")
    op.drop_constraint(
        "fk_council_sessions_thread_id_threads", "council_sessions", type_="foreignkey"
    )
    op.drop_table("council_trail_items")
    op.drop_column("council_sessions", "trail_seq")
    op.drop_column("council_sessions", "message_id")
    op.drop_column("council_sessions", "thread_id")
