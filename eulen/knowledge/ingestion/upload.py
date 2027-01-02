"""The student-upload ingestion flow, written once (§7.6, §7.7, §16.1, §18.5, §24.3, §32.28).

**A chat attachment and a Library upload are one flow over two tables.** They admit the same
action, run the same pipeline, are charged by the same `UploadMetering`, write the same
corpus document and fail the same ways. They used to be two hand-copied modules, and the copies
drifted: the Library door skipped the accepted-type filter, carried a different size cap than
the one it documented, retained no page images and could not be retried. The only things that
genuinely differ are which table holds the row and what a student calls the file, and that is
what `UploadStore` is — everything else is here.

```
claim → download → verify → bound → clear → extract → embed → store → write → references → ready
```

**The digest and the type are both re-derived here, and that is the point of doing it here.** A
presigned upload means the API never saw the bytes; the client declared a MIME type, a size and a
digest, and §7.6 refuses to trust any of them. This is the first and only place those claims meet
the thing they describe — before any parser touches them.

**A student's bytes wait in a place of their own until then** (`staging.staged_key`). An object
under its content address is shared by everyone who uploaded the same file (§32.22), so nothing but
this flow writes one, and only from bytes it has verified: a URL that let a client write there would
let one student replace another's file, and an answer of "already stored" would tell anyone who
knows a file's digest that somebody has it — and hand it to them.

**Cleared before every billed step, and charged exactly** (§18.5, §18.6, §32.108): work the
student's cost ceiling has no room for stops there honestly — before extraction as
`insufficient_credits`, before embedding by leaving the chunks lexically rankable. **A failed
upload never leaves a student charged**, and what it had already been billed — OCR pages a hosted
service read before the one that failed — is recorded as Eulen's.

**Idempotent, and safe to run twice** (§24.3). The corpus document's id *is* the upload's id, so
a re-run is an update: the previous run's chunks are superseded rather than deleted
(`knowledge/lifecycle.py`) and the new run's are written beside them.

**The upload may not have arrived yet, and that is not a failure.** `POST` returns a presigned
URL and enqueues the job; the bytes follow over a link a student may be on. A missing object
re-schedules the job itself with a growing delay for as long as `UPLOAD_GRACE_SECONDS` — an
explicit wait, not a retry, so it neither consumes the job's attempts nor holds a worker — and
only then ends as an honest `upload_not_received`.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Annotated, Final, Protocol

from pydantic import AfterValidator, StringConstraints
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.ledger import Reservation, reservation_for
from eulen.accounts.standing import admitted
from eulen.accounts.storage import still_named
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix, sha256_digest
from eulen.knowledge import corpus, lifecycle
from eulen.knowledge import text as text_config
from eulen.knowledge.corpus import EmbedManyFn
from eulen.knowledge.external.sanitize import is_blank
from eulen.knowledge.ingestion import INGESTION_VERSION
from eulen.knowledge.ingestion import pages as page_log
from eulen.knowledge.ingestion.checkpoint import DatabaseCheckpoint
from eulen.knowledge.ingestion.grobid import GrobidClient, has_reference_section
from eulen.knowledge.ingestion.hardening import SanitisationError
from eulen.knowledge.ingestion.metering import UploadMetering
from eulen.knowledge.ingestion.parsers import DocumentParseError, PageImage
from eulen.knowledge.ingestion.pipeline import (
    BillingBound,
    Extraction,
    ExtractionInterruptedError,
    Pipeline,
    RouteUnavailableError,
)
from eulen.knowledge.ingestion.registry import TITLE_CHARACTERS, IngestionRoute
from eulen.knowledge.ingestion.sniff import UnrecognisedUploadError
from eulen.knowledge.ingestion.staging import staged_key
from eulen.knowledge.models import (
    CorpusDocument,
    CorpusDocumentReferences,
    CorpusPageImage,
    DocumentKind,
)
from eulen.knowledge.uploaded_papers import OPENING_PAGES, stated_dois

logger = logging.getLogger(__name__)

UPLOAD_WAIT_SCHEDULE: Final[tuple[float, ...]] = (2.0, 4.0, 8.0, 16.0, 32.0)
"""The first delays between looks for an upload that has not landed; every later one is
`UPLOAD_WAIT_CEILING_SECONDS`."""

UPLOAD_WAIT_CEILING_SECONDS: Final = 60.0

UPLOAD_GRACE_SECONDS: Final = 1800.0
"""How long after being enqueued a job keeps looking for its object.

Half an hour: a 25 MB file on a 100 kbit/s link takes about half an hour to send, which is as
slow as a student on the busiest process's slowest link is plausibly asked to be (§4.3). It is
deliberately well inside `metering_concurrency_lease_seconds`, the bound on how long an action
may stay open — the wait plus the job's own time limit must fit in it, or the stranded-action
sweep would release a job that is still working."""

GROBID_MAXIMUM_PAGES: Final = 300
"""The longest document the reference lane is offered.

Grobid is for the scholarly article; a PDF past this is a book, a thesis or a course reader,
which §32.13 scopes it away from and which would occupy a JVM service for minutes."""

CANCELLED_READ_SECONDS: Final = 10.0
"""How long a stopped job waits for the pages already being read to come back: a hosted page
takes five to nine seconds, and one waited for is kept and on the ledger rather than bought
again."""


async def awaited_upload(
    storage: ObjectStorage, subject_id: uuid.UUID, *, mime: str, size: int
) -> str | None:
    """The URL a student sends an unread file to, or `None` once their copy of it has arrived —
    or where no bucket is configured, and the ingestion will report that nothing came.

    Decided on their own copy alone, never on whether anyone else has sent the same file."""
    if not storage.is_configured() or await storage.exists(staged_key(subject_id)):
        return None
    return await storage.presigned_write_url(
        staged_key(subject_id), content_type=mime, content_length=size
    )


def _legible(filename: str) -> str:
    if is_blank(filename):
        raise ValueError("A file name needs at least one visible character.")
    return filename.strip()


FileName = Annotated[str, StringConstraints(min_length=1, max_length=255), AfterValidator(_legible)]
"""What a student calls a file they upload, as sent but for the space around it."""


def upload_wait_delay(waited: int) -> float | None:
    """How long to wait before look number `waited + 1` for an upload, or `None` when the grace
    period is spent. Pure, so the schedule is a number someone can read rather than a loop."""
    elapsed = 0.0
    for attempt in range(waited + 1):
        step = (
            UPLOAD_WAIT_SCHEDULE[attempt]
            if attempt < len(UPLOAD_WAIT_SCHEDULE)
            else UPLOAD_WAIT_CEILING_SECONDS
        )
        if attempt == waited:
            return step if elapsed + step <= UPLOAD_GRACE_SECONDS else None
        elapsed += step
    return None  # pragma: no cover - the loop returns on its last iteration


class ObjectNotUploadedError(RuntimeError):
    """The presigned upload has not landed yet.

    Raised rather than recorded, so the job schedules another look instead of writing a
    `failed` row a success two seconds later would have to overwrite.
    """

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(f"No object is stored at {key}; the upload has not arrived.")


class IngestErrorReason:
    """The stable codes `error_reason` carries on an attachment and on a Library item (§26.3).

    Codes rather than prose, so the copy a student reads stays authored and bilingual (§22.1),
    and because a library's exception text is exactly where a credential leaks into durable
    storage (§21.1).
    """

    DIGEST_MISMATCH: Final = "digest_mismatch"
    """The bytes that arrived are not the ones the client said it was uploading (§7.6)."""

    TYPE_REJECTED: Final = "type_rejected"
    """Magic-byte re-validation refused the file. One code for "no accepted type" and "not
    the declared type", so a prober learns nothing from which they got (§21.2)."""

    NOT_SANITISABLE: Final = "not_sanitisable"
    """The file's active content could not be removed, or its container is built to hurt its
    reader, so no parser was given it (§7.6)."""

    PARSE_FAILED: Final = "parse_failed"
    """An engine was given the bytes and could not read them."""

    ROUTE_UNAVAILABLE: Final = "route_unavailable"
    """No engine here serves this file's route (§32.44). Reachable only by a client that
    ignored `GET /v1/capabilities/attachments`."""

    NO_CONTENT: Final = "no_content"
    """The file parsed and held nothing quotable — a blank scan, an empty spreadsheet. A real
    document with nothing in it, which is a different fact from a parse that failed."""

    UPLOAD_NOT_RECEIVED: Final = "upload_not_received"
    """The presigned upload never arrived within `UPLOAD_GRACE_SECONDS`."""

    NOT_DISPATCHED: Final = "not_dispatched"
    """The ingestion could not be handed to a worker at all, so nothing would ever have run
    it. Recorded, with the action released, rather than left `pending` and counted as running."""

    INSUFFICIENT_CREDITS: Final = "insufficient_credits"
    """The file would cost more to read than is left under the student's cost ceiling
    (§32.108). Refused before anything was billed, and charged nothing; a smaller file, or
    waiting for the ceiling to lift, is the remedy."""

    INTERRUPTED: Final = "interrupted"
    """The ingestion stopped before it finished — its worker died, its time ran out, or its
    action was closed — and nothing will resume it. The upload is intact: uploading it again starts
    a fresh ingestion."""


@dataclass(frozen=True, slots=True)
class UploadSubject:
    """One upload, as the flow needs it: who owns it, what to call it, and what was declared."""

    id: uuid.UUID
    owner_user_id: uuid.UUID
    title: str
    mime: str
    bytes: int
    sha256: str
    action: uuid.UUID | None
    """The reservation of the run that claimed it, or `None` for a run without one. Never left out:
    a failure that does not name its run is not recorded on a row read for another."""

    stored_key: str | None = None
    """Where the file is kept, for one verified before and read again. Any other is the student's
    staged copy (`staged_key`)."""


@dataclass(frozen=True, slots=True)
class Standing:
    """How an upload stands at the moment its text is written."""

    title: str | None = None
    """What its file is called by now, or `None` for one that keeps the name it was claimed by."""

    removed_at: datetime | None = None
    """When its owner took it out of their Library, so its text is written out of reach too."""


@dataclass(frozen=True, slots=True)
class UploadOutcome:
    """What one run of the flow came to."""

    ready: bool
    chunks: int = 0
    engine: str = ""
    page_count: int | None = None
    error_reason: str | None = None
    ocr_pages: int = 0
    """Pages an OCR engine read. Zero for every born-digital document, which is the
    instrument §10.3.2's verification asks for rather than an inspection of the code."""

    @property
    def read(self) -> bool:
        """Whether an engine read the file, which is what its student is charged for. A picture
        shown without its text (`Pipeline.unread_picture`) is ready and names no engine."""
        return self.ready and bool(self.engine)


class UploadStore(Protocol):
    """The one thing the two doors differ in: which row holds an upload's state."""

    async def claim(
        self, subject_id: uuid.UUID, action: uuid.UUID | None
    ) -> UploadSubject | UploadOutcome | None:
        """Mark the upload `processing` and return it; return its outcome if it is already
        `ready` (a retried job is a no-op), unless it is a picture shown without its text that is
        being read again for `action`, the run's reservation, and stays `ready` meanwhile; return
        one that is not `ready` and names no reason if it was sent again since, and so is read for
        another action (`staging.read_for`); return `None` if there is no such upload."""
        ...

    async def owner_of(self, subject_id: uuid.UUID) -> uuid.UUID | None:
        """Whose upload this is, for resolving who pays."""
        ...

    async def standing(self, session: AsyncSession, subject_id: uuid.UUID) -> Standing | None:
        """How the upload stands, held so until `session` ends — or `None` once it was erased.

        Reading a file takes minutes, and its owner may remove it, or an operator erase it,
        meanwhile. What is written afterwards must not bring it back."""
        ...

    async def mark_ready(
        self, subject_id: uuid.UUID, extraction: Extraction, action: uuid.UUID | None
    ) -> bool:
        """Record what the upload came to, and say whether it is `ready`, by this run or already.
        A picture no engine read (`Pipeline.unread_picture`) never takes the place of one that was,
        nor ends a reading for another `action`: sent again since, the upload is not ready and its
        staged copy is that reading's. Nor is one that was erased."""
        ...

    async def mark_failed(
        self, subject_id: uuid.UUID, reason: str, action: uuid.UUID | None
    ) -> bool | None:
        """Record a terminal failure. `False` where the upload had become `ready` meanwhile: a late
        failure never undoes a success, and ends only a second reading that was for `action`.
        `None` where there is nothing of `action`'s to fail: the upload was erased, has failed
        already and keeps its reason, or was sent again since and is read for another."""
        ...


class _Pages:
    """The pages a reading renders, each kept under §4.3's `page/` prefix before it is read.

    Only pages OCR renders: the render is paid for either way, and keeping it costs one upload. A
    born-digital file renders nothing and stores nothing, because the student's own file is what a
    highlight is drawn over. Where each went is recorded (`corpus_page_images`), because a content
    address says nothing about which page it is.

    `keep` runs on the thread that reads, and raises nothing (`KeepPage`): the first page the
    bucket refuses is the last one offered to it, and `failure` is raised once what the reading
    was billed is on the ledger.
    """

    def __init__(self, storage: ObjectStorage) -> None:
        self._storage = storage
        self.stored: list[tuple[int, str, int, int]] = []
        self.failure: Exception | None = None

    def keep(self, page: PageImage) -> None:
        if self.failure is not None:
            return
        try:
            key = self._storage.put_here(
                StoragePrefix.PAGE_IMAGE, page.content, content_type="image/png"
            )
        except Exception as error:
            self.failure = error
        else:
            self.stored.append((page.number, key, page.width, page.height))


def failure_reason(error: Exception) -> str:
    """The stable code for a failure the pipeline reports."""
    if isinstance(error, UnrecognisedUploadError):
        return IngestErrorReason.TYPE_REJECTED
    if isinstance(error, SanitisationError):
        return IngestErrorReason.NOT_SANITISABLE
    if isinstance(error, RouteUnavailableError):
        return IngestErrorReason.ROUTE_UNAVAILABLE
    return IngestErrorReason.PARSE_FAILED


@dataclass(frozen=True, slots=True)
class UploadIngestor:
    """Everything the flow needs, assembled once per worker process."""

    database: Database
    storage: ObjectStorage
    pipeline: Pipeline
    grobid: GrobidClient
    metering: UploadMetering
    store: UploadStore
    english_configuration: str
    arabic_configuration: str
    embedding_model: str | None = None
    embed: EmbedManyFn | None = None
    """How a batch of chunk texts becomes vectors, or `None` where no model is configured.

    `None` is a real state (§32.44): §10.5's lexical arm still ranks the chunks, which is the
    degradation §11.6 asks for rather than a document that failed to ingest."""

    shows_images: bool = False
    """Whether the model is shown an image that comes through this door as its pixels (§7.7), so
    that a diagram with no word in it is content rather than an empty file, and a picture whose text
    could not be read is ready without it."""

    async def run(
        self,
        subject_id: uuid.UUID,
        *,
        fallback_language: str | None = None,
        subscription: Subscription | None = None,
        reservation: Reservation | None = None,
    ) -> UploadOutcome:
        """Ingest one upload, end to end.

        `reservation` is the upload's action, which each billed step is charged to; without
        one — a test driving the flow alone — nothing is cleared or recorded.

        `fallback_language` is the owner's interface language and is used for **one** thing: the
        label of a document whose own text says nothing about its language (a spreadsheet of
        figures), because the lexical index needs some configuration. It is never a claim about
        the document, and never reaches the branch, the gates, an OCR engine or a transcriber.
        """
        claimed = await self.store.claim(
            subject_id, None if reservation is None else reservation.id
        )
        if claimed is None:
            logger.warning(
                "Ingestion asked for an upload that does not exist",
                extra={"upload_id": str(subject_id)},
            )
            return UploadOutcome(ready=False)
        if isinstance(claimed, UploadOutcome):
            return claimed
        subject = claimed
        stages: dict[str, float] = {}
        started = time.monotonic()

        staged = staged_key(subject.id)
        if subject.stored_key is None and not await self.storage.exists(staged):
            raise ObjectNotUploadedError(staged)
        data = await self.storage.get(subject.stored_key or staged)
        stages["download"] = time.monotonic() - started

        if len(data) != subject.bytes or sha256_digest(data) != subject.sha256:
            # Left in place it would answer the next upload of the real file as already sent.
            await self.storage.delete(staged)
            return await self._fail(subject, IngestErrorReason.DIGEST_MISMATCH)

        cancel = threading.Event()
        try:
            bound = await asyncio.to_thread(
                self.pipeline.billing_bound, data, declared_mime=subject.mime, cancel=cancel
            )
        except asyncio.CancelledError:
            cancel.set()
            raise
        except (UnrecognisedUploadError, SanitisationError, DocumentParseError) as failure:
            return await self._refuse(subject, failure)
        # Its text is an addition: the model is shown the picture whether or not it can be read.
        picture = self.shows_images and subject.mime.startswith("image/")
        unread: str | None = None
        extraction: Extraction | None = None
        pages: Sequence[tuple[int, str, int, int]] = ()
        if await self.metering.paused(reservation, bound):
            if not picture:
                return await self._fail(subject, IngestErrorReason.ROUTE_UNAVAILABLE)
            unread = "the OCR account is at its daily spend ceiling"
        elif not await self.metering.fits(
            subscription, reservation, await self.metering.still_to_buy(reservation, bound)
        ):
            if not picture:
                return await self._fail(subject, IngestErrorReason.INSUFFICIENT_CREDITS)
            unread = "the student's cost ceiling has no room for it"

        stage = time.monotonic()
        if unread is None:
            reading = asyncio.create_task(self._read(subject, data, bound, reservation, cancel))
            try:
                extraction, pages = await asyncio.shield(reading)
            except asyncio.CancelledError:
                # The thread cannot be interrupted from outside: it keeps reading pages — and a
                # hosted engine keeps billing for them — until it looks at this. Those already
                # being read are waited for, so that they are kept and their cost is recorded.
                cancel.set()
                reading.add_done_callback(_ended)
                await asyncio.wait((reading,), timeout=CANCELLED_READ_SECONDS)
                raise
            except ExtractionInterruptedError:
                raise  # The next attempt reads on from the pages this one kept.
            except (
                UnrecognisedUploadError,
                SanitisationError,
                RouteUnavailableError,
            ) as refusal:
                return await self._refuse(subject, refusal)
            except DocumentParseError as failure:
                if not picture:
                    return await self._refuse(subject, failure)
                unread = failure.reason
        if extraction is None:
            try:
                extraction = await asyncio.to_thread(
                    self.pipeline.unread_picture, data, declared_mime=subject.mime
                )
            except (UnrecognisedUploadError, DocumentParseError) as failure:
                return await self._refuse(subject, failure)
            logger.warning(
                "A picture is shown without its text, which could not be read",
                extra={"upload_id": str(subject.id), "ingestion_failure": unread},
            )
        stages["extract"] = time.monotonic() - stage

        shown = self.shows_images and extraction.entry.route is IngestionRoute.IMAGE
        if not extraction.chunks and not shown:
            return await self._fail(subject, IngestErrorReason.NO_CONTENT)

        stage = time.monotonic()
        # Embedded and stored before the write, which is a transaction: none is ever held open
        # across a call to a provider or to the bucket.
        vectors = await self._embed(extraction, subscription, reservation)
        key = await self.storage.put(
            StoragePrefix.ATTACHMENT, data, content_type=extraction.entry.mime
        )
        stages["store"] = time.monotonic() - stage

        stage = time.monotonic()
        written = await self._write(
            subject,
            extraction=extraction,
            vectors=vectors,
            pages=pages,
            fallback_language=fallback_language,
        )
        if written is None:
            await self._discard(subject, key)
            return UploadOutcome(ready=False)
        extraction = written
        stages["write"] = time.monotonic() - stage
        await self._extract_references(subject, extraction)
        if not await self.store.mark_ready(subject.id, extraction, subject.action):
            return UploadOutcome(ready=False)

        logger.info(
            "Upload ingested",
            extra={
                "upload_id": str(subject.id),
                "ingestion_engine": extraction.document.engine,
                "ingestion_chunks": len(extraction.chunks),
                "ingestion_ocr_pages": len(extraction.ocr_pages),
                "ingestion_ocr_billed": extraction.ocr_billed,
                "ingestion_language": extraction.language,
                "ingestion_seconds": round(time.monotonic() - started, 2),
                **{f"ingestion_{name}_seconds": round(value, 2) for name, value in stages.items()},
            },
        )
        return UploadOutcome(
            ready=True,
            chunks=len(extraction.chunks),
            engine=extraction.document.engine,
            page_count=extraction.document.page_count,
            ocr_pages=extraction.ocr_billed,
        )

    async def abandon(
        self, subject_id: uuid.UUID, reason: str, action: uuid.UUID | None
    ) -> UploadOutcome:
        """The terminal state for an upload whose work never ran — one that never arrived after
        every look, or could not be dispatched at all (§24.3's durable failure record, never a
        row left `processing`). A row that is `ready` or `failed` already is left as it is, and so
        is one that is no longer this action's, whose reading came to nothing."""
        wrote = await self.store.mark_failed(subject_id, reason, action)
        if wrote is None:
            return UploadOutcome(ready=False)
        if wrote:
            return UploadOutcome(ready=False, error_reason=reason)
        async with self.database.session() as session:
            document = await session.get(CorpusDocument, subject_id)
            engine = document.parse_engine if document is not None else None
        return UploadOutcome(ready=True, engine=engine or "")

    async def _read(
        self,
        subject: UploadSubject,
        data: bytes,
        bound: BillingBound,
        reservation: Reservation | None,
        cancel: threading.Event,
    ) -> tuple[Extraction, Sequence[tuple[int, str, int, int]]]:
        """Read the file on a worker thread, and record what that was billed however it ended."""
        pages = _Pages(self.storage)
        try:
            extraction = await asyncio.to_thread(
                self.pipeline.extract,
                data,
                declared_mime=subject.mime,
                # The title is the name the file was uploaded under — an attachment's filename,
                # a Library item's first 200 characters of it — and tells a `.py` file apart.
                filename=subject.title,
                hardened=bound.hardened,
                keep_page=pages.keep,
                cancel=cancel,
                checkpoint=DatabaseCheckpoint(
                    self.database, asyncio.get_running_loop(), subject.id
                ),
            )
        except DocumentParseError as failure:
            await self.metering.record_failure(reservation, failure)
            raise
        await self.metering.record_extraction(reservation, extraction)
        if pages.failure is not None:
            raise pages.failure
        return extraction, pages.stored

    async def _refuse(self, subject: UploadSubject, failure: Exception) -> UploadOutcome:
        if isinstance(failure, DocumentParseError):
            logger.warning(
                "An upload could not be read",
                extra={
                    "upload_id": str(subject.id),
                    "ingestion_engine": failure.engine,
                    "ingestion_failure": failure.reason,
                    "ingestion_billed_units": failure.billed_units,
                },
            )
        return await self._fail(subject, failure_reason(failure))

    async def _fail(self, subject: UploadSubject, reason: str) -> UploadOutcome:
        await self.store.mark_failed(subject.id, reason, subject.action)
        logger.warning(
            "Upload ingestion failed",
            extra={"upload_id": str(subject.id), "ingestion_reason": reason},
        )
        return UploadOutcome(ready=False, error_reason=reason)

    async def _write(
        self,
        subject: UploadSubject,
        *,
        extraction: Extraction,
        vectors: Sequence[list[float]] | None,
        pages: Sequence[tuple[int, str, int, int]],
        fallback_language: str | None,
    ) -> Extraction | None:
        """Write the corpus document, its chunks, its page addresses and its vectors
        (§10.4, §32.21), and return what now stands — or write nothing and return `None`, for an
        upload that has been erased.

        **A picture no engine read never replaces one that was.** Two runs of an upload can overlap,
        and the later may be the one the service failed. Asked under the upload's row lock, which
        every run writes under, so whichever wrote first is seen.

        **`document_id` is the upload's own id**, which is what makes §10.6's per-turn scope
        resolve without a lookup table: `knowledge/library.py` treats an upload id as the
        document it was ingested into, and this is the phase that creates the mapping.

        **`licence_cleared_at` is set to now**, and that is not a weakening of §10.3.1's gate.
        The gate governs *textbooks*, whose clearance is recorded by an external legal process
        this backend cannot see; a student's own file needs no clearance from anyone, and
        leaving the column null would make a student's own upload invisible to the student who
        uploaded it. The same reasoning `external/materialise.py` records for an open-access
        abstract.
        """
        now = datetime.now(UTC)
        language = extraction.language or fallback_language or ""
        # The running heads and footers too, which no chunk has: some journals print the DOI there.
        # On a thread, as the reading was: what a page holds is its author's to choose.
        stated = await asyncio.to_thread(
            stated_dois,
            (
                "\n\n".join(block.text for block in page.blocks)
                for page in extraction.document.pages
                if extraction.entry.route is IngestionRoute.PAGED and page.number <= OPENING_PAGES
            ),
        )
        async with self.database.session() as session:
            standing = await self.store.standing(session, subject.id)
            if standing is None:
                return None
            title = (standing.title or subject.title)[:TITLE_CHARACTERS]
            existing = await session.get(CorpusDocument, subject.id)
            if not extraction.document.engine and existing is not None and existing.parse_engine:
                return replace(
                    extraction,
                    document=replace(extraction.document, engine=existing.parse_engine),
                )
            if existing is not None:
                # A re-run replaces rather than appends: appending would leave the previous
                # run's chunks retrievable beside this run's, and a citation resolving to a
                # paragraph the document no longer contains is exactly the failure §10.12
                # exists to prevent — verified, and false. Superseded rather than deleted
                # (`knowledge/lifecycle.py`), so a replaced document has one lifecycle here
                # rather than one per caller's reading of how it was reached.
                await lifecycle.supersede(session, subject.id)
                existing.title = title
                existing.language = language
                existing.born_digital = extraction.document.born_digital
                existing.parse_engine = extraction.document.engine
                existing.parse_confidence = extraction.parse_confidence
                existing.content_sha256 = subject.sha256
                existing.stated_dois = stated
                document = existing
            else:
                document = await corpus.add_document(
                    session,
                    kind=DocumentKind.USER_UPLOAD,
                    title=title,
                    language=language,
                    licence_cleared_at=now,
                    owner_user_id=subject.owner_user_id,
                    born_digital=extraction.document.born_digital,
                    parse_engine=extraction.document.engine,
                    parse_confidence=extraction.parse_confidence,
                    content_sha256=subject.sha256,
                    stated_dois=stated,
                    document_id=subject.id,
                )
            document.ingestion_version = INGESTION_VERSION
            document.deleted_at = standing.removed_at

            written = []
            for piece in extraction.chunks:
                written.append(
                    await corpus.add_chunk(
                        session,
                        document,
                        body=piece.text,
                        order_index=piece.order_index,
                        page=piece.page,
                        bbox=piece.bbox.as_json() if piece.bbox is not None else None,
                        quality_flags=piece.flag_values,
                        english_configuration=self.english_configuration,
                        arabic_configuration=self.arabic_configuration,
                        # Lexed under its own text's language: a bilingual document's English
                        # paragraph is not stemmed as Arabic because its title page was.
                        language=text_config.dominant_language(piece.text) or language,
                        carried=piece.carried,
                        starts_at_seconds=piece.starts_at_seconds,
                    )
                )

            await page_log.replace(session, document.id, extraction.pages)
            await session.execute(
                delete(CorpusPageImage).where(CorpusPageImage.document_id == document.id)
            )
            for number, key, width, height in pages:
                session.add(
                    CorpusPageImage(
                        document_id=document.id,
                        page=number,
                        storage_key=key,
                        width=width,
                        height=height,
                    )
                )
            if self.embedding_model is not None and vectors is not None:
                for chunk, vector in zip(written, vectors, strict=True):
                    await corpus.add_embedding(
                        session, chunk, model=self.embedding_model, embedding=vector
                    )
        return extraction

    async def _discard(self, subject: UploadSubject, key: str) -> None:
        """Leave nothing of an upload that was erased while it was being read: neither the pages
        kept as they were recognised, nor the file, unless another row names it. Its page renders
        were written just now, so they are the sweep's (`lifecycle.wanted_until`)."""
        async with self.database.session() as session:
            await lifecycle.purge(session, subject.id)
            shared = await still_named(session, key)
        if not shared:
            await self.storage.delete(key)

    async def _embed(
        self,
        extraction: Extraction,
        subscription: Subscription | None,
        reservation: Reservation | None,
    ) -> Sequence[list[float]] | None:
        """A vector for each chunk (§10.4), charged to the student (§18.9), or `None`.

        The student's own upload, so the student's cost. A cost ceiling the embedding does
        not fit under, or a provider that fails, leaves the chunks lexically rankable —
        §11.6's degradation applied to §10.5's two arms rather than an ingestion that failed.
        """
        if self.embed is None or self.embedding_model is None or not extraction.chunks:
            return None
        if not await self.metering.embeds(
            subscription, reservation, extraction, self.embedding_model
        ):
            logger.info("This upload's embedding may not be bought now; indexed lexically only")
            return None
        embedded = await self.embed(tuple(chunk.text for chunk in extraction.chunks))
        await self.metering.record_calls(reservation, embedded.calls)
        return embedded.vectors

    async def _extract_references(self, subject: UploadSubject, extraction: Extraction) -> None:
        """Grobid's reference lane, for a scholarly PDF (§16.4, §32.13), and keep what it read.

        **Never for a textbook**, which §32.13 scopes it away from: the book-library pipeline
        contains no call to Grobid at all, so that scope is structural. Here it is further
        narrowed to what a scholarly article looks like — a PDF of a plausible length that has a
        reference section — because lecture slides and scanned notes are PDFs too, and sending
        them to a JVM service would be a cost with no bibliography to show for it.

        It is handed the **sanitised** bytes the parsers were (`Extraction.source`), not the
        upload, and a failure is logged rather than raised: a bibliography nobody could extract
        is an export affordance that is absent, not an upload that failed.
        """
        page_count = extraction.document.page_count or 0
        if (
            extraction.entry.route is not IngestionRoute.PAGED
            or not self.grobid.available()
            or page_count > GROBID_MAXIMUM_PAGES
            or not has_reference_section(extraction.chunks)
        ):
            return
        references = await self.grobid.references(extraction.source)
        if not references:
            return
        async with self.database.session() as session:
            row = await session.get(CorpusDocumentReferences, subject.id)
            entries = [asdict(reference) for reference in references]
            if row is None:
                session.add(CorpusDocumentReferences(document_id=subject.id, entries=entries))
            else:
                row.entries = entries
        logger.info(
            "References extracted from an uploaded document",
            extra={"upload_id": str(subject.id), "grobid_reference_count": len(references)},
        )


def _ended(reading: asyncio.Task[object]) -> None:
    """How a stopped read ended, which nothing is left to raise to."""
    if not reading.cancelled() and (error := reading.exception()) is not None:
        logger.info("A stopped read ended", extra={"ingestion_error": type(error).__name__})


# ---------------------------------------------------------------------------- the job ---


Requeue = Callable[[int, float], Awaitable[None]]
"""Schedules another run of the same job: `(waited, delay_seconds)`."""


@dataclass(frozen=True, slots=True)
class UploadJob:
    """The queue-facing half of the flow: the action, the wait for an upload, and the ending.

    **The reservation is settled here, not by the request.** `POST` admits the upload where the
    student is present and a refusal can name its binding window (§18.8); the work happens in
    the job, which clears each billed step and closes the action — charged exactly
    what was billed on success, nothing on failure (§18.5, §18.6, §29.2).
    """

    ingestor: UploadIngestor
    database: Database

    async def run(
        self,
        subject_id: uuid.UUID,
        reservation_id: uuid.UUID,
        *,
        language: str | None,
        waited: int,
        final_attempt: bool,
        requeue: Requeue,
    ) -> str:
        """Run once; return the state the job ended in (`ready`, `failed` or `waiting`).

        A **defect** (an unexpected exception) re-raises so the worker retries with the action
        still open — releasing it first would make the retry run under none, which is a run
        nobody pays for. Only the final attempt releases it and records `interrupted`. A
        **cancellation** (a deploy, a time limit) leaves both alone: a deploy's job is re-queued
        and resumes under the same action, and one that timed out is closed by the stalled-row
        sweep and the stranded-action sweep, which both exist for exactly that.
        """
        payer = await self._payer(subject_id, reservation_id)
        if payer is None:
            # The action is closed or was never opened. Running on would ingest a file for
            # nobody to pay for, so it does not: it ends the upload honestly, unless the upload
            # is already done (a redelivered job) or was sent again.
            outcome = await self.ingestor.abandon(
                subject_id, IngestErrorReason.INTERRUPTED, reservation_id
            )
            logger.info(
                "No open reservation for this ingestion",
                extra={"upload_id": str(subject_id), "ingestion_settled": outcome.ready},
            )
            return "ready" if outcome.ready else "failed"

        subscription, reservation = payer
        async with self.database.session() as session:
            may_use = await admitted(session, subscription.user_id)
        if not may_use:
            # Not started, so not read: nothing works for an account an operator has shut out
            # (§5.8) or its owner has deleted. One already read is charged for as it would be.
            outcome = await self.ingestor.abandon(
                subject_id, IngestErrorReason.INTERRUPTED, reservation_id
            )
            await self._close(subscription, reservation, succeeded=outcome.read)
            return "ready" if outcome.ready else "failed"
        try:
            outcome = await self.ingestor.run(
                subject_id,
                fallback_language=language,
                subscription=subscription,
                reservation=reservation,
            )
        except ObjectNotUploadedError:
            delay = upload_wait_delay(waited)
            if delay is not None:
                await requeue(waited + 1, delay)
                return "waiting"
            await self.ingestor.abandon(
                subject_id, IngestErrorReason.UPLOAD_NOT_RECEIVED, reservation_id
            )
            await self._close(subscription, reservation, succeeded=False)
            logger.warning(
                "Ingestion abandoned: the upload never arrived",
                extra={"upload_id": str(subject_id)},
            )
            return "failed"
        except Exception:
            if final_attempt:
                await self.ingestor.abandon(
                    subject_id, IngestErrorReason.INTERRUPTED, reservation_id
                )
                await self._close(subscription, reservation, succeeded=False)
            raise

        await self._close(subscription, reservation, succeeded=outcome.read)
        if not outcome.ready:
            # The student's copy stays for as long as the bucket keeps it, so sending the same
            # file again after a failure needs no second transfer.
            return "failed"
        await self.ingestor.storage.delete(staged_key(subject_id))
        return "ready"

    async def _payer(
        self, subject_id: uuid.UUID, reservation_id: uuid.UUID
    ) -> tuple[Subscription, Reservation] | None:
        """The upload's open action and its payer, or `None` where there is none to charge."""
        owner = await self.ingestor.store.owner_of(subject_id)
        if owner is None:
            return None
        async with self.database.session() as session:
            reservation = await reservation_for(session, reservation_id)
            if reservation is None:
                return None
            return await resolve_subscription(session, owner), reservation

    async def _close(
        self, subscription: Subscription, reservation: Reservation, *, succeeded: bool
    ) -> None:
        """Charge or release the action — idempotent through the ledger, so a retried failure
        handler cannot close it twice."""
        await self.ingestor.metering.close(subscription, reservation, succeeded=succeeded)


# `Extraction`, `GrobidClient` and `Pipeline` are this door's own vocabulary: `UploadIngestor`'s
# fields and `UploadStore.mark_ready` name them, so the two stores that fill those fields take
# them from here rather than reaching the pipeline and GROBID modules behind the door.
__all__ = [
    "GROBID_MAXIMUM_PAGES",
    "UPLOAD_GRACE_SECONDS",
    "Extraction",
    "FileName",
    "GrobidClient",
    "IngestErrorReason",
    "ObjectNotUploadedError",
    "Pipeline",
    "Requeue",
    "Standing",
    "UploadIngestor",
    "UploadJob",
    "UploadOutcome",
    "UploadStore",
    "UploadSubject",
    "awaited_upload",
    "failure_reason",
    "upload_wait_delay",
]
