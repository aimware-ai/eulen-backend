"""Serialising two requests that are about to write the same thing (§32.22, §18.5).

**The race the first one exists to close.** A presigned upload is keyed on the file's
SHA-256, so "has this student already uploaded these bytes" is a *read followed by a write*:
two simultaneous `POST`s for one file both read "no", both reserve a hold, both insert, and
the student pays for two ingestions of one file. Both doors — a chat attachment and a
Library upload — have that shape (`chat/attachment_router.py`, `workspace/library_router.py`).

A unique index stops the second *row*, but by then a reservation has been taken and a presigned
URL handed out, so it stops it by turning a benign double-tap into a `500` and a wasted hold.
A transaction-scoped advisory lock taken **before the read** closes the window instead: the
second request waits for the first to commit, then sees its row and takes the ordinary
"already uploaded" path, having reserved nothing.

**The second one is an admission.** `CreditService.reserve` counts the student's actions in
flight and then inserts one, which is the same read-then-write shape, and it cannot use the
`users` row for it: the callers that reserve — Council, Deep Research, memory's ceiling —
already hold that row in *their* transaction, so a reservation taking it from a transaction
of its own would wait for a commit that is waiting for the reservation. A lock keyed on the
student and on nothing else has no such cycle, and it serialises exactly the same set.

**The third is a redemption** (§19.6, §32.101). "Does this student already hold a seat that is
still paid for" is checked and then a key is claimed, and a student with no `subscriptions` row
yet — every new account — has no row to lock across the two: two keys redeemed at the same
moment both passed the check and both consumed a seat, leaving one referenced by nothing.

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
import uuid
from typing import Final

from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

NAMESPACE: Final = "eulen.content-address"
"""What this application's content-address locks are about, so they cannot collide with
another user's of the same database. Advisory locks share one 64-bit space with everything
else connected to that server, including a `psql` session's and a neighbour's job queue."""

ADMISSION_NAMESPACE: Final = "eulen.metering-admission"
"""The same, for the one lock that is about a student's admissions rather than their bytes.

A namespace of its own rather than a differently-shaped part under `NAMESPACE`: the two
locks answer different questions and neither may ever be mistaken for the other, which is a
property of the key derivation and not of what the callers happen to pass."""


REDEMPTION_NAMESPACE: Final = "eulen.seat-redemption"
"""The same, for one student's activation-key redemptions — a third question, so a third
namespace."""


def _key(namespace: str, *parts: str) -> int:
    """The signed 64-bit advisory-lock key for these parts under this namespace.

    Derived here rather than by Postgres's own `hashtext`, so the key does not depend on a
    server version, is identical in a test and in production, and can be asserted in a unit
    test without a database. Nothing depends on the *value*: two callers naming the same parts
    must land on the same number, and that is the whole requirement.
    """
    joined = "\x1f".join((namespace, *parts))
    digest = hashlib.blake2b(joined.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def content_address_key(*parts: str) -> int:
    """The advisory-lock key for these content-address parts — stable, and only compared
    against itself."""
    return _key(NAMESPACE, *parts)


def admission_key(user_id: uuid.UUID | str) -> int:
    """The advisory-lock key for one student's admissions."""
    return _key(ADMISSION_NAMESPACE, str(user_id))


def redemption_key(user_id: uuid.UUID | str) -> int:
    """The advisory-lock key for one student's key redemptions."""
    return _key(REDEMPTION_NAMESPACE, str(user_id))


async def _lock(session: AsyncSession, key: int) -> None:
    """Take this transaction's advisory lock and hold it until the transaction ends.

    The two int4 form is deliberately not used: a 64-bit key has one namespace rather than two,
    so there is no way for a caller to pass a collision-prone pair.

    **Called inside the transaction that reads and then writes**, never in a separate one — a
    lock released before the write protects nothing.
    """
    await session.execute(sql_text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


async def lock_content_address(session: AsyncSession, *parts: str) -> None:
    """Take this transaction's lock for these content-address parts."""
    await _lock(session, content_address_key(*parts))


async def lock_admission(session: AsyncSession, user_id: uuid.UUID | str) -> None:
    """Take this transaction's lock for one student's admissions.

    Held across the count of actions in flight and the insert that adds one, so the two are
    a single decision per student (`eulen.accounts.credits.reserve`).
    """
    await _lock(session, admission_key(user_id))


async def lock_redemption(session: AsyncSession, user_id: uuid.UUID | str) -> None:
    """Take this transaction's lock for one student's key redemptions, so a check that they
    hold no seat and the claim of a new one are a single decision (`billing.router`)."""
    await _lock(session, redemption_key(user_id))


__all__ = [
    "ADMISSION_NAMESPACE",
    "NAMESPACE",
    "REDEMPTION_NAMESPACE",
    "admission_key",
    "content_address_key",
    "lock_admission",
    "lock_content_address",
    "lock_redemption",
    "redemption_key",
]
