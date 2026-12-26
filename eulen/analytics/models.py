"""The audit table behind §25.4's platform-side account export (§32.69).

**One table, and it is the audit row rather than a job record that happens to be
auditable.** §25.4's second control is explicit: "Every export writes an audit row — who
ran it, which account, when, stated reason. The audit row is written *before* the export
runs, so an abandoned export still leaves a trace." A row written afterwards would record
only the exports that finished, which is the opposite of what an audit of a bulk-PII
operation is for.

**Deliberately not a user-scoped table**, although every row names an account. §4.2's
convention is that `user_id` means "this row is that student's data"; `subject_user_id`
here means "this row is *about* that student", written by an operator the student has
never met. Naming it `user_id` would put internal audit records inside every user-scoped
read the product performs, which is precisely the confusion the different name prevents —
the same reasoning `due_work.owner_user_id` and `outbound_events`' absent `user_id`
record.

**It is not reachable from `/v1` and holds no student-visible state.** The export is
internal-only with no user-facing surface (§25.4), and this row exists so that the
question "who assembled a complete record of this person, and why" always has an answer.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Boolean, Index, Text, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from eulen.data.base import Base, native_enum


class AccountExportStatus(StrEnum):
    """Where one export is in its asynchronous assembly (§25.4).

    `requested` exists because of the ordering §25.4 requires: the row is written before
    the work starts, so there is a state that means "somebody asked for this and it has
    not run". An abandoned export rests there permanently, which is exactly the trace the
    control is for.
    """

    REQUESTED = "requested"
    RUNNING = "running"
    READY = "ready"
    FAILED = "failed"


class AccountExport(Base):
    """§25.4's audit row, and the handle on the artifact it produced."""

    __tablename__ = "account_exports"
    __table_args__ = (
        Index("ix_account_exports_subject_user_id_created_at", "subject_user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    subject_user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """Which account was extracted. See the module docstring for why it is not
    `user_id`."""

    requested_by: Mapped[str] = mapped_column(nullable=False)
    """Who ran it.

    Free text rather than a foreign key, because the actor is an operator or a job
    identity rather than a Eulen account — this surface is service-authenticated and is
    "never reachable with a student JWT" (§25.4). A column referencing `users` would
    quietly assert the opposite.
    """

    reason: Mapped[str] = mapped_column(nullable=False)
    """The stated purpose. Required, and required at the API boundary too.

    §25.4 names the control "Purpose and audit", and a purpose nobody has to state is a
    purpose nobody states. It is the difference between an audit trail that answers "why"
    and one that only answers "when".
    """

    status: Mapped[AccountExportStatus] = mapped_column(
        native_enum(AccountExportStatus, "account_export_status"),
        nullable=False,
        server_default=text(f"'{AccountExportStatus.REQUESTED.value}'"),
    )

    subject_deleted: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), nullable=False
    )
    """Whether the account was soft-deleted when the export ran (§4.6, §25.4).

    §25.4's fifth control: soft-deleted accounts are **included, and flagged as such**.
    Omitting them would misrepresent the record — §4.6 retains their data — and including
    them unmarked would misrepresent their status. The flag is written on the row as well
    as into the archive's manifest so the fact survives the artifact's seven days.
    """

    storage_key: Mapped[str | None] = mapped_column(default=None)
    """Where the archive landed, or null until it has (§4.3, §25.4).

    Under its own prefix with a seven-day lifecycle. The source data is retained
    indefinitely; the extract is not, and this row outlives the object it names — which
    is correct, because the audit trail is the durable part and the archive is not.
    """

    error_reason: Mapped[str | None] = mapped_column(default=None)
    completed_at: Mapped[datetime | None] = mapped_column(default=None)


class AccountErasure(Base):
    """One run of an account's erasure (§4.6): who ran it, why, and what went.

    About an account rather than its data, like `AccountExport`, so its column is
    `subject_user_id`. Written in the transaction that erases the rows, and kept: it is how Eulen
    shows a request was answered. It holds counts and no content.
    """

    __tablename__ = "account_erasures"
    __table_args__ = (Index("ix_account_erasures_subject_user_id", "subject_user_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    subject_user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    operator: Mapped[str] = mapped_column(Text(), nullable=False)
    reason: Mapped[str] = mapped_column(Text(), nullable=False)

    rows: Mapped[dict[str, int]] = mapped_column(JSONB, nullable=False)
    """How many rows went from each table."""

    pending_objects: Mapped[list[str]] = mapped_column(ARRAY(Text()), nullable=False)
    """Stored objects still to delete. Their rows are gone, so this is the only way back to them:
    the next run takes them over."""

    pending_keys: Mapped[list[str]] = mapped_column(ARRAY(Text()), nullable=False)
    """Redis keys still to delete, for the same reason."""

    completed_at: Mapped[datetime | None] = mapped_column(default=None)
    """When everything was gone. Null means the erasure must be run again."""


__all__ = ["AccountErasure", "AccountExport", "AccountExportStatus"]
