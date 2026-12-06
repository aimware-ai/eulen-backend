"""Expand: add `threads.last_activity_at`, backfilled, and the index the thread list walks

Revision ID: 0067
Revises: 0066
Created: 2026-12-05

**The student's thread list orders by most recent activity** (founder decision, 2026-12-05;
§26.2). Ordering by when a thread was opened buried the conversation a student had just returned
to under every thread opened since. Activity is a message written into the thread
(`chat.models.Thread.last_activity_at` says what counts and why), kept on the row so the list is
one index range per page rather than a `max()` over every thread's messages on every load.

**Backfill: the newest message each thread holds, else when it was opened.** A hidden message
counts: it was activity when it was written, and the running code counts it the same way, so a
backfilled row and a row the application maintains agree.

**Expand-migrate-contract (§30.4).** The column is added with `DEFAULT now()`, so the previous
application version — which never names it — still inserts threads; it does not move the column
on a new message, so a thread written to during the rollout window may sort by its last activity
before the deploy until its next message. Nothing reads the column but the new version.
`ix_threads_user_id_created_at` stays for the readers that still walk by creation.

**Locks and size.** Adding a column whose default is not volatile is a catalogue change (no
rewrite). The backfill is one `UPDATE` over `threads`, reading each thread's newest message
through `ix_messages_thread_id_sequence`; it holds the rows it updates until the migration
commits, so a turn opening in that window waits for it. The index is a plain `CREATE INDEX`, as
every index in this schema is (0055's reasoning): `threads` holds one row per conversation.

**Renderable offline.** `alembic upgrade --sql` shows the three statements as they run.

**Rollback.** The downgrade drops the index and the column; the previous version never read
either, and nothing else is lost — the instant is derivable again from the messages.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0067"
down_revision: str | None = "0066"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "threads",
        sa.Column(
            "last_activity_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.execute(
        """
        UPDATE threads
        SET last_activity_at = coalesce(
            (SELECT max(messages.created_at) FROM messages WHERE messages.thread_id = threads.id),
            threads.created_at
        )
        """
    )
    op.create_index(
        op.f("ix_threads_user_id_last_activity_at_id"),
        "threads",
        ["user_id", "last_activity_at", "id"],
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_threads_user_id_last_activity_at_id"), table_name="threads")
    op.drop_column("threads", "last_activity_at")
