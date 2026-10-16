"""Export lifecycle: expiry, state age and attempts, so a stalled or expired export is recoverable

Revision ID: 0027
Revises: 0026
Created: 2026-10-13

**Expand-only** (§30.4). Every statement adds or fills a new column; the previous application
version runs unchanged against this schema — it never reads a new column, and every insert it
makes is covered by a server default or a null.

An export row said `ready` for ever. The object behind it is removed by the bucket after seven
days (§4.3), so a client polling an old export was handed a presigned URL to nothing; a row whose
job was never dispatched (no queue, a broker outage) or whose worker died stayed `pending` or
`processing` with nothing to end it. Three columns and a state make both recoverable:

- **`exports.expires_at`** — when the object stops being downloadable. Backfilled for the rows
  already `ready` from their own `completed_at`, with the same margin the application subtracts,
  so an old export reads as expired on the first poll after deploy instead of as a dead link.
- **`exports.status_changed_at`** — when `status` last changed, the age the recovery sweep reads.
  Backfilled from `completed_at` or `created_at`, so a row already stuck is recovered at the first
  sweep rather than one lease from the deploy.
- **`exports.attempts`** — how many times a worker began rendering the row, which bounds
  recovery. `0` on every existing row.
- **`export_status` gains `expired`**: rendered, and no longer downloadable. Not used anywhere in
  this migration — Postgres refuses a newly added enum value inside the transaction that added
  it — and `ADD VALUE` is expand-only, so the application version before this one simply never
  writes it.

The rollback drops the columns and the index. The enum member stays, for the reason 0019 records:
Postgres has no `DROP VALUE`, and an unused member costs nothing — but a row already `expired`
would then read as an unknown status to the older application, which is the one cost of rolling
this back after the sweep has run.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE export_status ADD VALUE IF NOT EXISTS 'expired'")

    op.add_column("exports", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "exports",
        sa.Column(
            "status_changed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.add_column(
        "exports",
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )

    # The application's retention is seven days less a one-hour margin (`exports.expiry_of`).
    op.execute(
        """
        UPDATE exports
           SET expires_at = completed_at + interval '7 days' - interval '1 hour'
         WHERE status = 'ready' AND completed_at IS NOT NULL
        """
    )
    op.execute("UPDATE exports SET status_changed_at = COALESCE(completed_at, created_at)")

    op.create_index(
        "ix_exports_status_status_changed_at", "exports", ["status", "status_changed_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_exports_status_status_changed_at", table_name="exports")
    op.drop_column("exports", "attempts")
    op.drop_column("exports", "status_changed_at")
    op.drop_column("exports", "expires_at")
