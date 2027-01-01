"""Expand: a plan is found by its processor customer

Revision ID: 0119
Revises: 0118
Created: 2027-01-01

**`subscriptions.stripe_customer_id`** holds the customer of whichever payment processor is in use
(§32.165), and was not indexed. Every payment event that names an account and a customer asks
whether that customer is on file for another account, and refuses the event if it is
(`billing.service.EventProcessor.apply`); giving an institution a customer asks whether a student
holds it (`accounts.institutions`). Each read the whole table.

Not unique. That a customer belongs to one account is enforced where the event is applied, under a
lock on the customer, and rows written before that rule may share one.

**Expand-only (§30.4).** One index, rewriting no row; the previous version's statements stay valid.
The table takes no writes while the index is built: one row for each account that ever had a plan.

**Renderable offline.** DDL only.

**Rollback.** The downgrade drops the index.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0119"
down_revision: str | None = "0118"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_subscriptions_stripe_customer_id", "subscriptions", ["stripe_customer_id"])


def downgrade() -> None:
    op.drop_index("ix_subscriptions_stripe_customer_id", table_name="subscriptions")
