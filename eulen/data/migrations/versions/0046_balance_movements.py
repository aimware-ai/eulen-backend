"""One durable economic effect on a student's ledger: `balance_movements`

Revision ID: 0046
Revises: 0045
Created: 2026-10-21

**Expand-only** (§30.4). One new table and its two enum types; nothing is rewritten,
backfilled or constrained on an existing one. The previous application version runs
unchanged against this schema: it never reads the table, and the foreign key points from
the new table at `users`, so no statement it issues is affected.

**What a row is: the intent of one economic effect.** "This signed amount must land on
this account's ledger, as of this instant, under this operation name." The row is inserted
in the same transaction as the write that authorises it — a purchase's grant, a refund's
clawback, a settle's return — so the two commit and roll back together. The Redis side is
then applied *after* that transaction commits, idempotently, from this row
(`eulen.accounts.movements`).

**Why this table exists.** Redis holds the live balances and Postgres is their mirror
(§4.4). Until now the Redis write happened inside the caller's transaction, so a rollback
left the balance moved and the guard that authorised it gone: a redelivered refund clawed
back twice, a grant survived a rollback its purchase did not, and a settle's mirror could
launder an uncommitted effect into the durable record. A durable intent plus a post-commit
apply is what lets an economic effect survive retries, concurrency and crashes exactly
once. §23.3 already requires an outbox event to share a transaction with the change that
caused it; this is the metering half of that same rule.

**`op_id` is the operation's name, not a fresh id.** It is the business-stable identity of
the effect — `grant:{checkout_session}`, `refund:{payment_intent}:{target}`,
`settle:{reservation}`, `hold:{reservation}`, `top:{reservation}:{step}` — so a replayed
event reaches the same row and no-ops, and a second row for the same fact is impossible
rather than merely unlikely. Unique rather than the primary key, so the row keeps the
schema-wide UUID primary key convention.

**`kind` is whether the effect is owed or asked for** (`MovementKind`). An owed effect —
a grant, a clawback, a settle's return — lands whatever the balances are. An asked-for one
is an admission's hold or a stepped action's top-up, recorded before the work begins, and
the bucket may refuse it; that is what `state = 'refused'` records, and why the two kinds
alone can end there. A refusal is terminal: re-asking on the next sweep would admit an
action the caller was already told could not be.

**`reservation_id` is the action whose hold an effect moves**, for the two asked-for kinds.
The hold's row exists before the bucket has agreed to it, so the movement is the only thing
that names it; a top-up extends the row its action already has. It is a foreign key on
`credit_ledger.reservation_id` rather than a name in `reference`, because the apply writes
that row and must not be able to write one that is not there. Owed effects leave it null and
name their action in `op_id` instead — they are addressed *by* an action, not *of* one.

**`from_overage` is null where the bucket decides the ledger.** An owed effect names the
ledger it moves. An admission's hold cannot: §18.7's check order picks it at the instant of
the debit, so the row says "yet to be decided" and the apply writes the answer onto it and
onto the action's row in the same write. The action's row is `pending` until then, so
nothing can book against a hold whose ledger is still unknown.

**`pool` is nullable, and that is the honest shape.** `from_overage` names the ledger the
effect moves; `pool` names the window pair. The overage ledger is one balance per account
and not per pool (§18.7), so a grant, a refund or a dispute moves it with no pool of its
own and the column is null. An effect that draws an action's overage still records that
action's pool, for the audit trail.

**`effective_at`** is the instant the effect is as-of. The bucket's monotone clock runs
forward from here and the refill is computed to it, never past it: a movement applied late
must not look like it landed late (§18.4).

**`capacity_5h` / `capacity_5d` are the effect's denomination**, null where the caller
named no plan. A return is the inverse of the spend that placed the hold, so it has to be
applied against the capacities that spend was admitted under; reading them anew at apply
time would clamp a return under a smaller plan and leave the round trip not netting to the
action's charge. The apply writes them onto the mirror rows beside the balance, which is
also how a plan change reaches the durable record.

**No backfill, and that is the honest choice.** A movement made before this migration has
no row: the Redis key was written and there is no intent to replay. Leaving that history
unrecorded is what was true — reconstructing it would mean inventing intents from balances
that have since moved. The ledger starts at deploy.

The rollback drops the table and the type. A movement then has nowhere to be recorded,
which is the state before this migration: the effect was applied inline or not at all. No
`credit_ledger`, `ledger_lines` or bucket row is touched.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0046"
down_revision: str | None = "0045"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CREDIT_POOL = postgresql.ENUM("general", "web_search", name="credit_pool", create_type=False)
"""The existing pool enum from `0003`, reused so a movement names its budget with the same
type every other metering row does."""

MOVEMENT_STATE = postgresql.ENUM(
    "pending",
    "applied",
    "refused",
    name="balance_movement_state",
    create_type=False,
)

MOVEMENT_KIND = postgresql.ENUM(
    "adjust",
    "hold",
    "top_up",
    name="balance_movement_kind",
    create_type=False,
)


def upgrade() -> None:
    MOVEMENT_STATE.create(op.get_bind(), checkfirst=True)
    MOVEMENT_KIND.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "balance_movements",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("op_id", sa.Text(), nullable=False),
        sa.Column("kind", MOVEMENT_KIND, nullable=False),
        sa.Column("reservation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("pool", CREDIT_POOL, nullable=True),
        sa.Column("from_overage", sa.Boolean(), nullable=True),
        sa.Column("amount", sa.Numeric(18, 6), nullable=False),
        sa.Column("capacity_5h", sa.Numeric(18, 6), nullable=True),
        sa.Column("capacity_5d", sa.Numeric(18, 6), nullable=True),
        sa.Column("state", MOVEMENT_STATE, nullable=False),
        sa.Column("reference", sa.Text(), nullable=True),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_balance_movements_user_id_users"
        ),
        sa.ForeignKeyConstraint(
            ["reservation_id"],
            ["credit_ledger.reservation_id"],
            name="fk_balance_movements_reservation_id_credit_ledger",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_balance_movements"),
        sa.UniqueConstraint("op_id", name="uq_balance_movements_op_id"),
    )
    # Two reads, both frequent and both narrow: the sweeper's "what is still pending", and
    # §25.2's "this student's movement history".
    op.create_index(
        "ix_balance_movements_state_created_at", "balance_movements", ["state", "created_at"]
    )
    op.create_index(
        "ix_balance_movements_user_id_created_at", "balance_movements", ["user_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_balance_movements_user_id_created_at", table_name="balance_movements")
    op.drop_index("ix_balance_movements_state_created_at", table_name="balance_movements")
    op.drop_table("balance_movements")
    MOVEMENT_KIND.drop(op.get_bind(), checkfirst=True)
    MOVEMENT_STATE.drop(op.get_bind(), checkfirst=True)
