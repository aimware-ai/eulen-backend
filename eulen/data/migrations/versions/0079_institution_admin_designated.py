"""An institution's history records its admin's designation: `institution_event_kind` gains
`admin_designated`

Revision ID: 0079
Revises: 0077
Created: 2026-12-10

Frontend-driven enhancement (2026-12-10), so an institution whose admin signs up after the deal
closed can still reach its page. `provision` names the admin only if the account already exists;
the signed operator surface now designates it, or moves it to another account, later
(`PUT /internal/v1/admin/institutions/{id}/admin`, `accounts.institutions.designate_admin`). That
is an authorization grant — the account sees every seat holder's address and usage (§19.6) — so
it is recorded in `institution_events` beside the lapses and renewals, naming the operator and
their evidence. The value is an operator kind, so the table's `operator_attributed` check already
requires both and its `stripe_attributed` check does not apply; neither constraint changes.

**Expand-only** (§30.4). One enum value, never used by this migration (Postgres refuses a new
value inside the transaction that added it — migration 0047's note), so the previous application
version runs unchanged: it never writes `admin_designated`, and no row carries the value until
this release's route records one.

**Renderable offline.** One `ALTER TYPE`; `alembic upgrade --sql` shows it as it runs.

**Rollback.** The downgrade leaves the value in place, as 0047's does: Postgres has no
`ALTER TYPE ... DROP VALUE`, and removing it would mean recreating the type and rewriting
`institution_events.kind` against live data in a rollback. An unused enum member costs nothing.
Once a designation has been recorded, a code rollback has one visible cost: the previous
release's ORM does not know the kind, so its operator routes that return *that* institution's
history (the read, and the lapse and the renewal, whose responses carry it — `billing.admin`'s
`_view`, the table's only reader) fail for it until this release is restored. Every other path
is unaffected, and the designated admin keeps their access, which lives in
`institutions.admin_user_id`.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0079"
down_revision: str | None = "0077"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Not used anywhere in this migration, for the reason the module docstring gives.
    op.execute("ALTER TYPE institution_event_kind ADD VALUE IF NOT EXISTS 'admin_designated'")


def downgrade() -> None:
    # Deliberately nothing: an enum member cannot be dropped without recreating the type.
    # See the module docstring.
    pass
