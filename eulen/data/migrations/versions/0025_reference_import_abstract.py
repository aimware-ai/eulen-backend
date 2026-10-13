"""Carry an imported record's abstract: `reference_import_records.abstract`

Revision ID: 0025
Revises: 0024
Created: 2026-10-13

**Expand-only** (§30.4). One nullable column; the previous application version never reads it
and every insert it makes is covered by the null default.

**Why.** Every vendor this backend imports from supplies an abstract — Zotero's
`abstractNote`, Mendeley's `abstract`, RIS's `AB`, BibTeX's `abstract`, EndNote's
`<abstract>` — and it was dropped on the floor, so a BibTeX/RIS export lost the one field a
student most expects to travel with an entry. It is a first-class column rather than a read out
of `raw_metadata` because it is also the richest retrieval text an imported paper has (the
metadata chunk `reference_manager/service.py` writes), and a column is what a query or an index
can reach.

The rollback drops it; the abstracts are not restored, and a re-import writes them again.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("reference_import_records", sa.Column("abstract", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("reference_import_records", "abstract")
