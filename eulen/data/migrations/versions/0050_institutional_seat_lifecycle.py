"""The institutional seat lifecycle: per-seat paid-through, an institution's history, and the
personal-card fallback

Revision ID: 0050
Revises: 0049
Created: 2026-10-22

**What this makes possible** (§32.100, §32.101). Until now a seat had no end: nothing wrote
`lapsed`, a redeemed seat was entitled indefinitely, the webhook path could not tell an
institution's invoice from a student's, and nothing recorded who changed an institution or
why. This revision gives each of those a place to live:

- `institution_seats.paid_through` — the instant the institution has paid a seat until, the
  date a redeemed seat stops (the founder's decision of 2026-10-22), and
  `notice_raised_for`, the term whose seven-day notice the holder has been sent;
- `institutions.stripe_customer_id` becomes unique, so an event about that customer names
  exactly one institution;
- `institution_events`, the append-only history of every operator action and every Stripe
  report on the institution's invoice;
- `seat_fallback_consents` and `seat_fallback_charges`, §19.6's personal-card fallback: what
  a student agreed to, and each off-session charge, written before Stripe is asked;
- a partial index on `subscriptions` for the seat sweep, and two reasons on
  `entitlement_transition_reason` — `seat_resumed` and `seat_fallback`.

**Expand, with one constrained column.** Every table, type and index is new, the two enum
values are never used here (Postgres refuses a value inside the transaction that added it —
migration 0007's note), and the unique constraint is over a column nothing has been allowed
to duplicate in practice — if a deployment does hold two institutions on one customer, the
upgrade fails on that constraint, which is the right outcome: the attribution it guards would
otherwise be ambiguous, and only a person can say which institution the customer is.

**`paid_through` is backfilled, then made `NOT NULL`.** A seat provisioned before this
revision was sold as §19.6's annual subscription from the day its institution was created,
so that is the term it receives: `institutions.created_at + 1 year`. It is the only reading
the record supports, and it is the one an operator corrects with a renewal if the contract
said otherwise. Nothing earlier wrote a term anywhere, so no other source exists to prefer.

The rollback drops what this added. The two enum values stay, for the reason 0047 records: an
enum member cannot be dropped without recreating its type.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0050"
down_revision: str | None = "0049"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INSTITUTION_STATUS = postgresql.ENUM(
    "active", "lapsed", name="institution_status", create_type=False
)
"""The existing status type from `0003`, reused so a history row names a status with the
type the institution row itself does."""

SUBSCRIPTION_TIER = postgresql.ENUM(
    "idle", "mach", "escape", name="subscription_tier", create_type=False
)
USER_LANGUAGE = postgresql.ENUM("en", "ar", name="user_language", create_type=False)

INSTITUTION_EVENT_KIND = postgresql.ENUM(
    "provisioned",
    "lapsed",
    "renewed",
    "invoice_paid",
    "invoice_payment_failed",
    name="institution_event_kind",
    create_type=False,
)

SEAT_FALLBACK_STATE = postgresql.ENUM(
    "pending",
    "charged",
    "refused",
    "abandoned",
    name="seat_fallback_state",
    create_type=False,
)


def upgrade() -> None:
    # The two reasons a seat-driven transition records. Not used anywhere below.
    op.execute("ALTER TYPE entitlement_transition_reason ADD VALUE IF NOT EXISTS 'seat_resumed'")
    op.execute("ALTER TYPE entitlement_transition_reason ADD VALUE IF NOT EXISTS 'seat_fallback'")

    op.add_column(
        "institution_seats",
        sa.Column("paid_through", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        """
        UPDATE institution_seats AS seat
           SET paid_through = institution.created_at + INTERVAL '1 year'
          FROM institutions AS institution
         WHERE institution.id = seat.institution_id
        """
    )
    op.alter_column("institution_seats", "paid_through", nullable=False)
    op.add_column(
        "institution_seats",
        sa.Column("notice_raised_for", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_unique_constraint(
        "uq_institutions_stripe_customer_id", "institutions", ["stripe_customer_id"]
    )

    op.create_index(
        "ix_subscriptions_institution_seat_id",
        "subscriptions",
        ["institution_seat_id"],
        postgresql_where=sa.text("status = 'institutional'"),
    )

    INSTITUTION_EVENT_KIND.create(op.get_bind(), checkfirst=True)
    op.create_table(
        "institution_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("institution_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", INSTITUTION_EVENT_KIND, nullable=False),
        sa.Column("from_status", INSTITUTION_STATUS, nullable=True),
        sa.Column("to_status", INSTITUTION_STATUS, nullable=False),
        sa.Column("paid_through", sa.DateTime(timezone=True), nullable=True),
        sa.Column("actor", sa.Text(), nullable=True),
        sa.Column("evidence", sa.Text(), nullable=True),
        sa.Column("stripe_event_id", sa.Text(), nullable=True),
        sa.Column("stripe_invoice_id", sa.Text(), nullable=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["institution_id"],
            ["institutions.id"],
            name="fk_institution_events_institution_id_institutions",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_institution_events"),
        sa.UniqueConstraint("stripe_event_id", name="uq_institution_events_stripe_event_id"),
        sa.CheckConstraint(
            "kind IN ('invoice_paid', 'invoice_payment_failed') "
            "OR (actor IS NOT NULL AND evidence IS NOT NULL)",
            name="ck_institution_events_operator_attributed",
        ),
        sa.CheckConstraint(
            "kind NOT IN ('invoice_paid', 'invoice_payment_failed') OR stripe_event_id IS NOT NULL",
            name="ck_institution_events_stripe_attributed",
        ),
    )
    op.create_index(
        "ix_institution_events_institution_id_at", "institution_events", ["institution_id", "at"]
    )

    op.create_table(
        "seat_fallback_consents",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("wording_version", sa.Text(), nullable=False),
        sa.Column("language", USER_LANGUAGE, nullable=False),
        sa.Column("tier", SUBSCRIPTION_TIER, nullable=False),
        sa.Column("amount_minor", sa.Integer(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("given_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_seat_fallback_consents_user_id_users"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_seat_fallback_consents"),
    )
    op.create_index("ix_seat_fallback_consents_user_id", "seat_fallback_consents", ["user_id"])
    # At most one live consent per account: agreeing again is a new row after the old one is
    # withdrawn, so the table keeps the history and the live one is never ambiguous.
    op.create_index(
        "uq_seat_fallback_consents_user_id_live",
        "seat_fallback_consents",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("withdrawn_at IS NULL"),
    )

    SEAT_FALLBACK_STATE.create(op.get_bind(), checkfirst=True)
    op.create_table(
        "seat_fallback_charges",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("seat_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("paid_through", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", SEAT_FALLBACK_STATE, nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("key_generation", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("price_id", sa.Text(), nullable=False),
        sa.Column("stripe_subscription_id", sa.Text(), nullable=True),
        sa.Column("failure", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["seat_id"],
            ["institution_seats.id"],
            name="fk_seat_fallback_charges_seat_id_institution_seats",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_seat_fallback_charges"),
        sa.UniqueConstraint(
            "seat_id", "paid_through", name="uq_seat_fallback_charges_seat_id_paid_through"
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_seat_fallback_charges_idempotency_key"),
        sa.UniqueConstraint(
            "stripe_subscription_id", name="uq_seat_fallback_charges_stripe_subscription_id"
        ),
    )
    op.create_index(
        "ix_seat_fallback_charges_state_started_at",
        "seat_fallback_charges",
        ["state", "started_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_seat_fallback_charges_state_started_at", table_name="seat_fallback_charges")
    op.drop_table("seat_fallback_charges")
    SEAT_FALLBACK_STATE.drop(op.get_bind(), checkfirst=True)

    op.drop_index("uq_seat_fallback_consents_user_id_live", table_name="seat_fallback_consents")
    op.drop_index("ix_seat_fallback_consents_user_id", table_name="seat_fallback_consents")
    op.drop_table("seat_fallback_consents")

    op.drop_index("ix_institution_events_institution_id_at", table_name="institution_events")
    op.drop_table("institution_events")
    INSTITUTION_EVENT_KIND.drop(op.get_bind(), checkfirst=True)

    op.drop_index("ix_subscriptions_institution_seat_id", table_name="subscriptions")
    op.drop_constraint("uq_institutions_stripe_customer_id", "institutions", type_="unique")
    op.drop_column("institution_seats", "notice_raised_for")
    op.drop_column("institution_seats", "paid_through")
    # `seat_resumed` and `seat_fallback` stay on `entitlement_transition_reason`: see the
    # module docstring.
