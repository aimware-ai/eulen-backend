"""Workspace's asynchronous work: Library uploads, reference-manager import, and export
rendering (§16.1, §16.4, §24.1's `long_running` queue).

Three job families, one collaborators object (`WorkspaceJobs`) built once per worker
process — the same shape `IngestionJobs` takes in `eulen/knowledge/ingestion/jobs.py`,
for the same reason: every job here needs the database and a handful of configuration
values, and rebuilding either per job would reopen a connection pool per run.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import httpx2
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix
from eulen.knowledge.corpus import EmbedManyFn
from eulen.workspace import bibliography, cards
from eulen.workspace.export import (
    render_doc_docx,
    render_doc_pdf,
    render_sheet_csv,
    render_sheet_xlsx,
    render_slides_pdf,
    render_slides_pptx,
)
from eulen.workspace.ingestion import LibraryIngestor
from eulen.workspace.models import (
    Document,
    EditorKind,
    Export,
    ExportFormat,
    ExportStatus,
    ExportSubjectKind,
    LibraryItem,
    ReferenceImportRecord,
    ReferenceManagerConnection,
    ReferenceManagerVendor,
)
from eulen.workspace.reference_manager import file_import, mendeley, zotero
from eulen.workspace.reference_manager import service as reference_service
from eulen.workspace.reference_manager.entries import ImportedEntry
from eulen.workspace.writer_content import DocContent, SheetContent, SlidesContent

logger = logging.getLogger(__name__)

STATE_KEY: Final = "workspace_jobs"


@dataclass(frozen=True, slots=True)
class WorkspaceJobs:
    database: Database
    storage: ObjectStorage
    ingestor: LibraryIngestor
    http: httpx2.AsyncClient
    english_configuration: str
    arabic_configuration: str
    reference_manager_import_max_entries: int
    zotero_client_id: str | None = None
    zotero_client_secret: str | None = None
    mendeley_client_id: str | None = None
    mendeley_client_secret: str | None = None
    embedding_model: str | None = None
    embed: EmbedManyFn | None = None


def _jobs(ctx: dict[str, Any]) -> WorkspaceJobs:
    jobs = ctx[STATE_KEY]
    if not isinstance(jobs, WorkspaceJobs):  # pragma: no cover — wiring defect
        raise RuntimeError("The worker context carries no workspace jobs collaborators.")
    return jobs


# ------------------------------------------------------------------- Library upload ---


async def ingest_library_item(ctx: dict[str, Any], library_item_id: str) -> str:
    """§16.1's Library upload path — the same shape §7.7 gives an attachment."""
    jobs = _jobs(ctx)
    result = await jobs.ingestor.run(uuid.UUID(library_item_id))
    return result.status.value


# ------------------------------------------------------------ reference-manager import ---


async def import_zotero(ctx: dict[str, Any], user_id: str) -> str:
    """§16.1's Zotero sync, for a student who has already connected an account."""
    jobs = _jobs(ctx)
    if jobs.zotero_client_id is None or jobs.zotero_client_secret is None:
        logger.warning("Zotero import requested with no application credentials configured")
        return "not_configured"
    owner_id = uuid.UUID(user_id)

    async with jobs.database.session() as session:
        connection = await _connection(session, owner_id, ReferenceManagerVendor.ZOTERO)
        if connection is None:
            return "not_connected"
        credentials = zotero.ZoteroCredentials(
            access_token=connection.access_token,
            access_token_secret=connection.access_token_secret or "",
            user_id=connection.external_account_id or "",
            username="",
        )

    entries = await zotero.fetch_items(
        jobs.http,
        client_id=jobs.zotero_client_id,
        client_secret=jobs.zotero_client_secret,
        credentials=credentials,
        max_entries=jobs.reference_manager_import_max_entries,
    )
    return await _import(jobs, owner_id, ReferenceManagerVendor.ZOTERO, entries)


async def import_mendeley(ctx: dict[str, Any], user_id: str) -> str:
    """§16.1's Mendeley sync, for a student who has already connected an account."""
    jobs = _jobs(ctx)
    owner_id = uuid.UUID(user_id)

    async with jobs.database.session() as session:
        connection = await _connection(session, owner_id, ReferenceManagerVendor.MENDELEY)
        if connection is None:
            return "not_connected"
        credentials = mendeley.MendeleyCredentials(
            access_token=connection.access_token, refresh_token=connection.refresh_token or ""
        )

    entries = await mendeley.fetch_documents(
        jobs.http, credentials=credentials, max_entries=jobs.reference_manager_import_max_entries
    )
    return await _import(jobs, owner_id, ReferenceManagerVendor.MENDELEY, entries)


class ReferenceFileNotUploadedError(RuntimeError):
    """The presigned upload has not landed yet — ARQ retries this exactly as it retries
    an attachment upload that has not arrived (`eulen/chat/ingestion.py`)."""


async def import_reference_file(
    ctx: dict[str, Any], user_id: str, filename: str, storage_key: str
) -> str:
    """§16.1's EndNote import — a `.ris`/`.bib`/`.xml` file uploaded the same presigned
    way an attachment is, parsed and deduplicated the same way a vendor's own API
    response is. The temporary object is removed once it has been read, since nothing
    else ever needs it again and `tmp/`'s own lifecycle rule would only remove it a day
    later (§4.3)."""
    jobs = _jobs(ctx)
    owner_id = uuid.UUID(user_id)

    if not await jobs.storage.exists(storage_key):
        raise ReferenceFileNotUploadedError(storage_key)
    data = await jobs.storage.get(storage_key)

    try:
        entries = file_import.parse(filename, data)
    except file_import.UnrecognisedReferenceFileError:
        return "unrecognised_file"
    result = await _import(jobs, owner_id, ReferenceManagerVendor.ENDNOTE, entries)
    await jobs.storage.delete(storage_key)
    return result


async def _connection(
    session: AsyncSession, owner_id: uuid.UUID, vendor: ReferenceManagerVendor
) -> ReferenceManagerConnection | None:
    found = await session.execute(
        select(ReferenceManagerConnection).where(
            ReferenceManagerConnection.user_id == owner_id,
            ReferenceManagerConnection.vendor == vendor,
        )
    )
    return found.scalars().first()


async def _import(
    jobs: WorkspaceJobs,
    owner_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    entries: tuple[ImportedEntry, ...],
) -> str:
    async with jobs.database.session() as session:
        result = await reference_service.import_entries(
            session,
            owner_user_id=owner_id,
            vendor=vendor,
            entries=entries,
            max_entries=jobs.reference_manager_import_max_entries,
            english_configuration=jobs.english_configuration,
            arabic_configuration=jobs.arabic_configuration,
            embedding_model=jobs.embedding_model,
            embed=jobs.embed,
        )
    logger.info(
        "Reference-manager import completed",
        extra={"import_vendor": vendor.value, "import_count": result.imported},
    )
    return f"imported={result.imported} skipped={result.skipped_duplicates}"


# ---------------------------------------------------------------------------- export ---


async def render_export(ctx: dict[str, Any], export_id: str) -> str:
    """Render one export artifact, whatever its subject and format (§16.4).

    Every render is synchronous CPU work handed to the worker rather than the request
    path — the same reasoning attachment ingestion follows — and a render that fails
    writes `failed` with a reason rather than leaving the row `processing` forever.
    """
    jobs = _jobs(ctx)
    identifier = uuid.UUID(export_id)

    async with jobs.database.session() as session:
        export = await session.get(Export, identifier)
        if export is None:
            return "missing"
        export.status = ExportStatus.PROCESSING
        subject_kind = export.subject_kind
        subject_id = export.subject_id
        export_format = export.format
        owner_id = export.user_id

    try:
        data, content_type = await _render(
            jobs, subject_kind, subject_id, export_format, owner_id
        )
    except _ExportError as error:
        async with jobs.database.session() as session:
            export = await session.get(Export, identifier)
            if export is not None:
                export.status = ExportStatus.FAILED
                export.error_reason = error.reason
        return "failed"

    key = await jobs.storage.put(StoragePrefix.EXPORT, data, content_type=content_type)
    async with jobs.database.session() as session:
        export = await session.get(Export, identifier)
        if export is not None:
            export.status = ExportStatus.READY
            export.storage_key = key
            export.completed_at = datetime.now(UTC)
    return "ready"


class _ExportError(RuntimeError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


_CONTENT_TYPES: Final[dict[ExportFormat, str]] = {
    ExportFormat.DOCX: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ExportFormat.PDF: "application/pdf",
    ExportFormat.XLSX: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ExportFormat.PPTX: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ExportFormat.CSV: "text/csv",
    ExportFormat.BIBTEX: "application/x-bibtex",
    ExportFormat.RIS: "application/x-research-info-systems",
}


async def _render(
    jobs: WorkspaceJobs,
    subject_kind: ExportSubjectKind,
    subject_id: uuid.UUID,
    export_format: ExportFormat,
    owner_id: uuid.UUID,
) -> tuple[bytes, str]:
    content_type = _CONTENT_TYPES[export_format]
    if subject_kind is ExportSubjectKind.DOCUMENT:
        return await _render_document(jobs, subject_id, owner_id, export_format), content_type
    if subject_kind is ExportSubjectKind.LIBRARY_ITEM:
        return await _render_library_item(jobs, subject_id, owner_id, export_format), content_type
    if subject_kind is ExportSubjectKind.CARD_SET:
        return await _render_card_set(jobs, subject_id, owner_id), content_type
    raise _ExportError(f"export of {subject_kind.value} is not yet supported")


async def _render_document(
    jobs: WorkspaceJobs,
    document_id: uuid.UUID,
    owner_id: uuid.UUID,
    export_format: ExportFormat,
) -> bytes:
    async with jobs.database.session() as session:
        document = await session.get(Document, document_id)
        if document is None or document.user_id != owner_id:
            raise _ExportError("document not found")
        kind = document.kind
        title = document.title
        content = document.content

    if kind is EditorKind.DOC:
        parsed = DocContent.model_validate(content)
        if export_format is ExportFormat.DOCX:
            return render_doc_docx(parsed, title=title)
        if export_format is ExportFormat.PDF:
            return render_doc_pdf(parsed, title=title)
    elif kind is EditorKind.SHEET:
        sheet = SheetContent.model_validate(content)
        if export_format is ExportFormat.XLSX:
            return render_sheet_xlsx(sheet)
        if export_format is ExportFormat.CSV:
            return render_sheet_csv(sheet)
    elif kind is EditorKind.SLIDES:
        slides = SlidesContent.model_validate(content)
        if export_format is ExportFormat.PPTX:
            return render_slides_pptx(slides)
        if export_format is ExportFormat.PDF:
            return render_slides_pdf(slides)
    raise _ExportError(f"{export_format.value} is not offered for a {kind.value} document")


async def _render_library_item(
    jobs: WorkspaceJobs, item_id: uuid.UUID, owner_id: uuid.UUID, export_format: ExportFormat
) -> bytes:
    async with jobs.database.session() as session:
        item = await session.get(LibraryItem, item_id)
        if item is None or item.user_id != owner_id:
            raise _ExportError("Library item not found")
        record = (
            await session.get(ReferenceImportRecord, item.source_record_id)
            if item.source_record_id is not None
            else None
        )
        citable = bibliography.citable_from(item, record)

    if export_format is ExportFormat.BIBTEX:
        return bibliography.to_bibtex(citable).encode("utf-8")
    if export_format is ExportFormat.RIS:
        return bibliography.to_ris(citable).encode("utf-8")
    raise _ExportError(f"{export_format.value} is not offered for a Library item")


async def _render_card_set(
    jobs: WorkspaceJobs, card_set_id: uuid.UUID, owner_id: uuid.UUID
) -> bytes:
    async with jobs.database.session() as session:
        rows = await cards.list_cards(session, owner_id, card_set_id)
    return cards.to_csv(rows).encode("utf-8")


__all__ = [
    "STATE_KEY",
    "WorkspaceJobs",
    "import_mendeley",
    "import_reference_file",
    "import_zotero",
    "ingest_library_item",
    "render_export",
]
