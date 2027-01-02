"""A turn's attachments: carried by the message, waited for, and read back as text — and an
image as its pixels too (§4.3, §7.6, §7.7, §9.3).

## Model Experience

**Model-visible text:** the extracted text of each file a message carries, in document order,
inside `wire.py`'s delimiters; an image's pixels beside its text (`vision_image`); and, for a
file whose text is not on the wire, the placeholder naming why (too large, unreadable, still
being read). A file that is, or is headed by, a retracted paper says so
(`wire.ATTACHMENT_RETRACTED`, §32.167).
This module authors no string of its own — it decides *which* files and *how much* of each.

**Token effect:** bounded by `inference_attachment_byte_budget` (256 KiB, roughly 64K tokens of
English prose) across the whole thread, newest file first, and re-sent with every later turn of
the thread because an attachment is rendered in place inside the message that carried it (§9.3).
That is the cost of "a thread about a file keeps the file in view"; the byte budget, not this
module, is the lever, and a file that does not fit costs about twenty tokens for its
placeholder instead of its text.

**KV cache effect:** neutral while a thread's attachments are stable — the rendering is
deterministic (chunks in order, the overlap removed the same way each turn) and nothing is
prepended. Negative once, on the turn a file's state changes (a file that was still being read
becomes ready, it becomes known to be retracted, or the budget first displaces an older one): the
prefix is rewritten from that message onward.

**The join table finally has a writer and a reader.** `message_attachments` was built for exactly
this — a message points at the attachment rows it carried, and a fork or an edit references its
parent's rather than copying them — and nothing wrote it or read it, so an uploaded file reached a
turn only if retrieval happened to find a passage in it. §7.7's promise is stronger: *"an
attachment is usable in a turn only once `ingest_status = 'ready'`. A turn referencing a
still-ingesting attachment waits on it with a visible state, and never silently answers without
it."* This module is that promise.

**The text a model reads is the chunks ingestion wrote, put back in order.** There is one
extraction of a file and it is the one retrieval ranks and §10.12 verifies a quotation against;
storing a second copy of the text to inline would be a second thing that could disagree with the
first. Chunks overlap so that a claim straddling a boundary is quotable from one side
(`ingestion/chunking.py`); the end of each chunk is repeated at the start of the next, the chunk
records how much (`corpus_chunks.carried_characters`), and `reassemble` removes exactly that so
the model is not read the same words twice.

**Only what fits is loaded.** Sizes are read first, in SQL, and attachments are admitted newest
first against the byte budget — the order `wire.displaced_attachments` displaces in, so the file a
student just attached is the one that survives — and only the admitted ones have their text
fetched. A thread with ten large uploads does not read ten large uploads out of Postgres on every
turn to throw nine away.

**Three honest absences, each said to the model** (`wire.AttachmentState`): too large for one turn
(the personal-material rung can still retrieve passages from it), unreadable (ingestion failed, or
a picture with no words in it whose pixels cannot be had), and still being read (the turn waited
as long as it will). A picture still being read is shown as its pixels, from the student's own
copy: only its text is still to come.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.chat.attachments import Attachment, IngestStatus, MessageAttachment
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.inference.wire import IMAGE_PAYLOAD_BYTES, AttachmentState
from eulen.inference.wire import Attachment as WireAttachment
from eulen.knowledge import retraction
from eulen.knowledge.ingestion.render import PageRenderError, single_image
from eulen.knowledge.ingestion.staging import declared_copy
from eulen.knowledge.models import CorpusChunk

logger = logging.getLogger(__name__)

MAXIMUM_ATTACHMENTS_PER_MESSAGE = 10
"""How many files one message may carry. A bound on what a single turn can be asked to read."""

POLL_SECONDS = 1.0
"""How often a waiting turn looks again. A second: an ingestion that finishes during the wait is
noticed promptly, and a database read per second per waiting turn is far below any limit."""

_PENDING = (IngestStatus.PENDING, IngestStatus.PROCESSING)

VISION_PIXELS: Final = 1300 * 1300
"""The most pixels an image is sent with. The provider resizes every image to about 1300×1300
before the model reads it (api-docs.deepseek.com/guides/vision.md), so pixels beyond that are
bandwidth the model never sees."""

VISION_JPEG_QUALITY: Final = 90
"""High enough that handwriting and small print survive the re-encode."""

MAXIMUM_IMAGES_PER_REQUEST: Final = MAXIMUM_ATTACHMENTS_PER_MESSAGE
"""The most images one request carries as pixels, newest first: as many as one message may
attach. An older image beyond it still goes as its text. Bounds what a turn reads from storage
and decodes, and what it sends, however many images a long thread has collected."""

RENDERED_IMAGES_CACHED: Final = 32
"""How many rendered images a process keeps, by content digest, so a thread about an image does
not read and decode it again on every turn. At most a few hundred kilobytes each."""

_rendered: OrderedDict[str, str] = OrderedDict()
"""Rendered images by the upload's SHA-256, least recently used first."""


@dataclass(frozen=True, slots=True)
class _Row:
    message_id: uuid.UUID
    attachment_id: uuid.UUID
    filename: str
    status: IngestStatus
    mime: str
    storage_key: str
    sha256: str

    @property
    def is_image(self) -> bool:
        return self.mime.startswith("image/")


def vision_image(data: bytes) -> str:
    """An uploaded image as the model is sent it: upright, stripped of metadata, at most
    `VISION_PIXELS`, as a JPEG `data:` URL.

    Decoded by ingestion's own `single_image`, so the pixels the model reads are the pixels OCR
    read — the EXIF orientation applied and a phone capture's GPS and device never leaving the
    process. Blocking CPU work: called through `asyncio.to_thread`.
    """
    from PIL import Image

    page = single_image(data)
    picture: Image.Image = Image.open(io.BytesIO(page.content))
    if picture.width * picture.height > VISION_PIXELS:
        scale = (VISION_PIXELS / (picture.width * picture.height)) ** 0.5
        size = (max(1, int(picture.width * scale)), max(1, int(picture.height * scale)))
        picture = picture.resize(size, Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    picture.convert("RGB").save(buffer, format="JPEG", quality=VISION_JPEG_QUALITY)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def reassemble(chunks: Sequence[tuple[str, int]]) -> str:
    """Chunk texts in document order, `(text, carried_characters)` each, without the overlap.

    A chunk opens with the `carried_characters` it repeats from the end of the chunk before
    it (`chunking.Chunk.carried`), and what follows them is exactly the whitespace the
    document had there — so the rest is appended as it stands, and a function split across
    two chunks comes back with its line ends and indentation where the file had them. A chunk
    that repeats nothing is set off from the one before by a blank line.
    """
    parts: list[str] = []
    for text, carried in chunks:
        if not parts:
            parts.append(text)
        elif carried:
            parts.append(text[carried:])
        else:
            parts.append(f"\n\n{text}")
    return "".join(parts)


async def attached_ids(session: AsyncSession, message_id: uuid.UUID) -> list[uuid.UUID]:
    """The attachments one message carries, in the order they were first attached."""
    found = await session.execute(
        select(MessageAttachment.attachment_id)
        .join(Attachment, Attachment.id == MessageAttachment.attachment_id)
        .where(MessageAttachment.message_id == message_id)
        .order_by(Attachment.created_at, Attachment.id)
    )
    return list(found.scalars())


async def attach(
    session: AsyncSession, message_id: uuid.UUID, attachment_ids: Sequence[uuid.UUID]
) -> None:
    """Record that a message carries these attachments, each once however often it is named."""
    for attachment_id in dict.fromkeys(attachment_ids):
        session.add(MessageAttachment(message_id=message_id, attachment_id=attachment_id))
    await session.flush()


async def owned(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    attachment_ids: Sequence[uuid.UUID],
    *,
    kit_key_id: uuid.UUID | None = None,
) -> bool:
    """Whether every one of these is an attachment this student uploaded in the app, or that the
    one Eulen Kit key named brought (`Attachment.kit_key_id`)."""
    wanted = set(attachment_ids)
    if not wanted:
        return True
    found = await session.execute(
        select(Attachment.id).where(
            Attachment.id.in_(wanted),
            Attachment.owner_user_id == owner_user_id,
            Attachment.kit_key_id.is_not_distinct_from(kit_key_id),
        )
    )
    return set(found.scalars()) == wanted


async def pending_count(database: Database, attachment_ids: Sequence[uuid.UUID]) -> int:
    """How many of these have not finished ingestion (neither `ready` nor `failed`)."""
    if not attachment_ids:
        return 0
    async with database.session() as session:
        counted = await session.scalar(
            select(func.count())
            .select_from(Attachment)
            .where(Attachment.id.in_(attachment_ids), Attachment.ingest_status.in_(_PENDING))
        )
    return int(counted or 0)


async def wait_until_read(
    database: Database,
    attachment_ids: Sequence[uuid.UUID],
    *,
    seconds: float,
    on_wait: Callable[[int], Awaitable[None]] | None = None,
    stop: Callable[[], bool] | None = None,
) -> int:
    """Wait, up to `seconds`, for every one of these to finish ingestion; return how many have
    not (§7.7).

    `on_wait` is called once, with the count, the first time there is something to wait for — the
    turn's visible state, so a pause is never an unexplained one. A file that finishes `failed`
    ends the wait as surely as one that finishes `ready`: waiting longer cannot change it.
    `stop` is the turn's Stop flag (§7.9): a student who stopped a turn is not made to wait out
    the files it was waiting for.
    """
    deadline = time.monotonic() + max(0.0, seconds)
    announced = False
    while True:
        pending = await pending_count(database, attachment_ids)
        if pending == 0:
            return 0
        if not announced and on_wait is not None:
            announced = True
            await on_wait(pending)
        if (stop is not None and stop()) or time.monotonic() >= deadline:
            logger.info(
                "A turn stopped waiting for attachments still being read",
                extra={"attachments_pending": pending},
            )
            return pending
        await asyncio.sleep(min(POLL_SECONDS, max(0.0, deadline - time.monotonic())))


async def wire_attachments(
    database: Database,
    message_ids: Sequence[uuid.UUID],
    *,
    byte_budget: int,
    storage: ObjectStorage | None = None,
) -> dict[uuid.UUID, tuple[WireAttachment, ...]]:
    """For each message (given oldest first), the attachments it carries as the model sees
    them. A message that carries none is absent from the result.

    **An image carries its pixels as well as its text** where `storage` is given
    (**[DECIDED — founder, 2026-12-15]**): the text is what OCR read, and the pixels are what it
    cannot hold — a diagram, a graph, a worked solution's layout. Each image is charged
    `IMAGE_PAYLOAD_BYTES` of the budget beside its text, the charge `wire.displaced_attachments`
    makes, so an image with no readable text at all is still carried. An image that can no longer
    be read from storage or decoded goes as its text alone, and is logged; one with no text either
    is said to be unreadable. Images are fetched once the transaction has closed, so a slow bucket
    holds up this turn alone."""
    return await _carried(
        database,
        select(MessageAttachment.message_id, *_READ)
        .join(Attachment, Attachment.id == MessageAttachment.attachment_id)
        .where(MessageAttachment.message_id.in_(message_ids)),
        message_ids,
        byte_budget=byte_budget,
        storage=storage,
    )


async def wire_files(
    database: Database, attachment_ids: Sequence[uuid.UUID], *, byte_budget: int
) -> tuple[WireAttachment, ...]:
    """These files as text, in the order given, for work that reads them before any message
    carries them (§16.7)."""
    found = await _carried(
        database,
        select(Attachment.id, *_READ).where(Attachment.id.in_(attachment_ids)),
        attachment_ids,
        byte_budget=byte_budget,
        storage=None,
    )
    return tuple(file for identifier in attachment_ids for file in found.get(identifier, ()))


_READ: Final = (
    Attachment.id,
    Attachment.filename,
    Attachment.ingest_status,
    Attachment.mime,
    Attachment.storage_key,
    Attachment.sha256,
)
"""What `_Row` holds of a file, after what carries it."""


async def _carried(
    database: Database,
    chosen: Select[Any],
    carriers: Sequence[uuid.UUID],
    *,
    byte_budget: int,
    storage: ObjectStorage | None,
) -> dict[uuid.UUID, tuple[WireAttachment, ...]]:
    """The files `chosen` names, by what carries them (`carriers`, oldest first)."""
    if not carriers:
        return {}
    async with database.session() as session:
        found = await session.execute(chosen.order_by(Attachment.created_at, Attachment.id))
        rows = [_Row(*row) for row in found.all()]
        if not rows:
            return {}

        ready = {row.attachment_id for row in rows if row.status is IngestStatus.READY}
        shown = ready | {
            row.attachment_id
            for row in rows
            if storage is not None and row.is_image and row.status in _PENDING
        }
        # Measured as `reassemble` will render it — each chunk without the overlap it repeats
        # — because summing whole chunks counts every overlap twice and refuses as too large a
        # file whose text fits.
        rendered = func.substr(CorpusChunk.text, CorpusChunk.carried_characters + 1)
        measured = await session.execute(
            select(CorpusChunk.document_id, func.sum(func.octet_length(rendered)))
            .where(CorpusChunk.document_id.in_(ready), CorpusChunk.superseded_at.is_(None))
            .group_by(CorpusChunk.document_id)
        )
        sizes = {document_id: int(total or 0) for document_id, total in measured.all()}

        # Newest first against the budget, the order the wire displaces in. An attachment that
        # appears on several messages (a fork shares its parent's) is read, and charged, once.
        order = {carrier: index for index, carrier in enumerate(carriers)}
        rows.sort(key=lambda row: order[row.message_id])
        included: dict[uuid.UUID, _Row] = {}
        displaced: set[uuid.UUID] = set()
        remaining = byte_budget
        for row in reversed(rows):
            if row.attachment_id not in shown or row.attachment_id in included:
                continue
            size = sizes.get(row.attachment_id, 0)
            if storage is not None and row.is_image:
                size += IMAGE_PAYLOAD_BYTES
            if size <= remaining:
                included[row.attachment_id] = row
                remaining -= size
            else:
                displaced.add(row.attachment_id)

        chunks = await session.execute(
            select(CorpusChunk.document_id, CorpusChunk.text, CorpusChunk.carried_characters)
            .where(CorpusChunk.document_id.in_(included), CorpusChunk.superseded_at.is_(None))
            .order_by(CorpusChunk.document_id, CorpusChunk.order_index)
        )
        pieces: dict[uuid.UUID, list[tuple[str, int]]] = {}
        for document_id, text, carried in chunks.all():
            pieces.setdefault(document_id, []).append((text, carried))
        retracted = await retraction.known(session, pieces.keys())
    texts = {document_id: reassemble(parts) for document_id, parts in pieces.items()}

    images: dict[uuid.UUID, str] = {}
    if storage is not None:
        for row in included.values():
            if not row.is_image:
                continue
            if len(images) >= MAXIMUM_IMAGES_PER_REQUEST:
                displaced.add(row.attachment_id)
                continue
            image = await _image(database, storage, row)
            if image is not None:
                images[row.attachment_id] = image

    grouped: dict[uuid.UUID, list[WireAttachment]] = {}
    for row in rows:
        grouped.setdefault(row.message_id, []).append(
            _wire(row, texts=texts, images=images, displaced=displaced, retracted=retracted)
        )
    return {message_id: tuple(items) for message_id, items in grouped.items()}


async def _image(database: Database, storage: ObjectStorage, row: _Row) -> str | None:
    """`row`'s image as `vision_image` renders it, or `None` where it cannot be had.

    Rendered once per process for each upload (`_rendered`): an upload is immutable and
    content-addressed, so its digest names its rendering.

    Until ingestion has verified an upload, its digest and type are only what its sender said. So
    its own staged copy is read, never the shared object or a rendering that another student's file
    may have left under that digest, and it is held to both claims first. That copy is gone once it
    has been read, which may be since `row` was: it is then shown from where it is kept."""
    verified = row.status is IngestStatus.READY
    cached = _rendered.get(row.sha256) if verified else None
    if cached is not None:
        _rendered.move_to_end(row.sha256)
        return cached
    try:
        data = await (
            storage.get(row.storage_key)
            if verified
            else declared_copy(storage, row.attachment_id, mime=row.mime, sha256=row.sha256)
        )
        image = await asyncio.to_thread(vision_image, data)
    except (BotoCoreError, ClientError, PageRenderError, OSError, ValueError) as error:
        if not verified and isinstance(error, ClientError):
            async with database.session() as session:
                current = await session.scalar(
                    select(Attachment.ingest_status).where(Attachment.id == row.attachment_id)
                )
            if current is IngestStatus.READY:
                return await _image(database, storage, replace(row, status=current))
        logger.warning(
            "An image attachment goes to the model without its pixels",
            extra={"attachment_id": str(row.attachment_id), "reason": type(error).__name__},
        )
        return None
    _rendered[row.sha256] = image
    while len(_rendered) > RENDERED_IMAGES_CACHED:
        _rendered.popitem(last=False)
    return image


def _wire(
    row: _Row,
    *,
    texts: dict[uuid.UUID, str],
    images: dict[uuid.UUID, str],
    displaced: set[uuid.UUID],
    retracted: set[uuid.UUID],
) -> WireAttachment:
    identifier = str(row.attachment_id)
    if row.attachment_id in texts or row.attachment_id in images:
        return WireAttachment(
            id=identifier,
            label=row.filename,
            text=texts.get(row.attachment_id, ""),
            image=images.get(row.attachment_id),
            retracted=row.attachment_id in retracted,
        )
    if row.attachment_id in displaced:
        state = AttachmentState.OVERSIZE
    elif row.status in _PENDING:
        state = AttachmentState.PENDING
    else:
        state = AttachmentState.UNREADABLE
    return WireAttachment(id=identifier, label=row.filename, state=state)


__all__ = [
    "MAXIMUM_ATTACHMENTS_PER_MESSAGE",
    "attach",
    "attached_ids",
    "owned",
    "pending_count",
    "reassemble",
    "wait_until_read",
    "wire_attachments",
    "wire_files",
]
