"""Expand: `institution_exports`

Revision ID: 0083
Revises: 0082
Created: 2026-12-12

Frontend-driven enhancement (2026-12-12), so an institution's admin can download the student
list the institution page shows (`GET /v1/institution/usage/export`, §19.6). The file is a copy
of student data leaving Eulen, so every download is recorded, in the transaction that read its
rows: one append-only row naming the institution, the admin account that took it, how many
students it named (checked non-negative) and when. Indexed on `(institution_id, at)`, an
institution's exports in order.

**The admin is `ON DELETE SET NULL`.** Account deletion is soft today (§4.6), but an audit row
must never be the thing that stops an account being removed; the institution, the count and the
instant outlive the reference.

**Its own table, not a new `institution_event_kind` value** (the founders' decision of
2026-12-12): the previous release's ORM could not read a value it does not know back out of
`institution_events`, so a rollback past one would break that history; a new table is invisible
to it.

**No index on the plan history.** The usage rule this release ships reads each holder's
`entitlement_snapshots` by account, which `ix_entitlement_snapshots_user_id` already serves:
measured on 2.4 million snapshots for 200 000 accounts, the planner reads a 500-seat
institution's holders through it in a few milliseconds, and a `(user_id, at)` index was not
chosen over it nor faster when forced.

**Nothing is backfilled.** No export was produced before this revision.

**Expand-migrate-contract (§30.4).** A new table: the previous application version neither
reads nor writes it.

**Renderable offline.** One `CREATE TABLE` and one index; `alembic upgrade --sql` shows both.

**Rollback.** The downgrade drops the table, and the audit rows of every export with it; nothing
else is touched.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0083"
down_revision: str | None = "0082"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "institution_exports",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("institution_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("admin_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_institution_exports"),
        sa.ForeignKeyConstraint(
            ["institution_id"],
            ["institutions.id"],
            name="fk_institution_exports_institution_id_institutions",
        ),
        sa.ForeignKeyConstraint(
            ["admin_user_id"],
            ["users.id"],
            name="fk_institution_exports_admin_user_id_users",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint("row_count >= 0", name="row_count_not_negative"),
    )
    op.create_index(
        "ix_institution_exports_institution_id_at", "institution_exports", ["institution_id", "at"]
    )


def downgrade() -> None:
    op.drop_index("ix_institution_exports_institution_id_at", table_name="institution_exports")
    op.drop_table("institution_exports")
