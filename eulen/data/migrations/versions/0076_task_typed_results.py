"""Expand: typed task-run results, idempotent task creation and an editable schedule

Revision ID: 0076
Revises: 0075
Created: 2026-12-09

Frontend-driven enhancements (2026-12-09), so the agent-tasks surface reads facts rather than
parsing them:

- **`task_runs.failure_code`, `result_message_id`, `research_run_id`, `result_excerpt`.**
  `result_ref` overloads three meanings — a message id, a Deep Research run id, or raw text — and
  `failure_reason` is English prose. The application now writes each fact into its own column
  wherever it writes those two, in the same transaction, and keeps writing both as before, so the
  notifications that read `result_ref` are unchanged. `failure_code` is text, as `exports.
  error_reason`'s codes are (0071): a code added later is one more string, not an enum migration.
- **`scheduled_tasks.idempotency_key`**, unique per student, so a resent `POST /v1/tasks` creates
  one task rather than two — the column `council_sessions` and `deep_research_runs` already carry.
- **`scheduled_tasks.rescheduled_at`**, the instant an edited schedule's recurrence is walked from
  (`ScheduledTask.anchor`); null for a task never edited, which keeps walking from `created_at`.
- **`ix_scheduled_tasks_user_id_created_at`**, the cursor-paginated task list's index.

**What is backfilled, and only where it is unambiguous.** A run whose `result_ref` is the id of an
existing message gets that id as `result_message_id`. A run that launched a Deep Research run gets
that run's id as `research_run_id`, found by the run's own record of which occurrence launched it
(`deep_research_runs.checkpoint -> 'origin' ->> 'task_run_id'`), which survives the report replacing
`result_ref` with its message. `last_run_at` — until now written only when a successor was booked —
is set from the newest finished run that was not a dormant skip, so a task that completed says when
it last ran. Everything else stays null: an English `failure_reason` is not translated into a code,
and raw text is not moved into `result_excerpt`.

The text-to-uuid casts are guarded by a `CASE` on the canonical form `str(uuid)` writes, so a
`result_ref` holding prose is never cast and the statement cannot fail on one.

**Expand-migrate-contract (§30.4).** Nullable columns, a new index and a new unique constraint
whose column is null on every existing row (Postgres treats nulls as distinct): the previous
application version neither reads nor writes any of them.

**Renderable offline.** DDL and three `UPDATE ... FROM` statements; `alembic upgrade --sql` shows
them.

**Rollback.** The downgrade drops the index, the constraint and the columns. The typed facts are
lost, and every run reads as it did before this revision through `result_ref` and
`failure_reason`, which this revision never changes; `last_run_at` keeps its backfilled values,
which the previous release reads as it read its own.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0076"
down_revision: str | None = "0075"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID_TEXT = "'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'"
"""The canonical text of a UUID, as `str(uuid.UUID)` writes it — the only form `result_ref`
ever held an id in."""


def upgrade() -> None:
    op.add_column("task_runs", sa.Column("failure_code", sa.Text(), nullable=True))
    op.add_column(
        "task_runs", sa.Column("result_message_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.add_column(
        "task_runs", sa.Column("research_run_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.add_column("task_runs", sa.Column("result_excerpt", sa.Text(), nullable=True))
    op.add_column("scheduled_tasks", sa.Column("idempotency_key", sa.Text(), nullable=True))
    op.add_column(
        "scheduled_tasks",
        sa.Column("rescheduled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_unique_constraint(
        "uq_scheduled_tasks_user_id_idempotency_key",
        "scheduled_tasks",
        ["user_id", "idempotency_key"],
    )
    op.create_index(
        "ix_scheduled_tasks_user_id_created_at",
        "scheduled_tasks",
        ["user_id", "created_at"],
    )

    op.execute(
        f"""
        UPDATE task_runs AS run
        SET result_message_id = message.id
        FROM messages AS message
        WHERE run.result_ref ~ {_UUID_TEXT}
          AND message.id = CASE
              WHEN run.result_ref ~ {_UUID_TEXT} THEN run.result_ref::uuid
          END
        """
    )
    op.execute(
        f"""
        UPDATE task_runs AS run
        SET research_run_id = research.id
        FROM deep_research_runs AS research
        WHERE research.checkpoint -> 'origin' ->> 'task_run_id' ~ {_UUID_TEXT}
          AND run.id = CASE
              WHEN research.checkpoint -> 'origin' ->> 'task_run_id' ~ {_UUID_TEXT}
                  THEN (research.checkpoint -> 'origin' ->> 'task_run_id')::uuid
          END
        """
    )
    op.execute(
        """
        UPDATE scheduled_tasks AS task
        SET last_run_at = latest.finished_at
        FROM (
            SELECT task_id, max(finished_at) AS finished_at
            FROM task_runs
            WHERE finished_at IS NOT NULL AND status <> 'skipped'
            GROUP BY task_id
        ) AS latest
        WHERE latest.task_id = task.id
          AND (task.last_run_at IS NULL OR task.last_run_at < latest.finished_at)
        """
    )


def downgrade() -> None:
    op.drop_index("ix_scheduled_tasks_user_id_created_at", table_name="scheduled_tasks")
    op.drop_constraint(
        "uq_scheduled_tasks_user_id_idempotency_key", "scheduled_tasks", type_="unique"
    )
    op.drop_column("scheduled_tasks", "rescheduled_at")
    op.drop_column("scheduled_tasks", "idempotency_key")
    op.drop_column("task_runs", "result_excerpt")
    op.drop_column("task_runs", "research_run_id")
    op.drop_column("task_runs", "result_message_id")
    op.drop_column("task_runs", "failure_code")
