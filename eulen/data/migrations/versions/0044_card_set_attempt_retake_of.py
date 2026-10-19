"""Which attempt a review was a retake of, so its scope is a fact rather than an inference

Revision ID: 0044
Revises: 0043
Created: 2026-10-19

**Expand-only** (§30.4). One nullable column, and the previous application version runs
unchanged against this schema: it reads nothing new, and its inserts are covered by the null.

- **`card_set_attempts.retake_of_attempt_id`** — the attempt this pass was a retake of, null
  for a pass through the whole set. A retake answers only the cards that attempt was marked
  wrong on, so its `score` is out of that scope's `total` rather than out of the set's size.
  Without the column the history surface could not tell a retake of two missed cards from a
  full pass through a two-card set, and `total` would have meant two different things on one
  screen.

**Deliberately no foreign key**, for the reason `document_edit_requests.revision_id` and
`document_revisions.generation_id` carry none. The only deletion path is `cards.delete_set`,
which removes a set's attempts together: a cascade from the attempt named here would take the
retake with it, which is a rule this record does not want ("the earlier attempt is gone, so
the student's later pass is gone too"), and a plain reference keeps `delete_set`'s single
statement working whatever order the rows go in. The link is validated at write
(`cards.record_attempt`): it must name an earlier attempt of the same set, owned by the same
student, and it is read back only through the set the attempt already belongs to.

The rollback drops the column. The scope of a retake becomes unrecorded — the state before
this migration, where a retake could not be expressed at all. No attempt, card or set is
touched.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0044"
down_revision: str | None = "0043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "card_set_attempts",
        sa.Column("retake_of_attempt_id", postgresql.UUID(as_uuid=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("card_set_attempts", "retake_of_attempt_id")
