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
over their *distinct* digests across both. The tables are named rather than imported —
`accounts` sits beneath both packages that own them.
"""

from __future__ import annotations

import uuid

from sqlalchemy import column, func, literal_column, select, table, union
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors

_ATTACHMENTS = table("attachments", column("owner_user_id"), column("sha256"), column("bytes"))
_LIBRARY_ITEMS = table(
    "library_items",
    column("user_id"),
    column("kind"),
    column("sha256"),
    column("bytes"),
)


async def stored_bytes(session: AsyncSession, user_id: uuid.UUID) -> tuple[int, frozenset[str]]:
    """The bytes this student stores, and the digests they are stored under."""
    uploads = union(
        select(_ATTACHMENTS.c.sha256, _ATTACHMENTS.c.bytes).where(
            _ATTACHMENTS.c.owner_user_id == user_id
        ),
        select(_LIBRARY_ITEMS.c.sha256, _LIBRARY_ITEMS.c.bytes).where(
            _LIBRARY_ITEMS.c.user_id == user_id,
            _LIBRARY_ITEMS.c.kind == literal_column("'upload'"),
            _LIBRARY_ITEMS.c.sha256.is_not(None),
        ),
    ).subquery()
    rows = (
        await session.execute(
            select(uploads.c.sha256, func.max(uploads.c.bytes)).group_by(uploads.c.sha256)
        )
    ).all()
    return sum(int(size or 0) for _, size in rows), frozenset(str(digest) for digest, _ in rows)


async def require_room(
    session: AsyncSession, user_id: uuid.UUID, *, digest: str, size: int, allowance: int
) -> None:
    """Refuse an upload of `size` bytes under `digest` that would take the student past
    `allowance` (`errors.storage_full`). Bytes they already store under that digest are
    already counted, and add nothing."""
    stored, digests = await stored_bytes(session, user_id)
    if digest not in digests and stored + size > allowance:
        raise errors.storage_full(allowance_bytes=allowance, stored_bytes=stored)


__all__ = ["require_room", "stored_bytes"]
