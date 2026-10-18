"""What happens to a chunk when its document changes or goes away (§10.3, §10.12, §6.2).

**Two operations, because there are two intents and they are not the same.** A document
whose text changed is *superseded*: the old words are no longer what the source says, but
an answer that quoted them last week still quoted them, and the citation beneath that
answer must still resolve. A document a student deleted is *purged*: they asked for their
content to be gone, and leaving it in the corpus because something once cited it would be
the wrong answer to a data-ownership request.

Every caller that used to delete chunks directly now calls one of these two, so the choice
between the two intents is made once, by name, in the place that knows which one happened.

**Why superseding rather than deleting, for the replacement case.** `message_citations`
holds a real foreign key onto `corpus_chunks` (§4.2), deliberately: §6.2 promises "the
passage, not just a title — exactly where the claim came from", and a citation that
resolves to nothing cannot keep that promise, so the schema refuses to hold one. Before
this module, every replacement path deleted the old chunks outright — and when a released
answer had cited one, Postgres raised a foreign-key violation, `materialise_all` logged
"an external result could not be materialised", and the student lost that source silently
and permanently, because the body would still differ on the next turn
(`eval/thinking/REPORT.md` §3.6).

Superseding satisfies both guarantees at once rather than trading one for the other. The
row stays, so the citation resolves and §10.12's verification still reads back the text
that was actually quoted. `superseded_at` is set, so `ranking.eligible()` stops returning
it and nothing can ground on it again.

**Retrieval versus resolution, which is the distinction that makes this work.** Finding a
chunk to cite and resolving a chunk already cited are different reads and they get
different answers here:

- *Retrieval* — `ranking.eligible()` and the visual arm's page resolution — sees only
  current chunks, because a superseded chunk is not what the document says any more.
- *Resolution* — `corpus.chunk_texts()` for §10.12's verification, and `chat/service.py`'s
  citation renderer — reads by chunk id and applies no lifecycle filter at all, because
  the question it answers is "what did this citation point at", and the answer does not
  change when the document moves on.

**Retention.** Superseded chunks accumulate, and `sweep()` is what stops that being
unbounded: a superseded chunk that no citation references has nothing keeping it, and is
deleted once it is older than the configured horizon. One that *is* cited stays for as long
as the citation does, which is the guarantee this module exists to keep.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import column, delete, func, select, table, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.data.engine import Database
from eulen.data.objects import DELETE_BATCH, ObjectStorage, StoragePrefix
from eulen.knowledge import corpus
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusChunkEmbedding,
    CorpusDocument,
    CorpusDocumentPage,
    CorpusDocumentReferences,
    CorpusPageEmbedding,
    CorpusPageImage,
    OcrPageResult,
)

logger = logging.getLogger(__name__)

_CITATIONS = table("message_citations", column("id"), column("chunk_id"))
"""`message_citations`, referenced **by name rather than by import** (§1).

The mirror of what `chat/models.py` already does in the other direction: its `chunk_id`
column names `corpus_chunks` as a string rather than importing this package, so that the
conversation system may know about the knowledge layer and the knowledge layer need not
know about it. This module has to read the same table to answer "is anything citing this
chunk", and importing the model to do it would invert exactly the dependency that
convention exists to protect.

Only the two columns this module actually uses. A partial definition is the point: it is a
reference to a table, not a second model of it, and nothing here can drift into being one.
"""


@dataclass(frozen=True, slots=True)
class Superseded:
    """What one supersession did, for the caller's log line and §25.3's counters."""

    chunks: int
    """Chunks marked. Zero where the document had none, which is not an error."""

    embeddings: int
    """Vectors removed, so the ANN index carries nothing that can never be returned."""

    cited: int
    """How many of the superseded chunks a released answer still cites.

    The number this module exists for: before it, every one of these was a foreign-key
    violation. Logged rather than merely counted, because a document that supersedes cited
    chunks on every ingestion run is a source churning under students' answers, and that is
    worth seeing (§25.3).
    """


async def supersede(
    session: AsyncSession, document_id: uuid.UUID, *, now: datetime | None = None
) -> Superseded:
    """Retire a document's current chunks, keeping them resolvable (§10.12, §6.2).

    Called where a document's text has been replaced — re-ingestion of an attachment or a
    Library item, a corpus batch re-run, or an external source whose body changed. The
    caller writes the new chunks afterwards; this only retires the old ones.

    **Already-superseded chunks are left alone**, so a document ingested three times keeps
    three honest timestamps rather than having the whole history restamped by the newest
    run. The predicate is `superseded_at IS NULL`, which is also what makes this idempotent:
    running it twice supersedes nothing the second time.

    The embeddings go and the rows stay — see `CorpusChunk.superseded_at`.
    """
    at = now if now is not None else datetime.now(UTC)
    current = select(CorpusChunk.id).where(
        CorpusChunk.document_id == document_id, CorpusChunk.superseded_at.is_(None)
    )
    chunk_ids = list((await session.execute(current)).scalars())
    if not chunk_ids:
        return Superseded(chunks=0, embeddings=0, cited=0)

    cited = int(
        (
            await session.execute(
                select(func.count(func.distinct(_CITATIONS.c.chunk_id))).where(
                    _CITATIONS.c.chunk_id.in_(chunk_ids)
                )
            )
        ).scalar_one()
    )
    # Counted before the delete rather than read from its `rowcount`: `execute` is typed as
    # returning a `Result`, and only the DML-specific subclass carries that attribute.
    embeddings = int(
        (
            await session.execute(
                select(func.count()).where(CorpusChunkEmbedding.chunk_id.in_(chunk_ids))
            )
        ).scalar_one()
    )
    # The lexeme statistics close while the chunks are still current (the moment they
    # leave the corpus is this one, and `retire_chunk_lexemes` selects current rows).
    await corpus.retire_chunk_lexemes(session, chunk_ids)
    await session.execute(
        delete(CorpusChunkEmbedding).where(CorpusChunkEmbedding.chunk_id.in_(chunk_ids))
    )
    await session.execute(
        update(CorpusChunk).where(CorpusChunk.id.in_(chunk_ids)).values(superseded_at=at)
    )
    await session.flush()

    if cited:
        logger.info(
            "Superseded chunks a released answer still cites; they stay resolvable",
            extra={"document_id": str(document_id), "chunks": len(chunk_ids), "cited": cited},
        )
    return Superseded(chunks=len(chunk_ids), embeddings=embeddings, cited=cited)


async def unnamed_page_objects(session: AsyncSession, keys: Sequence[str]) -> tuple[str, ...]:
    """Of `keys`, the ones no `corpus_page_images` row names — the only ones safe to delete.

    **The one statement of "may this page render go".** Content addressing means two documents
    scanned from the same pages share one object (`objects.py`), so removing one document's
    addresses must never remove a render the other still draws its highlights over. Every
    remover asks the question here rather than deriving it again: `forget_pages` (a document's
    addresses going), the operator's erasure (`workspace.library`), and `batch._PageStream`
    when an extraction failed after it had stored pages.

    Asked **after** the rows that named them are gone, so what it finds is another row's claim —
    the only claim that matters. The caller deletes the returned keys from the bucket once its
    transaction has committed: a bucket delete cannot be rolled back with a database that then
    fails.
    """
    if not keys:
        return ()
    named = set(
        (
            await session.execute(
                select(CorpusPageImage.storage_key)
                .where(CorpusPageImage.storage_key.in_(tuple(keys)))
                .distinct()
            )
        ).scalars()
    )
    return tuple(sorted(set(keys) - named))


async def forget_pages(session: AsyncSession, document_id: uuid.UUID) -> tuple[str, ...]:
    """Remove a document's page-image addresses, and say which stored objects are now unnamed.

    A page render is stored under the hash of its pixels, so two documents that were scanned
    from the same pages share an object, and removing one document must not remove a render the
    other still draws its highlights over. The rows go; an object goes only when **no remaining
    row names it** (`unnamed_page_objects`) — and those keys are returned for the caller to
    delete from storage after its transaction commits, because a delete from the bucket cannot
    be rolled back with a database that then fails.
    """
    found = await session.execute(
        select(CorpusPageImage.storage_key).where(CorpusPageImage.document_id == document_id)
    )
    keys = set(found.scalars())
    if not keys:
        return ()
    await session.execute(delete(CorpusPageImage).where(CorpusPageImage.document_id == document_id))
    await session.flush()
    return await unnamed_page_objects(session, sorted(keys))


async def purge(session: AsyncSession, document_id: uuid.UUID) -> int:
    """Delete a document's chunks outright, citations included (§32.21).

    Called where a student removed their own content — a Library item, and the corpus
    document it owns. **Superseding would be the wrong answer here**: the request is that
    the content stop existing, and retaining it so that an old citation keeps resolving
    would put a retention guarantee above a student's claim on their own material.

    **The citations go with it, and that is the deliberate part.** `message_citations` is
    the only thing that referenced these rows, and a foreign key means they cannot simply
    be left dangling. Deleting them is not a rewrite of history: §7's append-only guarantee
    is about `messages`, and the answer's own text is untouched — what disappears is the
    resolvable pointer beneath it, which is the honest consequence of the source being
    gone. `chat/service.py` joins citations to chunks, so a removed source simply stops
    rendering a footnote rather than rendering a broken one.

    **The document's page vectors go too**, because they are a vector of the document and
    the caller removes the document itself immediately afterwards: `corpus_page_embeddings`
    references `corpus_documents`, so a page vector left behind makes that removal fail on a
    foreign key. The replace path already drops them for this reason
    (`batch._supersede_document`, §33.1 item 5); a student's own deletion must not be the one
    path that does not.

    Returns the number of chunks removed.
    """
    # Unconditional, and before the early return: a document with page vectors is a
    # document whose vectors must go whatever its chunk count is. So are its page addresses
    # and its extracted references — both hold a foreign key onto the document the caller
    # removes immediately afterwards.
    await session.execute(
        delete(CorpusPageEmbedding).where(CorpusPageEmbedding.document_id == document_id)
    )
    await forget_pages(session, document_id)
    await session.execute(
        delete(CorpusDocumentPage).where(CorpusDocumentPage.document_id == document_id)
    )
    await session.execute(
        delete(CorpusDocumentReferences).where(CorpusDocumentReferences.document_id == document_id)
    )
    # The OCR checkpoint is the document's own work product (`checkpoint.py`): a student who
    # removed their file has asked for its text to stop existing, and a page reading kept
    # beside it would be that text.
    await session.execute(delete(OcrPageResult).where(OcrPageResult.scope_id == document_id))
    chunk_ids = list(
        (
            await session.execute(
                select(CorpusChunk.id).where(CorpusChunk.document_id == document_id)
            )
        ).scalars()
    )
    if not chunk_ids:
        await session.flush()
        return 0
    # The lexeme statistics, before the rows go: `retire_chunk_lexemes` takes the current
    # half of this set (a superseded chunk was counted out at supersession) and nothing
    # else, so the accounting closes exactly once per chunk's working life.
    await corpus.retire_chunk_lexemes(session, chunk_ids)
    citations = int(
        (
            await session.execute(select(func.count()).where(_CITATIONS.c.chunk_id.in_(chunk_ids)))
        ).scalar_one()
    )
    await session.execute(delete(_CITATIONS).where(_CITATIONS.c.chunk_id.in_(chunk_ids)))
    await session.execute(
        delete(CorpusChunkEmbedding).where(CorpusChunkEmbedding.chunk_id.in_(chunk_ids))
    )
    await session.execute(delete(CorpusChunk).where(CorpusChunk.id.in_(chunk_ids)))
    await session.flush()
    if citations:
        logger.info(
            "Purged chunks that released answers cited; their citations went with them",
            extra={"document_id": str(document_id), "chunks": len(chunk_ids)},
        )
    return len(chunk_ids)


async def sweep_orphan_checkpoints(
    session: AsyncSession, *, older_than_days: int, now: datetime | None = None
) -> int:
    """Delete OCR checkpoint rows whose document never came to exist (`checkpoint.ORPHAN_DAYS`).

    A scope that produced a document is cleaned by `purge` with it. One that did not — an upload
    that failed and was never retried — is the only row nothing else will ever remove, and it
    holds recognised text of a file the student no longer has an open ingestion for. Older than
    the horizon so a retry in flight is never swept from under itself.

    Returns the number of rows deleted.
    """
    horizon = (now if now is not None else datetime.now(UTC)) - timedelta(days=older_than_days)
    exists = select(CorpusDocument.id).where(CorpusDocument.id == OcrPageResult.scope_id)
    removed = await session.execute(
        delete(OcrPageResult).where(OcrPageResult.updated_at < horizon, ~exists.exists())
    )
    return int(getattr(removed, "rowcount", 0) or 0)


async def sweep_orphaned_page_images(
    database: Database,
    storage: ObjectStorage,
    *,
    older_than_days: int,
    limit: int = DELETE_BATCH,
    now: datetime | None = None,
) -> int:
    """Delete stored page renders that no row names and that no writer can still want.

    **The backstop for object storage's half of a transaction.** A page render is stored before
    the row that names it exists — `corpus_page_images` references a document the write has not
    created yet — so anything that fails between the put and the commit leaves an object nothing
    names: an extraction that failed after it had stored pages, a process killed between a put
    and its row, a `purge` whose caller did not run `forget_pages`, a write that rolled back
    with its objects already in the bucket. The immediate release (`batch._PageStream`) reaches
    the first and the last of those; this reaches all of them, including runs that never got to
    run any cleanup at all.

    Two conditions, both necessary, the same shape `sweep` applies to chunks:

    - **unnamed**, decided in the database (`unnamed_page_objects`), because a content address
      is shared by every document scanned from those pages;
    - **older than the horizon**, so a page stored by an ingestion that is still running is
      never swept from under itself — a book's extraction runs for hours and its puts happen
      throughout. The horizon is `checkpoint.ORPHAN_DAYS` and not `corpus_retention_days`:
      what it must exceed is one document's own ingestion, not a citation's lifetime, and it is
      the same fortnight a failed scope's checkpoint rows get.

    `limit` bounds one pass, as it does for chunks: a first run over a long-neglected bucket
    deletes a bounded number of objects rather than everything the prefix holds, and the caller
    repeats until it returns zero. Returns how many objects the bucket removed.
    """
    horizon = (now if now is not None else datetime.now(UTC)) - timedelta(days=older_than_days)
    candidates: list[str] = []
    async for stored in storage.list_objects(StoragePrefix.PAGE_IMAGE):
        if stored.written_at >= horizon:
            # The listing is in key order, not time order, so a fresh object says nothing
            # about the next one: keep scanning and skip this one.
            continue
        candidates.append(stored.key)
        if len(candidates) >= limit:
            break
    removed = 0
    for start in range(0, len(candidates), DELETE_BATCH):
        batch = candidates[start : start + DELETE_BATCH]
        async with database.session() as session:
            unnamed = await unnamed_page_objects(session, batch)
        if unnamed:
            removed += await storage.delete_many(unnamed)
    return removed


async def sweep(
    session: AsyncSession, *, older_than_days: int, now: datetime | None = None, limit: int = 1000
) -> int:
    """Delete superseded chunks that nothing cites and nothing will (§25.3).

    Retention, and the only thing that keeps supersession from growing without bound. Two
    conditions, and both are necessary:

    - **older than the horizon**, so a chunk superseded moments ago by a turn that is still
      streaming cannot be swept out from under the citation that turn is about to write;
    - **cited by nothing**, which is the guarantee itself — a cited chunk is kept for as
      long as its citation exists, however old it is.

    `limit` bounds one pass so a first sweep over a long-neglected corpus does not take a
    lock proportional to the whole backlog. The caller repeats until it returns zero.

    Returns the number of chunks deleted.
    """
    at = now if now is not None else datetime.now(UTC)
    horizon = at - timedelta(days=older_than_days)
    cited = select(_CITATIONS.c.id).where(_CITATIONS.c.chunk_id == CorpusChunk.id)
    stale = (
        select(CorpusChunk.id)
        .where(
            CorpusChunk.superseded_at.is_not(None),
            CorpusChunk.superseded_at < horizon,
            ~cited.exists(),
        )
        .limit(limit)
    )
    chunk_ids = list((await session.execute(stale)).scalars())
    if not chunk_ids:
        return 0
    # Embeddings are already gone -- `supersede` removes them -- but a chunk superseded by
    # an earlier version of this code, or by a path that set the column directly, may still
    # have one. Deleting unconditionally costs one statement and makes the sweep correct
    # whatever wrote the row.
    await session.execute(
        delete(CorpusChunkEmbedding).where(CorpusChunkEmbedding.chunk_id.in_(chunk_ids))
    )
    await session.execute(delete(CorpusChunk).where(CorpusChunk.id.in_(chunk_ids)))
    await session.flush()
    logger.info(
        "Swept superseded chunks that nothing cites",
        extra={"chunks": len(chunk_ids), "older_than_days": older_than_days},
    )
    return len(chunk_ids)


__all__ = [
    "Superseded",
    "forget_pages",
    "purge",
    "supersede",
    "sweep",
    "sweep_orphaned_page_images",
    "unnamed_page_objects",
]
