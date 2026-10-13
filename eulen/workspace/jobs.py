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
from eulen.data.objects import RETENTION, ObjectStorage, StoragePrefix
from eulen.knowledge.ingestion.upload import UploadJob
from eulen.knowledge.models import CorpusChunk, CorpusDocument
from eulen.security.secrets import SecretBox
from eulen.workspace import bibliography, cards, diagrams, exports, writer
from eulen.workspace.export import (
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
    EditorKind,
    Export,
    ExportFormat,
    ExportStatus,
    ExportSubjectKind,
    LibraryItem,
    ReferenceImportRecord,
    ReferenceManagerVendor,
)
from eulen.workspace.reference_manager import connection, file_import, mendeley, zotero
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
    secrets: SecretBox | None = None
    """The box that decrypts a stored vendor credential (§21.6), or `None` where no key is
    configured. A job with no box cannot reach a connection's token, so an import reports
    `not_configured` rather than reading a token it cannot decrypt."""
    token_refresh_margin_seconds: int = 300
    """How long before expiry a sync refreshes a Mendeley token (`config.base`)."""
    zotero_client_id: str | None = None
    zotero_client_secret: str | None = None
    mendeley_client_id: str | None = None
    mendeley_client_secret: str | None = None
    mendeley_redirect_uri: str | None = None
    """Mendeley's OAuth2 application credentials, needed by a sync that has to *refresh* a
    lapsed token rather than only read with one (§32.53). Zotero's pair renews nothing — an
    OAuth1 token does not expire — so it needs no third member."""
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
    if jobs.secrets is None or jobs.zotero_client_id is None or jobs.zotero_client_secret is None:
        logger.warning("Zotero import requested with no application credentials configured")
        return "not_configured"
    owner_id = uuid.UUID(user_id)

    async with jobs.database.session() as session:
        stored = await connection.load(
            session, jobs.secrets, user_id=owner_id, vendor=ReferenceManagerVendor.ZOTERO
        )
    if stored is None:
        return "not_connected"
    credentials = zotero.ZoteroCredentials(
        access_token=stored.access_token,
        access_token_secret=stored.access_token_secret or "",
        user_id=stored.external_account_id or "",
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
            raise
        # Zotero said how long to stay away, and a worker asleep for that long is a worker
        # nobody else can use: hand the job back, deferred by exactly the instruction.
        logger.warning(
            "Zotero asked for a longer pause than a sync may sleep; the import is deferred",
            extra={"zotero_wait_seconds": asked.retry_after_seconds},
        )
        raise Retry(defer=timedelta(seconds=asked.retry_after_seconds)) from asked
    return await _import(jobs, owner_id, ReferenceManagerVendor.ZOTERO, entries)


async def import_mendeley(ctx: dict[str, Any], user_id: str) -> str:
    """§16.1's Mendeley sync, rotating a lapsed access token before it is used (§32.53).

    **The refresh is why a Mendeley connection survives past its first hour.** Its access
    token is short-lived and a sync that sent a lapsed one would get a `401` and, before
    this, fail every time until the student reconnected. So a token within the configured
    margin of expiry is exchanged for a new one first, and the new grant is written back —
    including a rotated refresh token, where the vendor issues one — so the *next* sync
    starts from a live credential.
    """
    jobs = _jobs(ctx)
    if (
        jobs.secrets is None
        or jobs.mendeley_client_id is None
        or jobs.mendeley_client_secret is None
    ):
        logger.warning("Mendeley import requested with no application credentials configured")
        return "not_configured"
    owner_id = uuid.UUID(user_id)

    stored = await _load_connection(jobs, owner_id, ReferenceManagerVendor.MENDELEY)
    if stored is None:
        return "not_connected"
    credentials = mendeley.MendeleyCredentials(
        access_token=stored.access_token, refresh_token=stored.refresh_token or ""
    )
    if stored.refresh_token is not None and stored.expires_within(
        timedelta(seconds=jobs.token_refresh_margin_seconds), now=datetime.now(UTC)
    ):
        try:
            credentials = await _rotate_mendeley(jobs, owner_id, stored.refresh_token)
        except mendeley.MendeleyAuthorizationExpiredError:
            logger.warning(
                "The Mendeley grant was refused; the student must reconnect",
                extra={"reference_vendor": ReferenceManagerVendor.MENDELEY.value},
            )
            return "reconnect_required"

    entries = await mendeley.fetch_documents(
        jobs.http, credentials=credentials, max_entries=jobs.reference_manager_import_max_entries
    )
    return await _import(jobs, owner_id, ReferenceManagerVendor.MENDELEY, entries)


async def _rotate_mendeley(
    jobs: WorkspaceJobs, owner_id: uuid.UUID, refresh_token: str
) -> mendeley.MendeleyCredentials:
    """Exchange a lapsed access token for a fresh one and store the new grant (§32.53)."""
    secrets = jobs.secrets
    assert secrets is not None  # guarded by `import_mendeley`'s `not_configured` check
    rotated = await mendeley.refresh_access_token(
        jobs.http,
        client_id=jobs.mendeley_client_id or "",
        client_secret=jobs.mendeley_client_secret or "",
        refresh_token=refresh_token,
    )
    expires_at = (
        datetime.now(UTC) + timedelta(seconds=rotated.expires_in)
        if rotated.expires_in is not None
        else None
    )
    async with jobs.database.session() as session:
        existing = await connection.load(
            session, secrets, user_id=owner_id, vendor=ReferenceManagerVendor.MENDELEY
        )
        await connection.store(
            session,
            secrets,
            user_id=owner_id,
            vendor=ReferenceManagerVendor.MENDELEY,
            credentials=connection.Credentials(
                access_token=rotated.access_token,
                refresh_token=rotated.refresh_token,
                expires_at=expires_at,
                external_account_id=existing.external_account_id if existing is not None else None,
            ),
        )
    return rotated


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


async def _load_connection(
    jobs: WorkspaceJobs, owner_id: uuid.UUID, vendor: ReferenceManagerVendor
) -> connection.Credentials | None:
    """A student's decrypted credentials for one vendor, or `None` where they never
    connected. `jobs.secrets` is not `None` at every call site — each job refuses earlier
    without a box — so a connection that exists is always readable here."""
    assert jobs.secrets is not None  # guarded by each job's `not_configured` check
    async with jobs.database.session() as session:
        return await connection.load(session, jobs.secrets, user_id=owner_id, vendor=vendor)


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

_EXPORT_RETENTION: Final = RETENTION[StoragePrefix.EXPORT]
assert _EXPORT_RETENTION is not None, "the exp/ prefix must have a retention rule"

EXPORT_RETENTION: Final[timedelta] = _EXPORT_RETENTION
"""How long a rendered export stays downloadable (§4.3, §16.4).

**Read from the storage layer's own table rather than restated here.** The bucket's
lifecycle rule is what actually deletes the object, so a second number in this module would
eventually disagree with it — and the disagreement would show as a URL that outlives its
object. `RETENTION[StoragePrefix.EXPORT]` is the one place the seven days are stated."""

EXPORT_NOT_DISPATCHED: Final = (
    "This export was not accepted because the render service was unreachable."
)
"""The reason an export no worker received records (§24.3).

The same fact `IngestErrorReason.NOT_DISPATCHED` records for an upload, in this table's own
words: the request produced a row and no render will follow it, and saying so is what keeps
a client from waiting on a status that will never move."""

UNVERIFIED_CITATION: Final = (
    "This document cites a source that could not be verified, so it was not exported."
)
"""The reason a document whose citations do not all check out records (§10.12, §16.4).

Specific rather than generic because the student caused it and can fix it, and because
the alternative — printing the source as if it were verified — is a handed-in document
carrying a citation nobody checked."""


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
        if export.status is ExportStatus.EXPIRED:
            # An expired row is only rendered again once a client asks for it, which
            # re-queues it (`POST /v1/exports/{id}/regenerate`). A job still sitting in the
            # queue from before it expired must not silently bring it back.
            return "expired"
        export.status = ExportStatus.PROCESSING
        export.status_changed_at = datetime.now(UTC)
        subject_kind = export.subject_kind
        subject_id = export.subject_id
        export_format = export.format
        owner_id = export.user_id

    try:
        data, content_type = await _render(jobs, subject_kind, subject_id, export_format, owner_id)
        # Named by the export's own id and written unconditionally, so every render lands in
        # a fresh object with a fresh lifecycle clock (`eulen/data/objects.py`'s `named_key`).
        # A content address would be shared with any render of identical bytes and would
        # already be part-way through its life, which is what makes `expires_at` a fact.
        key = await jobs.storage.put(
            StoragePrefix.EXPORT,
            data,
            content_type=content_type,
            name=str(identifier),
            replace=True,
        )
    except exports.SubjectNotFoundError:
        return await _fail(jobs, identifier, "The item this export was of no longer exists.")
    except exports.NotExportableError as error:
        return await _fail(jobs, identifier, error.reason)
    except writer.CitationVerificationError:
        logger.info("Export refused; a citation did not verify", extra={"export_id": export_id})
        return await _fail(jobs, identifier, UNVERIFIED_CITATION)
    except Exception:
        logger.exception("Export render failed", extra={"export_id": export_id})
        return await _fail(jobs, identifier, RENDER_FAILED)

    completed_at = datetime.now(UTC)
    async with jobs.database.session() as session:
        export = await session.get(Export, identifier)
        if export is not None:
            export.status = ExportStatus.READY
            export.storage_key = key
            export.error_reason = None
            export.completed_at = completed_at
            export.status_changed_at = completed_at
            # The row's own retention, taken from the bucket's (`data.objects.RETENTION`) so
            # the two cannot state different numbers. A client is handed a URL only while
            # this is in the future, and the sweep moves the row on when it is not.
            export.expires_at = completed_at + EXPORT_RETENTION
    return "ready"


async def _fail(jobs: WorkspaceJobs, identifier: uuid.UUID, reason: str) -> str:
    async with jobs.database.session() as session:
        export = await session.get(Export, identifier)
        if export is not None:
            export.status = ExportStatus.FAILED
            export.status_changed_at = datetime.now(UTC)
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
    rendered = await _rendered_diagrams(jobs, diagram_blocks(content))
    if export_format is ExportFormat.DOCX:
        return render_doc_docx(
            content,
            title=title,
            language=language,
            sources=sources,
            diagrams=_rasterised(rendered),
        )
    return render_doc_pdf(
        content, title=title, language=language, sources=sources, diagrams=rendered
    )


def _rasterised(
    rendered: dict[int, diagrams.RenderedDiagram],
) -> dict[int, diagrams.RenderedDiagram]:
    """Every picture as PNG, for DOCX and PPTX, which cannot hold SVG."""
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
            rendered[index] = diagrams.render_chart(spec)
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
        parsed = DocContent.model_validate(content)
        # A citation may only reach a handed-in document if it verified (§10.12). Every write
        # checks what it introduces, so for a document written since that became true this
        # finds nothing to do; it catches a citation stored before list items were checked.
        async with jobs.database.session() as session:
            await writer.verify_exportable(session, owner_id, document_id, parsed)
        return await _render_doc(
            jobs,
            parsed,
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
    async with jobs.database.session() as session:
        language = await _language(session, owner_id)
    rendered = await _rendered_diagrams(jobs, diagram_blocks(slides))
    if export_format is ExportFormat.PPTX:
        return render_slides_pptx(slides, language=language, diagrams=_rasterised(rendered))
    return render_slides_pdf(slides, language=language, diagrams=rendered)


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
    "EXPORT_NOT_DISPATCHED",
    "EXPORT_RETENTION",
    "STATE_KEY",
    "UNVERIFIED_CITATION",
    "WorkspaceJobs",
    "import_mendeley",
    "import_reference_file",
    "import_zotero",
    "ingest_library_item",
    "render_export",
]
