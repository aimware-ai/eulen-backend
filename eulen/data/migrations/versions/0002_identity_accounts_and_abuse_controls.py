"""Identity, accounts, reference entities, abuse controls and the outbox

Revision ID: 0002
Revises: 0001
Created: 2026-08-22

The `accounts` domain of §4.2, plus the two tables §6 needs and the one §23.3 does.

**Creation order is a dependency order, not an alphabetical one.** `universities` and
`majors` precede `users` because `users` references them; `users` precedes
`user_identities` and `device_signals` for the same reason. Alembic emitted this order
from the metadata and it is preserved deliberately — reordering it would produce a
migration that applies against a database where the tables already exist and fails
against an empty one, which is the failure that only appears on a fresh environment.

**The two enum types are dropped in `downgrade`, and that line is the point of writing
this file by hand.** `op.drop_table` removes a table and leaves the enum types its
columns used behind, because Postgres types are schema objects in their own right. A
downgrade that leaves them succeeds quietly and breaks the *next* upgrade with
`type "user_role" already exists` — the run an operator does under pressure, after
rolling something back. `tests/eulen/data/test_migrations.py` upgrades, downgrades and
upgrades again precisely to catch this class of leftover.

Expand-migrate-contract (§30.4): this migration only creates, so it is trivially
backward-compatible with the application version that precedes it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

USER_ROLE = sa.Enum("student", "teacher", name="user_role")
"""§5.5's tone field. Two values, and a permission difference is not one of them."""

USER_LANGUAGE = sa.Enum("en", "ar", name="user_language")
"""§22.1's two equal languages."""


def upgrade() -> None:
    op.create_table(
        "disposable_domains",
        sa.Column("domain", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("domain", name=op.f("pk_disposable_domains")),
    )

    op.create_table(
        "majors",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("match_key", sa.Text(), nullable=False),
        sa.Column("canonical_name_en", sa.Text(), nullable=False),
        sa.Column("canonical_name_ar", sa.Text(), nullable=True),
        sa.Column(
            "aliases",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column("curated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_majors")),
        sa.UniqueConstraint("match_key", name=op.f("uq_majors_match_key")),
    )

    op.create_table(
        "universities",
        sa.Column("country", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("match_key", sa.Text(), nullable=False),
        sa.Column("canonical_name_en", sa.Text(), nullable=False),
        sa.Column("canonical_name_ar", sa.Text(), nullable=True),
        sa.Column(
            "aliases",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column("curated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_universities")),
        sa.UniqueConstraint("match_key", name=op.f("uq_universities_match_key")),
    )

    op.create_table(
        "users",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "institutional_email_detected",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("role", USER_ROLE, nullable=True),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("residence", sa.Text(), nullable=True),
        sa.Column("university_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("major_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "preferred_language",
            USER_LANGUAGE,
            server_default=sa.text("'en'"),
            nullable=False,
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["major_id"], ["majors.id"], name="fk_users_major_id_majors"),
        sa.ForeignKeyConstraint(
            ["university_id"], ["universities.id"], name="fk_users_university_id_universities"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
    )

    op.create_table(
        "user_identities",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("provider_subject", sa.Text(), nullable=False),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_user_identities_user_id_users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_user_identities")),
        sa.UniqueConstraint(
            "provider",
            "provider_subject",
            name=op.f("uq_user_identities_provider_provider_subject"),
        ),
    )
    op.create_index(
        op.f("ix_user_identities_user_id"), "user_identities", ["user_id"], unique=False
    )

    op.create_table(
        "device_signals",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("observed_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("signal_hash", sa.Text(), nullable=True),
        sa.Column("ip_hash", sa.Text(), nullable=False),
        sa.Column("asn", sa.Text(), nullable=True),
        sa.Column("header_hash", sa.Text(), nullable=False),
        sa.Column("first_seen", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen", sa.DateTime(timezone=True), nullable=False),
        sa.Column("count", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["observed_user_id"], ["users.id"], name="fk_device_signals_observed_user_id_users"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_device_signals")),
    )
    op.create_index(op.f("ix_device_signals_asn"), "device_signals", ["asn"], unique=False)
    op.create_index(
        op.f("ix_device_signals_last_seen"), "device_signals", ["last_seen"], unique=False
    )
    op.create_index(
        op.f("ix_device_signals_observed_user_id"),
        "device_signals",
        ["observed_user_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_device_signals_signal_hash"), "device_signals", ["signal_hash"], unique=False
    )

    op.create_table(
        "outbound_events",
        sa.Column("event_id", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("event_id", name=op.f("pk_outbound_events")),
    )
    op.create_index(
        op.f("ix_outbound_events_next_attempt_at"),
        "outbound_events",
        ["next_attempt_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_outbound_events_next_attempt_at"), table_name="outbound_events")
    op.drop_table("outbound_events")

    op.drop_index(op.f("ix_device_signals_signal_hash"), table_name="device_signals")
    op.drop_index(op.f("ix_device_signals_observed_user_id"), table_name="device_signals")
    op.drop_index(op.f("ix_device_signals_last_seen"), table_name="device_signals")
    op.drop_index(op.f("ix_device_signals_asn"), table_name="device_signals")
    op.drop_table("device_signals")

    op.drop_index(op.f("ix_user_identities_user_id"), table_name="user_identities")
    op.drop_table("user_identities")

    op.drop_table("users")
    op.drop_table("universities")
    op.drop_table("majors")
    op.drop_table("disposable_domains")

    # The enum types outlive the table whose columns used them. See this module's
    # docstring: dropping them here is what keeps a second upgrade after a rollback
    # working.
    bind = op.get_bind()
    USER_LANGUAGE.drop(bind, checkfirst=False)
    USER_ROLE.drop(bind, checkfirst=False)
