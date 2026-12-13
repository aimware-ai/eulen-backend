"""Expand: an admin designation in `institution_events` names the account it made the admin and
the one it replaced, and a provisioning names the admin it set

Revision ID: 0085
Revises: 0084
Created: 2026-12-13

The founders' decision of 2026-12-12. A designation (`admin_designated`, migration 0079) grants an
account sight of every seat holder's address and usage (§19.6), and its row said only *that* the
admin changed: the account it named appeared in a log line, and the account it replaced appeared
nowhere. Two nullable columns now carry both, so the history answers "who could see the seat list,
and since when" on its own:

- `admin_user_id`, the account the designation made the admin;
- `previous_admin_user_id`, the account it stopped being — null when the institution had none.

**A provisioning that names the admin is the first designation** (within the same decision: the
history records who became admin), so its `provisioned` row carries that account in `admin_user_id`.
It never carries a previous admin: an institution being provisioned has had none.

**Both `ON DELETE SET NULL`**, as `institution_exports.admin_user_id` is (0083): account deletion is
soft today (§4.6), but an audit row must never be the thing that stops an account being removed.

**Only a designation, or a provisioning's new admin, may name them**
(`ck_institution_events_admins_only_on_designation`): an `admin_designated` row may set either, a
`provisioned` row only `admin_user_id`, and every other kind — a lapse, a renewal, a Stripe report —
neither. Those are about the licence, not about who administers it, and a row of one that named an
admin would be claiming a grant that never happened. One-directional on purpose: a designation or a
provisioning may carry nulls, because the reference clears itself when an account is removed and
because the rows recorded before this revision have none (below). The check is validated as it is
added; every existing row has both columns null, so it holds, and `institution_events` is an
institution's handful of rows a year, so the scan under the lock is brief.

**Nothing is backfilled.** The account a past designation made the admin is in that release's log
line at best, and the one it replaced was never recorded anywhere; filling either in now would mean
inventing it. A provisioning's admin is not inferred either: `institutions.admin_user_id` says who
administers the institution now, not whom the provisioning named. A row recorded before this
revision keeps both columns null, and the operator view shows them as unknown rather than guessed.

**No index on either column.** The reads are an institution's history, served by
`ix_institution_events_institution_id_at`, and §25.4's archive of one account, which filters a table
of a few rows per institution; `institution_exports.admin_user_id` (0083) is unindexed for the same
reason.

**Expand-migrate-contract (§30.4).** Two nullable columns and a check the previous application
version already satisfies: it never writes either column, so every row it writes has both null.

**0050's two checks get the names the model gives them.** Migration 0050 passed full names
(`ck_institution_events_operator_attributed`, `…_stripe_attributed`) where the naming convention
expects the short one, so the convention prefixed them a second time and every database holds
`ck_institution_events_ck_institution_events_…`. Nothing reads a constraint's name except an
error message and a later migration that drops it, so they are renamed here, on the table this
revision already alters: a rename changes no definition and validates nothing. A scan of every
constraint and index after `upgrade head` for a repeated prefix found these two and no others.

**Renderable offline.** Two `ADD COLUMN`s, two foreign keys, one check and two renames;
`alembic upgrade --sql` shows each.

**Rollback.** The downgrade drops the check, the foreign keys and the columns, and with them the
record of which accounts each designation and provisioning named; the rows themselves stay. It
names 0050's checks back as 0050 left them, so 0050's own downgrade, and anything else written
against those names, finds them.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

_RENAMED: tuple[tuple[str, str], ...] = (
    (
        "ck_institution_events_ck_institution_events_operator_attributed",
        "ck_institution_events_operator_attributed",
    ),
    (
        "ck_institution_events_ck_institution_events_stripe_attributed",
        "ck_institution_events_stripe_attributed",
    ),
)
"""0050's checks: the name it left, and the name the model's convention gives."""

revision: str = "0085"
down_revision: str | None = "0084"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "institution_events",
        sa.Column("admin_user_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "institution_events",
        sa.Column("previous_admin_user_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_institution_events_admin_user_id_users",
        "institution_events",
        "users",
        ["admin_user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_institution_events_previous_admin_user_id_users",
        "institution_events",
        "users",
        ["previous_admin_user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    # Named by the convention, as 0072's is: ck_institution_events_admins_only_on_designation.
    op.create_check_constraint(
        "admins_only_on_designation",
        "institution_events",
        "kind = 'admin_designated' "
        "OR (kind = 'provisioned' AND previous_admin_user_id IS NULL) "
        "OR (admin_user_id IS NULL AND previous_admin_user_id IS NULL)",
    )
    for left, intended in _RENAMED:
        op.execute(f"ALTER TABLE institution_events RENAME CONSTRAINT {left} TO {intended}")


def downgrade() -> None:
    for left, intended in _RENAMED:
        op.execute(f"ALTER TABLE institution_events RENAME CONSTRAINT {intended} TO {left}")
    op.drop_constraint("admins_only_on_designation", "institution_events", type_="check")
    op.drop_constraint(
        "fk_institution_events_previous_admin_user_id_users",
        "institution_events",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_institution_events_admin_user_id_users", "institution_events", type_="foreignkey"
    )
    op.drop_column("institution_events", "previous_admin_user_id")
    op.drop_column("institution_events", "admin_user_id")
