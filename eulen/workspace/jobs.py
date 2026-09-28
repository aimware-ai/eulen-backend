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
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import httpx2
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.credits import CreditService, VendorUse
from eulen.accounts.ledger import Purpose, Reservation, reservation_for
from eulen.accounts.metering import Action
from eulen.accounts.models import DEFAULT_LANGUAGE, Language, User
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.analytics.vendors import Vendor
from eulen.chat.models import MessageCitation
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix
from eulen.knowledge.models import CorpusChunk, CorpusDocument
from eulen.pricing.units import hold_credits, usd_of
from eulen.workspace import bibliography, cards, diagrams, exports
from eulen.workspace.export import (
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
from eulen.workspace.ingestion import (
    LibraryIngestErrorReason,
    LibraryIngestor,
    ObjectNotUploadedError,
)
from eulen.workspace.models import (
    Document,
    EditorKind,
    Export,
    ExportFormat,
    ExportStatus,
    ExportSubjectKind,
    LibraryIngestStatus,
    LibraryItem,
    ReferenceImportRecord,
    ReferenceManagerConnection,
    ReferenceManagerVendor,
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
)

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
    indexer: LibraryIndexer | None = None
    """Embeds and charges a reference-manager import's entries (`eulen.workspace.indexing`),
    or `None` where nothing may embed them — they are then lexically rankable only."""

    diagrams: diagrams.MermaidRenderer | None = None
    """The deployment's Mermaid renderer, for a PDF export to embed a diagram's SVG (§16.4.1),
    or `None` where no hosted browser is configured and priced."""

    credits: CreditService | None = None
    """Charges an export's diagram rendering to its student (§18.9). Present wherever
    `diagrams` is: the hosted browser bills per session minute, and a render nobody could be
    charged for is never started."""

    diagram_max_characters: int = 20_000
    """`diagram_mermaid_max_characters`, the bound a diagram is validated against."""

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


# ------------------------------------------------------------------- Library upload ---


async def ingest_library_item(
    ctx: dict[str, Any], library_item_id: str, reservation_id: str
) -> str:
    """§16.1's Library upload path — the same shape §7.7 gives an attachment, hold and all:
    topped up before each billed step, charged exactly what was billed when the item is ready
    and returned in full otherwise.

    **An upload still in flight raises, so the worker retries it** (`eulen/worker.py`'s
    `retrying`); **the last attempt does not**, because raising there would abandon the row in
    `processing` and the reservation open. It writes `upload_not_received` and returns the
    credits instead — the durable failure record §24.3 requires.
    """
    jobs = _jobs(ctx)
    identifier = uuid.UUID(library_item_id)
    held = await _held_upload(jobs, identifier, reservation_id)
    try:
        result = await jobs.ingestor.run(
            identifier,
            subscription=held[0] if held is not None else None,
            reservation=held[1] if held is not None else None,
        )
    except ObjectNotUploadedError:
        if not _last_attempt(ctx, jobs):
            raise
        result = await jobs.ingestor.abandon(
            identifier, LibraryIngestErrorReason.UPLOAD_NOT_RECEIVED
        )
    except BaseException:
        # A defect or a cancelled worker: the run failed on Eulen's side, so the hold goes back
        # in full (§20.5) and the exception is the worker's to report.
        await _close_upload(jobs, identifier, reservation_id, succeeded=False)
        raise
    await _close_upload(
        jobs, identifier, reservation_id, succeeded=result.status is LibraryIngestStatus.READY
    )
    return result.status.value


async def _held_upload(
    jobs: WorkspaceJobs, item_id: uuid.UUID, reservation_id: str
) -> tuple[Subscription, Reservation] | None:
    """The upload's open hold and its payer, or `None` where there is none to top up."""
    async with jobs.database.session() as session:
        item = await session.get(LibraryItem, item_id)
        if item is None:
            return None
        reservation = await reservation_for(session, uuid.UUID(reservation_id))
        if reservation is None:
            return None
        subscription = await resolve_subscription(session, item.user_id)
    return subscription, reservation


async def _close_upload(
    jobs: WorkspaceJobs, item_id: uuid.UUID, reservation_id: str, *, succeeded: bool
) -> None:
    """Charge or release the upload's hold (§18.5, §18.6, §29.2) — idempotent through the
    ledger, so a retried failure handler cannot refund twice."""
    held = await _held_upload(jobs, item_id, reservation_id)
    if held is None:
        logger.info(
            "No open reservation to close for this Library upload",
            extra={"library_item_id": str(item_id)},
        )
        return
    subscription, reservation = held
    await jobs.ingestor.metering.close(subscription, reservation, succeeded=succeeded)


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
    session: AsyncSession, content: DocContent
) -> dict[uuid.UUID, references.Source]:
    """The document and page each cited passage came from, for its reference line."""
    chunk_ids = _cited_chunks(content)
    if not chunk_ids:
        return {}
    found = await session.execute(
        select(CorpusChunk.id, CorpusChunk.page, CorpusDocument.title)
        .join(CorpusDocument, CorpusDocument.id == CorpusChunk.document_id)
        .where(CorpusChunk.id.in_(chunk_ids))
    )
    return {
        chunk_id: references.Source(title=title, page=page) for chunk_id, page, title in found.all()
    }


async def _render_doc(
    jobs: WorkspaceJobs,
    content: DocContent,
    *,
    title: str,
    owner_id: uuid.UUID,
    export_format: ExportFormat,
) -> bytes:
    async with jobs.database.session() as session:
        language = await _language(session, owner_id)
        sources = await _sources(session, content)
    if export_format is ExportFormat.DOCX:
        return render_doc_docx(content, title=title, language=language, sources=sources)
    return render_doc_pdf(
        content,
        title=title,
        language=language,
        sources=sources,
        diagrams=await _rendered_diagrams(jobs, content, owner_id),
    )


async def _rendered_diagrams(
    jobs: WorkspaceJobs, content: DocContent, owner_id: uuid.UUID
) -> dict[int, bytes]:
    """Each diagram block's SVG, by its position, for the PDF to embed (§16.4.1).

    Rendered through `eulen/workspace/diagrams.py`, the decided renderers: a chart in pure
    Python, always; the Mermaid diagrams over the deployment's hosted Chromium, in one
    session, where one is configured and the student's window can hold it
    (`_render_mermaid`). A block with no SVG — Mermaid with no renderer or no room to pay
    for one, or a specification that no longer validates — is simply absent here, and the
    PDF carries its labelled source instead.
    """
    rendered: dict[int, bytes] = {}
    mermaid: dict[int, diagrams.MermaidSpec] = {}
    for index, block in enumerate(content.blocks):
        if not isinstance(block, DiagramBlock):
            continue
        try:
            spec = diagrams.validate(
                block.format, block.spec, max_characters=jobs.diagram_max_characters
            )
        except diagrams.DiagramValidationError:
            continue
        if isinstance(spec, diagrams.ChartSpec):
            rendered[index] = diagrams.render_chart_svg(spec)
        else:
            mermaid[index] = spec
    if mermaid:
        rendered.update(await _render_mermaid(jobs, mermaid, owner_id))
    return rendered


async def _render_mermaid(
    jobs: WorkspaceJobs, specs: dict[int, diagrams.MermaidSpec], owner_id: uuid.UUID
) -> Mapping[int, bytes]:
    """An export's Mermaid diagrams, held, rendered in one session and charged (§18.5,
    §18.6).

    The session is held at its bound before it opens and charged the minutes it was billed
    — including a session whose every diagram failed, because the browser billed it all the
    same; such an export is released instead, and its minutes are Eulen's (§20.5). A window
    that cannot hold the render leaves every diagram as its labelled source.
    """
    renderer, metering = jobs.diagrams, jobs.credits
    if renderer is None or metering is None or not renderer.is_configured:
        return {}
    now = datetime.now(UTC)
    if await metering.fuse.closed(Vendor.HOSTED_BROWSER.value, now):
        logger.info("The hosted browser's daily spend ceiling is reached; diagrams embed as text")
        return {}
    hold = hold_credits(
        usd_of(
            metering.vendor_credits(Vendor.HOSTED_BROWSER, renderer.minutes_bound(len(specs)), now)
        )
    )
    async with jobs.database.session() as session:
        subscription = await resolve_subscription(session, owner_id)
        admission = await metering.reserve(
            session, subscription, action=Action.DOCUMENT_EXPORT, now=now, hold=hold
        )
    if admission.reservation is None:
        logger.info("The window cannot hold this export's diagram render; they embed as text")
        return {}
    result = await renderer.render_all(specs)
    used = (
        (
            VendorUse(
                vendor=Vendor.HOSTED_BROWSER,
                units=result.minutes,
                purpose=Purpose.CHAT,
                occurred_at=now,
                step_key=uuid.uuid4().hex,
            ),
        )
        if result.minutes
        else ()
    )
    async with jobs.database.session() as session:
        subscription = await resolve_subscription(session, owner_id)
        if result.svgs:
            await metering.settle(
                session,
                subscription,
                reservation=admission.reservation,
                vendor=used,
                at=datetime.now(UTC),
            )
        else:
            await metering.release(
                session,
                subscription,
                reservation=admission.reservation,
                vendor=used,
                at=datetime.now(UTC),
            )
    return result.svgs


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
        )
    if kind is EditorKind.SHEET:
        sheet = SheetContent.model_validate(content)
        if export_format is ExportFormat.XLSX:
            return render_sheet_xlsx(sheet)
        return render_sheet_csv(sheet)
    slides = SlidesContent.model_validate(content)
    if export_format is ExportFormat.PPTX:
        return render_slides_pptx(slides)
    return render_slides_pdf(slides)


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
    return await _render_doc(
        jobs,
        document_from(found.text, stored),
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
