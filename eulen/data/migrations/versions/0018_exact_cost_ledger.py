"""Exact-cost accounting: the ledger's lines, and what a hold and a charge now record

Revision ID: 0018
Revises: 0017
Created: 2026-09-27

**Expand-only** (§30.4). One new table, three new enum types, one new enum member, and
nullable or defaulted columns on existing tables. Nothing rewrites a live row, and no column
is renamed or dropped.

- **`ledger_lines`** — one row per cost an action caused: what was consumed, which catalog
  entry priced it (`price_version`), its exact dollars and credits, and who paid — the
  student, or Eulen with the cause it absorbed it for (§18.6, §18.9). Unique on
  `(reservation_id, step_key)`, so a retried job writes a line once.
- **`credit_ledger`** gains what exact charging records on the action itself: the dollar
  value of its credits (`credit_usd`), how far a charge overran its hold, what Eulen
  absorbed, and a chat turn's post-turn retention. **Its two existing credit columns keep
  their names** — `estimated_credits` is the hold, `settled_credits` the charge — because a
  rename is the one change the previous release could not read.
- **`credit_action`** gains `library_indexing`, a pinned passage's or a reference import's
  embeddings (§16.1); `memory_embedding`, a fact the student wrote or corrected in the
  memory panel (§11.4); and `document_export`, an export's diagrams rendered in the hosted
  browser (§16.4.1). None is used in this migration: Postgres refuses a newly added member
  inside the transaction that added it.
- **`overage_purchases`** gains the payment a refund or dispute names, and the credits each
  took back; **`overage_balances`** the instant a lost dispute ended the account's
  purchases (§18.7).

**No balance is converted.** A credit's value is applied when it is consumed (founder,
2026-09-27): purchased credits are spent at the credit's value then, and a window's balance
is clamped to its tier's new capacity by the bucket script's own refill, as every capacity
change already is. **`credit_usd` is left null on existing rows**, which were written under
the weighted model in a unit that moved more than once; stating one now would be a claim
nobody recorded.

The previous application version runs unchanged against this schema: it never reads the new
table or columns, it inserts `credit_ledger` rows whose new columns default to null, and it
never writes the new enum member.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LEDGER_LINE_KIND = postgresql.ENUM(
    "model_call", "vendor_call", "transcription", name="ledger_line_kind", create_type=False
)
LEDGER_ATTRIBUTION = postgresql.ENUM(
    "student", "platform", name="ledger_attribution", create_type=False
)
ABSORBED_CAUSE = postgresql.ENUM(
    "citation_regeneration",
    "structured_retry",
    "failed_action",
    name="absorbed_cause",
    create_type=False,
)
_ENUMS = (LEDGER_LINE_KIND, LEDGER_ATTRIBUTION, ABSORBED_CAUSE)


def _credits(name: str, *, nullable: bool = True) -> sa.Column[Decimal]:
    return sa.Column(name, sa.Numeric(18, 6), nullable=nullable)


def _dollars(name: str, *, nullable: bool = True) -> sa.Column[Decimal]:
    return sa.Column(name, sa.Numeric(18, 10), nullable=nullable)


def upgrade() -> None:
    bind = op.get_bind()
    for enum in _ENUMS:
        enum.create(bind, checkfirst=False)

    op.create_table(
        "ledger_lines",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reservation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("step_key", sa.Text(), nullable=False),
        sa.Column("kind", LEDGER_LINE_KIND, nullable=False),
        sa.Column("attribution", LEDGER_ATTRIBUTION, nullable=False),
        sa.Column("cause", ABSORBED_CAUSE, nullable=True),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=True),
        sa.Column("model_requested", sa.Text(), nullable=True),
        sa.Column("model_served", sa.Text(), nullable=True),
        sa.Column("service_tier", sa.Text(), nullable=True),
        sa.Column(
            "served_model_priced", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("vendor", sa.Text(), nullable=True),
        sa.Column("units", sa.Integer(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("cached_input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("audio_seconds", sa.Integer(), nullable=True),
        sa.Column("estimated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("price_version", sa.Text(), nullable=False),
        _dollars("usd", nullable=False),
        _credits("credits", nullable=False),
        sa.Column("provider_request_id", sa.Text(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_ledger_lines_user_id_users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ledger_lines")),
        sa.UniqueConstraint(
            "reservation_id", "step_key", name=op.f("uq_ledger_lines_reservation_id_step_key")
        ),
    )
    op.create_index("ix_ledger_lines_reservation_id", "ledger_lines", ["reservation_id"])
    op.create_index(
        "ix_ledger_lines_user_id_attribution_occurred_at",
        "ledger_lines",
        ["user_id", "attribution", "occurred_at"],
    )
    op.create_index(op.f("ix_ledger_lines_user_id"), "ledger_lines", ["user_id"], unique=False)

    op.add_column("credit_ledger", sa.Column("credit_usd", sa.Numeric(12, 9), nullable=True))
    op.add_column("credit_ledger", _credits("overrun_credits"))
    op.add_column("credit_ledger", _dollars("absorbed_usd"))
    op.add_column("credit_ledger", _credits("retained_credits"))
    op.add_column("credit_ledger", _credits("retention_charged_credits"))
    op.add_column(
        "credit_ledger", sa.Column("retention_closed_at", sa.DateTime(timezone=True), nullable=True)
    )

    op.execute("ALTER TYPE credit_action ADD VALUE IF NOT EXISTS 'library_indexing'")
    op.execute("ALTER TYPE credit_action ADD VALUE IF NOT EXISTS 'memory_embedding'")
    op.execute("ALTER TYPE credit_action ADD VALUE IF NOT EXISTS 'document_export'")

    op.add_column(
        "overage_purchases", sa.Column("stripe_payment_intent_id", sa.Text(), nullable=True)
    )
    op.create_unique_constraint(
        op.f("uq_overage_purchases_stripe_payment_intent_id"),
        "overage_purchases",
        ["stripe_payment_intent_id"],
    )
    op.add_column(
        "overage_purchases",
        sa.Column(
            "credits_refunded", sa.Numeric(18, 6), server_default=sa.text("0"), nullable=False
        ),
    )
    op.add_column(
        "overage_purchases",
        sa.Column(
            "credits_disputed", sa.Numeric(18, 6), server_default=sa.text("0"), nullable=False
        ),
    )
    op.add_column(
        "overage_balances",
        sa.Column("purchases_blocked_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("overage_balances", "purchases_blocked_at")
    op.drop_column("overage_purchases", "credits_disputed")
    op.drop_column("overage_purchases", "credits_refunded")
    op.drop_constraint(
        op.f("uq_overage_purchases_stripe_payment_intent_id"), "overage_purchases", type_="unique"
    )
    op.drop_column("overage_purchases", "stripe_payment_intent_id")
    # `library_indexing`, `memory_embedding` and `document_export` are left on
    # `credit_action`, for the reason migration 0012 records: Postgres has no
    # `ALTER TYPE ... DROP VALUE`, and an unused member costs nothing.
    for column in (
        "retention_closed_at",
        "retention_charged_credits",
        "retained_credits",
        "absorbed_usd",
        "overrun_credits",
        "credit_usd",
    ):
        op.drop_column("credit_ledger", column)
    op.drop_index(op.f("ix_ledger_lines_user_id"), table_name="ledger_lines")
    op.drop_index("ix_ledger_lines_user_id_attribution_occurred_at", table_name="ledger_lines")
    op.drop_index("ix_ledger_lines_reservation_id", table_name="ledger_lines")
    op.drop_table("ledger_lines")
    bind = op.get_bind()
    for enum in reversed(_ENUMS):
        enum.drop(bind, checkfirst=False)
