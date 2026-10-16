"""Agentic-boundary corrections — Council call ids and labels, idempotency keys, deadline lead

Revision ID: 0026
Revises: 0025
Created: 2026-10-13

**Expand-only** (§30.4): every statement adds, and the previous application version runs
unchanged against this schema.

1. **`council_takes.provider_request_id` (text)** — the provider's own request id for the call
   that produced a row, the same identifier the ledger's cost row carries (§13.2, §25.2).
   `generation_id` held a locally minted uuid that named no call; it is left in place,
   unwritten, because the previous release still writes it, and is dropped in a later release.
2. **`council_takes.agent_role` holds a panelist's label, never its prompt** — the prompt is
   Eulen's internal instruction to the model and is not returned to a student (§26.3). The
   rows already written are rewritten from each of the four prompts to its label.
3. **`deep_research_runs.idempotency_key` and `council_sessions.idempotency_key`** —
   `Idempotency-Key` on the two cost-incurring start routes (§26.3), unique per student so a
   resend finds the run it already started rather than opening and holding for a second.
4. **`scheduled_tasks.prepare_before_minutes`** — how far ahead of its deadline a one-shot
   deadline task prepares (§14.1; founder decision 2026-10-16: a student-chosen preset, and a
   deadline closer than the lead is refused). Defaulted to a day so every existing task
   carries it; an occurrence already scheduled is left where it is, since recomputing a
   pending deadline task's occurrence could move it into the past and fire it at once.

The rollback drops what this adds. The labels written in step 2 stay labels: the previous
release returns `agent_role` as stored, and a label is what it should have returned.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The four panelist prompts as `council.PANELIST_ROLES` wrote them into `agent_role`, and the
# label each becomes. Frozen here rather than imported: a migration states the data it was
# written against, whatever the module says later.
_PROMPT_TO_LABEL: tuple[tuple[str, str], ...] = (
    (
        "You are one of several independent thinkers asked this question separately, with "
        "no knowledge of what the others will say. Answer rigorously and carefully, "
        "favouring precision over breadth — you would rather be narrowly right than "
        "broadly plausible.",
        "precision",
    ),
    (
        "You are one of several independent thinkers asked this question separately, with "
        "no knowledge of what the others will say. Answer by looking for what is easy to "
        "miss — an assumption worth questioning, an angle a straightforward reading would "
        "skip.",
        "lateral",
    ),
    (
        "You are one of several independent thinkers asked this question separately, with "
        "no knowledge of what the others will say. Answer practically, oriented toward "
        "what the student can actually do or conclude from this.",
        "practical",
    ),
    (
        "You are one of several independent thinkers asked this question separately, with "
        "no knowledge of what the others will say. Answer by stress-testing the obvious "
        "response — where would it break, what would a skeptic say.",
        "skeptic",
    ),
)


def upgrade() -> None:
    # ---------------------------------------------------------------- Council ---

    op.add_column("council_takes", sa.Column("provider_request_id", sa.Text(), nullable=True))
    for prompt, label in _PROMPT_TO_LABEL:
        op.execute(
            sa.text(
                "UPDATE council_takes SET agent_role = :label WHERE agent_role = :prompt"
            ).bindparams(label=label, prompt=prompt)
        )

    # ------------------------------------------------------------- idempotency ---

    op.add_column("deep_research_runs", sa.Column("idempotency_key", sa.Text(), nullable=True))
    op.create_unique_constraint(
        "uq_deep_research_runs_user_id_idempotency_key",
        "deep_research_runs",
        ["user_id", "idempotency_key"],
    )
    op.add_column("council_sessions", sa.Column("idempotency_key", sa.Text(), nullable=True))
    op.create_unique_constraint(
        "uq_council_sessions_user_id_idempotency_key",
        "council_sessions",
        ["user_id", "idempotency_key"],
    )

    # ------------------------------------------- the deadline's lead (§14.1, §14.2) ---

    op.add_column(
        "scheduled_tasks",
        sa.Column(
            "prepare_before_minutes", sa.Integer(), server_default=sa.text("1440"), nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_column("scheduled_tasks", "prepare_before_minutes")

    op.drop_constraint(
        "uq_council_sessions_user_id_idempotency_key", "council_sessions", type_="unique"
    )
    op.drop_column("council_sessions", "idempotency_key")
    op.drop_constraint(
        "uq_deep_research_runs_user_id_idempotency_key", "deep_research_runs", type_="unique"
    )
    op.drop_column("deep_research_runs", "idempotency_key")

    op.drop_column("council_takes", "provider_request_id")
