"""What may be exported, in which formats, and by whom (§16.4).

**§16.4's table, as data, checked in two places.** The route checks before a row is written,
so a request that can never be rendered is refused with its code (`ExportErrorReason`) rather
than accepted and failed a minute later on a worker; the job checks again when it renders,
because the subject may have been deleted in between. One function answers both, so the two
can never disagree about what is exportable.

Every subject is the requester's own or it does not exist (§21.2): another student's
document, message or deliberation is refused exactly as an id that names nothing.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.copy import EXPORT_NEUTRAL_TITLE
from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.models import DEFAULT_LANGUAGE, User
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat import service as chat_service
from eulen.chat.agent_reads import ReportKind, agent_reads
from eulen.chat.models import Message, MessageCitation, MessageRole, Thread
from eulen.data.objects import RETENTION, ObjectStorage, StoragePrefix
from eulen.services.labels import label
from eulen.workspace.export.message_content import StoredCitation
from eulen.workspace.models import (
    CardSet,
    Document,
    EditorKind,
    Export,
    ExportFormat,
    ExportStatus,
    ExportSubjectKind,
    LibraryItem,
)

DOCUMENT_FORMATS: Final[dict[EditorKind, frozenset[ExportFormat]]] = {
    EditorKind.DOC: frozenset({ExportFormat.DOCX, ExportFormat.PDF}),
    EditorKind.SHEET: frozenset({ExportFormat.XLSX, ExportFormat.CSV}),
    EditorKind.SLIDES: frozenset({ExportFormat.PPTX, ExportFormat.PDF}),
}
"""§16.4's rows for Writer: prose, spreadsheet and slide deck."""

SUBJECT_FORMATS: Final[dict[ExportSubjectKind, frozenset[ExportFormat]]] = {
    ExportSubjectKind.LIBRARY_ITEM: frozenset({ExportFormat.BIBTEX, ExportFormat.RIS}),
    ExportSubjectKind.LIBRARY_ITEMS: frozenset({ExportFormat.BIBTEX, ExportFormat.RIS}),
    ExportSubjectKind.CARD_SET: frozenset({ExportFormat.CSV}),
    ExportSubjectKind.MESSAGE: frozenset({ExportFormat.DOCX, ExportFormat.PDF}),
    ExportSubjectKind.COUNCIL_SESSION: frozenset({ExportFormat.DOCX, ExportFormat.PDF}),
}
"""§16.4's other rows. A document's formats depend on its editor, so it is not listed here."""

MAX_EXPORT_ITEMS: Final = 500
"""The most Library items one bibliography export names (`library_items`): a whole reading list,
and a bound on a render the request alone decides the size of."""


_configured_retention = RETENTION[StoragePrefix.EXPORT]
if _configured_retention is None:  # pragma: no cover - a change to the table, caught at import
    raise RuntimeError("exports are regenerable artifacts and expire (§4.3)")
_RETENTION: Final[timedelta] = _configured_retention

EXPIRY_MARGIN: Final = timedelta(hours=1)
"""How much sooner than the bucket's seven days a row is declared expired. The bucket's rule is
evaluated on a day boundary and deletes some time after an object comes of age, never before; the
margin is for clock skew between this process and the store, so a link is never offered in the
last hour of an object's life, when it might be gone by the time the student clicks it."""

PENDING_GRACE: Final = timedelta(minutes=2)
"""How long a row may sit `pending` before it is assumed lost: a job normally starts within
seconds, and a queue backed up for longer than this is redispatched harmlessly (a claimed row is
never rendered twice)."""

PROCESSING_LEASE: Final = timedelta(minutes=20)
"""How long a row may sit `processing` before its worker is assumed dead: the worker's job
ceiling (`JOB_TIMEOUT_SECONDS`, 15 minutes) and a margin."""

MAX_ATTEMPTS: Final = 5
"""How many times a worker may begin a render. A render that keeps killing its worker — an
out-of-memory on a pathological document — is failed with `render_failed`, not redispatched for
ever."""


class ExportErrorReason(StrEnum):
    """Why an export failed, or was refused: the closed set of stable codes `error_reason` and a
    `422 invalid_scope`'s `details.reason` carry on the export routes (§16.4, §26.3).

    Codes rather than prose, for `IngestErrorReason`'s reasons: the client words each one in the
    student's language (§22.1), and the English that explains a particular case — which formats a
    subject comes in, which cell was given twice — is an operator's, so it is logged and never
    returned. A failed export of any reason can be asked for again
    (`POST /v1/exports/{id}/regenerate`); `subject_not_found` answers that with `404`.
    """

    SUBJECT_NOT_FOUND = "subject_not_found"
    """The item the export was of was deleted, or stopped being the student's to export, between
    the request and the render. The same code an account export fails with for the same fact."""

    NOT_EXPORTABLE = "not_exportable"
    """§16.4 offers no such export (`NotExportableError`): a format the subject does not come in,
    a chat answer or a message the student sent, a deliberation with no synthesis yet, or a Writer
    document whose citation could not be verified at render."""

    LAYOUT_INVALID = "layout_invalid"
    """A spreadsheet that cannot be laid out (`SheetExportError`): a cell address off the grid or
    given twice, or a tab larger than a CSV export writes."""

    RENDER_FAILED = "render_failed"
    """Anything else: a renderer, the diagram browser or storage failed, or the render killed its
    worker `MAX_ATTEMPTS` times and the recovery sweep stopped retrying it. What failed is logged;
    the student learns only that this export did not work and can be asked for again (§26.3)."""


def expiry_of(completed_at: datetime) -> datetime:
    """When an export rendered at `completed_at` stops being offered for download."""
    return completed_at + _RETENTION - EXPIRY_MARGIN


def export_name(export_id: uuid.UUID) -> str:
    """The object's name under `exp/`: the row's own id (`ObjectStorage.put_named`)."""
    return str(export_id)


def is_expired(export: Export, now: datetime) -> bool:
    """Whether a `ready` export's retention has run out, by its own record.

    An export that predates the `expires_at` column and was not backfilled is judged from when it
    completed, so no row is ever treated as immortal.
    """
    if export.status is not ExportStatus.READY:
        return False
    if export.expires_at is not None:
        return export.expires_at <= now
    return expiry_of(export.completed_at or export.created_at) <= now


async def settle(export: Export, storage: ObjectStorage, now: datetime) -> bool:
    """Bring a `ready` export's status in line with whether its file can still be downloaded, and
    say whether that changed it.

    **The object is the authority, not the clock.** A row past its retention is expired; so is
    one whose object is missing for any reason (the bucket's rule ran early, someone deleted it,
    the render stored nothing) — a `ready` row that hands out a link to nothing is the defect
    this exists to end. A store that cannot be asked (an outage) leaves the row as it is: an
    unreachable bucket says nothing about whether the object exists, and expiring a good export
    on a blip would be worse than the brief uncertainty.

    Mutates `export`, which the caller stores. Idempotent.
    """
    if export.status is not ExportStatus.READY:
        return False
    expired = is_expired(export, now)
    if not expired and storage.is_configured() and export.storage_key is not None:
        try:
            expired = not await storage.exists(export.storage_key)
        except Exception:
            return False
    if expired:
        export.status = ExportStatus.EXPIRED
        export.status_changed_at = now
    return expired


async def regenerate(
    session: AsyncSession, *, owner_id: uuid.UUID, export_id: uuid.UUID, now: datetime
) -> tuple[Export, bool]:
    """Ask for an export to be rendered again: `(row, whether a job must now be dispatched)`.

    Only an `expired` or `failed` export is reset; one still `pending`, `processing` or `ready`
    is returned as it is, because asking twice is not a reason to render twice. The subject is
    checked again as at any request (`check`): it may have been deleted since, or the student's
    access to it may have changed, and a regenerated export must not outlive either.
    """
    export = await session.get(Export, export_id, with_for_update=True)
    if export is None or export.user_id != owner_id:
        raise SubjectNotFoundError
    if export.status not in (ExportStatus.EXPIRED, ExportStatus.FAILED):
        return export, False
    await check(
        session,
        owner_id=owner_id,
        subject_kind=export.subject_kind,
        subject_id=export.subject_id,
        subject_ids=export.subject_ids,
        export_format=export.format,
    )
    export.status = ExportStatus.PENDING
    export.status_changed_at = now
    export.attempts = 0
    export.error_reason = None
    export.storage_key = None
    export.completed_at = None
    export.expires_at = None
    return export, True


class SubjectNotFoundError(LookupError):
    """Not the requester's, deleted, or never existed — one refusal for all three (§21.2)."""


class NotExportableError(ValueError):
    """The subject exists and is the requester's, and §16.4 offers no such export of it.

    Answered with `ExportErrorReason.NOT_EXPORTABLE`, whatever the case; `detail` says which case
    in English, for the log alone.
    """

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(detail)


@dataclass(frozen=True, slots=True)
class Report:
    """A message or deliberation an export renders: its title and the text written."""

    title: str
    text: str
    message_id: uuid.UUID | None
    """The message whose verified citations belong to this text, where there is one."""


async def check(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    subject_kind: ExportSubjectKind,
    subject_id: uuid.UUID | None,
    export_format: ExportFormat,
    subject_ids: Sequence[uuid.UUID] | None = None,
) -> None:
    """Refuse an export §16.4 does not offer, or of a subject that is not the requester's.

    `library_items` names its subject by `subject_ids` and every other kind by `subject_id`; a
    subject named the other way names nothing (the request model refuses that shape first, so
    this is the render job's guard against a row no route writes)."""
    if subject_kind is ExportSubjectKind.LIBRARY_ITEMS:
        if subject_ids is None or not subject_ids:
            raise SubjectNotFoundError
        await live_library_items(session, owner_id=owner_id, item_ids=subject_ids)
        if export_format not in SUBJECT_FORMATS[subject_kind]:
            raise NotExportableError(
                f"Library items are exported as {_names(SUBJECT_FORMATS[subject_kind])}"
            )
        return
    if subject_id is None:
        raise SubjectNotFoundError
    if subject_kind is ExportSubjectKind.DOCUMENT:
        document = await session.get(Document, subject_id)
        if document is None or document.user_id != owner_id or document.deleted_at is not None:
            raise SubjectNotFoundError
        if export_format not in DOCUMENT_FORMATS[document.kind]:
            raise NotExportableError(
                f"a {document.kind.value} document is exported as "
                f"{_names(DOCUMENT_FORMATS[document.kind])}"
            )
        return

    offered = SUBJECT_FORMATS[subject_kind]
    if subject_kind is ExportSubjectKind.LIBRARY_ITEM:
        await live_library_items(session, owner_id=owner_id, item_ids=(subject_id,))
    elif subject_kind is ExportSubjectKind.CARD_SET:
        card_set = await session.get(CardSet, subject_id)
        if card_set is None or card_set.user_id != owner_id:
            raise SubjectNotFoundError
    else:
        await report(session, owner_id=owner_id, subject_kind=subject_kind, subject_id=subject_id)
    if export_format not in offered:
        raise NotExportableError(
            f"a {subject_kind.value.replace('_', ' ')} is exported as {_names(offered)}"
        )


async def live_library_items(
    session: AsyncSession, *, owner_id: uuid.UUID, item_ids: Sequence[uuid.UUID]
) -> list[LibraryItem]:
    """The requester's live Library items named by `item_ids`, in that order — or
    `SubjectNotFoundError` if any one is not: another student's, removed, or never existed.

    **A removed item is not exportable** (§16.1): removal takes an item out of the Library, and
    an export of it would hand back what the student asked to put away. One query for the whole
    list, since a bibliography export names up to `MAX_EXPORT_ITEMS`."""
    found = await session.execute(
        select(LibraryItem).where(
            LibraryItem.id.in_(tuple(item_ids)),
            LibraryItem.user_id == owner_id,
            LibraryItem.deleted_at.is_(None),
        )
    )
    by_id = {item.id: item for item in found.scalars()}
    if any(item_id not in by_id for item_id in item_ids):
        raise SubjectNotFoundError
    return [by_id[item_id] for item_id in item_ids]


async def stored_citations(
    session: AsyncSession, message_id: uuid.UUID
) -> tuple[StoredCitation, ...]:
    """A message's verified citations, in the order `message_content.document_from` hands them to
    the answer's markers."""
    rows = await session.execute(
        select(MessageCitation)
        .where(MessageCitation.message_id == message_id, MessageCitation.verified.is_(True))
        # The answer's own citation order — the `ordinal` its writer stored, which is the order
        # `chat.service`'s thread read gives them too. `created_at` cannot supply that order
        # (every row of one answer shares its transaction instant), so it is only the tie-break
        # for rows numbered by a writer that predates the column.
        .order_by(MessageCitation.ordinal, MessageCitation.created_at, MessageCitation.id)
    )
    return tuple(
        StoredCitation(quote=row.quote, chunk_id=row.chunk_id, page=row.page)
        for row in rows.scalars().all()
    )


async def report(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    subject_kind: ExportSubjectKind,
    subject_id: uuid.UUID,
) -> Report:
    """The text an exportable message or Council deliberation holds (§16.4).

    **A message is exportable only when it is a report**: a Deep Research run's write-up, a
    Council session's answer, or an agent task's result posted to a thread. An ordinary chat
    answer is §16.4's "— (in conversation)" row, and is refused. **A deliberation is exported
    as its synthesis only** (§16.4: "synthesis only, by default"), and only once one exists.

    **Anyone who can read a report may export it** (§16.5.1). Exporting renders what the
    student can already read, so it follows reading exactly: a thread's creator, and in a
    shared thread every member the group still admits — including the student who paid for
    it, whoever created the thread. A participant who has lost access keeps the report in
    their own copy of the thread, which is theirs to export; a copy is recognised as the
    report it copies (`chat.service.origin`). Access is read from the student's live plan
    here, because the render job re-checks it with no request to read it from.

    **A question is its student's alone.** A Deep Research or Council report is titled with its
    question only in its own student's export; any other reader's is titled with the thread's
    title, or a neutral one in their language (`accounts.copy.EXPORT_NEUTRAL_TITLE`), as the
    thread's read names the question to its student alone.

    What makes a message a report is `chat.service.reports_among`'s rule — the same one a
    thread's read marks messages with (`MessageResponse.report`), so a client offers Export
    exactly where this accepts it. It and the deliberation read `agent`'s rows through
    `agent_reads()` (B6), which is why this module is not allowed to name the tables. The
    refusal and the report's shape stay here.
    """
    if subject_kind is ExportSubjectKind.COUNCIL_SESSION:
        council = await agent_reads().council_deliberation(
            session, subject_id=subject_id, owner_id=owner_id
        )
        if council is None:
            raise SubjectNotFoundError
        if council.synthesis is None:
            raise NotExportableError("this deliberation has no synthesis yet")
        return Report(title=council.question, text=council.synthesis, message_id=None)

    message = await session.get(Message, subject_id)
    if message is None or message.deleted_at is not None:
        raise SubjectNotFoundError
    subscription = await resolve_subscription(session, owner_id)
    try:
        await chat_service.readable(
            session,
            message.thread_id,
            owner_id,
            entitled=entitlements_for(subscription).study_group_membership,
        )
    except errors.ApiError as refused:
        raise SubjectNotFoundError from refused
    if message.role is not MessageRole.ASSISTANT:
        raise NotExportableError("only a report is exported, not a message a student sent")

    source = (await chat_service.reports_among(session, [message])).get(message.id)
    if source is None:
        raise NotExportableError("a chat answer stays in the conversation and is not exported")
    if source.kind is ReportKind.TASK_RESULT:
        # A task's raw instruction is shaped into a label.
        title = label(source.title)
    elif source.run_user_id == owner_id:
        # A Deep Research or Council question is its student's own words, and theirs alone
        # (`MessageResponse.research_query`, `council_question`): it titles their export as
        # written.
        title = source.title
    else:
        # Anyone else who may read the report sees the work under the thread's title, never
        # the hidden question, and so does their export.
        thread = await session.get(Thread, message.thread_id)
        if thread is not None and thread.title:
            title = thread.title
        else:
            exporter = await session.get(User, owner_id)
            title = EXPORT_NEUTRAL_TITLE.resolve(
                exporter.preferred_language if exporter is not None else DEFAULT_LANGUAGE
            )
    return Report(title=title, text=message.content, message_id=message.id)


DOWNLOAD_FALLBACK: Final = "Eulen export"
"""What a download is called when its subject has no usable title, or no longer exists."""

MAX_DOWNLOAD_NAME: Final = 80
"""The most characters a download's name keeps, before its extension."""

EXTENSIONS: Final[dict[ExportFormat, str]] = {
    ExportFormat.DOCX: "docx",
    ExportFormat.PDF: "pdf",
    ExportFormat.XLSX: "xlsx",
    ExportFormat.PPTX: "pptx",
    ExportFormat.CSV: "csv",
    ExportFormat.BIBTEX: "bib",
    ExportFormat.RIS: "ris",
}

_UNSAFE: Final = re.compile(r"""[\\/"'`<>:|?*%;]""")
"""Path separators, quotes, the characters Windows refuses in a file name, and the two a
`Content-Disposition` parser could read as syntax."""


def download_name(title: str | None) -> str:
    """A subject's title as a file name, without its extension (§16.4).

    Control and formatting characters go — a bidirectional override in a title must not make
    `report.exe.pdf` look like something else — as do path separators, quotes and the characters
    a file system refuses; whitespace collapses; leading and trailing dots and spaces go. At most
    `MAX_DOWNLOAD_NAME` characters, never cut between a letter and a mark that sits on it, so an
    Arabic title keeps its vowel marks whole. A title with nothing left is `DOWNLOAD_FALLBACK`.
    """
    if title is None:
        return DOWNLOAD_FALLBACK
    kept = "".join(
        " " if unicodedata.category(character) in {"Cc", "Cf", "Zl", "Zp"} else character
        for character in title
    )
    name = " ".join(_UNSAFE.sub(" ", kept).split()).strip(". ")
    if len(name) > MAX_DOWNLOAD_NAME:
        cut = MAX_DOWNLOAD_NAME
        while cut > 0 and unicodedata.combining(name[cut]):
            cut -= 1
        name = name[:cut].rstrip(". ")
    return name or DOWNLOAD_FALLBACK


def content_disposition(title: str | None, export_format: ExportFormat) -> str:
    """The `Content-Disposition` an export downloads with: saved, never opened in the tab, and
    under its subject's title (RFC 6266).

    `filename*` carries the title as written, Arabic included, percent-encoded as UTF-8
    (RFC 8187); `filename` is the ASCII fallback for a client that reads only that, and is
    `DOWNLOAD_FALLBACK` where nothing of the title is ASCII. It is cleaned again once folded,
    because a full-width quotation mark folds to a plain one.
    """
    extension = EXTENSIONS[export_format]
    name = download_name(title)
    folded = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    ascii_name = download_name(folded)
    if not any(character.isalnum() for character in ascii_name):
        ascii_name = DOWNLOAD_FALLBACK
    encoded = quote(f"{name}.{extension}", safe="")
    return f"attachment; filename=\"{ascii_name}.{extension}\"; filename*=UTF-8''{encoded}"


async def title_of(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    subject_kind: ExportSubjectKind,
    subject_id: uuid.UUID | None,
    subject_ids: Sequence[uuid.UUID] | None = None,
) -> str | None:
    """What the subject of an export is called now, or `None` where it is gone (§16.4).

    A report's is the title its rendered document carries (`report`); a Writer document, a
    Library item and a card set are called what the student called them. A bibliography of
    several Library items (`library_items`) has no one title, so it downloads under
    `DOWNLOAD_FALLBACK`; one of a single item is called what that item is. A subject deleted or no
    longer the student's since the export rendered has no title — its export is still theirs to
    download until it expires, under `DOWNLOAD_FALLBACK`.
    """
    if subject_kind is ExportSubjectKind.LIBRARY_ITEMS:
        if subject_ids is None or len(subject_ids) != 1:
            return None
        subject_kind, subject_id = ExportSubjectKind.LIBRARY_ITEM, subject_ids[0]
    if subject_id is None:
        return None
    if subject_kind is ExportSubjectKind.DOCUMENT:
        document = await session.get(Document, subject_id)
        return document.title if document is not None and document.user_id == owner_id else None
    if subject_kind is ExportSubjectKind.LIBRARY_ITEM:
        item = await session.get(LibraryItem, subject_id)
        return item.title if item is not None and item.user_id == owner_id else None
    if subject_kind is ExportSubjectKind.CARD_SET:
        card_set = await session.get(CardSet, subject_id)
        return card_set.title if card_set is not None and card_set.user_id == owner_id else None
    try:
        found = await report(
            session, owner_id=owner_id, subject_kind=subject_kind, subject_id=subject_id
        )
    except (SubjectNotFoundError, NotExportableError):
        return None
    return found.title


def _names(formats: frozenset[ExportFormat]) -> str:
    return " or ".join(sorted(format_.value for format_ in formats))


__all__ = [
    "DOCUMENT_FORMATS",
    "DOWNLOAD_FALLBACK",
    "EXPIRY_MARGIN",
    "EXTENSIONS",
    "MAX_ATTEMPTS",
    "MAX_DOWNLOAD_NAME",
    "MAX_EXPORT_ITEMS",
    "PENDING_GRACE",
    "PROCESSING_LEASE",
    "SUBJECT_FORMATS",
    "ExportErrorReason",
    "NotExportableError",
    "Report",
    "SubjectNotFoundError",
    "check",
    "content_disposition",
    "download_name",
    "expiry_of",
    "export_name",
    "is_expired",
    "live_library_items",
    "regenerate",
    "report",
    "settle",
    "title_of",
]
