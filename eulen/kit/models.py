"""The Eulen Kit's own table: what each request with a key was and how it ended (§16.7)."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from eulen.data.base import Base, UserScopedMixin


class Experience(StrEnum):
    """What a caller may ask for. The values are the public identifiers, so they never change."""

    EULEN = "eulen"
    DEEP_RESEARCH = "eulen-deep-research"
    COUNCIL = "eulen-council"
    WRITER = "eulen-writer"
    FLASHCARDS = "eulen-flashcards"
    QUIZ = "eulen-quiz"


class KitRequestStatus(StrEnum):
    """How a request stands. Kept as text, like `experience`, so a new one is no migration."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    """RefusedError or broken: `error_code` says which."""

    CANCELLED = "cancelled"


class KitRequest(Base, UserScopedMixin):
    """One request made with a key. **Never any content**: what was asked and answered is in the
    request's thread, and here are only what it was, when, how it ended and what work it caused.

    Its id is what a Responses caller is given to read or continue the answer by."""

    __tablename__ = "kit_requests"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_kit_requests_user_id_users"),
        ForeignKeyConstraint(
            ["kit_key_id"], ["kit_keys.id"], name="fk_kit_requests_kit_key_id_kit_keys"
        ),
        ForeignKeyConstraint(
            ["previous_request_id"],
            ["kit_requests.id"],
            name="fk_kit_requests_previous_request_id_kit_requests",
        ),
        ForeignKeyConstraint(
            ["thread_id"], ["threads.id"], name="fk_kit_requests_thread_id_threads"
        ),
        ForeignKeyConstraint(
            ["message_id"], ["messages.id"], name="fk_kit_requests_message_id_messages"
        ),
        ForeignKeyConstraint(
            ["turn_request_id"],
            ["turn_requests.id"],
            name="fk_kit_requests_turn_request_id_turn_requests",
        ),
        ForeignKeyConstraint(
            ["deep_research_run_id"],
            ["deep_research_runs.id"],
            name="fk_kit_requests_deep_research_run_id_deep_research_runs",
        ),
        ForeignKeyConstraint(
            ["council_session_id"],
            ["council_sessions.id"],
            name="fk_kit_requests_council_session_id_council_sessions",
        ),
        UniqueConstraint(
            "kit_key_id", "idempotency_key", name="uq_kit_requests_kit_key_id_idempotency_key"
        ),
        CheckConstraint(
            "num_nonnulls(turn_request_id, deep_research_run_id, council_session_id) <= 1",
            name="one_piece_of_work",
        ),
        # The usage page's one read: an account's requests of the last days, newest first.
        Index("ix_kit_requests_user_id_created_at", "user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    kit_key_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    experience: Mapped[str] = mapped_column(Text, nullable=False)
    """An `Experience`."""

    status: Mapped[str] = mapped_column(
        Text, server_default=text("'running'"), default=KitRequestStatus.RUNNING, nullable=False
    )
    """A `KitRequestStatus`, as last written. A request whose work outlives the connection that
    asked for it is read through `requests.settled`, which asks the work itself."""

    error_code: Mapped[str | None] = mapped_column(Text, default=None)
    """The refusal's or failure's `ErrorCode`. Never a message."""

    reference: Mapped[str | None] = mapped_column(Text, default=None)
    """The id the response carried, which a person quotes when they ask for help."""

    background: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False, nullable=False
    )

    idempotency_key: Mapped[str | None] = mapped_column(default=None)
    previous_request_id: Mapped[uuid.UUID | None] = mapped_column(default=None)

    thread_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    message_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The answer, once there is one."""

    turn_request_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    deep_research_run_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    council_session_id: Mapped[uuid.UUID | None] = mapped_column(default=None)

    reservation_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The metered action, for a piece of work with no row of its own (a draft, a card set). The
    others' is read from the work (`requests.usage`)."""

    finished_at: Mapped[datetime | None] = mapped_column(default=None)


__all__ = ["Experience", "KitRequest", "KitRequestStatus"]
