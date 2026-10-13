"""Give a rendered export its own expiry: `expires_at`, a status-change stamp and an
`expired` state

Revision ID: 0101
Revises: 0100
Created: 2026-10-13

**Expand-only** (§30.4). Every statement adds; nothing rewrites a live row, and the previous
application version runs unchanged against this schema — it reads neither new column, and its
inserts are covered by the server default and the two nullables.

- **`exports.expires_at`** — when the rendered object stops being downloadable. Backfilled as
  `completed_at + 7 days` for a row that rendered, so an export made before this migration is
  given the retention the bucket has been applying to it all along rather than a fresh seven
  days it never earned.
- **`exports.status_changed_at`** — when the status last changed, which the export sweep reads
  to tell a render in flight from one whose worker died. The migration instant stamps every
  existing row, so a row already stuck is swept one horizon from now rather than immediately
  at deploy.
- **`export_status.expired`** — a fifth member. Postgres cannot remove an enum value, so the
  rollback leaves it in the type; that is harmless, because the previous version never writes
  it and a row carrying it is only ever read by the version that introduced it.

**Why `expires_at` is on the row at all, when the bucket already expires the object.** Because
a client has to be *told*, and because the object's clock is not the row's: the storage layer
now writes each export to its own named object (`eulen/data/objects.py`'s `named_key`), so the
row can state the retention its own object is on — and a client can see an export coming to
its end instead of discovering it by being handed a URL that no longer resolves.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0101"
down_revision: str | None = "0100"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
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

    # A ready row rendered at some point in the past, so its object has been ageing since
    # then — the seven days the bucket has been applying to it all along, not a fresh seven it
    # never earned (`data.objects.RETENTION[StoragePrefix.EXPORT]`, restated here because a
    # migration must not depend on application code that can move under it).
    #
    # The interval is written into the statement rather than bound: `bindparams` binds a
    # *value*, so a `sa.text("interval '7 days'")` passed as one is handed to the driver as a
    # parameter and asyncpg tries to encode it as a timestamp.
    op.execute(
        sa.text(
            "UPDATE exports "
            "SET expires_at = COALESCE(completed_at, created_at) + interval '7 days' "
            "WHERE status = 'ready'"
        )
    )

    op.create_index("ix_exports_status_expires_at", "exports", ["status", "expires_at"])
    op.execute("ALTER TYPE export_status ADD VALUE IF NOT EXISTS 'expired'")


def downgrade() -> None:
    op.drop_index("ix_exports_status_expires_at", table_name="exports")
    op.drop_column("exports", "status_changed_at")
    op.drop_column("exports", "expires_at")
    # `export_status.expired` is deliberately left in the type: Postgres cannot remove an
    # enum value, and a deployment that rolled back has no rows carrying it.
