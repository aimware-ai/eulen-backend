"""Files: uploaded ahead of a request or sent inside one, through the app's own attachment pipeline.

`POST /kit/v1/files` takes the bytes themselves, as both protocols do, where the app's clients send
them straight to storage. So the upload passes through this process, and its size is bounded by
`MAX_UPLOAD_BYTES` rather than by the app's larger bound for recordings. Everything after that is
the attachment's: the types accepted, the storage allowance, what reading it costs, and one row for
the same bytes however often a key sends them. That last is what lets a client that resends its
whole conversation, images included, pay for reading each of them once. An upload names that one
file anew; the same bytes inside a request leave its name alone.

**A file belongs to the key that brought it** (`Attachment.kit_key_id`). Whoever holds a key may not
be its owner, so a key reads, names and deletes its own files and no others: not the ones its owner
has in the app, and not another key's. A key that is ended gives its files up (`free`).

**The form is split here rather than by a library.** The protocols' clients send one small form
with one file in it, and the image has no form parser to lend. So the form is held to that shape:
few parts, short headers, and nothing searched beyond them but for the boundary.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import re
import uuid
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import Message
from email.parser import HeaderParser
from email.utils import collapse_rfc2231_value
from typing import Any, Final

from fastapi import Request, status
from pydantic import ValidationError
from sqlalchemy import ColumnElement, delete, literal, select, tuple_, update

from eulen.accounts import errors
from eulen.accounts.errors import ErrorCode
from eulen.accounts.kit_keys import KitKey, KitPrincipal
from eulen.accounts.storage import still_named
from eulen.chat import attachment_context
from eulen.chat.attachment_router import AttachmentRequest, AttachmentResponse, open_upload
from eulen.chat.attachments import Attachment, IngestStatus, MessageAttachment
from eulen.chat.runtime import runtime_of
from eulen.data.objects import ObjectStorage, StoragePrefix
from eulen.kit import asks
from eulen.kit.asks import File, Inline, Upload, file_id
from eulen.kit.envelopes import RefusedError
from eulen.knowledge import lifecycle
from eulen.knowledge.ingestion.registry import DOCUMENT_MAX_BYTES, TITLE_CHARACTERS
from eulen.knowledge.ingestion.staging import staged_key
from eulen.knowledge.models import CorpusDocument

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES: Final = DOCUMENT_MAX_BYTES
"""The largest file this surface takes. The whole of it is held in memory while it is hashed."""

NO_FILE: Final = (
    "There is no file with this id. Use the `id` that `POST /kit/v1/files` returned to this key."
)

GENERIC: Final = frozenset({"application/octet-stream", ""})
"""Types that say nothing, which a client sends when it did not look."""


PURPOSE: Final = "user_data"
"""What every file is for. The purpose an upload names is repeated to it and not kept."""


@dataclass(frozen=True, slots=True)
class Place:
    """Where a list goes on from. It holds though the file that was there is deleted meanwhile, as
    it is by whoever goes through the list to make room."""

    created: datetime
    id: uuid.UUID

    def __str__(self) -> str:
        moment = (self.created - _EPOCH) // timedelta(microseconds=1)
        return f"page_{moment:x}_{self.id.hex}"

    @classmethod
    def read(cls, sent: str, param: str) -> Place:
        try:
            _, moment, identifier = sent.split("_")
            return cls(_EPOCH + timedelta(microseconds=int(moment, 16)), uuid.UUID(hex=identifier))
        except (ValueError, OverflowError):
            raise RefusedError(
                "This is not a page of this list. Send the `next_page` of the page before it.",
                param=param,
            ) from None


_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class Stored:
    """A file as either protocol describes it."""

    id: uuid.UUID
    filename: str
    mime: str
    size: int
    created: datetime
    state: IngestStatus
    purpose: str = PURPOSE

    @classmethod
    def of(cls, row: Attachment) -> Stored:
        return cls(
            id=row.id,
            filename=row.filename,
            mime=row.mime,
            size=row.bytes,
            created=row.created_at,
            state=row.ingest_status,
        )

    def openai(self) -> dict[str, Any]:
        states = {IngestStatus.READY: "processed", IngestStatus.FAILED: "error"}
        return {
            "id": file_id(self.id),
            "object": "file",
            "bytes": self.size,
            "created_at": int(self.created.timestamp()),
            "filename": self.filename,
            "purpose": self.purpose,
            "status": states.get(self.state, "uploaded"),
        }

    def anthropic(self) -> dict[str, Any]:
        return {
            "id": file_id(self.id),
            "type": "file",
            "filename": self.filename,
            "mime_type": self.mime,
            "size_bytes": self.size,
            "created_at": self.created.isoformat().replace("+00:00", "Z"),
            "downloadable": False,
        }


# ------------------------------------------------------------------- reading the form ---


@dataclass(frozen=True, slots=True)
class Form:
    filename: str
    mime: str
    content: bytes
    purpose: str


MAX_PARTS: Final = 10
"""More than any of the protocols' forms has fields."""

MAX_PART_HEAD_BYTES: Final = 8 * 1024
_BOUNDARY: Final = re.compile(r"[0-9A-Za-z'()+_,\-./:=? ]{1,70}", re.ASCII)
"""What a boundary may be made of (RFC 2046)."""

MAX_RECEIVING: Final = 4
"""How many uploads one key may be sending at once: each is held whole while it arrives."""

_receiving: Counter[uuid.UUID] = Counter()
"""Uploads arriving now at this process, by key."""


def _parts(raw: bytes, boundary: bytes) -> list[tuple[Message, slice]]:
    """Each part's headers, and where in `raw` its content lies."""
    marker = b"--" + boundary
    found: list[tuple[Message, slice]] = []
    start = raw.find(marker)
    while start != -1:
        start += len(marker)
        if raw.startswith(b"--", start):
            break
        if len(found) == MAX_PARTS:
            raise RefusedError(f"The upload form has more than {MAX_PARTS} fields.")
        head = raw.find(b"\r\n\r\n", start, start + MAX_PART_HEAD_BYTES)
        end = raw.find(b"\r\n" + marker, head + 4) if head != -1 else -1
        if end == -1:
            raise RefusedError("The upload form is cut off or not well formed.")
        found.append(
            (
                HeaderParser().parsestr(raw[start + 2 : head].decode("utf-8", "replace")),
                slice(head + 4, end),
            )
        )
        start = end + 2
    return found


def _filename(head: Message) -> str:
    """The name a part's file was sent under: the one that says its own encoding, where there are
    two. Clients write a quotation mark in it either way: after a backslash, or as browsers do."""
    names: list[Any] = [
        value
        for field, value in head.get_params([], "content-disposition")
        if field == "filename" and value
    ]
    encoded = [value for value in names if isinstance(value, tuple)]
    sent = collapse_rfc2231_value((encoded or names or ["file"])[0])
    return asks.clean(sent.replace("%22", '"'), "file")


def _form(raw: bytes, boundary: bytes) -> Form:
    purpose = PURPOSE
    sent: tuple[Message, slice] | None = None
    for head, place in _parts(raw, boundary):
        name = head.get_param("name", header="content-disposition")
        if name == "purpose":
            purpose = asks.clean(raw[place][:64].decode("utf-8", "replace"), "purpose")
        elif name == "file":
            sent = head, place
    if sent is None:
        raise RefusedError("The form has no field called `file`.", param="file")
    head, place = sent
    if place.start == place.stop:
        raise RefusedError("This file is empty.", param="file")
    filename = _filename(head)
    mime = head.get_content_type() if "content-type" in head else ""
    if mime in GENERIC:
        mime = mimetypes.guess_type(filename)[0] or mime
    return Form(filename=filename, mime=mime, content=raw[place], purpose=purpose)


async def read_form(request: Request, kit: KitPrincipal) -> Form:
    """The `file` and `purpose` of an upload form, received and split apart from everything else
    this process is doing."""
    declared = Message()
    declared["content-type"] = request.headers.get("content-type", "")
    boundary = declared.get_param("boundary")
    if (
        declared.get_content_type() != "multipart/form-data"
        or not isinstance(boundary, str)
        or _BOUNDARY.fullmatch(boundary) is None
    ):
        raise RefusedError(
            "Send the file as `multipart/form-data`, in a field called `file`.", param="file"
        )
    if _receiving[kit.key.id] >= MAX_RECEIVING:
        raise RefusedError(
            f"This key is already sending {MAX_RECEIVING} files. Wait for one of them to finish.",
            code="too_many_uploads",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            retry_after=5,
        )
    _receiving[kit.key.id] += 1
    try:
        return await asyncio.to_thread(_form, await request.body(), boundary.encode())
    finally:
        _receiving[kit.key.id] -= 1
        if not _receiving[kit.key.id]:
            del _receiving[kit.key.id]


# ------------------------------------------------------------------------- storing ---


async def store(
    request: Request,
    kit: KitPrincipal,
    *,
    filename: str,
    mime: str,
    content: bytes,
    param: str,
    renames: bool = False,
) -> AttachmentResponse:
    """Keep one file for the key and start reading it, as the app does on an upload. `renames`:
    where the key has these bytes already, whether that file takes the name sent now."""
    if len(content) > MAX_UPLOAD_BYTES:
        raise RefusedError(
            f"This file is larger than {MAX_UPLOAD_BYTES} bytes, the most this takes.",
            param=param,
            code=ErrorCode.ATTACHMENT_TOO_LARGE.value,
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        )
    digest = (await asyncio.to_thread(hashlib.sha256, content)).hexdigest()
    try:
        wanted = AttachmentRequest(filename=filename, mime=mime, bytes=len(content), sha256=digest)
    except ValidationError:
        raise RefusedError(
            "This filename cannot be used. Send a shorter one.", param=param
        ) from None
    runtime = runtime_of(request)
    opened = await open_upload(request, kit.principal, wanted, kit_key_id=kit.key.id)
    stored = (
        await runtime.storage.put(StoragePrefix.ATTACHMENT, content, content_type=opened.mime)
        if opened.upload is not None
        else None
    )
    async with runtime.database.session() as session:
        if renames and opened.filename != wanted.filename:
            # The file before its document: whatever is writing the document holds the file's row
            # (`AttachmentStore.standing`), and has written it once this has that row.
            await session.execute(
                update(Attachment)
                .where(Attachment.id == opened.id)
                .values(filename=wanted.filename)
            )
            await session.execute(
                update(CorpusDocument)
                .where(CorpusDocument.id == opened.id)
                .values(title=wanted.filename[:TITLE_CHARACTERS])
            )
        key = await session.get_one(KitKey, kit.key.id)
    if key.revoked_at is not None:
        # Ended while this arrived, and its files given up (`free`) before this one's row was
        # there, or before its bytes were.
        await _erase(request, key.id, Attachment.id == opened.id)
        async with runtime.database.session() as session:
            left = stored is not None and not await still_named(session, stored)
        if stored is not None and left:
            await _discard(runtime.storage, [stored])
        raise errors.kit_key_invalid()
    return opened


async def read(request: Request, kit: KitPrincipal, identifier: uuid.UUID) -> Stored | None:
    async with runtime_of(request).database.session() as session:
        row = await session.scalar(
            select(Attachment).where(
                Attachment.id == identifier, Attachment.kit_key_id == kit.key.id
            )
        )
        return Stored.of(row) if row is not None else None


_NEWNESS: Final = (Attachment.created_at, Attachment.id)
"""What a list is in the order of: the id settles two files of one instant."""


async def listed(
    request: Request,
    kit: KitPrincipal,
    *,
    limit: int,
    after: Place | uuid.UUID | None = None,
    param: str = "after",
    oldest_first: bool = False,
    only: Sequence[uuid.UUID] | None = None,
) -> tuple[list[Stored], bool]:
    """At most `limit` of the key's own files, and whether more follow. They start behind `after`:
    a place in the list, or the file there, which the caller named in `param`."""
    async with runtime_of(request).database.session() as session:
        wanted = select(Attachment).where(Attachment.kit_key_id == kit.key.id)
        if only is not None:
            wanted = wanted.where(Attachment.id.in_(only))
        if isinstance(after, uuid.UUID):
            found = (
                await session.execute(
                    select(*_NEWNESS).where(
                        Attachment.id == after, Attachment.kit_key_id == kit.key.id
                    )
                )
            ).one_or_none()
            if found is None:
                raise RefusedError(NO_FILE, param=param)
            after = Place(*found)
        if after is not None:
            here, there = tuple_(*_NEWNESS), tuple_(literal(after.created), literal(after.id))
            wanted = wanted.where(here > there if oldest_first else here < there)
        order = [column.asc() if oldest_first else column.desc() for column in _NEWNESS]
        rows = (await session.scalars(wanted.order_by(*order).limit(limit + 1))).all()
        return [Stored.of(row) for row in rows[:limit]], len(rows) > limit


async def taken(
    request: Request, kit: KitPrincipal, files: Sequence[File]
) -> dict[File, uuid.UUID]:
    """Every file of a request as an attachment of the key's, stored where it was sent inline. One
    the key did not bring is as absent as one that never existed (§21.2)."""
    found: dict[File, uuid.UUID] = {file: file.id for file in files if isinstance(file, Upload)}
    if found:
        async with runtime_of(request).database.session() as session:
            own = set(
                await session.scalars(
                    select(Attachment.id).where(
                        Attachment.id.in_(found.values()), Attachment.kit_key_id == kit.key.id
                    )
                )
            )
        for file, identifier in found.items():
            if identifier not in own:
                raise RefusedError(NO_FILE, param=file.param)
    for sent in files:
        if isinstance(sent, Inline):
            kept = await store(
                request,
                kit,
                filename=sent.filename,
                mime=sent.mime,
                content=sent.content,
                param=sent.param,
            )
            found[sent] = kept.id
    return found


# ------------------------------------------------------------------------ giving up ---


async def remove(request: Request, kit: KitPrincipal, identifier: uuid.UUID) -> bool:
    """Delete one of the key's files for good, and whether there was one."""
    return bool(await _erase(request, kit.key.id, Attachment.id == identifier))


async def free(request: Request, key_id: uuid.UUID) -> None:
    """Delete every file of a key that was ended: nothing can name them again, and they would
    count against its owner's storage for as long as the account lasts."""
    await _erase(request, key_id)


async def _erase(
    request: Request, key_id: uuid.UUID, *which: ColumnElement[bool]
) -> Sequence[uuid.UUID]:
    """Delete files of one key: what was read from them, their place in the messages they were
    sent with, and the bytes no other upload names (`workspace.library.erase_item`, whose steps
    these are). An answer that quoted one keeps its words. Each is a transaction of its own, so
    one that fails leaves the others deleted, and deleting again finds it."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        found = (
            await session.scalars(
                select(Attachment.id).where(Attachment.kit_key_id == key_id, *which)
            )
        ).all()
    for identifier in found:
        async with runtime.database.session() as session:
            row = await session.get(Attachment, identifier, with_for_update=True)
            if row is None:
                continue
            orphaned = [*await lifecycle.forget_pages(session, identifier), staged_key(identifier)]
            await lifecycle.purge(session, identifier)
            await session.execute(
                delete(MessageAttachment).where(MessageAttachment.attachment_id == identifier)
            )
            await session.execute(delete(CorpusDocument).where(CorpusDocument.id == identifier))
            await session.delete(row)
            await session.flush()
            if not await still_named(session, row.storage_key):
                orphaned.append(row.storage_key)
        # After the commit: a bucket cannot take a delete back.
        await _discard(runtime.storage, orphaned)
    return found


async def _discard(storage: ObjectStorage, keys: Iterable[str]) -> None:
    """Delete stored objects that no row names."""
    for key in keys:
        try:
            if await lifecycle.wanted_until(storage, key) is None:
                await storage.delete(key)
        except Exception:
            logger.error("A deleted Kit file's stored object could not be deleted", exc_info=True)


def require_few(files: Sequence[File]) -> None:
    """Refuse more files in one message than a turn reads."""
    most = attachment_context.MAXIMUM_ATTACHMENTS_PER_MESSAGE
    if len(files) > most:
        raise RefusedError(
            f"One message carries at most {most} files. Send fewer.", param=files[most].param
        )


__all__ = [
    "MAX_UPLOAD_BYTES",
    "NO_FILE",
    "PURPOSE",
    "Form",
    "Place",
    "Stored",
    "free",
    "listed",
    "read",
    "read_form",
    "remove",
    "require_few",
    "store",
    "taken",
]
