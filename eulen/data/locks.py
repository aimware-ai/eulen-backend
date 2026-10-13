"""Serialising two requests that are about to write the same content address (§32.22).

**The race this exists to close.** A presigned upload is keyed on the file's SHA-256, so "has
this student already uploaded these bytes" is a *read followed by a write*: two simultaneous
`POST`s for one file both read "no", both reserve a hold, both insert, and the student pays for
two ingestions of one file. Both doors — a chat attachment and a Library upload — have that
shape (`chat/attachment_router.py`, `workspace/library_router.py`).

A unique index stops the second *row*, but by then a reservation has been taken and a presigned
URL handed out, so it stops it by turning a benign double-tap into a `500` and a wasted hold.
A transaction-scoped advisory lock taken **before the read** closes the window instead: the
second request waits for the first to commit, then sees its row and takes the ordinary
"already uploaded" path, having reserved nothing.

**Why `pg_advisory_xact_lock` rather than `SELECT … FOR UPDATE`.** There is no row to lock yet —
the whole point is that neither request has inserted one. An advisory lock is the only thing in
Postgres that serialises a *predicate* rather than a row, and the `xact` form releases it with
the transaction that took it, so there is no unlock path to forget and a worker that dies
mid-request leaves nothing held.

**The index is still the invariant; this only makes the race deterministic.** A writer that
never takes this lock — a migration, a backfill, a future endpoint — is refused by the
constraint, which is why the two are added together (`migrations/versions/0030_*`) rather than
either alone.
"""

from __future__ import annotations

import hashlib
from typing import Final

from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

NAMESPACE: Final = "eulen.content-address"
"""What this application's advisory locks are about, so they cannot collide with another
user's of the same database. Advisory locks share one 64-bit space with everything else
connected to that server, including a `psql` session's and a neighbour's job queue."""


def content_address_key(*parts: str) -> int:
    """The signed 64-bit advisory-lock key for these parts — stable, and only compared
    against itself.

    Derived here rather than by Postgres's own `hashtext`, so the key does not depend on a
    server version, is identical in a test and in production, and can be asserted in a unit
    test without a database. Nothing depends on the *value*: two callers naming the same parts
    must land on the same number, and that is the whole requirement.
    """
    joined = "\x1f".join((NAMESPACE, *parts))
    digest = hashlib.blake2b(joined.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


async def lock_content_address(session: AsyncSession, *parts: str) -> None:
    """Take this transaction's lock for these parts and hold it until the transaction ends.

    The two int4 form is deliberately not used: a 64-bit key has one namespace rather than two,
    so there is no way for a caller to pass a collision-prone pair.

    **Called inside the transaction that reads and then writes**, never in a separate one — a
    lock released before the write protects nothing.
    """
    await session.execute(
        sql_text("SELECT pg_advisory_xact_lock(:key)"), {"key": content_address_key(*parts)}
    )


__all__ = ["NAMESPACE", "content_address_key", "lock_content_address"]
