"""The OCR checkpoint: a scanned book resumes where it stopped, and no page is bought twice
(§10.3.4, §18.9 Group C, §24.3).

**Why this exists.** The adopted engine bills per page analysed, whether or not the document
later survives. The first build kept nothing between attempts: a three-hundred-page scan that
failed on page 290 — a dropped connection, a deploy, a worker killed at its time limit — was read
again from page 1 on the retry, and every page already read was paid for a second time. §24.3
assumes at-least-once execution of every job, so "the retry re-buys the book" was not an edge
case but the expected cost of the first failure.

**What is persisted, and when.** Two writes per page, both before anything else can lose them:

1. *Submitted* — the vendor's operation id, the moment the analysis is accepted. A worker that
   dies while the vendor finishes the page leaves an analysis the vendor holds for a day
   (Microsoft Learn, *Document Intelligence analyze response*: the result is retrieved from the
   `Operation-Location` URL and kept for 24 hours). The next run collects it instead of buying
   the page again. Recovery is a hint, never a promise: a lookup that finds nothing falls back to
   reading the page, which is the behaviour without a checkpoint.
2. *Completed* — the page as the engine's mapping produced it, the moment it was mapped. This is
   the durable half: it survives the vendor's retention window and does not depend on the vendor
   at all.

**Idempotent, versioned, and safe under retries and concurrency.**

* The key is the digest of the exact PNG the engine was shown (`page_key`), scoped to one
  document. The same pixels in the same document are the same row, so a retry of any shape — a
  re-delivered job, a second attempt, a re-read after a pipeline-version bump — asks the same
  question and gets the same answer. Two identical pages of one book are read once.
* The `fingerprint` names the engine, model, API version and the version of the code that maps
  its answer to a page (`checkpoint_fingerprint`). A row written under another fingerprint is
  never reused — a model or mapping change cannot serve yesterday's reading — and is pruned
  when the document finishes.
* Writes are `INSERT .. ON CONFLICT DO UPDATE` keyed on the primary key, so concurrent writers
  converge on one row and a completed row is never downgraded to a submitted one. Two workers
  *can* both read the same page if two ingestions of one document genuinely overlap; the job
  claim (`UploadStore.claim`) and the batch's single process serialise that in practice, and the
  cost of the exception is one page, once.
* A checkpoint is **best effort by construction**: a failed read is a miss and a failed write is
  logged and ignored. Losing a row costs a page's price; failing a document because the ledger
  of its pages could not be written would cost the document.

**Scope and deletion.** Rows belong to the document being ingested (`scope_id`) and go with it
(`lifecycle.purge`). It is a checkpoint, never a shared cache: another student uploading the same
scan does not find this student's rows, which keeps deletion one `DELETE` and leaks nothing across
accounts. A scope that never produced a document — an upload abandoned after a failure — is swept
after `ORPHAN_DAYS`.

**What cannot be recovered, with the reason.** A page whose analysis was *submitted* in the
instant before the process died, with the id not yet written, is the one residual: the vendor
accepted it and nothing on our side knows its id. That window is one database write wide per
in-flight page (at most `INGESTION_OCR_CONCURRENCY` pages), and the vendor offers no way to list
or look up an analysis by anything but the id it returned.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Collection, Coroutine, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol, TypeVar, runtime_checkable
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from eulen.data.engine import Database
from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion.parsers import (
    BlockKind,
    PageImage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.models import OcrPageResult

logger = logging.getLogger(__name__)

T = TypeVar("T")

RESULT_SCHEMA: Final = 1
"""The shape of a stored `result`. A row of another schema is a miss, never an error."""

RESUME_WINDOW: Final = timedelta(hours=20)
"""How long after submission a recorded operation id is still worth asking the vendor about.

The vendor keeps an analysis for 24 hours; four hours of margin covers clock skew and the
time a retry spends queued, and an id past this is not asked about at all."""

ORPHAN_DAYS: Final = 14
"""How long a scope with no document keeps its rows. An abandoned failed upload is retried
within the hour or not at all; a fortnight outlasts every retry path and the sweep that
follows it, and keeps a student's page text from outliving their interest in it."""

DATABASE_TIMEOUT_SECONDS: Final = 30.0
"""How long a worker thread waits for the event loop to run one checkpoint statement."""


def page_key(image: PageImage) -> str:
    """The digest of the exact bytes an engine is shown: the identity of a page of work."""
    return hashlib.sha256(image.content).hexdigest()


@dataclass(frozen=True, slots=True)
class PageOutcome:
    """One recognised page, independent of the number it sat at in any document."""

    page: ParsedPage
    warnings: tuple[str, ...] = ()

    def at(self, number: int) -> PageOutcome:
        """The same reading, placed at page `number` — for a page that is identical to one
        already read, or recovered from a run that numbered it differently."""
        blocks = tuple(
            replace(block, page=number if block.page is not None else None)
            for block in self.page.blocks
        )
        return PageOutcome(replace(self.page, number=number, blocks=blocks), self.warnings)


def encode(outcome: PageOutcome) -> dict[str, Any]:
    """A reading as the JSON a checkpoint row holds."""
    page = outcome.page
    return {
        "v": RESULT_SCHEMA,
        "confidence": page.confidence,
        "replacement_ratio": page.replacement_ratio,
        "warnings": list(outcome.warnings),
        "blocks": [
            {
                "text": block.text,
                "kind": block.kind.value,
                "bbox": block.bbox.as_json() if block.bbox is not None else None,
                "confidence": block.confidence,
            }
            for block in page.blocks
        ],
    }


def decode(payload: dict[str, Any], number: int) -> PageOutcome | None:
    """A stored reading placed at page `number`, or `None` where it is not one this code can
    read — an older schema, a damaged row. A miss costs a page's price; a guess would put
    text in a book that nothing read."""
    try:
        if payload.get("v") != RESULT_SCHEMA:
            return None
        blocks = []
        for stored in payload["blocks"]:
            bbox = Rect.from_json(stored["bbox"]) if stored["bbox"] is not None else None
            blocks.append(
                ParsedBlock(
                    text=stored["text"],
                    kind=BlockKind(stored["kind"]),
                    page=number if bbox is not None else None,
                    bbox=bbox,
                    confidence=stored["confidence"],
                )
            )
        page = ParsedPage(
            number=number,
            blocks=tuple(blocks),
            confidence=payload["confidence"],
            replacement_ratio=payload["replacement_ratio"],
        )
        return PageOutcome(page, tuple(str(warning) for warning in payload["warnings"]))
    except (KeyError, TypeError, ValueError):
        logger.warning("A stored OCR page could not be read and will be read again")
        return None


@dataclass(frozen=True, slots=True)
class Saved:
    """What a checkpoint holds for one page."""

    outcome: PageOutcome | None = None
    """The finished reading, when there is one."""

    operation_id: str | None = None
    """The vendor's id for an analysis submitted and not yet collected."""

    submitted_at: datetime | None = None


class RecognitionHooks(Protocol):
    """What a resumable engine is given for one `recognise` call.

    Called from the engine's worker threads, once per page, so an implementation must be safe
    to call concurrently. None of them may raise: a checkpoint that failed is a page that will
    be read again, not a document that failed.
    """

    def resume(self, image: PageImage) -> str | None:
        """The operation id of an earlier, uncollected analysis of this page, if any."""
        ...

    def submitted(self, image: PageImage, operation_id: str) -> None:
        """The vendor accepted the page and named the analysis."""
        ...

    def completed(self, image: PageImage, outcome: PageOutcome) -> None:
        """The page has been read and mapped."""
        ...


@runtime_checkable
class ResumableEngine(Protocol):
    """An OCR engine that bills per page, reads pages as a stream, and can be told what it has
    already done.

    Declared by the adopted engine alone. The engines that run on hardware Eulen already pays for
    cost nothing to re-read, so a checkpoint for them would be a write per page in exchange for no
    saving, and they read one page after another, so they have no pool for a stream to keep full.
    `deepseek_ocr.py` bills per page as well and is a candidate: a scan it fails on is read again
    from its first page.
    """

    @property
    def name(self) -> str: ...

    @property
    def checkpoint_fingerprint(self) -> str:
        """Names every input that decides what a reading is: engine, model, API version and the
        version of the code that maps the answer. Bumped, never edited in place."""
        ...

    def recognise_stream(
        self,
        images: Iterable[PageImage],
        *,
        language: str | None = None,
        hooks: RecognitionHooks | None = None,
    ) -> ParsedDocument:
        """Read `images` as they are produced, taking the next only when a worker is free.

        An exception raised by `images` ends the read and propagates, with `billed_units`
        counting the pages already read when it is a `DocumentParseError`.
        """
        ...


def resumable(engine: object) -> ResumableEngine | None:
    """`engine` as a resumable one, or `None` where it does not checkpoint its work."""
    return engine if isinstance(engine, ResumableEngine) else None


class OcrCheckpoint(Protocol):
    """The store a pipeline reads and writes while it recognises a document's pages.

    Synchronous, because extraction runs in a worker thread; every method is best effort and
    none raises (see the module docstring).
    """

    def load(self, fingerprint: str, keys: Collection[str]) -> dict[str, Saved]: ...

    def submitted(self, fingerprint: str, key: str, operation_id: str) -> None: ...

    def completed(self, fingerprint: str, key: str, outcome: PageOutcome) -> None: ...

    def finish(self, fingerprint: str, keep: Collection[str]) -> None:
        """The document is done: drop rows of another fingerprint and pages it no longer has."""
        ...


class PageHooks:
    """`RecognitionHooks` for one document's pages: the checkpoint, narrowed to what was loaded.

    `saved` is the caller's own dict and may gain entries while the hooks are in use — a stream
    loads the checkpoint a batch at a time, always before the pages of that batch reach a
    worker, and never removes one."""

    def __init__(
        self,
        checkpoint: OcrCheckpoint,
        fingerprint: str,
        saved: dict[str, Saved],
        *,
        now: datetime | None = None,
    ) -> None:
        self._checkpoint = checkpoint
        self._fingerprint = fingerprint
        self._saved = saved
        self._now = now or datetime.now(UTC)

    def resume(self, image: PageImage) -> str | None:
        held = self._saved.get(page_key(image))
        if held is None or held.outcome is not None or held.operation_id is None:
            return None
        if held.submitted_at is None or self._now - held.submitted_at > RESUME_WINDOW:
            return None
        return held.operation_id

    def submitted(self, image: PageImage, operation_id: str) -> None:
        self._checkpoint.submitted(self._fingerprint, page_key(image), operation_id)

    def completed(self, image: PageImage, outcome: PageOutcome) -> None:
        self._checkpoint.completed(self._fingerprint, page_key(image), outcome)


class DatabaseCheckpoint:
    """`OcrCheckpoint` over `ocr_page_results`, called from a worker thread.

    The statements run on the application's event loop — the only loop the async engine is bound
    to — and the calling thread waits for each, so extraction code stays synchronous and the
    connection pool stays the one the rest of the process uses.
    """

    def __init__(self, database: Database, loop: asyncio.AbstractEventLoop, scope_id: UUID) -> None:
        self._database = database
        self._loop = loop
        self._scope = scope_id

    def _run(self, work: Coroutine[Any, Any, T], default: T, what: str) -> T:
        try:
            future = asyncio.run_coroutine_threadsafe(work, self._loop)
            return future.result(DATABASE_TIMEOUT_SECONDS)
        except Exception:
            # Best effort, by design: see the module docstring. The page is read again.
            logger.warning(
                "An OCR checkpoint could not be %s",
                what,
                extra={"checkpoint_scope": str(self._scope)},
                exc_info=True,
            )
            return default

    def load(self, fingerprint: str, keys: Collection[str]) -> dict[str, Saved]:
        return self._run(self._load(fingerprint, tuple(keys)), {}, "read")

    def submitted(self, fingerprint: str, key: str, operation_id: str) -> None:
        self._run(self._submitted(fingerprint, key, operation_id), None, "written")

    def completed(self, fingerprint: str, key: str, outcome: PageOutcome) -> None:
        self._run(self._completed(fingerprint, key, outcome), None, "written")

    def finish(self, fingerprint: str, keep: Collection[str]) -> None:
        self._run(self._finish(fingerprint, tuple(keep)), None, "pruned")

    async def _load(self, fingerprint: str, keys: tuple[str, ...]) -> dict[str, Saved]:
        if not keys:
            return {}
        async with self._database.session() as session:
            rows = (
                await session.execute(
                    select(OcrPageResult).where(
                        OcrPageResult.scope_id == self._scope,
                        OcrPageResult.fingerprint == fingerprint,
                        OcrPageResult.page_sha256.in_(keys),
                    )
                )
            ).scalars()
            found: dict[str, Saved] = {}
            for row in rows:
                outcome = decode(row.result, 1) if row.result is not None else None
                found[row.page_sha256] = Saved(
                    outcome=outcome, operation_id=row.operation_id, submitted_at=row.updated_at
                )
            return found

    async def _submitted(self, fingerprint: str, key: str, operation_id: str) -> None:
        statement = insert(OcrPageResult).values(
            scope_id=self._scope,
            page_sha256=key,
            fingerprint=fingerprint,
            operation_id=operation_id,
        )
        # A completed row is never downgraded: only an unfinished one takes a newer id.
        statement = statement.on_conflict_do_update(
            index_elements=["scope_id", "page_sha256", "fingerprint"],
            set_={"operation_id": operation_id, "updated_at": datetime.now(UTC)},
            where=OcrPageResult.result.is_(None),
        )
        async with self._database.session() as session:
            await session.execute(statement)

    async def _completed(self, fingerprint: str, key: str, outcome: PageOutcome) -> None:
        payload = encode(outcome)
        statement = insert(OcrPageResult).values(
            scope_id=self._scope, page_sha256=key, fingerprint=fingerprint, result=payload
        )
        statement = statement.on_conflict_do_update(
            index_elements=["scope_id", "page_sha256", "fingerprint"],
            set_={"result": payload, "updated_at": datetime.now(UTC)},
        )
        async with self._database.session() as session:
            await session.execute(statement)

    async def _finish(self, fingerprint: str, keep: tuple[str, ...]) -> None:
        async with self._database.session() as session:
            await session.execute(
                delete(OcrPageResult).where(
                    OcrPageResult.scope_id == self._scope,
                    (OcrPageResult.fingerprint != fingerprint)
                    | OcrPageResult.page_sha256.not_in(keep),
                )
            )


__all__ = [
    "DATABASE_TIMEOUT_SECONDS",
    "ORPHAN_DAYS",
    "RESULT_SCHEMA",
    "RESUME_WINDOW",
    "DatabaseCheckpoint",
    "OcrCheckpoint",
    "PageHooks",
    "PageOutcome",
    "RecognitionHooks",
    "ResumableEngine",
    "Saved",
    "decode",
    "encode",
    "page_key",
    "resumable",
]
