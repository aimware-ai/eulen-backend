"""Where a vendor credential lives, and how it leaves (§16.1, §21.6, §32.53).

**The security property these pin: a database dump is not a set of working tokens.** The
columns hold ciphertext, the plaintext never reaches a row, and the only thing that can read a
connection back is the key that wrote it. The remaining tests cover the two ways a connection
ends — a student disconnecting, and a student leaving — plus the rotation that keeps a Mendeley
grant alive past its first hour.
"""

from __future__ import annotations

import base64
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.security.secrets import KEY_BYTES, CredentialCipherError, SecretBox
from eulen.workspace.models import ReferenceManagerVendor
from eulen.workspace.reference_manager import connection

pytestmark = pytest.mark.usefixtures("database")

ACCESS = "zotero-access-token-abc123"
SECRET = "zotero-token-secret-xyz789"
REFRESH = "mendeley-refresh-token-qq77"

KEY = base64.b64encode(os.urandom(KEY_BYTES)).decode()
OTHER_KEY = base64.b64encode(os.urandom(KEY_BYTES)).decode()


def _box(encoded: str = KEY) -> SecretBox:
    return SecretBox.from_base64(encoded)


async def _user(session: AsyncSession) -> uuid.UUID:
    user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user.id


async def _raw_token(session: AsyncSession, *, user_id: uuid.UUID) -> str:
    """The stored column exactly as the database holds it — what a dump would show."""
    found = await session.execute(
        text(
            "SELECT access_token FROM reference_manager_connections "
            "WHERE user_id = :user_id AND vendor = 'zotero'"
        ),
        {"user_id": user_id},
    )
    return str(found.scalar_one())


async def test_a_stored_credential_is_ciphertext_not_the_token(session: AsyncSession) -> None:
    owner = await _user(session)

    await connection.store(
        session,
        _box(),
        user_id=owner,
        vendor=ReferenceManagerVendor.ZOTERO,
        credentials=connection.Credentials(access_token=ACCESS, access_token_secret=SECRET),
    )

    stored = await _raw_token(session, user_id=owner)
    assert stored.startswith("v1:")
    assert ACCESS not in stored
    assert SECRET not in stored


async def test_a_stored_credential_reads_back_in_the_clear(session: AsyncSession) -> None:
    owner = await _user(session)
    await connection.store(
        session,
        _box(),
        user_id=owner,
        vendor=ReferenceManagerVendor.ZOTERO,
        credentials=connection.Credentials(
            access_token=ACCESS, access_token_secret=SECRET, external_account_id="12345"
        ),
    )

    loaded = await connection.load(
        session, _box(), user_id=owner, vendor=ReferenceManagerVendor.ZOTERO
    )

    assert loaded is not None
    assert (loaded.access_token, loaded.access_token_secret) == (ACCESS, SECRET)
    assert loaded.external_account_id == "12345"


async def test_a_connection_read_with_another_key_fails_loudly(session: AsyncSession) -> None:
    """A rotated key with no re-encryption is an operator error a student must not pay for by
    having their connection quietly stop working — and it must not read as "never connected"."""
    owner = await _user(session)
    await connection.store(
        session,
        _box(),
        user_id=owner,
        vendor=ReferenceManagerVendor.ZOTERO,
        credentials=connection.Credentials(access_token=ACCESS, access_token_secret=SECRET),
    )

    with pytest.raises(CredentialCipherError):
        await connection.load(
            session, _box(OTHER_KEY), user_id=owner, vendor=ReferenceManagerVendor.ZOTERO
        )


async def test_a_connection_that_was_never_made_is_none_not_an_error(
    session: AsyncSession,
) -> None:
    owner = await _user(session)

    assert (
        await connection.load(
            session, _box(), user_id=owner, vendor=ReferenceManagerVendor.MENDELEY
        )
        is None
    )


async def test_reconnecting_replaces_the_grant(session: AsyncSession) -> None:
    """The callback and a re-connect both issue a new grant; keeping the old token beside the
    new one would leave a second live credential nothing ever revokes."""
    owner = await _user(session)
    for token in (ACCESS, "a-second-grant"):
        await connection.store(
            session,
            _box(),
            user_id=owner,
            vendor=ReferenceManagerVendor.ZOTERO,
            credentials=connection.Credentials(access_token=token, access_token_secret=SECRET),
        )

    loaded = await connection.load(
        session, _box(), user_id=owner, vendor=ReferenceManagerVendor.ZOTERO
    )

    assert loaded is not None and loaded.access_token == "a-second-grant"


async def test_disconnecting_destroys_the_only_copy_and_is_idempotent(
    session: AsyncSession,
) -> None:
    owner = await _user(session)
    await connection.store(
        session,
        _box(),
        user_id=owner,
        vendor=ReferenceManagerVendor.MENDELEY,
        credentials=connection.Credentials(
            access_token=ACCESS, refresh_token=REFRESH, expires_at=datetime.now(UTC)
        ),
    )

    assert await connection.forget(session, user_id=owner, vendor=ReferenceManagerVendor.MENDELEY)
    assert not await connection.forget(
        session, user_id=owner, vendor=ReferenceManagerVendor.MENDELEY
    )
    assert (
        await connection.load(
            session, _box(), user_id=owner, vendor=ReferenceManagerVendor.MENDELEY
        )
        is None
    )


async def test_account_deletion_removes_every_connection(session: AsyncSession) -> None:
    """§4.6 keeps a deleted account's *content*; a live authorization is not content, and
    holding one for an account that has left is a standing capability nobody asked for."""
    owner = await _user(session)
    await connection.store(
        session,
        _box(),
        user_id=owner,
        vendor=ReferenceManagerVendor.ZOTERO,
        credentials=connection.Credentials(access_token=ACCESS, access_token_secret=SECRET),
    )
    await connection.store(
        session,
        _box(),
        user_id=owner,
        vendor=ReferenceManagerVendor.MENDELEY,
        credentials=connection.Credentials(access_token=ACCESS, refresh_token=REFRESH),
    )

    departure = connection.departure()
    aftermath = await departure(session, owner, datetime.now(UTC))
    await aftermath()

    for vendor in (ReferenceManagerVendor.ZOTERO, ReferenceManagerVendor.MENDELEY):
        assert await connection.load(session, _box(), user_id=owner, vendor=vendor) is None


async def test_one_students_disconnect_leaves_the_others_connection_alone(
    session: AsyncSession,
) -> None:
    mine = await _user(session)
    theirs = await _user(session)
    for owner in (mine, theirs):
        await connection.store(
            session,
            _box(),
            user_id=owner,
            vendor=ReferenceManagerVendor.ZOTERO,
            credentials=connection.Credentials(access_token=ACCESS, access_token_secret=SECRET),
        )

    await connection.forget(session, user_id=mine, vendor=ReferenceManagerVendor.ZOTERO)

    assert (
        await connection.load(session, _box(), user_id=theirs, vendor=ReferenceManagerVendor.ZOTERO)
        is not None
    )


# -------------------------------------------------------------------- token rotation ---


def test_a_token_without_an_expiry_never_needs_refreshing() -> None:
    """Zotero's OAuth1 token is issued in a pair and does not expire; "does not expire" and
    "expires in a hundred years" are different facts."""
    credentials = connection.Credentials(access_token=ACCESS, expires_at=None)

    assert not credentials.expires_within(timedelta(minutes=5), now=datetime.now(UTC))


def test_a_token_inside_the_margin_is_refreshed_early() -> None:
    """A minute-scale margin, so a token that lapses while a sync is in flight is refreshed
    rather than sent and refused."""
    now = datetime.now(UTC)
    credentials = connection.Credentials(
        access_token=ACCESS, expires_at=now + timedelta(seconds=30)
    )

    assert credentials.expires_within(timedelta(minutes=5), now=now)


def test_a_token_well_inside_its_life_is_left_alone() -> None:
    now = datetime.now(UTC)
    credentials = connection.Credentials(access_token=ACCESS, expires_at=now + timedelta(hours=2))

    assert not credentials.expires_within(timedelta(minutes=5), now=now)


async def test_a_rotated_credential_is_stored_encrypted_too(session: AsyncSession) -> None:
    """Rotation writes a new token through the same boundary, so a refreshed grant is not the
    one row that ends up in the clear."""
    owner = await _user(session)
    await connection.store(
        session,
        _box(),
        user_id=owner,
        vendor=ReferenceManagerVendor.MENDELEY,
        credentials=connection.Credentials(
            access_token=ACCESS,
            refresh_token=REFRESH,
            expires_at=datetime.now(UTC) + timedelta(seconds=10),
        ),
    )

    await connection.store(
        session,
        _box(),
        user_id=owner,
        vendor=ReferenceManagerVendor.MENDELEY,
        credentials=connection.Credentials(
            access_token="a-rotated-access",
            refresh_token="a-rotated-refresh",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        ),
    )

    found = await session.execute(
        text(
            "SELECT access_token, refresh_token FROM reference_manager_connections "
            "WHERE user_id = :user_id"
        ),
        {"user_id": owner},
    )
    access, refresh = found.one()
    assert access.startswith("v1:") and refresh.startswith("v1:")
    assert "a-rotated-access" not in access
