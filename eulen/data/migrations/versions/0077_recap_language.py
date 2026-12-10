"""Expand: `recaps.language`

Revision ID: 0077
Revises: 0076
Created: 2026-12-10

Frontend-driven enhancement (2026-12-10), so the Dashboard can mark the recap's language. A
recap's `summary` is phrased in the account's `preferred_language` at the moment the weekly job
writes it (`retention.jobs._generate_one`), and that language may differ from the interface's when
the recap is read — the account's language changed since, or the interface follows the device. A
client that renders the paragraph must name its language and direction (WCAG 2.2 SC 3.1.2,
Language of Parts), which it can only do if the row says which language it is in. The column
stores that language, in the `user_language` type every other language column in the schema uses
(`users.preferred_language`, `seat_fallback_consents.language`).

**Nothing is backfilled.** The language a stored summary was phrased in was never recorded, and the
account's language today is not evidence of it: a student who switched since would have their old
recaps mislabelled, which is worse for a client than an honest null. A row written before this
revision keeps a null `language`; every recap written after it carries one.

**Expand-migrate-contract (§30.4).** A nullable column of an existing type: the previous application
version neither reads nor writes it, and its inserts, which do not name it, leave it null.

**Renderable offline.** One `ALTER TABLE`; `alembic upgrade --sql` shows it as it runs.

**Rollback.** The downgrade drops the column. The languages recorded since are lost and every recap
reads as it did before this revision; the `user_language` type stays, since `users` still uses it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0077"
down_revision: str | None = "0076"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

USER_LANGUAGE = postgresql.ENUM("en", "ar", name="user_language", create_type=False)
"""The type migration 0002 created for `users.preferred_language`, reused rather than recreated."""


def upgrade() -> None:
    op.add_column("recaps", sa.Column("language", USER_LANGUAGE, nullable=True))


def downgrade() -> None:
    op.drop_column("recaps", "language")
