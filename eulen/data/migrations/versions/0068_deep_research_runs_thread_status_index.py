"""Index `deep_research_runs` by `(thread_id, status)`: a thread's runs that are still working

Revision ID: 0068
Revises: 0067
Created: 2026-12-06

**A thread's read lists the Deep Research runs still working in it** (§7.1, §12.3), so a reload,
a second tab or another member of a shared thread finds a queued or running run without waiting
for its next round. That read runs on every thread open, and asks for the runs of one thread
that are `queued` or `running`. `deep_research_runs` had no index leading with `thread_id`: the
only one that could answer was `ix_deep_research_runs_status`, which walks every unfinished run
on the platform to find one thread's. A study group member leaving a thread already asks the same
question (`agent.study_groups._depart`), and is served by the same index.

**One statement, and it rewrites no row.** The index is added beside the existing ones, so the
previous application version's statements are untouched and it never reads the index. A plain
`CREATE INDEX`, as every index in this schema is (0055's reasoning): one row per run.

**Renderable offline.** `alembic upgrade --sql` shows the statement as it runs.

**Rollback.** The downgrade drops the index and returns the schema to 0067's shape. No run is
read or written either way.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0068"
down_revision: str | None = "0067"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_deep_research_runs_thread_id_status", "deep_research_runs", ["thread_id", "status"]
    )


def downgrade() -> None:
    op.drop_index("ix_deep_research_runs_thread_id_status", table_name="deep_research_runs")
