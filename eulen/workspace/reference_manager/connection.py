"""Storing, reading and forgetting a student's vendor credentials (§16.1, §21.6, §32.53).

**One module owns the boundary between a plaintext token and a stored one.** Every read and
every write of `reference_manager_connections` goes through here, so "is this token
encrypted" is answered in one place rather than by each caller remembering to. The rows
themselves hold ciphertext (`eulen/security/secrets.py`); nothing else in the codebase
touches the token columns.

**A load that cannot decrypt is not a missing connection.** `SecretBox.decrypt` raises on a
`v1` value that will not authenticate, and this module lets that propagate: a database whose
credential key changed without a re-encryption is a fact an operator must see, and returning
`None` would look exactly like a student who never connected — silently dropping their
Library sync with no explanation anywhere.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.service import AccountDeparture, Aftermath
from eulen.security.secrets import SecretBox
from eulen.workspace.models import ReferenceManagerConnection, ReferenceManagerVendor


@dataclass(frozen=True, slots=True)
class Credentials:
    """One connection's credentials, in the clear — what a vendor adapter is handed.

    Never persisted and never logged. `expires_at` is `None` for a token that does not
    expire (Zotero's OAuth1 pair), which is why it is `None` rather than a far-future
    sentinel: "does not expire" and "expires in a hundred years" are different facts.
    """

    access_token: str
    access_token_secret: str | None = None
    refresh_token: str | None = None
    expires_at: datetime | None = None
    external_account_id: str | None = None

    def expires_within(self, margin: timedelta, *, now: datetime) -> bool:
        """Whether this token should be refreshed before it is used.

        A token with no expiry never needs one. The margin means a token that lapses while a
        sync is in flight is refreshed rather than sent and refused (`config.base`).
        """
        if self.expires_at is None:
            return False
        return self.expires_at - margin <= now


async def store(
    session: AsyncSession,
    box: SecretBox,
    *,
    user_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    credentials: Credentials,
) -> None:
    """Write one student's connection for one vendor, encrypting every secret field.

    An existing connection is replaced, which is what a re-connect and the OAuth callback
    both are: the vendor has just issued a new grant, and keeping the old token beside it
    would leave a second live credential nothing ever revokes.
    """
    encrypted_access = box.encrypt(credentials.access_token)
    encrypted_secret = (
        box.encrypt(credentials.access_token_secret)
        if credentials.access_token_secret is not None
        else None
    )
    encrypted_refresh = (
        box.encrypt(credentials.refresh_token) if credentials.refresh_token is not None else None
    )

    found = await session.execute(
        select(ReferenceManagerConnection).where(
            ReferenceManagerConnection.user_id == user_id,
            ReferenceManagerConnection.vendor == vendor,
        )
    )
    existing = found.scalars().first()
    if existing is not None:
        existing.access_token = encrypted_access
        existing.access_token_secret = encrypted_secret
        existing.refresh_token = encrypted_refresh
        existing.token_expires_at = credentials.expires_at
        existing.external_account_id = credentials.external_account_id
        await session.flush()
        return

    session.add(
        ReferenceManagerConnection(
            id=uuid.uuid4(),
            user_id=user_id,
            vendor=vendor,
            access_token=encrypted_access,
            access_token_secret=encrypted_secret,
            refresh_token=encrypted_refresh,
            token_expires_at=credentials.expires_at,
            external_account_id=credentials.external_account_id,
        )
    )
    await session.flush()


async def load(
    session: AsyncSession,
    box: SecretBox,
    *,
    user_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
) -> Credentials | None:
    """One student's decrypted credentials for one vendor, or `None` where they never
    connected. Raises `CredentialCipherError` where a stored value will not open."""
    found = await session.execute(
        select(ReferenceManagerConnection).where(
            ReferenceManagerConnection.user_id == user_id,
            ReferenceManagerConnection.vendor == vendor,
        )
    )
    row = found.scalars().first()
    if row is None:
        return None
    return Credentials(
        access_token=box.decrypt(row.access_token),
        access_token_secret=(
            box.decrypt(row.access_token_secret) if row.access_token_secret is not None else None
        ),
        refresh_token=box.decrypt(row.refresh_token) if row.refresh_token is not None else None,
        expires_at=row.token_expires_at,
        external_account_id=row.external_account_id,
    )


async def forget(
    session: AsyncSession, *, user_id: uuid.UUID, vendor: ReferenceManagerVendor
) -> bool:
    """Remove one student's connection, and say whether there was one.

    This is what a disconnect is, and what an account deletion does. Deleting the row
    destroys the only copy of the token — Eulen can no longer read that library on the
    student's behalf. It does not reach the vendor: neither Zotero nor Mendeley documents a
    programmatic revocation endpoint, and inventing one would be guessing at an API. A
    student who wants the grant itself withdrawn withdraws it at the vendor, and their
    Eulen Library keeps the entries they already imported.
    """
    removed = await session.execute(
        delete(ReferenceManagerConnection).where(
            ReferenceManagerConnection.user_id == user_id,
            ReferenceManagerConnection.vendor == vendor,
        )
    )
    await session.flush()
    return bool(getattr(removed, "rowcount", 0) or 0)


async def forget_all(session: AsyncSession, *, user_id: uuid.UUID) -> int:
    """Remove every connection a student holds — what account deletion runs (§4.6, §21.6).

    A deleted account keeps its imported entries (they are content, retained indefinitely),
    but not the live grants that could still read a reference library on its behalf.
    """
    removed = await session.execute(
        delete(ReferenceManagerConnection).where(ReferenceManagerConnection.user_id == user_id)
    )
    await session.flush()
    return int(getattr(removed, "rowcount", 0) or 0)


async def _nothing() -> None:
    return None


def departure() -> AccountDeparture:
    """The account-deletion hook that drops a student's vendor connections (§4.6, §21.6).

    Registered where the application is assembled, because `accounts` owns the deletion but
    cannot import the package that owns these rows — the same reason the study-group
    departure is a registration.

    **Deleted, not retained with the rest of the account's content.** §4.6 keeps a deleted
    account's content indefinitely, and the entries a student imported stay in their Library
    under that rule. A connection is not content: it is a live authorization to read a
    reference library on their behalf, and holding one for an account that has left is a
    standing capability nobody asked Eulen to keep. Deleting the row destroys the only copy
    of the token.
    """

    async def run(session: AsyncSession, user_id: uuid.UUID, now: datetime) -> Aftermath:
        await forget_all(session, user_id=user_id)
        return _nothing

    return run


__all__ = ["Credentials", "departure", "forget", "forget_all", "load", "store"]
