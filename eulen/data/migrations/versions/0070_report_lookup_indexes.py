"""Index the two columns that say which messages are reports: `deep_research_runs.message_id`
and `task_runs.result_ref`

Revision ID: 0070
Revises: 0069
Created: 2026-12-07

**A thread's read now marks each message that is an exportable report** (§16.4,
`MessageResponse.report`), so a client offers Export only where the export would be accepted.
That read runs on every thread open and asks, for every message on the path, whether a Deep
Research run wrote it (`deep_research_runs.message_id`) or a task's run posted it
(`task_runs.result_ref`). Neither column had an index, so each read would walk both tables; the
export's own check asked the same question one message at a time, rarely enough to hide it.

**Two statements, and they rewrite no row.** Each index is added beside the existing ones, so
the previous application version's statements are untouched and it never reads them. A plain
`CREATE INDEX`, as every index in this schema is (0055's reasoning).

**Renderable offline.** `alembic upgrade --sql` shows both statements as they run.

**Rollback.** The downgrade drops both indexes and returns the schema to 0069's shape. No row is
read or written either way.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0070"
down_revision: str | None = "0069"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_deep_research_runs_message_id", "deep_research_runs", ["message_id"])
    op.create_index("ix_task_runs_result_ref", "task_runs", ["result_ref"])


def downgrade() -> None:
    op.drop_index("ix_task_runs_result_ref", table_name="task_runs")
    op.drop_index("ix_deep_research_runs_message_id", table_name="deep_research_runs")
