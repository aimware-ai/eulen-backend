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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx2
from arq.worker import Retry
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import DEFAULT_LANGUAGE, Language, User
from eulen.accounts.standing import admitted
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix, sha256_digest
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.data.scheduling import DueWorkRepository
from eulen.knowledge import retraction
from eulen.knowledge.external.credibility import normalise_doi
from eulen.knowledge.external.preprint_resolution import PreprintResolver
from eulen.knowledge.ingestion.upload import UploadJob, upload_wait_delay
from eulen.knowledge.models import CorpusChunk, CorpusDocument
from eulen.security.secretbox import SecretBox, SecretBoxError
from eulen.services import diagrams
from eulen.workspace import bibliography, cards, exports, writer
from eulen.workspace.export import (
    SheetExportError,
    formulas,
    rasterise,
    references,
    render_doc_docx,
    render_doc_pdf,
    render_sheet_csv,
    render_sheet_xlsx,
    render_slides_pdf,
    render_slides_pptx,
)
from eulen.workspace.export.message_content import document_from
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
    ReferenceFileImport,
    ReferenceFileImportReason,
    ReferenceFileImportStatus,
    ReferenceImportRecord,
    ReferenceManagerConnection,
    ReferenceManagerVendor,
)
from eulen.workspace.reference_manager import connections, file_import, mendeley, zotero
from eulen.workspace.reference_manager import service as reference_service
from eulen.workspace.reference_manager.entries import ImportedEntry
from eulen.workspace.schedules import (
    EXPORT_SWEEP_INTERVAL,
    REFERENCE_CONNECTION_SWEEP_INTERVAL,
    SWEEP_EXPORTS,
    SWEEP_REFERENCE_CONNECTIONS,
)
from eulen.workspace.writer_content import (
    DiagramBlock,
    DocContent,
    SheetContent,
    SlidesContent,
    citations_in,
    diagram_blocks,
)

logger = logging.getLogger(__name__)

STATE_KEY: Final = "workspace_jobs"
SHUT_OUT: Final = "shut_out"
"""How an import ends that found its account shut out or deleted: nothing was read or recorded."""


@dataclass(frozen=True, slots=True)
class WorkspaceJobs:
    database: Database
    storage: ObjectStorage
    ingestor: LibraryIngestor | None
    """The Library upload path, for `ingest_library_item` — read through `require_ingestor`.
    `None` in a worker that serves no ingestion job, which builds no ingestion runtime to run
    it on (WP-R, `eulen/worker.py`'s `on_startup`)."""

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
    mendeley_redirect_uri: str | None = None
    """What Mendeley's token refresh is asked with (its documentation requires the registered
    redirect URI on a refresh as on the code exchange)."""

    secrets: SecretBox | None = None
    """Opens and seals the reference-manager tokens. `None` where this process has no key: a
    sealed token then cannot be read, and the import says so rather than guess."""

    indexer: LibraryIndexer | None = None
    """Embeds and charges a reference-manager import's entries (`eulen.workspace.indexing`),
    or `None` where nothing may embed them — they are then lexically rankable only."""

    preprints: PreprintResolver | None = None
    """§22.4's record rung, asked before an import writes (`external.preprint_resolution`), or
    `None` where this process built none. An import then labels its rows from the venue rung
    alone — true of every row, and simply not reaching a general repository's deposit."""

    diagrams: diagrams.DiagramRenderer | None = None
    """The deployment's Mermaid renderer (`MermaidRenderer` today), for a DOCX, PDF or PPTX
    export to embed a diagram's picture (§16.4.1)."""

    diagram_max_characters: int = 20_000
    """`diagram_max_characters`, the bound a diagram is validated against."""

    max_tries: int = 5
    """The worker's retry ceiling, so a job's last attempt can recognise itself — passed in
    rather than imported from `eulen/worker.py`, which imports this module
    (`IngestionJobs.max_tries`'s own reason)."""

    def require_ingestor(self) -> LibraryIngestor:
        """The Library upload path, or `IngestorNotBuiltError` where this process built none.

        Loud by design: `ingest_library_item` runs only on the long-running queue, whose worker
        builds it, so reaching this anywhere else is a composition defect, never a job to skip.
        """
        if self.ingestor is None:
            raise IngestorNotBuiltError
        return self.ingestor


class IngestorNotBuiltError(RuntimeError):
    """The Library upload path was asked for in a worker that built none (WP-R)."""

    def __init__(self) -> None:
        super().__init__(
            "This worker built no ingestion runtime, so no Library upload path: only a worker "
            "serving an ingestion job builds one (eulen/worker.py's on_startup)."
        )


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
    """§16.1's Library upload path — the same flow §7.7 gives an attachment, metering and all:
    cleared before each billed step, charged exactly what was billed when the item is ready
    and nothing otherwise (`knowledge/ingestion/upload.py`).

    **An upload still in flight is waited for, not retried**: the job schedules itself again
    with a growing delay for as long as the shared grace period, and only then writes
    `upload_not_received` and releases the action — the durable failure record §24.3 requires.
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

    return await UploadJob(ingestor=jobs.require_ingestor().core, database=jobs.database).run(
        uuid.UUID(library_item_id),
        uuid.UUID(reservation_id),
        language=None,
        waited=waited,
        final_attempt=_last_attempt(ctx, jobs),
        requeue=requeue,
    )


# ------------------------------------------------------------ reference-manager import ---


async def _record_sync(
    jobs: WorkspaceJobs,
    owner_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    outcome: connections.SyncOutcome,
    *,
    imported: int | None = None,
    skipped: int | None = None,
    grant: str | None = None,
) -> None:
    """Leave how a sync ended where the student can read it (`GET /v1/reference-managers`).

    Its own transaction, never part of the import's: a sync that failed has nothing else to
    commit, and one that succeeded must not lose its record to a later failure.
    """
    async with jobs.database.session() as session:
        await connections.record_sync(
            session,
            owner_id,
            vendor,
            outcome,
            now=datetime.now(UTC),
            imported=imported,
            skipped=skipped,
            grant=grant,
        )


async def _may_import(jobs: WorkspaceJobs, owner_id: uuid.UUID) -> bool:
    """Whether a queued import still runs: not once its account is shut out (§5.8) or deleted."""
    async with jobs.database.session() as session:
        return await admitted(session, owner_id)


async def _tokens_unreadable(
    jobs: WorkspaceJobs, owner_id: uuid.UUID, vendor: ReferenceManagerVendor
) -> str:
    """A connection whose sealed tokens this process cannot open: recorded, and left connected.

    The key that sealed them is not in this deployment's ring, so no sync can run on them.
    Returning without a record left the connection reading its last good outcome, for ever, while
    nothing imported. It is a deployment fact rather than a lapsed grant — a key dropped from the
    ring, or one a rolling rotation has not reached this worker yet — so the status stays
    `connected` and the student is not told to reconnect (`_NotConfiguredError`'s reason): once
    the key is back, the next sync works.
    """
    logger.error(
        "A reference-manager token could not be opened; is the key configured?",
        extra={"reference_manager_vendor": vendor.value},
    )
    await _record_sync(jobs, owner_id, vendor, connections.SyncOutcome.TOKENS_UNREADABLE)
    return connections.SyncOutcome.TOKENS_UNREADABLE.value


def _chain(ctx: dict[str, Any], chain: str | None) -> str:
    """The sync this run belongs to: the one it was handed, or — for a sync's first run — this
    job's own id, which every retry of the job shares, so a retried first run names the same
    sync as the attempt before it."""
    return chain or str(ctx.get("job_id") or uuid.uuid4().hex)


async def _continue(
    ctx: dict[str, Any],
    jobs: WorkspaceJobs,
    job: str,
    *args: object,
    chain: str,
    position: object,
    defer_seconds: float,
) -> None:
    """Queue the next run of a sync or file import, which starts at `position`, where this one
    stopped.

    **One run writes at most `reference_manager_import_max_entries`**, the bound that keeps a
    large library from becoming one unbounded job on the shared queue; the next run carries on
    from the position this one reached, so the ceiling bounds a run rather than the Library. It
    waits `defer_seconds` first where the vendor asked for a pause.

    **Queued once, however often this run is retried.** The job id names the sync (`chain`, one
    per sync, carried by every run of it) and the position, so a run retried after it queued its
    successor — its outcome failed to record, say — finds that successor already queued instead
    of starting a second chain over the rest of the library.
    """
    await ctx["redis"].enqueue_job(
        job,
        *args,
        _job_id=f"{job}:{chain}:{position}",
        _queue_name=jobs.queue_name,
        _defer_by=timedelta(seconds=defer_seconds) if defer_seconds > 0 else None,
    )


async def import_zotero(
    ctx: dict[str, Any],
    user_id: str,
    start: int = 0,
    imported: int = 0,
    skipped: int = 0,
    chain: str | None = None,
) -> str:
    """§16.1's Zotero sync, for a student who has already connected an account.

    Ends in a state the student can see: `ok`, `truncated` (more of the library remains, and the
    next run is already queued to read it from `start`), `rate_limited` (retried, after exactly
    what Zotero asked), `provider_error` (retried), `save_failed` (no attempt left),
    `unauthorized` — Zotero refused the key, which only the student can renew, so it is not retried
    and the connection says so — or `tokens_unreadable`, where this deployment cannot open the
    stored key (`_tokens_unreadable`).
    `imported` and `skipped` are the earlier runs' counts, so the one the student reads is the
    whole sync's.
    """
    jobs = _jobs(ctx)
    if jobs.zotero_client_id is None or jobs.zotero_client_secret is None:
        logger.warning("Zotero import requested with no application credentials configured")
        return "not_configured"
    owner_id = uuid.UUID(user_id)
    vendor = ReferenceManagerVendor.ZOTERO
    if not await _may_import(jobs, owner_id):
        return SHUT_OUT

    try:
        async with jobs.database.session() as session:
            loaded = await connections.load(session, jobs.secrets, owner_id, vendor)
            if loaded is None:
                return "not_connected"
            connection, tokens = loaded
            if connection.status == connections.ConnectionStatus.REAUTHORIZATION_REQUIRED:
                return connection.status
            credentials = zotero.ZoteroCredentials(
                access_token=tokens.access_token,
                access_token_secret=tokens.access_token_secret or "",
                user_id=connection.external_account_id or "",
            )
            grant = connection.access_token
    except SecretBoxError:
        return await _tokens_unreadable(jobs, owner_id, vendor)

    try:
        fetched = await zotero.fetch_items(
            jobs.http,
            credentials=credentials,
            max_entries=jobs.reference_manager_import_max_entries,
            start=start,
        )
    except zotero.ZoteroRateLimitedError as asked:
        await _record_sync(jobs, owner_id, vendor, connections.SyncOutcome.RATE_LIMITED)
        # The queue may have no attempt left to come back on, and a `Retry` a job raises itself
        # passes through untouched (`eulen/worker.py`): deferring past the ceiling is not a wait,
        # so the limit surfaces with `rate_limited` already recorded on the connection.
        if _last_attempt(ctx, jobs):
            raise
        # Zotero said how long to stay away, and a worker asleep for that long is a worker
        # nobody else can use: hand the job back, deferred by exactly the instruction.
        logger.warning(
            "Zotero asked for a longer pause than a sync may sleep; the import is deferred",
            extra={"zotero_wait_seconds": asked.retry_after_seconds},
        )
        raise Retry(defer=timedelta(seconds=asked.retry_after_seconds)) from asked
    except zotero.ZoteroUnauthorizedError:
        # Connecting again revokes the key a sync under way is using, and queues its own sync.
        await _record_sync(
            jobs, owner_id, vendor, connections.SyncOutcome.UNAUTHORIZED, grant=grant
        )
        return connections.ConnectionStatus.REAUTHORIZATION_REQUIRED.value
    except (zotero.ZoteroError, httpx2.HTTPError):
        await _record_sync(jobs, owner_id, vendor, connections.SyncOutcome.PROVIDER_ERROR)
        raise

    sync = _chain(ctx, chain)

    async def resume(total: reference_service.ImportResult) -> None:
        await _continue(
            ctx,
            jobs,
            import_zotero.__name__,
            user_id,
            fetched.resume_at,
            total.imported,
            total.skipped_duplicates,
            sync,
            chain=sync,
            position=fetched.resume_at,
            defer_seconds=fetched.wait_seconds,
        )

    return await _import_and_record(
        ctx,
        jobs,
        owner_id,
        vendor,
        fetched.entries,
        before=reference_service.ImportResult(imported=imported, skipped_duplicates=skipped),
        resume=None if fetched.resume_at is None else resume,
        waiting=fetched.limited,
    )


class _ReauthorizationRequiredError(Exception):
    """The connection cannot be used until the student connects again."""


class _NotConfiguredError(Exception):
    """This process cannot refresh a Mendeley token: no key, or no application credentials. A
    deployment fact, not the student's to fix, so it is never reported as a lapsed grant."""


async def _mendeley_credentials(
    jobs: WorkspaceJobs, owner_id: uuid.UUID, *, force: bool
) -> mendeley.MendeleyCredentials | None:
    """An access token that works, refreshed first if it is about to lapse (or `force`).

    **The refresh happens under the connection row's lock.** Mendeley may rotate the refresh
    token, so two jobs refreshing at once would present the same one twice and the second would
    be refused as if the grant were gone; serialised, the second finds the first's fresh token
    and uses it. A rotated token is stored with the new one in the same transaction as the lock,
    so there is never a moment where Mendeley has issued a token we have not kept.

    `None` where the student has no connection. Raises `_ReauthorizationRequiredError` where the
    connection needs them, and Mendeley's own errors for anything transient.
    """
    if (
        jobs.secrets is None
        or jobs.mendeley_client_id is None
        or jobs.mendeley_client_secret is None
        or jobs.mendeley_redirect_uri is None
    ):
        raise _NotConfiguredError
    now = datetime.now(UTC)
    async with jobs.database.session() as session:
        loaded = await connections.load(
            session, jobs.secrets, owner_id, ReferenceManagerVendor.MENDELEY, for_update=True
        )
        if loaded is None:
            return None
        connection, tokens = loaded
        if connection.status == connections.ConnectionStatus.REAUTHORIZATION_REQUIRED:
            raise _ReauthorizationRequiredError
        if tokens.refresh_token is None:
            raise _ReauthorizationRequiredError
        if not force and not connections.needs_refresh(connection, now):
            return mendeley.MendeleyCredentials(
                access_token=tokens.access_token, refresh_token=tokens.refresh_token
            )
        fresh = await mendeley.refresh(
            jobs.http,
            client_id=jobs.mendeley_client_id,
            client_secret=jobs.mendeley_client_secret,
            redirect_uri=jobs.mendeley_redirect_uri,
            refresh_token=tokens.refresh_token,
        )
        lifetime = (
            timedelta(seconds=fresh.expires_in)
            if fresh.expires_in is not None
            else connections.DEFAULT_ACCESS_TOKEN_LIFETIME
        )
        await connections.replace_tokens(
            session,
            jobs.secrets,
            connection,
            connections.Tokens(access_token=fresh.access_token, refresh_token=fresh.refresh_token),
            expires_at=now + lifetime,
        )
        return fresh


async def import_mendeley(
    ctx: dict[str, Any],
    user_id: str,
    marker: str | None = None,
    imported: int = 0,
    skipped: int = 0,
    chain: str | None = None,
) -> str:
    """§16.1's Mendeley sync, for a student who has already connected an account.

    **Mendeley's access tokens last an hour**, so a sync a day after the connection used to
    send a dead token and fail five times, silently. Now the token is refreshed before it is
    used when it is about to lapse, and once more if Mendeley refuses it anyway (revoked, clock
    skew); a refresh Mendeley refuses means the grant is gone, and the connection says so
    (`reauthorization_required`) instead of retrying. Transient failures are retried, and each
    leaves its outcome where the student can read it.

    A library larger than one run reads on in the next, from `marker` (`import_zotero`'s reason).
    """
    jobs = _jobs(ctx)
    owner_id = uuid.UUID(user_id)
    vendor = ReferenceManagerVendor.MENDELEY
    if not await _may_import(jobs, owner_id):
        return SHUT_OUT

    fetched: mendeley.Fetched | None = None
    try:
        for attempt in (False, True):
            credentials = await _mendeley_credentials(jobs, owner_id, force=attempt)
            if credentials is None:
                return "not_connected"
            try:
                fetched = await mendeley.fetch_documents(
                    jobs.http,
                    credentials=credentials,
                    max_entries=jobs.reference_manager_import_max_entries,
                    marker=marker,
                )
                break
            except mendeley.MendeleyUnauthorizedError:
                if attempt:
                    raise mendeley.MendeleyReauthorizationRequiredError(
                        "Mendeley refused a freshly refreshed token"
                    ) from None
    except _NotConfiguredError:
        logger.warning("Mendeley import requested with no key or application credentials")
        return "not_configured"
    except (_ReauthorizationRequiredError, mendeley.MendeleyReauthorizationRequiredError):
        await _record_sync(jobs, owner_id, vendor, connections.SyncOutcome.UNAUTHORIZED)
        return connections.ConnectionStatus.REAUTHORIZATION_REQUIRED.value
    except mendeley.MendeleyRateLimitedError as asked:
        await _record_sync(jobs, owner_id, vendor, connections.SyncOutcome.RATE_LIMITED)
        if _last_attempt(ctx, jobs):
            raise
        raise Retry(defer=timedelta(seconds=asked.retry_after_seconds)) from asked
    except SecretBoxError:
        return await _tokens_unreadable(jobs, owner_id, vendor)
    except (mendeley.MendeleyError, httpx2.HTTPError):
        await _record_sync(jobs, owner_id, vendor, connections.SyncOutcome.PROVIDER_ERROR)
        raise
    assert fetched is not None
    read = fetched
    sync = _chain(ctx, chain)

    async def resume(total: reference_service.ImportResult) -> None:
        await _continue(
            ctx,
            jobs,
            import_mendeley.__name__,
            user_id,
            read.resume_marker,
            total.imported,
            total.skipped_duplicates,
            sync,
            chain=sync,
            position=read.resume_marker,
            defer_seconds=read.wait_seconds,
        )

    return await _import_and_record(
        ctx,
        jobs,
        owner_id,
        vendor,
        read.entries,
        before=reference_service.ImportResult(imported=imported, skipped_duplicates=skipped),
        resume=None if read.resume_marker is None else resume,
        waiting=read.limited,
    )


async def _import_and_record(
    ctx: dict[str, Any],
    jobs: WorkspaceJobs,
    owner_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    entries: tuple[ImportedEntry, ...],
    *,
    before: reference_service.ImportResult,
    resume: Callable[[reference_service.ImportResult], Awaitable[None]] | None,
    waiting: bool,
) -> str:
    """Write one run's entries, queue the next run where more of the library remains, and
    record how the sync stands (§16.1).

    `truncated` while more remains and the next run is already queued, so the student is told
    more is coming rather than shown a short library as if it were the whole of theirs;
    `rate_limited` where that next run waits out a pause the vendor asked for; `ok` once the
    library has been read to its end. The counts are the whole sync's, earlier runs included.
    The next run is queued before the outcome is recorded, so `truncated` never stands for a
    continuation that does not exist. A run that cannot do either is retried, and records
    `save_failed` once no attempt is left: until then the next one may still succeed.
    """
    outcome = connections.SyncOutcome.OK
    try:
        result = await _write_entries(jobs, owner_id, vendor, entries)
        total = reference_service.ImportResult(
            imported=before.imported + result.imported,
            skipped_duplicates=before.skipped_duplicates + result.skipped_duplicates,
        )
        if resume is not None:
            await resume(total)
            outcome = (
                connections.SyncOutcome.RATE_LIMITED
                if waiting
                else connections.SyncOutcome.TRUNCATED
            )
    except Exception:
        if _last_attempt(ctx, jobs):
            await _record_sync(jobs, owner_id, vendor, connections.SyncOutcome.SAVE_FAILED)
        raise
    await _record_sync(
        jobs,
        owner_id,
        vendor,
        outcome,
        imported=total.imported,
        skipped=total.skipped_duplicates,
    )
    return _summary(total)


async def import_reference_file(
    ctx: dict[str, Any],
    user_id: str,
    filename: str,
    storage_key: str,
    sha256: str | None = None,
    start: int = 0,
    imported: int = 0,
    skipped: int = 0,
    import_id: str | None = None,
    waited: int = 0,
) -> str:
    """§16.1's EndNote import — a `.ris`/`.bib`/`.xml` file uploaded the same presigned
    way an attachment is, parsed and deduplicated the same way a vendor's own API
    response is.

    **The bytes that landed are checked against the digest the student declared** (`sha256`),
    as every other upload path checks its own, and refused when they differ. A job dispatched
    before the digest was passed has `None` here and is read as it always was.

    **A file that has not arrived is waited for, not retried**, exactly as an attachment is
    (`upload_wait_delay`): the job queues its own next look, `waited` counting them, and only
    then ends as `upload_not_received`.

    **A file larger than one run writes is written across several** (`_continue`), each from
    the entry the last one stopped at; the ceiling bounds a run, and nothing past it is dropped.

    **Every way it ends is recorded on the import's own row** (`reference_file_imports`, named by
    `import_id`), which is what `GET /v1/reference-managers/endnote/imports/{id}` reads: imported
    with its counts, or failed with a `ReferenceFileImportReason` — including a failure this job
    did not anticipate, once its last attempt has run. A job dispatched before the row existed has
    `None` here and records nothing, as before.

    The temporary object is removed once the import has ended and its end is recorded, since
    nothing else ever needs it again and `tmp/`'s own lifecycle rule would only remove it a day
    later (§4.3). Recorded first: a removal that fails is retried, and the retry finds every entry
    already in the Library."""
    jobs = _jobs(ctx)
    record = uuid.UUID(import_id) if import_id is not None else None
    try:
        outcome, total = await _import_reference_file(
            ctx,
            jobs,
            user_id,
            filename,
            storage_key,
            sha256,
            start,
            imported,
            skipped,
            import_id,
            waited,
        )
    except Exception:
        if record is not None and _last_attempt(ctx, jobs):
            await _finish_file_import(jobs, record, failed=ReferenceFileImportReason.IMPORT_FAILED)
        raise
    failed = outcome if isinstance(outcome, ReferenceFileImportReason) else None
    if failed is not None or total is not None:
        if record is not None:
            await _finish_file_import(jobs, record, failed=failed, total=total)
        await jobs.storage.delete(storage_key)
    return outcome if failed is None else failed.value


async def _import_reference_file(
    ctx: dict[str, Any],
    jobs: WorkspaceJobs,
    user_id: str,
    filename: str,
    storage_key: str,
    sha256: str | None,
    start: int,
    imported: int,
    skipped: int,
    import_id: str | None,
    waited: int,
) -> tuple[str | ReferenceFileImportReason, reference_service.ImportResult | None]:
    """One run of `import_reference_file`: how it ended, and the whole import's counts where this
    run was its last — `None` where a later run carries on."""
    owner_id = uuid.UUID(user_id)
    if not await _may_import(jobs, owner_id):
        return ReferenceFileImportReason.IMPORT_FAILED, None

    if not await jobs.storage.exists(storage_key):
        delay = upload_wait_delay(waited)
        if delay is None:
            # Nothing to import and nothing reserved: the upload never arrived, and saying so
            # is the whole of the terminal state (§24.3).
            return ReferenceFileImportReason.UPLOAD_NOT_RECEIVED, None
        await _continue(
            ctx,
            jobs,
            import_reference_file.__name__,
            user_id,
            filename,
            storage_key,
            sha256,
            start,
            imported,
            skipped,
            import_id,
            waited + 1,
            chain=storage_key,
            position=f"waited-{waited + 1}",
            defer_seconds=delay,
        )
        return "waiting", None
    data = await jobs.storage.get(storage_key)
    if sha256 is not None and sha256_digest(data) != sha256:
        return ReferenceFileImportReason.DIGEST_MISMATCH, None

    try:
        entries = await _offload(file_import.parse, filename, data)
    except file_import.UnrecognisedReferenceFileError:
        return ReferenceFileImportReason.UNRECOGNISED_FILE, None
    ceiling = jobs.reference_manager_import_max_entries
    result = await _write_entries(
        jobs, owner_id, ReferenceManagerVendor.ENDNOTE, entries[start : start + ceiling]
    )
    total = reference_service.ImportResult(
        imported=imported + result.imported,
        skipped_duplicates=skipped + result.skipped_duplicates,
    )
    if start + ceiling < len(entries):
        await _continue(
            ctx,
            jobs,
            import_reference_file.__name__,
            user_id,
            filename,
            storage_key,
            sha256,
            start + ceiling,
            total.imported,
            total.skipped_duplicates,
            import_id,
            # The key is this upload's own (`named_key`), so it names the import exactly.
            chain=storage_key,
            position=start + ceiling,
            defer_seconds=0.0,
        )
        return f"{_summary(total)} continues_at={start + ceiling}", None
    return _summary(total), total


async def _finish_file_import(
    jobs: WorkspaceJobs,
    import_id: uuid.UUID,
    *,
    failed: ReferenceFileImportReason | None = None,
    total: reference_service.ImportResult | None = None,
) -> None:
    """Write a file import's terminal state, once: a row already finished is left as it is, so a
    retried run cannot turn an import that ended into a different ending."""
    async with jobs.database.session() as session:
        row = await session.get(ReferenceFileImport, import_id, with_for_update=True)
        if row is None or row.status is not ReferenceFileImportStatus.PENDING:
            return
        row.finished_at = datetime.now(UTC)
        if failed is not None:
            row.status = ReferenceFileImportStatus.FAILED
            row.reason = failed.value
            return
        assert total is not None
        row.status = ReferenceFileImportStatus.IMPORTED
        row.imported = total.imported
        row.skipped = total.skipped_duplicates


def _summary(result: reference_service.ImportResult) -> str:
    return f"imported={result.imported} skipped={result.skipped_duplicates}"


async def _preprints_for(
    jobs: WorkspaceJobs, entries: tuple[ImportedEntry, ...]
) -> dict[str, bool]:
    """What the registrants say these entries are, keyed by the bare DOI the write reads.

    **Empty on every failure**, including no resolver at all, and that is the designed outcome
    rather than a fallback: `external.preprint_resolution`'s standing rule is that a lookup
    degrades to nothing, so an import that cannot reach a registrant writes its rows with the
    generic label instead of failing. The label is still true of every row it writes; what is
    lost is the specificity a general repository's deposit would otherwise have been given.

    `background=True` because this is a queue job rather than a turn: it takes the pacing token
    a sweep may spend, not the one a student is waiting on (§32.73).
    """
    if jobs.preprints is None:
        return {}
    ids = [f"doi:{doi}" for entry in entries if (doi := normalise_doi(entry.doi)) is not None]
    if not ids:
        return {}
    answered = await jobs.preprints.resolve(ids, background=True)
    return {
        doi: verdict
        for identity, verdict in answered.items()
        if (doi := normalise_doi(identity)) is not None
    }


async def _account_may_consume(jobs: WorkspaceJobs, owner_id: uuid.UUID) -> bool:
    """Whether the importing account has verified its email (§6.2's hard entitlement block).

    Read from the account's own row, not from the request that queued the job: a job already
    in the queue when the account is found unverified must still be refused the charge.
    """
    async with jobs.database.session() as session:
        owner = await session.get(User, owner_id)
        return owner is not None and owner.email_verified_at is not None


async def _write_entries(
    jobs: WorkspaceJobs,
    owner_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    entries: tuple[ImportedEntry, ...],
) -> reference_service.ImportResult:
    """Write the entries, then embed them as one charged indexing action (§16.1, §18.9).

    Embedded once the import's own transaction has committed, the ones it already had among them
    where they never got a vector: they may be this import's own, from a run that was stopped
    (`eulen.workspace.indexing`).

    §22.4's record rung is asked **before** the session opens — "resolve, then write" — so
    a registrant that is slow or unreachable costs these rows their specific label and never
    the import itself. The lookup is bounded by the same `reference_manager_import_max_entries`
    the write is, so a look-up is never spent on an entry that cannot be written.

    **An unverified account imports without any of that** (§6.2): the rows are written
    lexically, no action is admitted, no vector is bought and the outbound record lookup is skipped
    — the same shape as §11.6's degradation for a fact with no embedding. The import itself is
    a free operation and stays available, which is what the gate permits.
    """
    verified = await _account_may_consume(jobs, owner_id)
    preprints = (
        await _preprints_for(jobs, entries[: jobs.reference_manager_import_max_entries])
        if verified
        else {}
    )
    async with jobs.database.session() as session:
        await reference_service.one_import_at_a_time(session, owner_id)
        result = await reference_service.import_entries(
            session,
            owner_user_id=owner_id,
            vendor=vendor,
            entries=entries,
            max_entries=jobs.reference_manager_import_max_entries,
            english_configuration=jobs.english_configuration,
            arabic_configuration=jobs.arabic_configuration,
            preprints=preprints,
        )
        subscription = await resolve_subscription(session, owner_id)
    if not verified:
        logger.info(
            "Reference import written without indexing: the account has not verified its email"
        )
    elif jobs.indexer is not None:
        await jobs.indexer.index(subscription, result.items)
    logger.info(
        "Reference-manager import completed",
        extra={"import_vendor": vendor.value, "import_count": result.imported},
    )
    return result


# ------------------------------------------------- connections of deleted accounts ---


async def sweep_reference_connections(ctx: dict[str, Any]) -> int:
    """End every reference-manager connection whose account has been deleted.

    The deletion hook (`connections.departure`) removes a student's connections when they delete
    their account; this finds the ones it never saw — accounts deleted before it existed, a
    deletion whose hook failed. A deleted student's standing access to their library is not
    something to keep. Each is removed first and revoked at the vendor after, as everywhere:
    the credential stops existing whether or not the vendor answers.
    """
    jobs = _jobs(ctx)
    now = datetime.now(UTC)
    async with jobs.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            SWEEP_REFERENCE_CONNECTIONS,
            now + REFERENCE_CONNECTION_SWEEP_INTERVAL,
            reference=SWEEP_REFERENCE_CONNECTIONS,
        )

    removed: list[tuple[ReferenceManagerVendor, connections.Tokens]] = []
    async with jobs.database.session() as session:
        found = await session.execute(
            select(ReferenceManagerConnection.user_id, ReferenceManagerConnection.vendor)
            .join(User, User.id == ReferenceManagerConnection.user_id)
            .where(User.deleted_at.is_not(None))
            .limit(CONNECTION_SWEEP_BATCH)
        )
        for user_id, vendor in found.all():
            tokens = await connections.remove(session, jobs.secrets, user_id, vendor)
            if tokens is not None:
                removed.append((vendor, tokens))

    application = connections.VendorApplication(
        zotero_client_id=jobs.zotero_client_id, zotero_client_secret=jobs.zotero_client_secret
    )
    for vendor, tokens in removed:
        try:
            await connections.revoke(jobs.http, vendor, tokens, application)
        except Exception:
            logger.warning(
                "A deleted account's grant could not be revoked",
                exc_info=True,
                extra={"vendor": vendor.value},
            )
    if removed:
        logger.info(
            "Connections of deleted accounts were removed", extra={"connections": len(removed)}
        )
    return len(removed)


CONNECTION_SWEEP_BATCH: Final = 100
"""The most one pass removes, so a first sweep over a long backlog is several short passes."""


# ---------------------------------------------------------------------------- export ---


async def render_export(ctx: dict[str, Any], export_id: str) -> str:
    """Render one export artifact, whatever its subject and format (§16.4).

    Every render is synchronous CPU work handed to the worker rather than the request
    path — the same reasoning attachment ingestion follows — and a render that fails
    writes `failed` with an `ExportErrorReason` rather than leaving the row `processing`
    forever; the English behind the code is logged, never stored. **Any**
    failure: not only the subject having been deleted meanwhile, but content that no longer
    validates, a PDF engine whose system libraries are missing, or storage refusing the
    write — each of which used to escape and leave the row `processing` with nothing ever
    coming back to finish it.
    """
    jobs = _jobs(ctx)
    identifier = uuid.UUID(export_id)

    # Claimed under the row's lock, so two jobs for one export (a redispatch the recovery sweep
    # made while the first sat in a backed-up queue) cannot both render it: the second finds it
    # claimed and leaves. A `processing` row past its lease is a dead worker's, and is taken over.
    now = datetime.now(UTC)
    async with jobs.database.session() as session:
        export = await session.get(Export, identifier, with_for_update=True)
        if export is None:
            return "missing"
        if export.status is ExportStatus.READY:
            return "ready"
        if export.status in (ExportStatus.FAILED, ExportStatus.EXPIRED):
            # A job queued before the export was settled. Regenerating resets the row to
            # `pending` first (`exports.regenerate`), so a terminal row here is not wanted.
            return "settled"
        if (
            export.status is ExportStatus.PROCESSING
            and export.status_changed_at > now - exports.PROCESSING_LEASE
        ):
            return "in_progress"
        export.status = ExportStatus.PROCESSING
        export.status_changed_at = now
        export.attempts += 1
        subject_kind = export.subject_kind
        subject_id = export.subject_id
        subject_ids = tuple(export.subject_ids or ())
        export_format = export.format
        owner_id = export.user_id

    try:
        data, content_type = await _render(
            jobs, subject_kind, subject_id, subject_ids, export_format, owner_id
        )
        key = await jobs.storage.put_named(
            StoragePrefix.EXPORT,
            exports.export_name(identifier),
            data,
            content_type=content_type,
        )
    except exports.SubjectNotFoundError:
        return await _fail(jobs, identifier, exports.ExportErrorReason.SUBJECT_NOT_FOUND)
    except exports.NotExportableError as error:
        return await _fail(
            jobs, identifier, exports.ExportErrorReason.NOT_EXPORTABLE, detail=error.detail
        )
    except SheetExportError as error:
        return await _fail(
            jobs, identifier, exports.ExportErrorReason.LAYOUT_INVALID, detail=str(error)
        )
    except Exception:
        logger.exception("Export render failed", extra={"export_id": export_id})
        return await _fail(jobs, identifier, exports.ExportErrorReason.RENDER_FAILED)

    completed = datetime.now(UTC)
    async with jobs.database.session() as session:
        export = await session.get(Export, identifier)
        if export is not None:
            export.status = ExportStatus.READY
            export.status_changed_at = completed
            export.storage_key = key
            export.error_reason = None
            export.completed_at = completed
            export.expires_at = exports.expiry_of(completed)
    return "ready"


async def _fail(
    jobs: WorkspaceJobs,
    identifier: uuid.UUID,
    reason: exports.ExportErrorReason,
    *,
    detail: str | None = None,
) -> str:
    """Record the export as `failed` with its code. `detail`, the case in English, is logged for
    an operator and stored nowhere: what a client is told is the code, which it words itself."""
    if detail is not None:
        logger.info(
            "Export not rendered",
            extra={"export_id": str(identifier), "error_reason": reason.value, "detail": detail},
        )
    async with jobs.database.session() as session:
        export = await session.get(Export, identifier)
        if export is not None:
            export.status = ExportStatus.FAILED
            export.status_changed_at = datetime.now(UTC)
            export.error_reason = reason.value
    return "failed"


# ------------------------------------------------------------------------ recovery ---

EXPORT_SWEEP_BATCH: Final = 200
"""The most rows one pass handles, so a first sweep after a long outage is several short passes
rather than one long lock."""


@dataclass(frozen=True, slots=True)
class ExportRecovery:
    """What one pass did."""

    redispatched: int = 0
    failed: int = 0
    expired: int = 0

    @property
    def total(self) -> int:
        return self.redispatched + self.failed + self.expired


async def recover_exports(
    database: Database,
    storage: ObjectStorage,
    enqueue: Callable[[str], Awaitable[None]],
    now: datetime,
) -> ExportRecovery:
    """Put every export that has outlived its state back on a path to a terminal one (§24.3).

    - **`pending` past the grace period** was never dispatched (no queue, a broker outage when
      it was asked for) or was dispatched and lost. It is dispatched again.
    - **`processing` past the lease** belongs to a worker that died. It goes back to `pending`
      and is dispatched again — unless a worker has already begun it `MAX_ATTEMPTS` times, which
      is a render that kills its worker, and that is failed with a reason instead.
    - **`ready` past `expires_at`** is expired and its object removed. The bucket's own rule
      would remove it anyway; doing it here is what makes the row say so.

    The row is changed and committed *before* it is dispatched, so a row whose dispatch then
    fails stays `pending` and is found again next pass — never lost between the two. A job that
    runs twice for one row is harmless (`render_export` claims the row).
    """
    redispatch: list[uuid.UUID] = []
    removable: list[str] = []
    failed = expired = 0
    async with database.session() as session:
        found = await session.execute(
            select(Export)
            .where(
                or_(
                    and_(
                        Export.status == ExportStatus.PENDING,
                        Export.status_changed_at < now - exports.PENDING_GRACE,
                    ),
                    and_(
                        Export.status == ExportStatus.PROCESSING,
                        Export.status_changed_at < now - exports.PROCESSING_LEASE,
                    ),
                    and_(Export.status == ExportStatus.READY, Export.expires_at <= now),
                )
            )
            .order_by(Export.status_changed_at)
            .limit(EXPORT_SWEEP_BATCH)
            .with_for_update(skip_locked=True)
        )
        for export in found.scalars():
            if export.status is ExportStatus.READY:
                export.status = ExportStatus.EXPIRED
                export.status_changed_at = now
                expired += 1
                if export.storage_key is not None:
                    removable.append(export.storage_key)
            elif export.attempts >= exports.MAX_ATTEMPTS:
                export.status = ExportStatus.FAILED
                export.status_changed_at = now
                export.error_reason = exports.ExportErrorReason.RENDER_FAILED.value
                failed += 1
                logger.warning(
                    "Export failed: its render began the most times it may and never finished",
                    extra={"export_id": str(export.id), "attempts": export.attempts},
                )
            else:
                export.status = ExportStatus.PENDING
                export.status_changed_at = now
                redispatch.append(export.id)

    dispatched = 0
    for identifier in redispatch:
        try:
            await enqueue(str(identifier))
            dispatched += 1
        except BROKER_UNAVAILABLE:
            logger.warning(
                "Export render could not be redispatched; it stays pending",
                exc_info=True,
                extra={"export_id": str(identifier)},
            )
    for key in removable:
        try:
            await storage.delete(key)
        except Exception:
            logger.warning("An expired export's object could not be deleted", exc_info=True)
    return ExportRecovery(redispatched=dispatched, failed=failed, expired=expired)


async def sweep_exports(ctx: dict[str, Any]) -> int:
    """The scheduled pass of `recover_exports`. Returns how many rows it handled."""
    jobs = _jobs(ctx)
    now = datetime.now(UTC)
    async with jobs.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            SWEEP_EXPORTS, now + EXPORT_SWEEP_INTERVAL, reference=SWEEP_EXPORTS
        )
    pool = ctx["redis"]

    async def enqueue(export_id: str) -> None:
        await pool.enqueue_job(render_export.__name__, export_id, _queue_name=jobs.queue_name)

    recovery = await recover_exports(jobs.database, jobs.storage, enqueue, now)
    if recovery.total:
        logger.info(
            "Exports were recovered",
            extra={
                "exports_redispatched": recovery.redispatched,
                "exports_failed": recovery.failed,
                "exports_expired": recovery.expired,
            },
        )
    return recovery.total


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
    subject_id: uuid.UUID | None,
    subject_ids: tuple[uuid.UUID, ...],
    export_format: ExportFormat,
    owner_id: uuid.UUID,
) -> tuple[bytes, str]:
    async with jobs.database.session() as session:
        await exports.check(
            session,
            owner_id=owner_id,
            subject_kind=subject_kind,
            subject_id=subject_id,
            subject_ids=subject_ids or None,
            export_format=export_format,
        )
    content_type = _CONTENT_TYPES[export_format]
    if subject_kind is ExportSubjectKind.LIBRARY_ITEMS:
        rendered = await _render_library_items(jobs, subject_ids, owner_id, export_format)
        return rendered, content_type
    if subject_id is None:  # pragma: no cover — exports.check has just refused it
        raise exports.SubjectNotFoundError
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


RETRACTION_SECONDS: Final = 60.0
"""The longest an export waits to learn which of its sources are retracted (`_sources`)."""


async def _sources(
    session: AsyncSession,
    content: DocContent,
    *,
    owner_id: uuid.UUID | None,
    document_id: uuid.UUID | None = None,
) -> dict[uuid.UUID, references.Source]:
    """The document and page each cited passage came from, for its reference line.

    With `owner_id`, only passages that student may cite: a Writer document's citations are
    the student's own claims, so a title is never looked up for a document they could not
    read. A report's citations were verified for the thread it was written in, which may be a
    group's, so those are looked up as they always were (`owner_id=None`).

    **A source that is gone is still named.** Where a cited chunk no longer exists, or its
    document has been removed from the student's Library, the citation's own snapshot supplies
    the title it had when the citation was verified (`document_citations`, §16.2), and the line
    is marked as removed. The snapshot is the student's own record, written when the citation
    was verified against what they could read, so it names nothing they could not. A citation
    with no snapshot title is left out of the map on purpose, so its line falls back to the
    quoted words plus the same mark rather than to an empty title.

    **The `deleted_at` filter is what makes reconnection automatic.** A removed document is
    excluded here, so its citations render as removed; a restored one is included again, so the
    very same citations render normally without anything being rewired (§16.1).

    **A paper known to be retracted is marked** (§32.165), whether it is still held or gone.
    """
    chunk_ids = {citation.chunk_id for citation in citations_in(content)}
    if not chunk_ids:
        return {}
    statement = (
        select(CorpusChunk.id, CorpusChunk.page, CorpusDocument.title, CorpusDocument.id)
        .join(CorpusDocument, CorpusDocument.id == CorpusChunk.document_id)
        .where(CorpusChunk.id.in_(chunk_ids), CorpusDocument.deleted_at.is_(None))
    )
    if owner_id is not None:
        statement = statement.where(
            or_(CorpusDocument.owner_user_id.is_(None), CorpusDocument.owner_user_id == owner_id)
        )
    found = await session.execute(statement)
    sources: dict[uuid.UUID, references.Source] = {}
    documents: dict[uuid.UUID, uuid.UUID] = {}
    for chunk_id, page, title, held in found.tuples():
        sources[chunk_id] = references.Source(title=title, page=page)
        documents[chunk_id] = held
    missing = chunk_ids - sources.keys()
    if missing and document_id is not None:
        snapshots = await session.execute(
            select(
                DocumentCitation.source_chunk_id,
                DocumentCitation.source_title,
                DocumentCitation.page,
                DocumentCitation.source_document_id,
            ).where(
                DocumentCitation.document_id == document_id,
                DocumentCitation.source_chunk_id.in_(missing),
            )
        )
        for source_chunk_id, source_title, page, was_in in snapshots.tuples():
            if source_chunk_id is None or not source_title:
                continue
            sources[source_chunk_id] = references.Source(
                title=source_title, page=page, removed=True
            )
            if was_in is not None:
                documents[source_chunk_id] = was_in
    # Not `retraction.known`: the file is kept and passed on, so one that could not be marked is not
    # written. The job fails, and is tried again.
    async with asyncio.timeout(RETRACTION_SECONDS):
        known = await retraction.retracted(session, set(documents.values()))
    return {
        chunk_id: replace(source, retracted=documents.get(chunk_id) in known)
        for chunk_id, source in sources.items()
    }


async def _render_doc(
    jobs: WorkspaceJobs,
    content: DocContent,
    *,
    title: str,
    owner_id: uuid.UUID,
    export_format: ExportFormat,
    writer_document_id: uuid.UUID | None = None,
) -> bytes:
    """`writer_document_id` is set for a Writer document, whose citations are the student's
    own claims and are verified before anything is drawn (`writer.verify_exportable`)."""
    async with jobs.database.session() as session:
        if writer_document_id is not None:
            try:
                await writer.verify_exportable(session, owner_id, writer_document_id, content)
            except writer.CitationVerificationError as error:
                raise exports.NotExportableError(
                    f"a citation in this document could not be verified ({error})"
                ) from error
        language = await _language(session, owner_id)
        sources = await _sources(
            session,
            content,
            owner_id=owner_id if writer_document_id is not None else None,
            document_id=writer_document_id,
        )
    rendered = await _rendered_diagrams(jobs, diagram_blocks(content))
    # Typesetting is CPU work over the whole document: in a worker thread, so the loop that
    # holds this worker's heartbeat and every other job's I/O is not stalled behind it.
    if export_format is ExportFormat.DOCX:
        return await _offload(
            render_doc_docx,
            content,
            title=title,
            language=language,
            sources=sources,
            diagrams=await _offload(_rasterised, rendered),
            formulas=await _offload(_rasterised_formulas, content),
        )
    return await _offload(
        render_doc_pdf,
        content,
        title=title,
        language=language,
        sources=sources,
        diagrams=rendered,
        formulas=await _offload(formulas.draw_all, content),
    )


def _rasterised_formulas(content: DocContent) -> formulas.Formulas:
    """Every formula's picture as PNG, for DOCX, which cannot hold SVG."""
    return {
        key: formulas.with_picture(formula, rasterise(formula.picture))
        for key, formula in formulas.draw_all(content).items()
    }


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
    deck's by slide index. Rendered through `eulen/services/diagrams.py`, the decided
    renderers: a chart as SVG in pure Python; every Mermaid diagram, and a chart with a word
    written from the right, as PNG in one browser on the deployment's diagram browser, where one
    is configured. A diagram with no picture — no browser reachable for one that needs it, or a
    specification that no longer validates — is simply absent here, and the export carries its
    labelled source instead. DOCX and PPTX, which cannot hold SVG, rasterise the charts; PDF
    embeds them as drawn.
    """
    rendered: dict[int, diagrams.RenderedDiagram] = {}
    for_browser: dict[int, diagrams.MermaidSpec | diagrams.ChartSpec] = {}
    for index, block in blocks.items():
        try:
            spec = diagrams.validate(
                block.format, block.spec, max_characters=jobs.diagram_max_characters
            )
        except diagrams.DiagramValidationError:
            continue
        if isinstance(spec, diagrams.ChartSpec) and not diagrams.written_from_the_right(spec):
            rendered[index] = await _offload(diagrams.render_chart, spec)
        else:
            for_browser[index] = spec
    if for_browser and jobs.diagrams is not None:
        drawn = await jobs.diagrams.render(list(for_browser.values()))
        for index, picture in zip(for_browser, drawn, strict=True):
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
            writer_document_id=document_id,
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
        stored = (
            await exports.stored_citations(session, found.message_id)
            if found.message_id is not None
            else ()
        )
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


async def _render_library_items(
    jobs: WorkspaceJobs,
    item_ids: tuple[uuid.UUID, ...],
    owner_id: uuid.UUID,
    export_format: ExportFormat,
) -> bytes:
    """Several Library items as one bibliography file, one entry each in the order asked for —
    each entry exactly what the item would export as on its own (`bibliography.citable_from`).
    """
    async with jobs.database.session() as session:
        items = await exports.live_library_items(session, owner_id=owner_id, item_ids=item_ids)
        record_ids = [item.source_record_id for item in items if item.source_record_id]
        found = await session.execute(
            select(ReferenceImportRecord).where(ReferenceImportRecord.id.in_(record_ids))
        )
        records = {record.id: record for record in found.scalars()}
        citables = tuple(
            bibliography.citable_from(
                item,
                records.get(item.source_record_id) if item.source_record_id else None,
            )
            for item in items
        )

    if export_format is ExportFormat.BIBTEX:
        return bibliography.bibliography_bibtex(citables).encode("utf-8")
    return bibliography.bibliography_ris(citables).encode("utf-8")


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
    "ExportRecovery",
    "WorkspaceJobs",
    "import_mendeley",
    "import_reference_file",
    "import_zotero",
    "ingest_library_item",
    "recover_exports",
    "render_export",
    "sweep_exports",
    "sweep_reference_connections",
]
