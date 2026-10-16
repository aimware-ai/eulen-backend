"""§25.4's platform-side full-account export — internal-only, audited, short-lived
(§32.69).

**This is not a data-portability feature and is not shaped like one.** Its purpose is
platform analysis: investigating a quality complaint end to end, reconstructing what a
turn actually saw, building an evaluation set from real usage, an abuse investigation.
There is no user-facing surface, no `/v1` route, and no student token that reaches it
(§25.4). `EULEN_UX_BLUEPRINT.md` §9.9's user-facing half is per-artifact export (§16.4),
which is a different capability that already exists.

**What the archive holds** (§25.4's own list): newline-delimited JSON per table —
`users` minus credentials, `threads`, `messages` **including soft-deleted rows**,
`turn_requests` — every submission the account made, including those withdrawn or refused
before they became messages (§7.9) — `generations`, `message_citations`, `user_memories`
**including superseded rows**,
`library_items`, `documents` with revisions and their `document_citations`, the imported
`reference_import_records` and the `reference_manager_connections` behind them,
`card_sets` with their `cards`, `scheduled_tasks` and runs, `deep_research_runs`,
`council_sessions` with their `council_takes`, the `skills` the account authored and their
`skill_publications`, `credit_ledger`
with every `ledger_lines` row that priced it, `notifications`, and the account's part in
every study group (§16.5) — the groups it owns or was ever in, its own memberships, the
invites it issued or redeemed, the reports it filed or was the subject of, and the group
history entries it took part in — plus a **manifest of
object-storage keys rather than the objects themselves**. The archive references a 200 MB
lecture recording; it does not contain one.

**Five controls, because this is a bulk-PII operation** (§25.4). Four of them are here:

1. **The audit row is written before the export runs**, so an abandoned export still
   leaves a trace. That ordering is `AccountExport`'s reason for existing, and it is why
   `assemble` takes a row that already exists rather than creating one.
2. **Credential exclusion** reuses §21.1's own rule — `is_credential_field`, the same
   predicate the log formatter applies — so "the export path is scrubbed exactly as logs
   are" is one implementation rather than two that can drift. It is deliberately
   over-inclusive: `idempotency_key` is redacted although it is not a secret, which costs
   a diagnostic field and cannot cost a credential.
3. **Soft-deleted accounts are included and flagged**, in the manifest and on the audit
   row. §4.6 retains their data, so omitting them would misrepresent the record and
   including them unmarked would misrepresent their status.
4. **The artifact is short-lived** — its own storage prefix, seven days, matching §4.3's
   `exp/` lifecycle. The source data is retained indefinitely; the extract is not.

The fifth control — access — belongs to the surface that calls this, not to this module.

**Content is not redacted, and that is the point.** §21.1's scrubbing removes
*credentials*; removing message content as well would produce an archive that cannot
answer the question the capability exists for, which is what a turn actually saw.

**Embeddings are excluded**, alone among non-credential columns. A memory's vector is a
regenerable index artifact rather than a record of anything that happened, and a thousand
floats per row would dominate the archive's size while answering nothing an investigation
asks. The fact that a row *has* an embedding survives as a boolean.
"""

from __future__ import annotations

import io
import json
import logging
import uuid
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Final

from sqlalchemy import Select, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.inspection import inspect

from eulen.accounts.metering import CreditLedgerEntry, LedgerLine
from eulen.accounts.models import User
from eulen.agent.models import (
    CouncilSession,
    CouncilTake,
    DeepResearchRun,
    ScheduledTask,
    Skill,
    SkillPublication,
    StudyGroup,
    StudyGroupEvent,
    StudyGroupInvite,
    StudyGroupMember,
    StudyGroupReport,
    TaskRun,
)
from eulen.analytics.models import AccountExport, AccountExportStatus
from eulen.chat.attachments import Attachment
from eulen.chat.models import Generation, Message, MessageCitation, Thread, TurnRequest
from eulen.data.base import Base
from eulen.data.objects import ObjectStorage, StoragePrefix
from eulen.memory.models import UserMemory
from eulen.observability.redaction import REDACTED, is_credential_field
from eulen.retention.models import Notification
from eulen.workspace.models import (
    Card,
    CardSet,
    Document,
    DocumentCitation,
    DocumentRevision,
    Export,
    LibraryItem,
    ReferenceImportRecord,
    ReferenceManagerConnection,
)

logger = logging.getLogger(__name__)

MANIFEST_NAME: Final = "manifest.json"
"""The archive's index: what it holds, who ran it, and the object-storage keys it
references rather than contains (§25.4)."""

ARCHIVE_CONTENT_TYPE: Final = "application/zip"

EXCLUDED_COLUMNS: Final[frozenset[str]] = frozenset({"embedding"})
"""Non-credential columns kept out of the archive by name.

One entry, and it is not a security exclusion — see the module docstring. Credentials are
excluded by §21.1's predicate rather than by this list, because a list is a thing someone
forgets to add to and a predicate is not.
"""


@dataclass(frozen=True, slots=True)
class TableExtract:
    """One table's contribution to the archive."""

    name: str
    rows: tuple[dict[str, Any], ...]

    def as_jsonl(self) -> bytes:
        """Newline-delimited JSON, as §25.4 specifies the archive's per-table format.

        NDJSON rather than one JSON array per file, because an investigation streams
        these — `jq` over a line at a time — and because a partially written array is
        unreadable while a partially written NDJSON file is just shorter.
        """
        return "".join(
            json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in self.rows
        ).encode("utf-8")


@dataclass(frozen=True, slots=True)
class Archive:
    """The assembled export, before it is stored."""

    subject_user_id: uuid.UUID
    subject_deleted: bool
    manifest: dict[str, Any]
    tables: tuple[TableExtract, ...]

    def as_zip(self) -> bytes:
        """One archive per account (§25.4), as a deterministic zip.

        `ZIP_DEFLATED`, because these are text tables and an uncompressed archive of a
        long conversation history is several times larger for no gain. Entries are
        written in a fixed order with a fixed timestamp so two exports of unchanged data
        produce identical bytes — which matters because §32.22 content-addresses what is
        stored, and a nondeterministic archive would store a new object on every re-run of
        an investigation that changed nothing.
        """
        buffer = io.BytesIO()
        manifest = json.dumps(self.manifest, ensure_ascii=False, sort_keys=True, indent=2).encode(
            "utf-8"
        )
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for entry, payload in (
                (MANIFEST_NAME, manifest),
                *((f"{table.name}.jsonl", table.as_jsonl()) for table in self.tables),
            ):
                info = zipfile.ZipInfo(entry, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, payload)
        return buffer.getvalue()


def _serialise(value: object) -> Any:
    """One column value, as JSON.

    `Decimal` becomes a string rather than a float for the reason §25.2's cost rows do:
    the credit and dollar columns are exact, and an archive that rounded them would be an
    archive a reconciliation cannot be run against.
    """
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, list | tuple):
        return [_serialise(item) for item in value]
    return value


def row_of(instance: Base) -> dict[str, Any]:
    """One mapped row as a JSON object, credentials excluded (§25.4, §21.1).

    Built from the mapper's own columns rather than from a hand-kept field list per table.
    A list would be a second place to remember a schema change, and the failure mode of
    forgetting is silent: a column added by a later phase would simply be absent from
    every archive, and nobody would notice until an investigation needed it.
    """
    mapper = inspect(type(instance))
    row: dict[str, Any] = {}
    for column in mapper.column_attrs:
        name = column.key
        if name in EXCLUDED_COLUMNS:
            # Present as a fact rather than as a value: whether a memory had been embedded
            # is part of the record, the vector is not.
            row[f"has_{name}"] = getattr(instance, name) is not None
            continue
        row[name] = REDACTED if is_credential_field(name) else _serialise(getattr(instance, name))
    return row


async def _extract(session: AsyncSession, name: str, statement: Select[Any]) -> TableExtract:
    result = await session.execute(statement)
    return TableExtract(name=name, rows=tuple(row_of(row) for row in result.scalars().all()))


async def assemble(session: AsyncSession, subject_user_id: uuid.UUID) -> Archive:
    """Build one account's complete archive (§25.4).

    **Every query is scoped to this one account, and the two that cannot be are scoped
    through it.** `messages` and `message_citations` carry no `user_id` — a message
    belongs to a thread and a citation to a message — so both are reached through the
    subject's own threads, and through the messages the subject authored in threads shared
    with them (§16.5), rather than by a filter on a column they do not have. That is
    the same tenant boundary §32.21 puts in application code everywhere else, applied to
    the one surface that reads a person's entire record.

    Soft-deleted rows are included throughout: §25.4 names `messages` "including
    soft-deleted rows" and `user_memories` "including superseded rows", and the account
    itself is included whether or not it is deleted.
    """
    subject = await session.get(User, subject_user_id)
    if subject is None:
        raise SubjectNotFoundError(subject_user_id)

    threads = select(Thread).where(Thread.user_id == subject_user_id)
    thread_ids = select(Thread.id).where(Thread.user_id == subject_user_id).scalar_subquery()
    # The subject's messages are those in their own threads **and** those they wrote in
    # threads other students shared with them through a study group (§16.5) — the second
    # half is where their turns there live, and without it the `generations` below would
    # reference messages the archive does not contain. Other participants' words in those
    # threads are theirs, and stay out.
    subjects_messages = or_(
        Message.thread_id.in_(thread_ids), Message.author_user_id == subject_user_id
    )
    messages = select(Message).where(subjects_messages)
    message_ids = select(Message.id).where(subjects_messages).scalar_subquery()
    documents = select(Document).where(Document.user_id == subject_user_id)
    document_ids = select(Document.id).where(Document.user_id == subject_user_id).scalar_subquery()
    tasks = select(ScheduledTask).where(ScheduledTask.user_id == subject_user_id)
    task_ids = (
        select(ScheduledTask.id).where(ScheduledTask.user_id == subject_user_id).scalar_subquery()
    )
    # §12–§15's agentic records: the runs and deliberations the account started, and the
    # skills it authored. `council_takes` carries no `user_id` — like `message_citations`,
    # it is reached through its session.
    research = select(DeepResearchRun).where(DeepResearchRun.user_id == subject_user_id)
    council = select(CouncilSession).where(CouncilSession.user_id == subject_user_id)
    council_ids = (
        select(CouncilSession.id).where(CouncilSession.user_id == subject_user_id).scalar_subquery()
    )
    skills = select(Skill).where(Skill.owner_user_id == subject_user_id)
    skill_ids = select(Skill.id).where(Skill.owner_user_id == subject_user_id).scalar_subquery()

    # A group the account owns, is in, or ever was in — a departed member's row is gone, and
    # what remains of their time there is the history (`StudyGroupEvent`). Only the
    # subject's own rows of each group table: other members' words and memberships are
    # theirs, and stay out, as they do for messages.
    took_part = or_(
        StudyGroupEvent.actor_user_id == subject_user_id,
        StudyGroupEvent.subject_user_id == subject_user_id,
    )
    groups = select(StudyGroup).where(
        or_(
            StudyGroup.owner_user_id == subject_user_id,
            StudyGroup.id.in_(
                select(StudyGroupMember.group_id).where(StudyGroupMember.user_id == subject_user_id)
            ),
            StudyGroup.id.in_(select(StudyGroupEvent.group_id).where(took_part)),
        )
    )

    tables = (
        TableExtract(name="users", rows=(row_of(subject),)),
        await _extract(session, "threads", threads),
        await _extract(session, "messages", messages.order_by(Message.created_at)),
        # What the account submitted, including what never became a message: a queued
        # message was readable by the whole thread while it waited (§7.9), so an abuse
        # investigation needs it even after its author withdrew it.
        await _extract(
            session,
            "turn_requests",
            select(TurnRequest)
            .where(TurnRequest.author_user_id == subject_user_id)
            .order_by(TurnRequest.created_at),
        ),
        await _extract(
            session,
            "generations",
            select(Generation).where(Generation.user_id == subject_user_id),
        ),
        await _extract(
            session,
            "message_citations",
            select(MessageCitation).where(MessageCitation.message_id.in_(message_ids)),
        ),
        await _extract(
            session,
            "user_memories",
            select(UserMemory).where(UserMemory.user_id == subject_user_id),
        ),
        await _extract(
            session,
            "library_items",
            select(LibraryItem).where(LibraryItem.user_id == subject_user_id),
        ),
        await _extract(session, "documents", documents),
        await _extract(
            session,
            "document_revisions",
            select(DocumentRevision).where(DocumentRevision.document_id.in_(document_ids)),
        ),
        # The citations a document's revisions carry — §16.2's `document_citations` — reached
        # through the subject's own documents, the same way `message_citations` is reached
        # through their messages.
        await _extract(
            session,
            "document_citations",
            select(DocumentCitation).where(DocumentCitation.document_id.in_(document_ids)),
        ),
        # §16.1's imported bibliographic records and the OAuth connections behind them. The
        # connections carry `access_token`/`access_token_secret`/`refresh_token`, all redacted
        # by §21.1's own predicate (`is_credential_field`), so the archive records that a
        # vendor is linked without carrying the credential that links it.
        await _extract(
            session,
            "reference_import_records",
            select(ReferenceImportRecord).where(ReferenceImportRecord.user_id == subject_user_id),
        ),
        await _extract(
            session,
            "reference_manager_connections",
            select(ReferenceManagerConnection).where(
                ReferenceManagerConnection.user_id == subject_user_id
            ),
        ),
        # §16.3's flashcards and quizzes, through the subject's own sets.
        await _extract(
            session,
            "card_sets",
            select(CardSet).where(CardSet.user_id == subject_user_id),
        ),
        await _extract(
            session,
            "cards",
            select(Card).where(
                Card.card_set_id.in_(
                    select(CardSet.id).where(CardSet.user_id == subject_user_id).scalar_subquery()
                )
            ),
        ),
        await _extract(session, "scheduled_tasks", tasks),
        await _extract(session, "task_runs", select(TaskRun).where(TaskRun.task_id.in_(task_ids))),
        await _extract(
            session, "deep_research_runs", research.order_by(DeepResearchRun.created_at)
        ),
        await _extract(session, "council_sessions", council.order_by(CouncilSession.created_at)),
        await _extract(
            session,
            "council_takes",
            select(CouncilTake)
            .where(CouncilTake.session_id.in_(council_ids))
            .order_by(CouncilTake.created_at),
        ),
        await _extract(session, "skills", skills.order_by(Skill.created_at)),
        await _extract(
            session,
            "skill_publications",
            select(SkillPublication)
            .where(SkillPublication.skill_id.in_(skill_ids))
            .order_by(SkillPublication.created_at),
        ),
        await _extract(
            session,
            "credit_ledger",
            select(CreditLedgerEntry).where(CreditLedgerEntry.user_id == subject_user_id),
        ),
        await _extract(
            session,
            "ledger_lines",
            select(LedgerLine).where(LedgerLine.user_id == subject_user_id),
        ),
        await _extract(
            session,
            "notifications",
            select(Notification).where(Notification.user_id == subject_user_id),
        ),
        await _extract(session, "study_groups", groups.order_by(StudyGroup.created_at)),
        await _extract(
            session,
            "study_group_members",
            select(StudyGroupMember)
            .where(StudyGroupMember.user_id == subject_user_id)
            .order_by(StudyGroupMember.created_at),
        ),
        await _extract(
            session,
            "study_group_invites",
            select(StudyGroupInvite)
            .where(
                or_(
                    StudyGroupInvite.created_by == subject_user_id,
                    StudyGroupInvite.redeemed_by == subject_user_id,
                )
            )
            .order_by(StudyGroupInvite.created_at),
        ),
        await _extract(
            session,
            "study_group_reports",
            select(StudyGroupReport)
            .where(
                or_(
                    StudyGroupReport.reporter_user_id == subject_user_id,
                    StudyGroupReport.reported_user_id == subject_user_id,
                )
            )
            .order_by(StudyGroupReport.created_at),
        ),
        await _extract(
            session,
            "study_group_events",
            select(StudyGroupEvent).where(took_part).order_by(StudyGroupEvent.created_at),
        ),
    )

    keys = await _object_keys(session, subject_user_id)
    return Archive(
        subject_user_id=subject_user_id,
        subject_deleted=subject.deleted_at is not None,
        manifest={
            "subject_user_id": str(subject_user_id),
            # §25.4's fifth control, in the archive itself as well as on the audit row.
            "subject_deleted": subject.deleted_at is not None,
            "assembled_at": datetime.now(UTC).isoformat(),
            "tables": {table.name: len(table.rows) for table in tables},
            # §25.4: a manifest of object-storage keys "rather than the objects
            # themselves". The archive references them; an operator with bucket access
            # fetches what they need.
            "object_storage_keys": keys,
        },
        tables=tables,
    )


async def _object_keys(session: AsyncSession, subject_user_id: uuid.UUID) -> dict[str, list[str]]:
    """The storage keys this account's record references (§25.4, §4.3).

    Three classes, and all named rather than inlined: chat attachments and Library
    uploads, which are the student's own files, and generated exports, which are regenerable
    artifacts that may already have expired. Rendered page images are omitted deliberately —
    they belong to the corpus document rather than to the account, and a content-addressed
    page image is shared across every student whose upload produced the same bytes (§32.22).
    """
    attachments = await session.execute(
        select(Attachment.storage_key).where(Attachment.owner_user_id == subject_user_id)
    )
    uploads = await session.execute(
        select(LibraryItem.storage_key).where(
            LibraryItem.user_id == subject_user_id, LibraryItem.storage_key.is_not(None)
        )
    )
    exports = await session.execute(
        select(Export.storage_key).where(Export.user_id == subject_user_id)
    )
    return {
        "attachments": sorted({key for key in attachments.scalars().all() if key}),
        "library_uploads": sorted({key for key in uploads.scalars().all() if key}),
        "exports": sorted({key for key in exports.scalars().all() if key}),
    }


class SubjectNotFoundError(LookupError):
    """No account with that id, deleted or otherwise.

    Distinct from a soft-deleted account, which is exported and flagged. This is the id
    naming nobody at all, and it is an error rather than an empty archive because an empty
    archive would look like an account with no activity.
    """

    def __init__(self, subject_user_id: uuid.UUID) -> None:
        self.subject_user_id = subject_user_id
        super().__init__(f"No account {subject_user_id} exists to export.")


async def request(
    session: AsyncSession,
    *,
    subject_user_id: uuid.UUID,
    requested_by: str,
    reason: str,
) -> AccountExport:
    """Write §25.4's audit row. Does not commit, and does not run the export.

    Separated from `run` deliberately, and this is the control rather than a convenience:
    the row is written *before* the export runs, so an export that was requested and never
    completed — abandoned, crashed, cancelled — still leaves a trace of who asked and why.
    """
    row = AccountExport(
        subject_user_id=subject_user_id,
        requested_by=requested_by,
        reason=reason,
        status=AccountExportStatus.REQUESTED,
    )
    session.add(row)
    await session.flush()
    logger.info(
        "Account export requested",
        extra={
            "account_export_id": str(row.id),
            "subject_user_id": str(subject_user_id),
            "requested_by": requested_by,
        },
    )
    return row


async def run(
    session: AsyncSession,
    storage: ObjectStorage,
    export: AccountExport,
    *,
    at: datetime,
) -> AccountExport:
    """Assemble the archive, store it, and close the audit row.

    Idempotent in the way §24.3 requires: an export already `ready` or `failed` is
    returned untouched, so a retried job neither re-assembles a completed archive nor
    reopens a closed audit row.
    """
    if export.status in (AccountExportStatus.READY, AccountExportStatus.FAILED):
        return export

    export.status = AccountExportStatus.RUNNING
    await session.flush()

    archive = await assemble(session, export.subject_user_id)
    key = await storage.put(
        StoragePrefix.ACCOUNT_EXPORT, archive.as_zip(), content_type=ARCHIVE_CONTENT_TYPE
    )

    export.status = AccountExportStatus.READY
    export.subject_deleted = archive.subject_deleted
    export.storage_key = key
    export.completed_at = at
    await session.flush()
    logger.info(
        "Account export completed",
        extra={
            "account_export_id": str(export.id),
            "subject_user_id": str(export.subject_user_id),
            "subject_deleted": archive.subject_deleted,
        },
    )
    return export


async def fail(
    session: AsyncSession, export: AccountExport, *, reason: str, at: datetime
) -> AccountExport:
    """Close the audit row on a failure, with the reason on it (§24.3).

    A durable failure record rather than an exception that reaches only a log: §24.3
    requires a job that exhausts its retries to write one, and an audit row stuck at
    `running` forever would be indistinguishable from an export still in flight.
    """
    export.status = AccountExportStatus.FAILED
    export.error_reason = reason
    export.completed_at = at
    await session.flush()
    return export


async def listing(
    session: AsyncSession, *, subject_user_id: uuid.UUID | None = None, limit: int = 50
) -> Sequence[AccountExport]:
    """The audit trail, newest first — optionally for one account.

    The reason the audit row is worth having: "who assembled a complete record of this
    person, and why" is a question somebody eventually asks, and it has to be answerable
    without reading a log archive.
    """
    statement = select(AccountExport).order_by(AccountExport.created_at.desc()).limit(limit)
    if subject_user_id is not None:
        statement = statement.where(AccountExport.subject_user_id == subject_user_id)
    result = await session.execute(statement)
    return result.scalars().all()


__all__ = [
    "ARCHIVE_CONTENT_TYPE",
    "EXCLUDED_COLUMNS",
    "MANIFEST_NAME",
    "Archive",
    "SubjectNotFoundError",
    "TableExtract",
    "assemble",
    "fail",
    "listing",
    "request",
    "row_of",
    "run",
]
