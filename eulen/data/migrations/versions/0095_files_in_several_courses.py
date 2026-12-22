"""Contract: a Library item is filed under several courses; and a day's card reviews are counted

Revision ID: 0095
Revises: 0094
Created: 2026-12-22

**`library_items.course_ids` replaces `course_id`** (founder decision, 2026-12-22, §32.135): an
array of the catalogue courses the item is in, empty for none. An item filed under a course before
keeps it as its one entry. An array, as `tags` is: it is read only with its item, and a course is
never deleted, only withdrawn, so there is nothing for a foreign key to guard against.

**`daily_activity.cards_reviewed`** counts the cards a student answered in saved reviews on a day,
which now count towards the streak. **Nothing is backfilled**: days before this keep the rule they
were counted by, so no student finds a past day changed.

**Expand-migrate-contract (§30.4).** The new columns and the drop of `course_id` are one release, as
0039's drop was and for its reason: nothing has been deployed (`OPERATIONS.md` §1), so no running
version can still select the column.

**Renderable offline.** `ALTER TABLE`s, one `UPDATE` and one index drop.

**Rollback.** The downgrade restores `course_id`, its foreign key and its index, and files each item
under the first course it was added to. **An item's other courses are lost**, because the older
schema has room for one. The review counts are dropped, and a day that held only reviews goes with
them: the older rule never counted it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0095"
down_revision: str | None = "0094"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "library_items",
        sa.Column(
            "course_ids",
            postgresql.ARRAY(postgresql.UUID(as_uuid=True)),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
    )
    op.execute("UPDATE library_items SET course_ids = ARRAY[course_id] WHERE course_id IS NOT NULL")
    op.drop_index("ix_library_items_user_id_course_id", table_name="library_items")
    op.drop_constraint("fk_library_items_course_id_courses", "library_items", type_="foreignkey")
    op.drop_column("library_items", "course_id")
    op.add_column(
        "daily_activity",
        sa.Column("cards_reviewed", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )


def downgrade() -> None:
    op.execute("DELETE FROM daily_activity WHERE turns = 0")
    op.drop_column("daily_activity", "cards_reviewed")
    op.add_column(
        "library_items", sa.Column("course_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.execute("UPDATE library_items SET course_id = course_ids[1]")
    op.create_foreign_key(
        "fk_library_items_course_id_courses", "library_items", "courses", ["course_id"], ["id"]
    )
    op.create_index(
        "ix_library_items_user_id_course_id",
        "library_items",
        ["user_id", "course_id"],
        postgresql_where=sa.text("course_id IS NOT NULL"),
    )
    op.drop_column("library_items", "course_ids")
