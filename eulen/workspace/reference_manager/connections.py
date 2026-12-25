"""A student's connection to Zotero or Mendeley: its tokens, its health, and its end.

**The one place that seals or opens a token.** `reference_manager_connections` holds a standing
grant to a student's library, so its three token columns are AES-256-GCM envelopes
(`eulen/security/secretbox.py`) and nothing else selects them to use them: the routes, the import
jobs and the account-deletion hook all come through here. A value is bound to its own row and
column (`context_for`), so ciphertext copied elsewhere does not open.

**A connection has a health a student can see.** `status` says whether it works
(`connected`) or needs the student (`reauthorization_required`: the vendor revoked or refused the
grant), and the last sync leaves a typed outcome and counts (`SyncOutcome`). A sync is a queued
job, and its failure used to be a line in a worker log — a student whose Mendeley grant had
lapsed saw "connected" for ever and no new references.

**A connection ends cleanly.** `remove` takes the row and hands back the tokens so the caller can
revoke the grant at the vendor *after* the row is gone: the student's intent (disconnect, delete
the account) never waits on a vendor that is slow or down, and a failed revocation is reported,
not retried against a credential we no longer hold.

**Plain tokens from before encryption are tolerated and healed**, not trusted: `load` reads a
legacy value as it is and seals it the next time it touches the row, so a rolling deploy, or a
row written by the previous version after the migration, never breaks a connection and never
stays plain.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final

import httpx2
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.security.secretbox import SecretBox, SecretBoxError, is_sealed
from eulen.workspace.models import ReferenceManagerConnection, ReferenceManagerVendor
from eulen.workspace.reference_manager import zotero

logger = logging.getLogger(__name__)

ACCESS_TOKEN_SKEW: Final = timedelta(seconds=60)
"""How early before its stated expiry an access token is refreshed, so one that is about to
lapse is not sent to the vendor to be refused mid-sync."""

DEFAULT_ACCESS_TOKEN_LIFETIME: Final = timedelta(hours=1)
"""What Mendeley's own documentation states for an access token, used where a response says
nothing."""


class ConnectionStatus(StrEnum):
    """Whether a connection works."""

    CONNECTED = "connected"
    REAUTHORIZATION_REQUIRED = "reauthorization_required"
    """The vendor revoked or refused the grant. Only the student can renew it, so nothing is
    retried until they connect again."""


class SyncOutcome(StrEnum):
    """How the last sync ended — a closed set a client writes its own copy for (§26.3)."""

    OK = "ok"
    TRUNCATED = "truncated"
    """The sync is part-way through: a run wrote `reference_manager_import_max_entries`, more of
    the library remains, and the next run is already queued to read it. Said so, rather than
    showing a short library as if it were the whole of the student's own (§16.1); `ok` follows
    once the last run reaches the library's end."""

    RATE_LIMITED = "rate_limited"
    """The vendor asked us to wait. The sync is retried; this is what the student sees meanwhile."""

    UNAUTHORIZED = "unauthorized"
    """The vendor refused the grant (see `ConnectionStatus.REAUTHORIZATION_REQUIRED`)."""

    PROVIDER_ERROR = "provider_error"
    """The vendor failed or could not be reached. The sync is retried."""

    SAVE_FAILED = "save_failed"
    """The vendor answered, and what it sent could not be saved here on any attempt (§32.148).
    Entries an earlier run wrote stay; syncing again brings the rest."""

    TOKENS_UNREADABLE = "tokens_unreadable"
    """The stored tokens cannot be opened by this deployment — the key that sealed them is not
    in its ring. A deployment fact, not a lapsed grant: the connection stays `connected`, the
    student is not told to reconnect, and the next sync after the key is restored works."""


@dataclass(frozen=True, slots=True)
class Tokens:
    """A connection's secrets, open. Held only for as long as one call needs them.

    `repr=False` on every field: an exception, a log call or a debugger that formats this must
    not print a credential.
    """

    access_token: str = field(repr=False)
    access_token_secret: str | None = field(default=None, repr=False)
    refresh_token: str | None = field(default=None, repr=False)


_COLUMNS: Final = ("access_token", "access_token_secret", "refresh_token")


def context_for(user_id: uuid.UUID, vendor: ReferenceManagerVendor, column: str) -> str:
    """What a stored value is bound to: this student's row for this vendor, this column.

    Migration 0028 builds the same string for the values it seals; a test opens one with the
    other.
    """
    return f"reference_manager_connections:{user_id}:{vendor.value}:{column}"


async def find(
    session: AsyncSession,
    user_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    *,
    for_update: bool = False,
    refresh: bool = False,
) -> ReferenceManagerConnection | None:
    """The student's connection to `vendor`, or `None`.

    `refresh` overwrites a copy this session already holds with what the row holds now, which a
    read taken under a lock needs: without it the session hands back the copy it read before.
    """
    statement = select(ReferenceManagerConnection).where(
        ReferenceManagerConnection.user_id == user_id, ReferenceManagerConnection.vendor == vendor
    )
    if for_update:
        statement = statement.with_for_update()
    if refresh:
        statement = statement.execution_options(populate_existing=True)
    return (await session.execute(statement)).scalars().first()


def _seal(
    box: SecretBox,
    user_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    column: str,
    value: str | None,
) -> str | None:
    if value is None:
        return None
    return box.seal(value, context=context_for(user_id, vendor, column))


def _open(
    box: SecretBox | None,
    user_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    column: str,
    value: str | None,
) -> str | None:
    if value is None or not is_sealed(value):
        return value
    if box is None:
        raise SecretBoxError("a sealed token and no key to open it")
    return box.open(value, context=context_for(user_id, vendor, column))


def open_tokens(box: SecretBox | None, connection: ReferenceManagerConnection) -> Tokens:
    """The tokens `connection` holds, open. A plain (pre-encryption) value passes through.

    Raises `SecretBoxError` for a sealed value that cannot be opened — a key this process lacks,
    or a value that was moved or altered — which the caller treats as a connection it cannot use
    rather than as something to guess around.
    """
    access = _open(
        box, connection.user_id, connection.vendor, "access_token", connection.access_token
    )
    assert access is not None, "access_token is not nullable"
    return Tokens(
        access_token=access,
        access_token_secret=_open(
            box,
            connection.user_id,
            connection.vendor,
            "access_token_secret",
            connection.access_token_secret,
        ),
        refresh_token=_open(
            box, connection.user_id, connection.vendor, "refresh_token", connection.refresh_token
        ),
    )


def _store(
    box: SecretBox,
    connection: ReferenceManagerConnection,
    tokens: Tokens,
) -> None:
    """Write `tokens` into `connection`, sealed."""
    connection.access_token = (
        _seal(box, connection.user_id, connection.vendor, "access_token", tokens.access_token) or ""
    )
    connection.access_token_secret = _seal(
        box,
        connection.user_id,
        connection.vendor,
        "access_token_secret",
        tokens.access_token_secret,
    )
    connection.refresh_token = _seal(
        box, connection.user_id, connection.vendor, "refresh_token", tokens.refresh_token
    )


async def save(
    session: AsyncSession,
    box: SecretBox,
    *,
    user_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    tokens: Tokens,
    external_account_id: str | None = None,
    expires_at: datetime | None = None,
) -> Tokens | None:
    """Create or renew a connection: sealed tokens, `connected`, and a clean slate.

    Renewing resets the status and clears the last sync's outcome, because a student who just
    connected again has fixed whatever it was reporting. The tokens it replaced are returned, for
    the grant they carry to be revoked as `remove`'s are; `None` for a first connection.
    """
    connection = await find(session, user_id, vendor, for_update=True)
    replaced: Tokens | None = None
    if connection is None:
        connection = ReferenceManagerConnection(
            id=uuid.uuid4(), user_id=user_id, vendor=vendor, access_token=""
        )
        session.add(connection)
    else:
        replaced = _to_revoke(box, connection)
    _store(box, connection, tokens)
    connection.external_account_id = external_account_id
    connection.token_expires_at = expires_at
    connection.status = ConnectionStatus.CONNECTED.value
    connection.last_sync_outcome = None
    await session.flush()
    return replaced


async def load(
    session: AsyncSession,
    box: SecretBox | None,
    user_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    *,
    for_update: bool = False,
) -> tuple[ReferenceManagerConnection, Tokens] | None:
    """The connection and its open tokens, or `None` where the student has none.

    **Heals as it reads**: a plain legacy value, or one sealed under a key that is no longer the
    primary, is sealed under the current one before this returns. That is why a row can never
    stay plain after the application has touched it, whatever the migration did or did not reach.

    **A heal writes under the row's lock.** It writes back the tokens it read, so read without
    one it could overwrite tokens another transaction stored in between — a Mendeley refresh
    that rotated the refresh token — and bring the spent one back. Where the caller did not lock,
    the row is locked and read again first, and healed from what it then holds.
    """
    connection = await find(session, user_id, vendor, for_update=for_update)
    if connection is None:
        return None
    tokens = open_tokens(box, connection)
    if box is not None and _needs_healing(box, connection):
        if not for_update:
            connection = await find(session, user_id, vendor, for_update=True, refresh=True)
            if connection is None:
                return None
            tokens = open_tokens(box, connection)
        if _needs_healing(box, connection):
            _store(box, connection, tokens)
            await session.flush()
    return connection, tokens


def _needs_healing(box: SecretBox, connection: ReferenceManagerConnection) -> bool:
    return any(
        value is not None and box.needs_rotation(value)
        for value in (
            connection.access_token,
            connection.access_token_secret,
            connection.refresh_token,
        )
    )


async def replace_tokens(
    session: AsyncSession,
    box: SecretBox,
    connection: ReferenceManagerConnection,
    tokens: Tokens,
    *,
    expires_at: datetime | None,
) -> None:
    """Store the tokens a refresh produced — including a rotated refresh token — and when the new
    access token expires."""
    _store(box, connection, tokens)
    connection.token_expires_at = expires_at
    await session.flush()


def needs_refresh(connection: ReferenceManagerConnection, now: datetime) -> bool:
    """Whether the access token should be exchanged before it is next used.

    An unknown expiry is treated as expired: a connection stored before expiry was tracked is
    refreshed once, which is cheap, rather than trusted until a vendor refuses it.
    """
    expiry = connection.token_expires_at
    return expiry is None or expiry <= now + ACCESS_TOKEN_SKEW


async def record_sync(
    session: AsyncSession,
    user_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    outcome: SyncOutcome,
    *,
    now: datetime,
    imported: int | None = None,
    skipped: int | None = None,
    grant: str | None = None,
) -> None:
    """Leave the sync's outcome where the student can read it. A no-op for a connection that
    has since been removed, or renewed since `grant`, the stored access token the sync ran on:
    what the vendor said of the old grant is not true of the new one.

    The counts are those of a sync that wrote something: one that finished or is part-way
    through (`ok`, `truncated`), and one paused by the vendor after writing what it had read
    (`rate_limited` with counts) — so the student sees what is already in their Library rather
    than the last sync's numbers.
    """
    connection = await find(session, user_id, vendor)
    if connection is None or (grant is not None and connection.access_token != grant):
        return
    connection.last_sync_at = now
    connection.last_sync_outcome = outcome.value
    if outcome in (SyncOutcome.OK, SyncOutcome.TRUNCATED) or (
        outcome is SyncOutcome.RATE_LIMITED and imported is not None
    ):
        connection.last_sync_imported = imported
        connection.last_sync_skipped = skipped
    if outcome in (SyncOutcome.OK, SyncOutcome.TRUNCATED):
        connection.status = ConnectionStatus.CONNECTED.value
    elif outcome is SyncOutcome.UNAUTHORIZED:
        connection.status = ConnectionStatus.REAUTHORIZATION_REQUIRED.value


async def remove(
    session: AsyncSession,
    box: SecretBox | None,
    user_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
) -> Tokens | None:
    """Delete the connection, and return its open tokens so the grant can be revoked at the
    vendor. `None` if there was no connection.
    """
    connection = await find(session, user_id, vendor, for_update=True)
    if connection is None:
        return None
    tokens = _to_revoke(box, connection)
    await session.delete(connection)
    await session.flush()
    return tokens


def _to_revoke(box: SecretBox | None, connection: ReferenceManagerConnection) -> Tokens:
    """The tokens of a grant that is ending. Empty where they cannot be opened: the student's
    intent comes first, and the revocation is simply not attempted."""
    try:
        return open_tokens(box, connection)
    except SecretBoxError:
        logger.warning(
            "A connection's tokens could not be opened; it ends without revocation",
            extra={"vendor": connection.vendor.value},
        )
        return Tokens(access_token="")


async def remove_all(
    session: AsyncSession, box: SecretBox | None, user_id: uuid.UUID
) -> list[tuple[ReferenceManagerVendor, Tokens]]:
    """Every connection a student has, removed, with the tokens to revoke them by."""
    removed: list[tuple[ReferenceManagerVendor, Tokens]] = []
    for vendor in (ReferenceManagerVendor.ZOTERO, ReferenceManagerVendor.MENDELEY):
        tokens = await remove(session, box, user_id, vendor)
        if tokens is not None:
            removed.append((vendor, tokens))
    return removed


@dataclass(frozen=True, slots=True)
class VendorApplication:
    """The Zotero application credentials a revocation is signed with."""

    zotero_client_id: str | None
    zotero_client_secret: str | None


async def revoke(
    http: httpx2.AsyncClient,
    vendor: ReferenceManagerVendor,
    tokens: Tokens,
    application: VendorApplication,
) -> bool:
    """Revoke the grant at the vendor, best-effort, and say whether the vendor did.

    **Zotero** deletes the API key it issued (`DELETE /keys/<key>`). **Mendeley documents no
    revocation endpoint** — only that the refresh token "is valid indefinitely" — so deleting
    our copy is all that can be done from here, and this returns `False`: a student who wants
    Eulen's access ended at Mendeley itself removes it in their Mendeley account's connected-apps
    settings. Said plainly to the caller rather than reported as a revocation that did not happen.
    """
    if (
        vendor is not ReferenceManagerVendor.ZOTERO
        or not tokens.access_token
        or tokens.access_token_secret is None
        or application.zotero_client_id is None
        or application.zotero_client_secret is None
    ):
        return False
    return await zotero.revoke_key(
        http,
        client_id=application.zotero_client_id,
        client_secret=application.zotero_client_secret,
        credentials=zotero.ZoteroCredentials(
            access_token=tokens.access_token,
            access_token_secret=tokens.access_token_secret,
            user_id="",
        ),
    )


type Departure = Callable[
    [AsyncSession, uuid.UUID, datetime], Awaitable[Callable[[], Awaitable[None]]]
]


def departure(
    box: SecretBox | None, http: httpx2.AsyncClient, application: VendorApplication
) -> Departure:
    """The account-deletion hook (`eulen.accounts.service.register_departure`).

    A student who deletes their account has not left their Zotero key behind with us. The rows
    go in the deletion's own transaction — the credentials stop existing with the account — and
    the revocation runs after it commits, with the tokens held in memory only, so a slow vendor
    can never hold the deletion open or fail it.
    """

    async def leave(
        session: AsyncSession, user_id: uuid.UUID, at: datetime
    ) -> Callable[[], Awaitable[None]]:
        removed = await remove_all(session, box, user_id)

        async def revoke_all() -> None:
            for vendor, tokens in removed:
                try:
                    await revoke(http, vendor, tokens, application)
                except Exception:
                    logger.warning(
                        "A deleted account's grant could not be revoked",
                        exc_info=True,
                        extra={"vendor": vendor.value},
                    )

        return revoke_all

    return leave


async def rotate(session: AsyncSession, box: SecretBox) -> tuple[int, int]:
    """Seal every token under the current primary key; returns how many rows changed, and how many
    no key in the ring opens. Those are left as they are, and hold back none of the others.

    What lets an old key be retired: run it after a new key is put in front, and when it reports
    nothing left, the old one can be removed from the setting. Also seals any plain value left by
    a row the migration did not reach.
    """
    rows: Sequence[ReferenceManagerConnection] = (
        (await session.execute(select(ReferenceManagerConnection).with_for_update()))
        .scalars()
        .all()
    )
    changed = unreadable = 0
    for connection in rows:
        if not _needs_healing(box, connection):
            continue
        try:
            tokens = open_tokens(box, connection)
        except SecretBoxError:
            unreadable += 1
            continue
        _store(box, connection, tokens)
        changed += 1
    await session.flush()
    return changed, unreadable


__all__ = [
    "ACCESS_TOKEN_SKEW",
    "DEFAULT_ACCESS_TOKEN_LIFETIME",
    "ConnectionStatus",
    "Departure",
    "SyncOutcome",
    "Tokens",
    "VendorApplication",
    "context_for",
    "departure",
    "find",
    "load",
    "needs_refresh",
    "open_tokens",
    "record_sync",
    "remove",
    "remove_all",
    "replace_tokens",
    "revoke",
    "rotate",
    "save",
]
