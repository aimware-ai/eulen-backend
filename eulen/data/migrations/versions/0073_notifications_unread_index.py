"""`notifications`: a partial index over the unread in-app rows

Revision ID: 0073
Revises: 0072
Created: 2026-12-09

**What it serves.** The notification centre's three reads of one student's unread set:
`GET /v1/notifications/unread-count` (the badge, read on every page load), `GET
/v1/notifications?unread_only=true`, and `POST /v1/notifications/read`'s update of everything
at or before a point. `ix_notifications_user_id_created_at` already leads with `user_id`, but
it holds every notification a student has ever received, read or not, so each of those reads
visited every one of them to find the few still unread. This index holds only rows with
`read_at IS NULL AND in_app IS TRUE` — the exact predicate all three share — ordered by
`(created_at, id)`, the list's own keyset, so its size and each read's cost follow what is
unread.

**`in_app IS TRUE`, written as the queries write it.** Postgres uses a partial index only when
it can prove the query's predicate implies the index's, and the queries say `in_app IS TRUE`
(`Notification.in_app.is_(True)`); an index on bare `in_app` was measured not to be chosen for
them, and this one is (200,000 rows over 2,000 students: the count's estimated cost fell from
341.9 to 16.1, through this index rather than a scan of the student's every row).

**One statement, and it rewrites no row.** A new index leaves the previous application
version's statements valid; this revision never reads or writes a notification. A plain `CREATE
INDEX`, like every other index in the schema: `notifications` holds a few rare, factual rows per
student (§17.4), so the build is short.

The rollback drops the index and returns the schema to 0072's shape.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0073"
down_revision: str | None = "0072"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_notifications_user_id_unread",
        "notifications",
        ["user_id", "created_at", "id"],
        postgresql_where=sa.text("read_at IS NULL AND in_app IS TRUE"),
    )


def downgrade() -> None:
    op.drop_index("ix_notifications_user_id_unread", table_name="notifications")
