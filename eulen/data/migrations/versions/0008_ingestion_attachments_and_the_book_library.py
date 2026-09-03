"""Ingestion: attachments, and consuming the book library

Revision ID: 0008
Revises: 0007
Created: 2026-08-29

§4.2's last two `chat` tables — `attachments` and `message_attachments` (§7.6, §7.7) — plus
two columns: the one an incremental book-library re-run needs (§10.3) and the one a
reservation closed by a job rather than by its own request needs (§18.6).

**`attachments.owner_user_id`, not `user_id`, and the name is the decision.** §4.2's
convention puts an indexed `user_id` on every user-scoped table; this column is the
*uploader*, and the object it points at is content-addressed and shared with every other
student who uploaded the same bytes (§32.22). A column named `user_id` would claim exclusive
ownership of a shared object — the same distinction `corpus_documents.owner_user_id` already
spells the same way, and the reason `tests/eulen/data/test_conventions.py` keys on the exact
name rather than on a suffix.

**`message_attachments` has a composite primary key and no surrogate id**, because the pair
*is* the fact. §4.3 makes a fork **reference** its parent's attachments rather than copy them,
which is what closes the unpriced fork-storage consequence — fork-on-edit makes conversation
duplication routine, and copy-on-fork would multiply a 200 MB lecture recording by the number
of times a student edited a question.

**`attachments.id` is deliberately also the `corpus_documents.id` ingestion writes**, so
§10.6's per-turn scope resolves an attachment id straight to a document id with no lookup
table. That is an application invariant rather than a constraint here: a foreign key between
them would make an attachment undeletable until its corpus document went, and would make the
`pending` state — a row that exists before anything has been ingested — unrepresentable.

**`corpus_documents.content_sha256` is what makes a re-run incremental** (§10.3, plan §0.5).
The book library is ingested from a manifest appended to as universities are scanned, and a
run that could not tell an unchanged document from a new one would re-OCR the entire corpus
every time — the largest single item on §18.9's platform-cost register, paid again for
nothing. Nullable, because the external rungs materialise documents from text rather than from
a file (§10.10) and there is no file whose digest it would be.

**`credit_ledger.from_overage` is what a job needs to refund correctly** (§18.6, §18.7).
While a reservation was opened and closed inside one request, "did purchased credits pay for
this" lived in memory; from this phase onward a **job** closes reservations a **request**
opened. A refund must return credits to the ledger they came from, and an overage credit
returned to a rolling window would be a purchase silently converted into an allowance.

**Expand-migrate-contract (§30.4).** Two new tables and two added columns — one nullable, one
carrying a server default — so it is backward-compatible with the application version that
precedes it: an older process ignores the tables it does not know about, and inserts rows
without naming columns the database either accepts as null or fills in itself. No rollback
needs a down-migration against live data.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INGEST_STATUS = "ingest_status"
"""The enum's name in Postgres. Named here because `downgrade` has to drop the type as well
as the column that uses it — a native enum outlives the table when the table is dropped."""


def upgrade() -> None:
    ingest_status = postgresql.ENUM(
        "pending",
        "processing",
        "ready",
        "failed",
        name=INGEST_STATUS,
        create_type=False,
    )
    ingest_status.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "attachments",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("owner_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("storage_key", sa.Text(), nullable=False),
        # The type the **sniffer** established, never the one the client declared (§7.6).
        # Between the upload and that check it holds the declared value, which is what the
        # size cap was matched against and what the ingestion job will refuse if the bytes
        # disagree.
        sa.Column("mime", sa.Text(), nullable=False),
        sa.Column("bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("ingest_status", ingest_status, nullable=False),
        sa.Column("ingest_engine", sa.Text(), nullable=True),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("error_reason", sa.Text(), nullable=True),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["owner_user_id"], ["users.id"], name="fk_attachments_owner_user_id_users"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_attachments"),
    )
    # The whole of the ownership check before a presigned read is issued (§4.3, §32.21).
    op.create_index("ix_attachments_owner_user_id", "attachments", ["owner_user_id"])
    # §24.3's ingestion idempotency key and §32.22's dedupe lookup. **Not unique**: two
    # students uploading the same PDF share one object and get two rows, which is the whole
    # point of content addressing.
    op.create_index("ix_attachments_sha256", "attachments", ["sha256"])

    op.create_table(
        "message_attachments",
        sa.Column("message_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("attachment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["message_id"], ["messages.id"], name="fk_message_attachments_message_id_messages"
        ),
        sa.ForeignKeyConstraint(
            ["attachment_id"],
            ["attachments.id"],
            name="fk_message_attachments_attachment_id_attachments",
        ),
        sa.PrimaryKeyConstraint("message_id", "attachment_id", name="pk_message_attachments"),
    )
    # "Which messages carried this file" — the direction the primary key does not serve, and
    # what an account export (§25.4) and a delete-impact check both ask.
    op.create_index(
        "ix_message_attachments_attachment_id", "message_attachments", ["attachment_id"]
    )

    op.add_column("corpus_documents", sa.Column("content_sha256", sa.Text(), nullable=True))

    # §18.7's refund destination, made durable. While a reservation was opened and closed
    # inside one request, "did purchased credits pay for this" lived in memory; from this
    # phase onward a **job** closes reservations a **request** opened — an attachment ingested
    # minutes later, and every action in §24.1's long-running class after it. A refund must
    # return credits to the ledger they came from (§18.6), and an overage credit returned to a
    # rolling window would be a purchase silently converted into an allowance.
    #
    # `false` as the server default rather than null: every existing row was reserved and
    # closed inside its own request, where the value was known and honoured, and `false` is
    # what those closures actually did.
    op.add_column(
        "credit_ledger",
        sa.Column("from_overage", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("credit_ledger", "from_overage")
    op.drop_column("corpus_documents", "content_sha256")

    op.drop_index("ix_message_attachments_attachment_id", table_name="message_attachments")
    op.drop_table("message_attachments")

    op.drop_index("ix_attachments_sha256", table_name="attachments")
    op.drop_index("ix_attachments_owner_user_id", table_name="attachments")
    op.drop_table("attachments")

    # A native enum outlives the table that used it, so dropping the table is not enough:
    # re-running `upgrade` afterwards would meet a type that already exists.
    postgresql.ENUM(name=INGEST_STATUS).drop(op.get_bind(), checkfirst=True)
