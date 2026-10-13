"""Assistant edit requests, and what a student scored on a card set

Revision ID: 0102
Revises: 0101
Created: 2026-10-13

**Expand-only** (§30.4). Every statement adds a nullable column or a new table, and the
previous application version runs unchanged against this schema: it reads nothing new, and its
inserts are covered by nulls.

- **`card_sets.idempotency_key`** — what makes generating a set once mean once. Unique per
  student; null for a set a student typed, which a retry cannot duplicate.
- **`card_set_attempts`** and **`card_attempts`** — §16.3's review surface: one row per pass
  through a set, one per card in it, so "which ones did I get right" is a query. Empty until a
  student reviews a set after this migration.
- **`document_edit_requests`** — one row per ask the assistant answered into a document, with
  the instruction, the target it was scoped to, the revision that carried it out and the
  client's idempotency key. This is what makes an assistant-authored revision attributable to
  the request that caused it rather than only to the fact that it was the assistant, and what
  stops a retried request buying a second model call. Empty until an edit is asked for.

`document_edit_requests.revision_id` deliberately carries **no** foreign key, for the same
reason `document_revisions.generation_id` carries none: the request is the record of what was
asked, and a cascade from a revision would delete it along with an edit the student reverted.

The rollback drops all of it. An attempt history and an edit-request log are lost, which is the
state before this migration; no document, card or set is touched.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0102"
down_revision: str | None = "0101"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EDIT_REQUEST_STATUS = postgresql.ENUM(
    "pending",
    "applied",
    "refused",
    name="edit_request_status",
    create_type=False,
)


def upgrade() -> None:
    EDIT_REQUEST_STATUS.create(op.get_bind(), checkfirst=True)

    op.add_column("card_sets", sa.Column("idempotency_key", sa.Text(), nullable=True))
    op.create_unique_constraint(
        "uq_card_sets_user_id_idempotency_key",
        "card_sets",
        ["user_id", "idempotency_key"],
    )

    op.create_table(
        "card_set_attempts",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("card_set_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("score", sa.Integer(), nullable=False),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_card_set_attempts_user_id_users"
        ),
        sa.ForeignKeyConstraint(
            ["card_set_id"],
            ["card_sets.id"],
            name="fk_card_set_attempts_card_set_id_card_sets",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_card_set_attempts"),
    )
    # `UserScopedMixin`'s own index, which every user-scoped table carries (§4.2): the
    # authorization predicate is this column on every read, so it is declared by the mixin
    # and has to be created here or the models and the migrations disagree.
    op.create_index("ix_card_set_attempts_user_id", "card_set_attempts", ["user_id"])
    op.create_index(
        "ix_card_set_attempts_user_id_card_set_id_created_at",
        "card_set_attempts",
        ["user_id", "card_set_id", "created_at"],
    )

    op.create_table(
        "card_attempts",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("attempt_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("card_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("answer", sa.Text(), nullable=True),
        sa.Column("correct", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id"],
            ["card_set_attempts.id"],
            name="fk_card_attempts_attempt_id_card_set_attempts",
        ),
        sa.ForeignKeyConstraint(["card_id"], ["cards.id"], name="fk_card_attempts_card_id_cards"),
        sa.PrimaryKeyConstraint("id", name="pk_card_attempts"),
        sa.UniqueConstraint("attempt_id", "card_id", name="uq_card_attempts_attempt_id_card_id"),
    )

    op.create_table(
        "document_edit_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("instruction", sa.Text(), nullable=False),
        sa.Column("target", postgresql.JSONB(), nullable=True),
        sa.Column("status", EDIT_REQUEST_STATUS, nullable=False),
        sa.Column("revision_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("error_reason", sa.Text(), nullable=True),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_document_edit_requests_user_id_users"
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name="fk_document_edit_requests_document_id_documents",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_document_edit_requests"),
        sa.UniqueConstraint(
            "user_id",
            "idempotency_key",
            name="uq_document_edit_requests_user_id_idempotency_key",
        ),
    )
    op.create_index("ix_document_edit_requests_user_id", "document_edit_requests", ["user_id"])
    op.create_index(
        "ix_document_edit_requests_document_id_created_at",
        "document_edit_requests",
        ["document_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_document_edit_requests_document_id_created_at", table_name="document_edit_requests"
    )
    op.drop_index("ix_document_edit_requests_user_id", table_name="document_edit_requests")
    op.drop_table("document_edit_requests")
    op.drop_table("card_attempts")
    op.drop_index(
        "ix_card_set_attempts_user_id_card_set_id_created_at", table_name="card_set_attempts"
    )
    op.drop_index("ix_card_set_attempts_user_id", table_name="card_set_attempts")
    op.drop_table("card_set_attempts")
    op.drop_constraint("uq_card_sets_user_id_idempotency_key", "card_sets", type_="unique")
    op.drop_column("card_sets", "idempotency_key")
    EDIT_REQUEST_STATUS.drop(op.get_bind(), checkfirst=True)
