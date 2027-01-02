"""§4.2's `attachments` and `message_attachments`: uploaded files, immutable and
content-addressed (§4.3, §7.6, §7.7, §24.3, §32.22).

**An attachment row is ownership; the object is content.** Two students who upload the same
PDF share one object at one storage key — the SHA-256 of its bytes — and get two rows. That is
§32.22's content addressing, and the split is what makes it safe: the key is derived from the
content and is therefore *not* an authorization boundary, so the check that this student may
read this object happens against `owner_user_id` here, before a presigned URL is issued
(§4.3).

**A fork references, never copies** (§4.3, §7.3). Fork-on-edit makes conversation duplication
routine, so `message_attachments` is a join table and an edited turn's new message points at
the same attachment rows its parent did. Copying would multiply a 200 MB lecture recording by
the number of times a student edited a question — the unpriced fork-storage consequence the
research flagged.

**Ingestion is keyed on the SHA-256** (§24.3: *"Ingestion keys on the attachment's `sha256`"*).
At-least-once execution is assumed, so the job must be safe to run twice; deriving the
corpus document's identity from the digest is what makes a re-run an update rather than a
second copy of the same book in the index.

**`corpus_documents.id` is this row's id, and that is a decision with a caller.**
`knowledge/library.py` resolves §10.6's per-turn scope by treating an attachment id as the
document id it was ingested into — *"the resolution is the identity function today because
Phase 9's ingestion is what creates the mapping"*. This module is that phase, and it honours
the mapping rather than introducing a lookup table nothing else would use.

**`ingest_status` is the honest state a turn waits on** (§7.7). An attachment is usable in a
turn only once it is `ready`; a turn referencing one that is still ingesting waits on it with a
visible state and never silently answers without it. `failed` carries a reason so a student is
told what happened rather than watching a spinner become nothing, and a `failed` row is not
final: uploading the same bytes again reuses the row (and so the document id) and starts a fresh
ingestion. `ingest_status_changed_at` records when the status last moved, which is what the
stalled-ingestion sweep reads to close a row whose worker died.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import ForeignKeyConstraint, Index, Integer, PrimaryKeyConstraint
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from eulen.data.base import Base, native_enum
from eulen.knowledge.ingestion.staging import READING, reading_for


class IngestStatus(StrEnum):
    """Where one attachment is in §7.7's asynchronous ingestion.

    Four states, and the two terminal ones are deliberately not one. `ready` is content the
    model may read; `failed` is a file that will never be read and carries a reason. A single
    "done" would make an attachment that could not be parsed indistinguishable from one that
    was — and a turn would then answer as though it had read a document it never saw.
    """

    PENDING = "pending"
    """The row exists and the object has not been confirmed in storage.

    The state a presigned upload sits in between `POST /v1/attachments` and the bytes
    arriving.
    """

    PROCESSING = "processing"
    """The ingestion job holds it. Set by the job rather than by the API, so the value means
    "something is working on this" rather than "something was asked to"."""

    READY = "ready"
    """Extracted, chunked and retrievable. The only state in which a turn may use it
    (§7.7)."""

    FAILED = "failed"
    """It will not become ready, and `error_reason` says why."""


class Attachment(Base):
    """§4.2's `attachments`: one uploaded file, immutable and content-addressed (§7.6).

    **`owner_user_id` rather than `user_id`, and the name is the decision.** §4.2's convention
    puts an indexed `user_id` on every user-scoped table; this column is the *uploader*, and
    the object it points at is shared with every other student who uploaded the same bytes. A
    column called `user_id` would claim exclusive ownership of a shared object, and
    `corpus_documents.owner_user_id` already spells the same distinction the same way.
    """

    __tablename__ = "attachments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id"], ["users.id"], name="fk_attachments_owner_user_id_users"
        ),
        # The whole of the ownership check before a presigned read is issued (§4.3), and the
        # listing an account export reads (§25.4).
        Index("ix_attachments_owner_user_id", "owner_user_id"),
        # §24.3's idempotency key for ingestion, and §32.22's dedupe lookup: "has this student
        # already uploaded these bytes" is one indexed predicate rather than a scan.
        Index("ix_attachments_sha256", "sha256"),
        # **One attachment per student per file in the app, enforced by the database** (§7.6,
        # §32.22).
        # The same partial-unique idiom `library_items` carries, and for the same reason: the
        # dedupe that decides "has this student already uploaded these bytes" is a read followed
        # by a write, so two simultaneous uploads of one file both read "no" and both insert —
        # two ingestions, two OCR bills and two embedding runs for bytes already held.
        # `data/locks.py` serialises the race; this is what makes the duplicate impossible
        # regardless, including for the migration that reconciles the rows written before it.
        Index(
            "uq_attachments_owner_user_id_sha256",
            "owner_user_id",
            "sha256",
            unique=True,
            postgresql_where=sql_text("kit_key_id IS NULL"),
        ),
        # The same for each Eulen Kit key, whose files are its own (`kit_key_id`).
        Index(
            "uq_attachments_kit_key_id_sha256",
            "kit_key_id",
            "sha256",
            unique=True,
            postgresql_where=sql_text("kit_key_id IS NOT NULL"),
        ),
        ForeignKeyConstraint(
            ["kit_key_id"], ["kit_keys.id"], name="fk_attachments_kit_key_id_kit_keys"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    """Also the `corpus_documents.id` this attachment is ingested into.

    See this module's docstring: §10.6's per-turn scope resolves an attachment id straight to
    a document id, and a second identifier would need a mapping table that only this
    resolution would ever read.
    """

    owner_user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    kit_key_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The student's Eulen Kit key that brought this file, or null for a file of the app (§16.7).

    **It is that key's file and nobody else's.** Whoever uses the key may not be the student, so
    the key finds, reads and names only files it brought, and the app none of them. The same bytes
    in the app, or brought by another key, are another row, and this one never says so. The
    account still stores it, and its export and erasure hold it."""

    filename: Mapped[str] = mapped_column(nullable=False)
    """What the student called the file.

    Model-visible, inside `wire.py`'s attachment delimiters — it is how a student refers to
    "the slides" in their next message. Stored as given and used for nothing else: it decides
    no route and grants no trust (§7.6).
    """

    storage_key: Mapped[str] = mapped_column(nullable=False)
    """`att/<sha256>` (§4.3). Derived rather than allocated, so the same bytes always land in
    the same place and a fork shares its parent's object."""

    mime: Mapped[str] = mapped_column(nullable=False)
    """The type the **sniffer** established, never the one the client declared (§7.6).

    Written by the ingestion job after magic-byte re-validation. Between the upload and that
    check it holds the declared value, which is what the registry matched the size cap
    against — and which the job will refuse if the bytes disagree.
    """

    bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(nullable=False)
    """The lowercase hex digest of the content — the object's address (§32.22).

    Supplied by the client at `POST /v1/attachments`, because a presigned upload means the API
    never sees the bytes. **It is never trusted**: the ingestion job recomputes it from what it
    downloaded and refuses a mismatch, which is the only point at which the claim can be
    checked against the thing it describes.
    """

    ingest_status: Mapped[IngestStatus] = mapped_column(
        native_enum(IngestStatus, "ingest_status"), nullable=False
    )

    ingest_engine: Mapped[str | None] = mapped_column(default=None)
    """Which engine read it (§10.3.4). Until one has, `READING` and the reservation it is read for
    (`staging.reading_for`), which stays when it fails: a job delivered again for an earlier
    reservation neither reads the file, so that its student pays once, nor ends that reading. Null
    where the release that opened the upload recorded none.

    Empty for a picture that is `ready` without its text, which is read again when its student
    sends it again (§7.7). Sending it once more meanwhile starts no second reading.

    Text rather than an enum, for the reason `corpus_documents.parse_engine` is: the engine
    choice is settled by §10.3.4's bake-off, and a native enum would turn that outcome into a
    migration over rows that were accurate when written. A document read by two engines
    records both.
    """

    page_count: Mapped[int | None] = mapped_column(Integer, default=None)
    """How many pages the *source* carries, or null where it has none.

    The file's own page count rather than the number that parsed: a scan whose OCR failed on
    page 40 still has 120 pages, and a student told otherwise would be told something false
    about their own document.
    """

    error_reason: Mapped[str | None] = mapped_column(default=None)
    """Why ingestion failed, as a stable code rather than as prose (§26.3).

    A code, so the copy a student reads stays authored and bilingual (§22.1) and so a client
    can branch. Never a provider or library message: §21.1 keeps third-party error text out of
    durable storage, and an exception string is exactly where a credential leaks.
    """

    ingested_at: Mapped[datetime | None] = mapped_column(default=None)
    """When it became `ready`, or null. What distinguishes a job that has not started from one
    that finished and produced nothing."""

    ingest_status_changed_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )
    """When `ingest_status` last changed.

    What the stalled-ingestion sweeper reads (`knowledge/jobs.py`): a row that has
    sat `pending` or `processing` for longer than any job can legitimately run is a row whose
    worker died, whose job was lost or whose time limit expired, and it needs a terminal state
    rather than a spinner. Written wherever the status is, by the ingestion store — and when a
    picture is read again, whose reading the sweeper ends by it."""

    def in_app_of(self, user_id: uuid.UUID) -> bool:
        """Whether the app may show this file to `user_id`: their own, and not a file only one of
        their Eulen Kit keys brought."""
        return self.owner_user_id == user_id and self.kit_key_id is None

    @property
    def shown_unread(self) -> bool:
        """Whether this is a picture the model is shown without its text (§7.7)."""
        return (
            self.ingest_status is IngestStatus.READY
            and self.mime.startswith("image/")
            and (not self.ingest_engine or self.being_read_again)
        )

    @property
    def being_read_again(self) -> bool:
        """Whether a picture shown without its text is being read again."""
        return (self.ingest_engine or "").startswith(READING)

    def read_again(self, action: uuid.UUID) -> None:
        """Take a picture shown without its text to be read again, for the reservation `action`. It
        stays `ready`."""
        self.ingest_engine = reading_for(action)
        self.ingest_status_changed_at = datetime.now(UTC)

    def read_again_for(self, action: uuid.UUID | None) -> bool:
        """Whether `action` is what it is being read again for."""
        return action is not None and self.ingest_engine == reading_for(action)

    def stop_reading_again(self, action: uuid.UUID | None) -> None:
        """Let go of the reading for `action`, which ended without its text."""
        if self.read_again_for(action):
            self.ingest_engine = ""


class MessageAttachment(Base):
    """§4.2's `message_attachments`: the join a fork shares rather than copies (§4.3).

    No surrogate key and no `created_at`-ordered read: the pair *is* the fact, and the row
    exists to say that this message carried this file. The composite primary key is what makes
    attaching the same file to the same message twice impossible rather than merely unusual.
    """

    __tablename__ = "message_attachments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["message_id"], ["messages.id"], name="fk_message_attachments_message_id_messages"
        ),
        ForeignKeyConstraint(
            ["attachment_id"],
            ["attachments.id"],
            name="fk_message_attachments_attachment_id_attachments",
        ),
        PrimaryKeyConstraint("message_id", "attachment_id", name="pk_message_attachments"),
        # "Which messages carried this file" — what a delete-impact check and an account
        # export both ask, and the direction the primary key does not already serve.
        Index("ix_message_attachments_attachment_id", "attachment_id"),
    )

    message_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    attachment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)


__all__ = ["Attachment", "IngestStatus", "MessageAttachment"]
