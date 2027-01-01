"""Files: uploaded ahead of a request or sent inside one, through the app's own attachment pipeline.

`POST /kit/v1/files` takes the bytes themselves, as both protocols do, where the app's clients send
them straight to storage. So the upload passes through this process, and its size is bounded by
`MAX_UPLOAD_BYTES` rather than by the app's larger bound for recordings. Everything after that is
the attachment's: the types accepted, the storage allowance, what reading it costs, and one row for
the same bytes however often they are sent. That last is what lets a client that resends its whole
conversation, images included, pay for reading each of them once.

**The form is split here rather than by a library.** The protocols' clients send one small form
with one file in it, and the image has no form parser to lend.
"""

from __future__ import annotations

import hashlib
import mimetypes
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from email.message import Message
from email.parser import BytesHeaderParser
from typing import Any, Final

from fastapi import Request, status
from pydantic import ValidationError

from eulen.accounts.dependencies import Principal
from eulen.accounts.errors import ErrorCode
from eulen.chat import attachment_context
from eulen.chat.attachment_router import AttachmentRequest, AttachmentResponse, open_upload
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.chat.runtime import runtime_of
from eulen.data.objects import StoragePrefix
from eulen.kit.asks import File, Inline, Upload, file_id
from eulen.kit.envelopes import RefusedError
from eulen.knowledge.ingestion.registry import DOCUMENT_MAX_BYTES

MAX_UPLOAD_BYTES: Final = DOCUMENT_MAX_BYTES
"""The largest file this surface takes. The whole of it is held in memory while it is hashed."""

GENERIC: Final = frozenset({"application/octet-stream", ""})
"""Types that say nothing, which a client sends when it did not look."""


@dataclass(frozen=True, slots=True)
class Stored:
    """A file as either protocol describes it."""

    id: uuid.UUID
    filename: str
    mime: str
    size: int
    created: datetime
    state: IngestStatus
    purpose: str = "user_data"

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


def _disposition(head: bytes) -> Message:
    return BytesHeaderParser().parsebytes(head)


def _parts(raw: bytes, boundary: bytes) -> list[tuple[Message, bytes]]:
    """Each part's headers and its bytes, exactly as sent."""
    marker = b"--" + boundary
    found: list[tuple[Message, bytes]] = []
    start = raw.find(marker)
    while start != -1:
        start += len(marker)
        if raw.startswith(b"--", start):
            break
        end = raw.find(b"\r\n" + marker, start)
        head, blank, content = raw[start + 2 : end if end != -1 else None].partition(b"\r\n\r\n")
        if end == -1 or not blank:
            raise RefusedError("The upload form is cut off or not well formed.")
        found.append((_disposition(head), content))
        start = end + 2
    return found


async def read_form(request: Request) -> Form:
    """The `file` and `purpose` of an upload form."""
    declared = Message()
    declared["content-type"] = request.headers.get("content-type", "")
    boundary = declared.get_param("boundary")
    if declared.get_content_type() != "multipart/form-data" or not isinstance(boundary, str):
        raise RefusedError(
            "Send the file as `multipart/form-data`, in a field called `file`.", param="file"
        )
    purpose = "user_data"
    sent: tuple[str, str, bytes] | None = None
    for head, content in _parts(await request.body(), boundary.encode("latin-1")):
        name = head.get_param("name", header="content-disposition")
        if name == "purpose":
            purpose = content.decode("utf-8", "replace")[:64]
        elif name == "file":
            sent = (head.get_filename() or "file", head.get_content_type(), content)
            if head.get("content-type") is None:
                sent = (sent[0], "", content)
    if sent is None:
        raise RefusedError("The form has no field called `file`.", param="file")
    filename, mime, content = sent
    if not content:
        raise RefusedError("This file is empty.", param="file")
    if mime in GENERIC:
        mime = mimetypes.guess_type(filename)[0] or mime
    return Form(filename=filename, mime=mime, content=content, purpose=purpose)


# ------------------------------------------------------------------------- storing ---


async def store(
    request: Request,
    principal: Principal,
    *,
    filename: str,
    mime: str,
    content: bytes,
    param: str,
) -> AttachmentResponse:
    """Keep one file for `principal` and start reading it, as the app does on an upload."""
    if len(content) > MAX_UPLOAD_BYTES:
        raise RefusedError(
            f"This file is larger than {MAX_UPLOAD_BYTES} bytes, the most this takes.",
            param=param,
            code=ErrorCode.ATTACHMENT_TOO_LARGE.value,
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        )
    digest = hashlib.sha256(content).hexdigest()
    try:
        wanted = AttachmentRequest(filename=filename, mime=mime, bytes=len(content), sha256=digest)
    except ValidationError:
        raise RefusedError(
            "This filename cannot be used. Send a shorter one.", param=param
        ) from None
    opened = await open_upload(request, principal, wanted, from_kit=True)
    if opened.upload is not None:
        await runtime_of(request).storage.put(
            StoragePrefix.ATTACHMENT, content, content_type=opened.mime
        )
    return opened


async def read(request: Request, principal: Principal, identifier: uuid.UUID) -> Stored | None:
    async with runtime_of(request).database.session() as session:
        row = await session.get(Attachment, identifier)
        if row is None or row.owner_user_id != principal.user_id:
            return None
        return Stored(
            id=row.id,
            filename=row.filename,
            mime=row.mime,
            size=row.bytes,
            created=row.created_at,
            state=row.ingest_status,
        )


async def taken(
    request: Request, principal: Principal, files: Sequence[File]
) -> dict[File, uuid.UUID]:
    """Every file of a request as an attachment of the key owner's, stored where it was sent
    inline. A file another account owns is as absent as one that never existed (§21.2)."""
    uploaded = [file for file in files if isinstance(file, Upload)]
    if uploaded:
        async with runtime_of(request).database.session() as session:
            for file in uploaded:
                if not await attachment_context.owned(session, principal.user_id, (file.id,)):
                    raise RefusedError(
                        "There is no file with this id. Use the `id` that `POST /kit/v1/files` "
                        "returned.",
                        param=file.param,
                    )
    found: dict[File, uuid.UUID] = {file: file.id for file in uploaded}
    for sent in files:
        if isinstance(sent, Inline):
            kept = await store(
                request,
                principal,
                filename=sent.filename,
                mime=sent.mime,
                content=sent.content,
                param=sent.param,
            )
            found[sent] = kept.id
    return found


def require_few(files: Sequence[File]) -> None:
    """Refuse more files in one message than a turn reads."""
    most = attachment_context.MAXIMUM_ATTACHMENTS_PER_MESSAGE
    if len(files) > most:
        raise RefusedError(
            f"One message carries at most {most} files. Send fewer.", param=files[most].param
        )


__all__ = [
    "MAX_UPLOAD_BYTES",
    "Form",
    "Stored",
    "read",
    "read_form",
    "require_few",
    "store",
    "taken",
]
