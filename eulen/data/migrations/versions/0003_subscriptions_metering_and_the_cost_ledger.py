"""Subscriptions, institutional seats, the two credit pools, and the cost ledger

Revision ID: 0003
Revises: 0002
Created: 2026-08-23

§4.2's `metering` and `billing` domains, plus the plan and institutional tables the
`accounts` domain owns (§18, §19, §25.2).

**Every enum type is created once, before any table uses it.** Four of them are shared —
`subscription_tier` appears on `subscriptions`, `entitlement_snapshots` (twice) and
`institutions`; `billing_interval` and `subscription_status` likewise — and a
`sa.Enum(...)` inline in `op.create_table` emits `CREATE TYPE` on every use. The second
one fails with `type already exists`, on a migration that passed review because the
first table created fine. So the types are created explicitly at the top and the columns
reference them with `create_type=False`.

**The same types are dropped explicitly in `downgrade`**, for the reason migration 0002
records: `op.drop_table` leaves the enum types behind, a downgrade that leaves them
succeeds quietly, and the *next* upgrade fails with `type "credit_pool" already exists`
— the run an operator does under pressure, after rolling something back.
`tests/eulen/data/test_migrations.py` upgrades, downgrades and upgrades again precisely
to catch that class of leftover.

**Creation order is a dependency order.** `institutions` precedes `institution_seats`;
everything user-scoped follows `users`, which migration 0002 created.

**Two structurally identical tables, deliberately** (§4.2, §18.2). `credit_buckets` holds
the general pool and `web_search_quota` holds the separate web-search budget. §4.2 names
them separately, and the separation is what makes "two independent budgets" a property of
the schema rather than of the code that reads it.

Expand-migrate-contract (§30.4): this migration only creates, so it is trivially
backward-compatible with the application version that precedes it.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SUBSCRIPTION_TIER = postgresql.ENUM(
    "idle", "mach", "escape", name="subscription_tier", create_type=False
)
"""§19.2's three plans. Shared by `subscriptions`, `entitlement_snapshots` and
`institutions`."""

BILLING_INTERVAL = postgresql.ENUM("month", "year", name="billing_interval", create_type=False)
"""§19.2's two billing periods. Annual ships at launch and is the default toggle
position."""

SUBSCRIPTION_STATUS = postgresql.ENUM(
    "active", "past_due", "paused", "institutional", name="subscription_status", create_type=False
)
"""§4.2's four statuses. `paused` is §19.5's single answer to both a deliberate
downgrade and a failed payment."""

TRANSITION_REASON = postgresql.ENUM(
    "checkout",
    "renewal",
    "upgrade",
    "downgrade",
    "payment_failed",
    "cancelled",
    "seat_redeemed",
    "seat_lapsed",
    name="entitlement_transition_reason",
    create_type=False,
)
"""Why a tier moved, on §19.5's audit row."""

INSTITUTION_STATUS = postgresql.ENUM(
    "active", "lapsed", name="institution_status", create_type=False
)

INSTITUTION_SEAT_STATUS = postgresql.ENUM(
    "available", "redeemed", name="institution_seat_status", create_type=False
)

CREDIT_WINDOW = postgresql.ENUM("5h", "5d", name="credit_window", create_type=False)
"""§18.1's dual rolling windows."""

CREDIT_POOL = postgresql.ENUM("general", "web_search", name="credit_pool", create_type=False)
"""§18.2's two independent budgets."""

CREDIT_ACTION = postgresql.ENUM(
    "low_reasoning_message",
    "medium_reasoning_message",
    "high_reasoning_message",
    "council_deliberation",
    "attachment_processing",
    "deep_research",
    "web_search_call",
    name="credit_action",
    create_type=False,
)
"""§18.3's metered actions."""

CREDIT_LEDGER_STATUS = postgresql.ENUM(
    "reserved", "settled", "released", name="credit_ledger_status", create_type=False
)
"""§18.5's reserve-then-settle cycle."""

_TYPES = (
    SUBSCRIPTION_TIER,
    BILLING_INTERVAL,
    SUBSCRIPTION_STATUS,
    TRANSITION_REASON,
    INSTITUTION_STATUS,
    INSTITUTION_SEAT_STATUS,
    CREDIT_WINDOW,
    CREDIT_POOL,
    CREDIT_ACTION,
    CREDIT_LEDGER_STATUS,
)


def _timestamp() -> sa.Column[datetime]:
    """§4.2's first convention, on every table."""
    return sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
    )


def _credits(name: str, *, nullable: bool = False) -> sa.Column[Decimal]:
    """A credit column: `numeric(18, 6)`, never a float.

    Credits are debited in fractional amounts — `w_aux` is 0.4, a web-search call is
    31.58 — and a binary float accumulates a residue over thousands of debits that
    eventually shows up as a balance that will not reach zero.
    """
    return sa.Column(name, sa.Numeric(18, 6), nullable=nullable)


def upgrade() -> None:
    bind = op.get_bind()
    for enum_type in _TYPES:
        enum_type.create(bind, checkfirst=False)

    op.create_table(
        "subscriptions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tier", SUBSCRIPTION_TIER, nullable=False),
        sa.Column("billing_interval", BILLING_INTERVAL, nullable=True),
        sa.Column("status", SUBSCRIPTION_STATUS, nullable=False),
        sa.Column("stripe_customer_id", sa.Text(), nullable=True),
        sa.Column("stripe_subscription_id", sa.Text(), nullable=True),
        sa.Column("institution_seat_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
        _timestamp(),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_subscriptions_user_id_users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_subscriptions")),
        sa.UniqueConstraint("user_id", name=op.f("uq_subscriptions_user_id")),
    )
    op.create_index(op.f("ix_subscriptions_user_id"), "subscriptions", ["user_id"], unique=False)

    op.create_table(
        "entitlement_snapshots",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("from_tier", SUBSCRIPTION_TIER, nullable=False),
        sa.Column("to_tier", SUBSCRIPTION_TIER, nullable=False),
        sa.Column("from_status", SUBSCRIPTION_STATUS, nullable=False),
        sa.Column("to_status", SUBSCRIPTION_STATUS, nullable=False),
        sa.Column("reason", TRANSITION_REASON, nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        _timestamp(),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_entitlement_snapshots_user_id_users"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_entitlement_snapshots")),
    )
    op.create_index(
        op.f("ix_entitlement_snapshots_user_id"), "entitlement_snapshots", ["user_id"], unique=False
    )

    op.create_table(
        "institutions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("tier", SUBSCRIPTION_TIER, nullable=False),
        sa.Column("billing_interval", BILLING_INTERVAL, nullable=False),
        sa.Column("seat_count", sa.Integer(), nullable=False),
        sa.Column("discount", sa.Numeric(5, 4), nullable=False),
        sa.Column("status", INSTITUTION_STATUS, nullable=False),
        sa.Column("admin_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("stripe_customer_id", sa.Text(), nullable=True),
        _timestamp(),
        sa.ForeignKeyConstraint(
            ["admin_user_id"], ["users.id"], name="fk_institutions_admin_user_id_users"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_institutions")),
    )
    op.create_index(
        op.f("ix_institutions_admin_user_id"), "institutions", ["admin_user_id"], unique=False
    )

    op.create_table(
        "institution_seats",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("institution_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("activation_key_hash", sa.Text(), nullable=False),
        sa.Column("status", INSTITUTION_SEAT_STATUS, nullable=False),
        sa.Column("redeemed_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("redeemed_at", sa.DateTime(timezone=True), nullable=True),
        _timestamp(),
        sa.ForeignKeyConstraint(
            ["institution_id"],
            ["institutions.id"],
            name="fk_institution_seats_institution_id_institutions",
        ),
        sa.ForeignKeyConstraint(
            ["redeemed_by_user_id"],
            ["users.id"],
            name="fk_institution_seats_redeemed_by_user_id_users",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_institution_seats")),
        sa.UniqueConstraint(
            "activation_key_hash", name=op.f("uq_institution_seats_activation_key_hash")
        ),
    )
    op.create_index(
        op.f("ix_institution_seats_institution_id"),
        "institution_seats",
        ["institution_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_institution_seats_redeemed_by_user_id"),
        "institution_seats",
        ["redeemed_by_user_id"],
        unique=False,
    )

    for table in ("credit_buckets", "web_search_quota"):
        # §4.2 gives the two pools two tables of the same shape (§18.2). Built from one
        # loop so they cannot drift apart in a later edit — a difference between them
        # would be a difference between the two budgets that nothing decided.
        op.create_table(
            table,
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("window", CREDIT_WINDOW, nullable=False),
            _credits("balance"),
            sa.Column("last_refill_at", sa.DateTime(timezone=True), nullable=False),
            _credits("capacity"),
            _credits("refill_per_second"),
            _timestamp(),
            sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=f"fk_{table}_user_id_users"),
            sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}")),
            sa.UniqueConstraint("user_id", "window", name=op.f(f"uq_{table}_user_id_window")),
        )
        op.create_index(op.f(f"ix_{table}_user_id"), table, ["user_id"], unique=False)

    op.create_table(
        "overage_balances",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        _credits("balance"),
        _timestamp(),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_overage_balances_user_id_users"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_overage_balances")),
        sa.UniqueConstraint("user_id", name=op.f("uq_overage_balances_user_id")),
    )
    op.create_index(
        op.f("ix_overage_balances_user_id"), "overage_balances", ["user_id"], unique=False
    )

    op.create_table(
        "credit_ledger",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reservation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("action", CREDIT_ACTION, nullable=False),
        sa.Column("pool", CREDIT_POOL, nullable=False),
        sa.Column("status", CREDIT_LEDGER_STATUS, nullable=False),
        _credits("estimated_credits"),
        _credits("settled_credits", nullable=True),
        sa.Column("real_cost_usd", sa.Numeric(18, 10), nullable=True),
        sa.Column("usage_input_tokens", sa.Integer(), nullable=True),
        sa.Column("usage_cached_input_tokens", sa.Integer(), nullable=True),
        sa.Column("usage_output_tokens", sa.Integer(), nullable=True),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        _timestamp(),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_credit_ledger_user_id_users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_credit_ledger")),
        sa.UniqueConstraint("reservation_id", name=op.f("uq_credit_ledger_reservation_id")),
    )
    op.create_index(
        "ix_credit_ledger_user_id_created_at", "credit_ledger", ["user_id", "created_at"]
    )
    op.create_index("ix_credit_ledger_settled_at", "credit_ledger", ["settled_at"])
    op.create_index(op.f("ix_credit_ledger_user_id"), "credit_ledger", ["user_id"], unique=False)

    op.create_table(
        "stripe_events",
        sa.Column("stripe_event_id", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        _timestamp(),
        sa.PrimaryKeyConstraint("stripe_event_id", name=op.f("pk_stripe_events")),
    )
    op.create_index(
        "ix_stripe_events_processed_at_created_at",
        "stripe_events",
        ["processed_at", "created_at"],
    )

    op.create_table(
        "overage_purchases",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("stripe_checkout_session_id", sa.Text(), nullable=False),
        _credits("credits_granted"),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        _timestamp(),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_overage_purchases_user_id_users"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_overage_purchases")),
        sa.UniqueConstraint(
            "stripe_checkout_session_id",
            name=op.f("uq_overage_purchases_stripe_checkout_session_id"),
        ),
    )
    op.create_index(
        op.f("ix_overage_purchases_user_id"), "overage_purchases", ["user_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_overage_purchases_user_id"), table_name="overage_purchases")
    op.drop_table("overage_purchases")

    op.drop_index("ix_stripe_events_processed_at_created_at", table_name="stripe_events")
    op.drop_table("stripe_events")

    op.drop_index(op.f("ix_credit_ledger_user_id"), table_name="credit_ledger")
    op.drop_index("ix_credit_ledger_settled_at", table_name="credit_ledger")
    op.drop_index("ix_credit_ledger_user_id_created_at", table_name="credit_ledger")
    op.drop_table("credit_ledger")

    op.drop_index(op.f("ix_overage_balances_user_id"), table_name="overage_balances")
    op.drop_table("overage_balances")

    for table in ("web_search_quota", "credit_buckets"):
        op.drop_index(op.f(f"ix_{table}_user_id"), table_name=table)
        op.drop_table(table)

    op.drop_index(op.f("ix_institution_seats_redeemed_by_user_id"), table_name="institution_seats")
    op.drop_index(op.f("ix_institution_seats_institution_id"), table_name="institution_seats")
    op.drop_table("institution_seats")

    op.drop_index(op.f("ix_institutions_admin_user_id"), table_name="institutions")
    op.drop_table("institutions")

    op.drop_index(op.f("ix_entitlement_snapshots_user_id"), table_name="entitlement_snapshots")
    op.drop_table("entitlement_snapshots")

    op.drop_index(op.f("ix_subscriptions_user_id"), table_name="subscriptions")
    op.drop_table("subscriptions")

    # The enum types outlive the tables whose columns used them. See this module's
    # docstring: dropping them here is what keeps a second upgrade after a rollback
    # working. Reversed, so a type is dropped after every table that referenced it.
    bind = op.get_bind()
    for enum_type in reversed(_TYPES):
        enum_type.drop(bind, checkfirst=False)
