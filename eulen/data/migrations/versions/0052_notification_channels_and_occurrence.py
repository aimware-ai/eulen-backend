"""Whether a notification was recorded in-app, and the occurrence it was raised for

Revision ID: 0052
Revises: 0051
Created: 2026-10-21

**Expand-only** (§30.4). Two columns and one unique constraint, and the previous application
version runs unchanged against this schema: it reads neither column, its inserts take the
default `in_app = true` and a null `occurrence`, and nulls are distinct under the constraint.

- **`notifications.in_app`** — whether the student had the category on in-app when the row was
  recorded. §17.4 makes each channel its own switch, but a category off in-app used to record
  nothing at all, which took its email with it. A category still on for email is now recorded
  `false`, so the email has a durable row to be delivered from and `emailed_at` to be kept on,
  and no in-app surface shows it. Every existing row was recorded with the category on in-app
  — the only way a row could be written before this revision — so the default is the truth
  about each of them.
- **`notifications.occurrence`** with **`uq_notifications_user_id_category_occurrence`** — what
  makes a notification the one for a single real event. A streak milestone was raised again by
  every answered turn on the day it was reached and by every retry of the job that raised it;
  naming the streak's first day and the rung lets the database refuse the second row. Existing
  rows are left null: nothing they were raised for can be reconstructed, and a null is
  unconstrained.

The rollback drops the constraint and both columns. Rows recorded only for email then read as
in-app ones — the state before this migration could not express them — and a milestone can be
raised twice again. No notification is deleted.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0052"
down_revision: str | None = "0051"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "notifications",
        sa.Column("in_app", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )
    op.add_column("notifications", sa.Column("occurrence", sa.Text(), nullable=True))
    op.create_unique_constraint(
        "uq_notifications_user_id_category_occurrence",
        "notifications",
        ["user_id", "category", "occurrence"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_notifications_user_id_category_occurrence", "notifications", type_="unique"
    )
    op.drop_column("notifications", "occurrence")
    op.drop_column("notifications", "in_app")
