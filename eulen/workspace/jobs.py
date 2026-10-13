"""Workspace's asynchronous work: Library uploads, reference-manager import, and export
rendering (§16.1, §16.4, §24.1's `long_running` queue).

Three job families, one collaborators object (`WorkspaceJobs`) built once per worker
process — the same shape `IngestionJobs` takes in `eulen/knowledge/ingestion/jobs.py`,
for the same reason: every job here needs the database and a handful of configuration
values, and rebuilding either per job would reopen a connection pool per run.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx2
from arq.worker import Retry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import DEFAULT_LANGUAGE, Language, User
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat.models import MessageCitation
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix
from eulen.knowledge.ingestion.upload import UploadJob
from eulen.knowledge.models import CorpusChunk, CorpusDocument
from eulen.workspace import bibliography, cards, diagrams, exports
from eulen.workspace.export import (
    SheetTooLargeError,
    rasterise,
    references,
    render_doc_docx,
    render_doc_pdf,
    render_sheet_csv,
    render_sheet_xlsx,
    render_slides_pdf,
    render_slides_pptx,
)
from eulen.workspace.export.message_content import StoredCitation, document_from
from eulen.workspace.indexing import LibraryIndexer
from eulen.workspace.ingestion import LibraryIngestor
from eulen.workspace.models import (
    Document,
    DocumentCitation,
    EditorKind,
    Export,
    ExportFormat,
    ExportStatus,
    ExportSubjectKind,
    LibraryItem,
    ReferenceImportRecord,
    ReferenceManagerConnection,
    ReferenceManagerVendor,
    ReferenceSyncStatus,
)
from eulen.workspace.reference_manager import file_import, mendeley, zotero
from eulen.workspace.reference_manager import service as reference_service
from eulen.workspace.reference_manager.entries import ImportedEntry
from eulen.workspace.writer_content import (
    DiagramBlock,
    DocContent,
    ListBlock,
    SheetContent,
    SlidesContent,
    citations_in,
    diagram_blocks,
)

logger = logging.getLogger(__name__)

STATE_KEY: Final = "workspace_jobs"


@dataclass(frozen=True, slots=True)
class WorkspaceJobs:
    database: Database
    storage: ObjectStorage
    ingestor: LibraryIngestor
    queue_name: str
    """The queue `ingest_library_item` runs on, so it can schedule its own next look at the
    same one (`knowledge/ingestion/jobs.py`'s reason)."""

    http: httpx2.AsyncClient
    english_configuration: str
    arabic_configuration: str
    reference_manager_import_max_entries: int
    zotero_client_id: str | None = None
    zotero_client_secret: str | None = None
    mendeley_client_id: str | None = None
    mendeley_client_secret: str | None = None
    indexer: LibraryIndexer | None = None
    """Embeds and charges a reference-manager import's entries (`eulen.workspace.indexing`),
    or `None` where nothing may embed them — they are then lexically rankable only."""

    diagrams: diagrams.MermaidRenderer | None = None
    """The deployment's Mermaid renderer, for a DOCX, PDF or PPTX export to embed a diagram's
    picture (§16.4.1)."""

    diagram_max_characters: int = 20_000
    """`diagram_max_characters`, the bound a diagram is validated against."""

    max_tries: int = 5
    """The worker's retry ceiling, so a job's last attempt can recognise itself — passed in
    rather than imported from `eulen/worker.py`, which imports this module
    (`IngestionJobs.max_tries`'s own reason)."""


def _last_attempt(ctx: dict[str, Any], jobs: WorkspaceJobs) -> bool:
    return int(ctx.get("job_try", 1)) >= jobs.max_tries


def _jobs(ctx: dict[str, Any]) -> WorkspaceJobs:
    jobs = ctx[STATE_KEY]
    if not isinstance(jobs, WorkspaceJobs):  # pragma: no cover — wiring defect
        raise RuntimeError("The worker context carries no workspace jobs collaborators.")
    return jobs


async def _offload[Result](function: Callable[..., Result], *args: Any, **kwargs: Any) -> Result:
    """Run a synchronous renderer on a thread, keeping the worker's event loop free.

    WeasyPrint, `python-docx`, `openpyxl` and `python-pptx` are synchronous CPU work, and the
    job that calls them runs on the one event loop the process has. `worker.py`'s claim
    renewal (`claimed`) — a 60-second TTL renewed every 15 — runs on that same loop, so a
    render that blocked it for longer than the TTL would lapse *every* concurrent job's claim,
    not just this one's (`CLAIM_TTL`). A thread hop is what a synchronous renderer costs to
    keep that from happening.
    """
    return await asyncio.to_thread(function, *args, **kwargs)


# ------------------------------------------------------------------- Library upload ---


async def ingest_library_item(
    ctx: dict[str, Any], library_item_id: str, reservation_id: str, waited: int = 0
) -> str:
    """§16.1's Library upload path — the same flow §7.7 gives an attachment, hold and all:
    topped up before each billed step, charged exactly what was billed when the item is ready
    and returned in full otherwise (`knowledge/ingestion/upload.py`).

    **An upload still in flight is waited for, not retried**: the job schedules itself again
    with a growing delay for as long as the shared grace period, and only then writes
    `upload_not_received` and returns the credits — the durable failure record §24.3 requires.
    """
    jobs = _jobs(ctx)

    async def requeue(next_wait: int, delay: float) -> None:
        await ctx["redis"].enqueue_job(
            ingest_library_item.__name__,
            library_item_id,
            reservation_id,
            next_wait,
            _defer_by=delay,
            _queue_name=jobs.queue_name,
        )

    return await UploadJob(ingestor=jobs.ingestor.core, database=jobs.database).run(
        uuid.UUID(library_item_id),
        uuid.UUID(reservation_id),
        language=None,
        waited=waited,
        final_attempt=_last_attempt(ctx, jobs),
        requeue=requeue,
    )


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

    try:
        entries = await zotero.fetch_items(
            jobs.http,
            client_id=jobs.zotero_client_id,
            client_secret=jobs.zotero_client_secret,
            credentials=credentials,
            max_entries=jobs.reference_manager_import_max_entries,
        )
    except zotero.ZoteroRateLimitedError as asked:
        if _last_attempt(ctx, jobs):
            await _record(
                jobs,
                owner_id,
                ReferenceManagerVendor.ZOTERO,
                status=ReferenceSyncStatus.FAILED,
                error="Zotero asked for a longer pause than a sync could wait",
            )
            raise
        # Zotero said how long to stay away, and a worker asleep for that long is a worker
        # nobody else can use: hand the job back, deferred by exactly the instruction.
        logger.warning(
            "Zotero asked for a longer pause than a sync may sleep; the import is deferred",
            extra={"zotero_wait_seconds": asked.retry_after_seconds},
        )
        raise Retry(defer=timedelta(seconds=asked.retry_after_seconds)) from asked
    except zotero.ZoteroError:
        await _record(
            jobs,
            owner_id,
            ReferenceManagerVendor.ZOTERO,
            status=ReferenceSyncStatus.FAILED,
            error="the Zotero API could not be reached",
        )
        raise
    return await _import(
        jobs,
        owner_id,
        ReferenceManagerVendor.ZOTERO,
        entries,
        truncated=len(entries) >= jobs.reference_manager_import_max_entries,
    )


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

    try:
        entries = await mendeley.fetch_documents(
            jobs.http,
            credentials=credentials,
            max_entries=jobs.reference_manager_import_max_entries,
        )
    except mendeley.MendeleyError:
        await _record(
            jobs,
            owner_id,
            ReferenceManagerVendor.MENDELEY,
            status=ReferenceSyncStatus.FAILED,
            error="the Mendeley API could not be reached, or the token has expired",
        )
        raise
    return await _import(
        jobs,
        owner_id,
        ReferenceManagerVendor.MENDELEY,
        entries,
        truncated=len(entries) >= jobs.reference_manager_import_max_entries,
    )


class ReferenceFileNotUploadedError(RuntimeError):
    """The presigned upload has not landed yet — raised so the worker retries it, exactly as
    an attachment upload that has not arrived is retried (`eulen/worker.py`'s `retrying`),
    until the last attempt, which reports `upload_not_received` instead."""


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
        if not _last_attempt(ctx, jobs):
            raise ReferenceFileNotUploadedError(storage_key)
        # Nothing to import and nothing reserved: the upload never arrived, and saying so is
        # the whole of the terminal state (§24.3) — raising here would record nothing more.
        return "upload_not_received"
    data = await jobs.storage.get(storage_key)

    try:
        entries = file_import.parse(filename, data)
    except file_import.UnrecognisedReferenceFileError:
        return "unrecognised_file"
    # EndNote is file import, so the whole export is in hand and truncation is exact: only
    # more entries than the cap means the cap actually cut something.
    result = await _import(
        jobs,
        owner_id,
        ReferenceManagerVendor.ENDNOTE,
        entries,
        truncated=len(entries) > jobs.reference_manager_import_max_entries,
    )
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


async def _record(
    jobs: WorkspaceJobs,
    owner_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    *,
    status: ReferenceSyncStatus,
    imported: int | None = None,
    skipped: int | None = None,
    error: str | None = None,
) -> None:
    """Record a sync's outcome on the connection it ran for (§16.1).

    A no-op where there is no connection row — an EndNote file import has none — and where the
    write itself fails, because a status that could not be written must not fail a sync that
    otherwise succeeded. `last_error` is a closed-set sentence, never a vendor's own text.
    """
    try:
        async with jobs.database.session() as session:
            connection = await _connection(session, owner_id, vendor)
            if connection is None:
                return
            connection.last_synced_at = datetime.now(UTC)
            connection.last_status = status
            connection.last_imported = imported
            connection.last_skipped = skipped
            connection.last_error = error
    except Exception:
        # A status that could not be written must never fail the sync it describes.
        logger.warning("A sync outcome could not be recorded", exc_info=True)


async def _import(
    jobs: WorkspaceJobs,
    owner_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    entries: tuple[ImportedEntry, ...],
    *,
    truncated: bool,
) -> str:
    """Write the entries, embedding them as one charged indexing action (§16.1, §18.9).

    The action closes after the import's own transaction: an import whose write failed is
    released rather than charged for vectors nobody kept (`eulen.workspace.indexing`).
    """
    if jobs.indexer is None:
        async with jobs.database.session() as session:
            result = await reference_service.import_entries(
                session,
                owner_user_id=owner_id,
                vendor=vendor,
                entries=entries,
                max_entries=jobs.reference_manager_import_max_entries,
                english_configuration=jobs.english_configuration,
                arabic_configuration=jobs.arabic_configuration,
            )
    else:
        async with jobs.database.session() as session:
            subscription = await resolve_subscription(session, owner_id)
            session.expunge_all()
        # The session closes -- and commits -- before the indexing action does, so the
        # student is charged only for vectors that were kept.
        async with (
            jobs.indexer.charging(subscription) as indexing,
            jobs.database.session() as session,
        ):
            result = await reference_service.import_entries(
                session,
                owner_user_id=owner_id,
                vendor=vendor,
                entries=entries,
                max_entries=jobs.reference_manager_import_max_entries,
                english_configuration=jobs.english_configuration,
                arabic_configuration=jobs.arabic_configuration,
                indexing=indexing,
            )
    logger.info(
        "Reference-manager import completed",
        extra={"import_vendor": vendor.value, "import_count": result.imported},
    )
    await _record(
        jobs,
        owner_id,
        vendor,
        status=ReferenceSyncStatus.TRUNCATED if truncated else ReferenceSyncStatus.OK,
        imported=result.imported,
        skipped=result.skipped_duplicates,
    )
    return f"imported={result.imported} skipped={result.skipped_duplicates}"


# ---------------------------------------------------------------------------- export ---


RENDER_FAILED: Final = "The export could not be rendered."
"""The reason a render that failed for any reason other than §16.4's own refusals records.

Deliberately general: what reaches a student is that this export did not work and can be
asked for again, never the library or the storage layer that failed (§26.3)."""


async def render_export(ctx: dict[str, Any], export_id: str) -> str:
    """Render one export artifact, whatever its subject and format (§16.4).

    Every render is synchronous CPU work handed to the worker rather than the request
    path — the same reasoning attachment ingestion follows — and a render that fails
    writes `failed` with a reason rather than leaving the row `processing` forever. **Any**
    failure: not only the subject having been deleted meanwhile, but content that no longer
    validates, a PDF engine whose system libraries are missing, or storage refusing the
    write — each of which used to escape and leave the row `processing` with nothing ever
    coming back to finish it.
    """
    jobs = _jobs(ctx)
    identifier = uuid.UUID(export_id)

    async with jobs.database.session() as session:
        export = await session.get(Export, identifier)
        if export is None:
            return "missing"
        if export.status is ExportStatus.READY:
            return "ready"
        export.status = ExportStatus.PROCESSING
        subject_kind = export.subject_kind
        subject_id = export.subject_id
        export_format = export.format
        owner_id = export.user_id

    try:
        data, content_type = await _render(jobs, subject_kind, subject_id, export_format, owner_id)
        key = await jobs.storage.put(StoragePrefix.EXPORT, data, content_type=content_type)
    except exports.SubjectNotFoundError:
        return await _fail(jobs, identifier, "The item this export was of no longer exists.")
    except exports.NotExportableError as error:
        return await _fail(jobs, identifier, error.reason)
    except SheetTooLargeError as error:
        return await _fail(jobs, identifier, str(error))
    except Exception:
        logger.exception("Export render failed", extra={"export_id": export_id})
        return await _fail(jobs, identifier, RENDER_FAILED)

    async with jobs.database.session() as session:
        export = await session.get(Export, identifier)
        if export is not None:
            export.status = ExportStatus.READY
            export.storage_key = key
            export.error_reason = None
            export.completed_at = datetime.now(UTC)
    return "ready"


async def _fail(jobs: WorkspaceJobs, identifier: uuid.UUID, reason: str) -> str:
    async with jobs.database.session() as session:
        export = await session.get(Export, identifier)
        if export is not None:
            export.status = ExportStatus.FAILED
            export.error_reason = reason
    return "failed"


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
    async with jobs.database.session() as session:
        await exports.check(
            session,
            owner_id=owner_id,
            subject_kind=subject_kind,
            subject_id=subject_id,
            export_format=export_format,
        )
    content_type = _CONTENT_TYPES[export_format]
    if subject_kind is ExportSubjectKind.DOCUMENT:
        return await _render_document(jobs, subject_id, owner_id, export_format), content_type
    if subject_kind is ExportSubjectKind.LIBRARY_ITEM:
        return await _render_library_item(jobs, subject_id, export_format), content_type
    if subject_kind is ExportSubjectKind.CARD_SET:
        return await _render_card_set(jobs, subject_id, owner_id), content_type
    report = await _render_report(jobs, subject_kind, subject_id, owner_id, export_format)
    return report, content_type


async def _language(session: AsyncSession, owner_id: uuid.UUID) -> Language:
    """The language an export's own labels are written in: the student's (§22.1)."""
    user = await session.get(User, owner_id)
    return user.preferred_language if user is not None else DEFAULT_LANGUAGE


def _cited_chunks(content: DocContent) -> set[uuid.UUID]:
    in_lists = {
        run.citation.chunk_id
        for block in content.blocks
        if isinstance(block, ListBlock)
        for item in block.items
        for run in item
        if run.citation is not None
    }
    return {citation.chunk_id for citation in citations_in(content)} | in_lists


async def _sources(
    session: AsyncSession, content: DocContent, *, document_id: uuid.UUID | None = None
) -> dict[uuid.UUID, references.Source]:
    """The document and page each cited passage came from, for its reference line.

    **A source that is gone is still named.** Where a cited chunk no longer exists, or its
    document has been removed from the student's Library, the citation's own snapshot supplies
    the title it had when the citation was verified (`document_citations`, §16.2), and the line
    is marked as removed. A citation with no snapshot title is left out of the map on purpose, so
    its line falls back to the quoted words plus the same mark rather than to an empty title.

    **The `deleted_at` filter is what makes reconnection automatic.** A removed document is
    excluded here, so its citations render as removed; a restored one is included again, so the
    very same citations render normally without anything being rewired (§16.1).
    """
    chunk_ids = _cited_chunks(content)
    if not chunk_ids:
        return {}
    found = await session.execute(
        select(CorpusChunk.id, CorpusChunk.page, CorpusDocument.title)
        .join(CorpusDocument, CorpusDocument.id == CorpusChunk.document_id)
        .where(
            CorpusChunk.id.in_(chunk_ids),
            CorpusDocument.deleted_at.is_(None),
        )
    )
    sources = {
        chunk_id: references.Source(title=title, page=page) for chunk_id, page, title in found.all()
    }
    missing = chunk_ids - sources.keys()
    if not missing or document_id is None:
        return sources
    snapshots = await session.execute(
        select(
            DocumentCitation.source_chunk_id,
            DocumentCitation.source_title,
            DocumentCitation.page,
        ).where(
            DocumentCitation.document_id == document_id,
            DocumentCitation.source_chunk_id.in_(missing),
        )
    )
    for source_chunk_id, source_title, page in snapshots.all():
        if source_chunk_id in missing and source_title:
            sources[source_chunk_id] = references.Source(
                title=source_title, page=page, removed=True
            )
    return sources


async def _render_doc(
    jobs: WorkspaceJobs,
    content: DocContent,
    *,
    title: str,
    owner_id: uuid.UUID,
    export_format: ExportFormat,
    document_id: uuid.UUID | None = None,
) -> bytes:
    async with jobs.database.session() as session:
        language = await _language(session, owner_id)
        sources = await _sources(session, content, document_id=document_id)
    rendered = await _rendered_diagrams(jobs, diagram_blocks(content))
    if export_format is ExportFormat.DOCX:
        return await _offload(
            render_doc_docx,
            content,
            title=title,
            language=language,
            sources=sources,
            diagrams=await _offload(_rasterised, rendered),
        )
    return await _offload(
        render_doc_pdf, content, title=title, language=language, sources=sources, diagrams=rendered
    )


def _rasterised(
    rendered: dict[int, diagrams.RenderedDiagram],
) -> dict[int, diagrams.RenderedDiagram]:
    """Every picture as PNG, for DOCX and PPTX, which cannot hold SVG — each drawn by
    WeasyPrint, so the whole set is offloaded to a thread together."""
    return {index: rasterise(diagram) for index, diagram in rendered.items()}


async def _rendered_diagrams(
    jobs: WorkspaceJobs, blocks: dict[int, DiagramBlock]
) -> dict[int, diagrams.RenderedDiagram]:
    """Each diagram's picture, by its position, for the export to embed (§16.4.1).

    `blocks` is `writer_content.diagram_blocks` — a document's diagrams by block index, a
    deck's by slide index. Rendered through `eulen/workspace/diagrams.py`, the decided
    renderers: a chart as SVG in pure Python, always; every Mermaid diagram as PNG in one
    browser on the deployment's diagram browser, where one is configured. A diagram with no
    picture — Mermaid with no browser reachable, or a specification that no longer validates
    — is simply absent here, and the export carries its labelled source instead. DOCX and
    PPTX, which cannot hold SVG, rasterise the charts; PDF embeds them as drawn.
    """
    rendered: dict[int, diagrams.RenderedDiagram] = {}
    mermaid: dict[int, diagrams.MermaidSpec] = {}
    for index, block in blocks.items():
        try:
            spec = diagrams.validate(
                block.format, block.spec, max_characters=jobs.diagram_max_characters
            )
        except diagrams.DiagramValidationError:
            continue
        if isinstance(spec, diagrams.ChartSpec):
            rendered[index] = await _offload(diagrams.render_chart, spec)
        else:
            mermaid[index] = spec
    if mermaid and jobs.diagrams is not None:
        drawn = await jobs.diagrams.render(list(mermaid.values()))
        for index, picture in zip(mermaid, drawn, strict=True):
            if picture is not None:
                rendered[index] = picture
    return rendered


async def _render_document(
    jobs: WorkspaceJobs,
    document_id: uuid.UUID,
    owner_id: uuid.UUID,
    export_format: ExportFormat,
) -> bytes:
    async with jobs.database.session() as session:
        document = await session.get(Document, document_id)
        if document is None:  # pragma: no cover — `exports.check` has just found it
            raise exports.SubjectNotFoundError
        kind = document.kind
        title = document.title
        content = document.content

    if kind is EditorKind.DOC:
        return await _render_doc(
            jobs,
            DocContent.model_validate(content),
            title=title,
            owner_id=owner_id,
            export_format=export_format,
            document_id=document_id,
        )
    if kind is EditorKind.SHEET:
        sheet = SheetContent.model_validate(content)
        if export_format is ExportFormat.XLSX:
            return await _offload(render_sheet_xlsx, sheet)
        return await _offload(render_sheet_csv, sheet)
    slides = SlidesContent.model_validate(content)
    async with jobs.database.session() as session:
        language = await _language(session, owner_id)
    rendered = await _rendered_diagrams(jobs, diagram_blocks(slides))
    if export_format is ExportFormat.PPTX:
        return await _offload(
            render_slides_pptx,
            slides,
            language=language,
            diagrams=await _offload(_rasterised, rendered),
        )
    return await _offload(render_slides_pdf, slides, language=language, diagrams=rendered)


async def _render_report(
    jobs: WorkspaceJobs,
    subject_kind: ExportSubjectKind,
    subject_id: uuid.UUID,
    owner_id: uuid.UUID,
    export_format: ExportFormat,
) -> bytes:
    """A Deep Research report, a task's result, or a Council synthesis (§16.4)."""
    async with jobs.database.session() as session:
        found = await exports.report(
            session, owner_id=owner_id, subject_kind=subject_kind, subject_id=subject_id
        )
        stored: list[StoredCitation] = []
        if found.message_id is not None:
            rows = await session.execute(
                select(MessageCitation).where(
                    MessageCitation.message_id == found.message_id,
                    MessageCitation.verified.is_(True),
                )
            )
            stored = [
                StoredCitation(quote=row.quote, chunk_id=row.chunk_id, page=row.page)
                for row in rows.scalars().all()
            ]
    # Markdown parsing is CPU on a report that can be long, so it is offloaded with the
    # renderers rather than run on the job's loop.
    document = await _offload(document_from, found.text, stored)
    return await _render_doc(
        jobs,
        document,
        title=found.title,
        owner_id=owner_id,
        export_format=export_format,
    )


async def _render_library_item(
    jobs: WorkspaceJobs, item_id: uuid.UUID, export_format: ExportFormat
) -> bytes:
    async with jobs.database.session() as session:
        item = await session.get(LibraryItem, item_id)
        if item is None:  # pragma: no cover — `exports.check` has just found it
            raise exports.SubjectNotFoundError
        record = (
            await session.get(ReferenceImportRecord, item.source_record_id)
            if item.source_record_id is not None
            else None
        )
        citable = bibliography.citable_from(item, record)

    if export_format is ExportFormat.BIBTEX:
        return bibliography.to_bibtex(citable).encode("utf-8")
    return bibliography.to_ris(citable).encode("utf-8")


async def _render_card_set(
    jobs: WorkspaceJobs, card_set_id: uuid.UUID, owner_id: uuid.UUID
) -> bytes:
    async with jobs.database.session() as session:
        rows = await cards.list_cards(session, owner_id, card_set_id)
    # UTF-8 with a BOM, so Excel reads an Arabic quiz as UTF-8 rather than in a legacy code
    # page — the same reason the sheet CSV carries one (§22.1).
    return cards.to_csv(rows).encode("utf-8-sig")


__all__ = [
    "STATE_KEY",
    "WorkspaceJobs",
    "import_mendeley",
    "import_reference_file",
    "import_zotero",
    "ingest_library_item",
    "render_export",
]
