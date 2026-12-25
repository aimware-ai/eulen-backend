"""What one student stores, against the storage allowance every account has (§4.3, §18.9).

**Why an allowance exists at all.** Processing an upload is charged exactly, but storing it is
not an action: the bytes are billed by the object store every month for as long as they are
kept, and they are kept indefinitely (§4.6). A hold is refunded down to what processing cost,
so a file that is cheap to process — a large PDF with little text — costs its uploader almost
nothing while its storage accrues to Eulen forever. Without a bound on the total, storage is
the one cost in the product nothing limits.

**One allowance for every tier, never an upgrade prompt** — confirmed product policy (founder,
2026-09-28). §7.6's per-file cap carries a founder decision that it has "no tier multiplier"
and "never becomes an upgrade prompt" (`eulen.accounts.errors.ATTACHMENT_TOO_LARGE`); the
aggregate follows the same rule, so the allowance is a cost bound rather than an entitlement
a plan sells.

**Counted by content, once.** Uploads are content-addressed (§32.22): the same bytes in a
chat attachment and a Library upload are one stored object, so a student's usage is the sum
over their *distinct* digests across both. An upload that failed stored nothing, and counts for
nothing.

**A file removed from the Library stops counting** (founder, 2026-12-25), though it is kept
(§4.6) and Eulen goes on paying for it: removing is a student's one way to make room, and a
full account would otherwise stay full for good. Bringing it back takes the room again
(`workspace.library.restore_item`). A chat attachment counts for as long as it exists: it stays
part of the student's own material, and nothing takes it out.

The tables are named rather than imported — `accounts` sits beneath both packages that own them.
"""

from __future__ import annotations

import uuid

from sqlalchemy import (
    ColumnClause,
    column,
    exists,
    func,
    literal_column,
    select,
    table,
    union,
)
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors

_ATTACHMENTS = table(
    "attachments",
    column("owner_user_id"),
    column("sha256"),
    column("bytes"),
    column("ingest_status"),
    column("storage_key"),
)
_LIBRARY_ITEMS = table(
    "library_items",
    column("user_id"),
    column("kind"),
    column("sha256"),
    column("bytes"),
    column("ingest_status"),
    column("storage_key"),
    column("deleted_at"),
)
_FAILED: ColumnClause[str] = literal_column("'failed'")


async def stored_bytes(session: AsyncSession, user_id: uuid.UUID) -> dict[str, int]:
    """The files this student stores and has not removed, or is sending: the size of each, by
    its digest."""
    uploads = union(
        select(_ATTACHMENTS.c.sha256, _ATTACHMENTS.c.bytes).where(
            _ATTACHMENTS.c.owner_user_id == user_id,
            _ATTACHMENTS.c.ingest_status != _FAILED,
        ),
        select(_LIBRARY_ITEMS.c.sha256, _LIBRARY_ITEMS.c.bytes).where(
            _LIBRARY_ITEMS.c.user_id == user_id,
            _LIBRARY_ITEMS.c.kind == literal_column("'upload'"),
            _LIBRARY_ITEMS.c.ingest_status != _FAILED,
            _LIBRARY_ITEMS.c.deleted_at.is_(None),
        ),
    ).subquery()
    rows = await session.execute(
        select(uploads.c.sha256, func.max(uploads.c.bytes)).group_by(uploads.c.sha256)
    )
    return {str(digest): int(size) for digest, size in rows}


async def require_room(
    session: AsyncSession, user_id: uuid.UUID, *, digest: str, size: int, allowance: int
) -> None:
    """Refuse an upload of `size` bytes under `digest` that would take the student past
    `allowance` (`errors.storage_full`). Bytes they already store under that digest are
    already counted, and add nothing."""
    files = await stored_bytes(session, user_id)
    stored = sum(files.values())
    added = size - files.get(digest, 0)
    if added > 0 and stored + added > allowance:
        raise errors.storage_full(allowance_bytes=allowance, stored_bytes=stored)


async def still_named(session: AsyncSession, key: str) -> bool:
    """Whether any upload, whoever's it is, still names the stored object at `key`.

    Asked before a shared object is deleted: these two tables are the only ones that ever name
    an `att/` key."""
    return bool(
        await session.scalar(
            select(
                exists().where(_ATTACHMENTS.c.storage_key == key)
                | exists().where(_LIBRARY_ITEMS.c.storage_key == key)
            )
        )
    )


__all__ = ["require_room", "still_named", "stored_bytes"]
