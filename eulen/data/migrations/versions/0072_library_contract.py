"""Expand: record EndNote file imports, and let one export name several Library items

Revision ID: 0072
Revises: 0071
Created: 2026-12-08

**`reference_file_imports`** — one row per EndNote file import (§16.1). The import runs on a
worker after the client has uploaded the file, and its outcome used to be the job's return value,
which nothing reads: a student who uploaded a file that was not a reference export, or whose
upload never landed, was told nothing. The route now writes the row `pending` and the job writes
how it ended — `imported` with its counts, or `failed` with a stable reason — so
`GET /v1/reference-managers/endnote/imports/{id}` can say. Its status is a native enum,
`reference_file_import_status`, as every other status in this schema is; its reason is text, as
every other failure reason is.

**`exports.subject_ids`, `exports.subject_id` nullable, and `export_subject_kind` gains
`library_items`** — a bibliography of several Library items rendered as one BibTeX or RIS file
(§16.4). Such an export names a list of items rather than one, so the list goes in an array
column and `subject_id` is null for it; the check constraint `ck_exports_one_subject_reference`
holds every row to exactly one of the two. The new enum value is **not used in this revision**:
Postgres refuses a value inside the transaction that added it, and an `ADD VALUE` is expand-only.

**Expand-migrate-contract (§30.4).** A new table, a new nullable column, a relaxed `NOT NULL`
and a new enum value are all backward-compatible with the application version before this one:
it writes `subject_id` on every row, which satisfies the constraint, and reads none of the rest.

**Renderable offline.** `CREATE TYPE`, `CREATE TABLE`, `CREATE INDEX`, `ALTER TYPE ... ADD
VALUE` and `ALTER TABLE`s; `alembic upgrade --sql` shows each as it runs.

**Rollback.** The downgrade drops `reference_file_imports` and its type, which discards how past
file imports ended (the references they imported stay in the Library). It deletes every
`library_items` export before restoring `subject_id`'s `NOT NULL` — such a row has no single
subject the previous release could read, and an export is a regenerable artifact the bucket
removes within seven days anyway — then drops the constraint and `subject_ids`. The
`library_items` enum value stays: Postgres has no `DROP VALUE`, and an unused member costs
nothing (migration 0012's note).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0072"
down_revision: str | None = "0071"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FILE_IMPORT_STATUS = postgresql.ENUM(
    "pending", "imported", "failed", name="reference_file_import_status", create_type=False
)


def upgrade() -> None:
    bind = op.get_bind()
    FILE_IMPORT_STATUS.create(bind, checkfirst=False)
    op.create_table(
        "reference_file_imports",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("status", FILE_IMPORT_STATUS, nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("imported", sa.Integer(), nullable=True),
        sa.Column("skipped", sa.Integer(), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_reference_file_imports_user_id_users"
        ),
    )
    op.create_index("ix_reference_file_imports_user_id", "reference_file_imports", ["user_id"])
    op.create_index(
        "ix_reference_file_imports_user_id_created_at",
        "reference_file_imports",
        ["user_id", "created_at"],
    )

    op.execute("ALTER TYPE export_subject_kind ADD VALUE IF NOT EXISTS 'library_items'")
    op.add_column(
        "exports",
        sa.Column("subject_ids", postgresql.ARRAY(postgresql.UUID(as_uuid=True)), nullable=True),
    )
    op.alter_column("exports", "subject_id", existing_type=postgresql.UUID(), nullable=True)
    op.create_check_constraint(
        "one_subject_reference", "exports", "(subject_id IS NULL) <> (subject_ids IS NULL)"
    )


def downgrade() -> None:
    op.execute("DELETE FROM exports WHERE subject_id IS NULL")
    op.drop_constraint("one_subject_reference", "exports", type_="check")
    op.alter_column("exports", "subject_id", existing_type=postgresql.UUID(), nullable=False)
    op.drop_column("exports", "subject_ids")

    op.drop_index(
        "ix_reference_file_imports_user_id_created_at", table_name="reference_file_imports"
    )
    op.drop_index("ix_reference_file_imports_user_id", table_name="reference_file_imports")
    op.drop_table("reference_file_imports")
    FILE_IMPORT_STATUS.drop(op.get_bind(), checkfirst=False)
