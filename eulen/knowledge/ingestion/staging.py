"""A student's own copy of an upload that has not been read yet, and which action it is read for
(§7.6, §7.7).

Apart from `upload.py`, which reads and charges for it, because a chat turn and an erasure need only
the copy: importing this loads no ingestion pipeline and nothing of an account's.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Final

from eulen.data.objects import ObjectStorage, StoragePrefix, named_key, sha256_digest
from eulen.knowledge.ingestion.registry import SIGNATURE_BYTES, by_mime, signature_matches

READING: Final = "reading:"
"""What an upload's `ingest_engine` starts with until an engine has read it. No engine's name
does."""


def reading_for(action: uuid.UUID) -> str:
    """`ingest_engine` while an upload is read for `action`, the reservation it was sent under."""
    return f"{READING}{action}"


def read_for(ingest_engine: str | None) -> uuid.UUID | None:
    """The reservation an upload is being read for, or was when it failed. `None` once an engine has
    read it, and for one a release that recorded none left."""
    if ingest_engine is None or not ingest_engine.startswith(READING):
        return None
    return uuid.UUID(ingest_engine.removeprefix(READING))


def staged_key(subject_id: uuid.UUID) -> str:
    """Where a student's own copy of one upload waits to be read.

    Named by the upload's row, so only the student whose row it is was ever given a URL to it, and
    kept under `tmp/`, whose objects the bucket deletes after a day."""
    return named_key(StoragePrefix.TEMPORARY, str(subject_id))


async def declared_copy(
    storage: ObjectStorage, subject_id: uuid.UUID, *, mime: str, sha256: str
) -> bytes:
    """A student's own copy of an image that has not been read yet, held to what they declared of
    it. Raises `ValueError` where it is another file.

    Told by its declared type's own signature, never by `sniff`, which opens a container to learn
    what it holds: a request waits for this, and a container can take seconds to open."""
    data = await storage.get(staged_key(subject_id))
    entry = by_mime(mime)
    if entry is None or not signature_matches(entry, data[:SIGNATURE_BYTES]):
        raise ValueError("the bytes are not of the declared type")
    if await asyncio.to_thread(sha256_digest, data) != sha256:
        raise ValueError("the bytes are not the ones declared")
    return data


__all__ = ["READING", "declared_copy", "read_for", "reading_for", "staged_key"]
