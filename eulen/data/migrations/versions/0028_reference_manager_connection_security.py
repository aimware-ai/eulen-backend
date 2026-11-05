"""Reference-manager connections: sync status columns, and the stored tokens encrypted

Revision ID: 0028
Revises: 0027
Created: 2026-10-13

Two changes to `reference_manager_connections`, and the second is a data migration.

**Status a student can see.** `status` (`connected`, or `reauthorization_required` once a vendor
has revoked or refused the grant), `last_sync_at`, `last_sync_outcome` (`ok`, `rate_limited`,
`unauthorized`, `provider_error`) and the counts of the last sync. A sync used to be a queued job
whose result lived only in a worker log: a Mendeley grant that had expired failed five times and
said nothing to anyone. The columns are additive, with defaults, so the previous application runs
unchanged against them.

**The tokens are encrypted in place.** `access_token`, `access_token_secret` and `refresh_token`
held a student's standing access to their Zotero or Mendeley library as plain text. Each value is
rewritten as an AES-256-GCM envelope (`eulen/security/secretbox.py`) bound to its own row and
column, so a copy of one in another row, or in another column, does not open. Idempotent: a value
already sealed is left as it is, so a re-run, or a re-run after a partial one, is safe.

- **It needs the key.** `OAUTH_TOKEN_ENCRYPTION_KEYS` must be set in the environment that runs
  the migration. With rows to seal and no key it **refuses to run**, aborting the deploy before
  the new application starts — the alternative is a migration that reports success and leaves the
  grants readable. With no rows (a fresh database, CI) it needs nothing.
- **The application tolerates the window.** During a rolling deploy an older instance may still
  write a plain token after this has run; the new application reads either, and seals a plain one
  the next time it touches the row (`connections.load`). The migration is the guarantee, the
  runtime is the safety net.
- **The envelope and the associated data are repeated here, not imported.** A migration must
  mean the same thing after the application has changed, and `eulen/data` may import no
  functional area (the `layers` contract in `pyproject.toml` holds that, migrations
  included — D8). So this carries its own small copy of
  `eulen/security/secretbox.py`'s format, built directly on `cryptography`, and
  `tests/eulen/data/test_migrations.py` opens what it seals with the application's own code and
  the reverse, which is what keeps the two honest.

The rollback opens every sealed value back to plain text — it needs the key too — and drops the
columns. It refuses, saying why, if a sealed value cannot be opened, rather than writing
something else in its place.
"""

from __future__ import annotations

import base64
import binascii
import os
from collections.abc import Mapping, Sequence
from typing import NamedTuple

import sqlalchemy as sa
from alembic import context, op
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TOKEN_COLUMNS = ("access_token", "access_token_secret", "refresh_token")


def _context(user_id: object, vendor: str, column: str) -> str:
    """What the application binds each value to. Must equal `connections.context_for`."""
    return f"reference_manager_connections:{user_id}:{vendor}:{column}"


_PREFIX = "sealed:v1:"
"""What every sealed value begins with; vendor tokens never do."""


class _UnopenableError(ValueError):
    """A sealed value that cannot be opened with the configured keys."""


class _Keys(NamedTuple):
    keys: Mapping[str, bytes]
    primary: str


def _is_sealed(value: str) -> bool:
    return value.startswith(_PREFIX)


def _b64decode(text: str) -> bytes:
    standard = text.replace("-", "+").replace("_", "/")
    try:
        return base64.b64decode(standard + "=" * (-len(standard) % 4), validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError("not valid base64") from error


def _parse_keys(spec: str) -> _Keys:
    """`id:base64key[,id:base64key...]`; the first seals, all open (the setting's format)."""
    keys: dict[str, bytes] = {}
    primary: str | None = None
    for entry in (part.strip() for part in spec.split(",") if part.strip()):
        identifier, separator, encoded = entry.partition(":")
        identifier = identifier.strip()
        if not separator or not identifier or identifier in keys:
            raise ValueError("each key is written id:base64key, once")
        key = _b64decode(encoded.strip())
        if len(key) != 32:
            raise ValueError(f"key {identifier!r} is not 32 bytes")
        keys[identifier] = key
        primary = primary or identifier
    if primary is None:
        raise ValueError("no key was given")
    return _Keys(keys=keys, primary=primary)


def _seal(keys: _Keys, plaintext: str, context_: str) -> str:
    nonce = os.urandom(12)
    sealed = AESGCM(keys.keys[keys.primary]).encrypt(
        nonce, plaintext.encode("utf-8"), context_.encode("utf-8")
    )
    payload = base64.urlsafe_b64encode(nonce + sealed).decode("ascii").rstrip("=")
    return f"{_PREFIX}{keys.primary}:{payload}"


def _open(keys: _Keys, envelope: str, context_: str) -> str:
    identifier, separator, payload = envelope[len(_PREFIX) :].partition(":")
    key = keys.keys.get(identifier)
    if not separator or key is None:
        raise _UnopenableError("sealed under a key this process does not hold")
    try:
        raw = _b64decode(payload)
        return AESGCM(key).decrypt(raw[:12], raw[12:], context_.encode("utf-8")).decode("utf-8")
    except (InvalidTag, ValueError) as error:
        raise _UnopenableError("could not be opened") from error


def _box(*, needed: bool, action: str) -> _Keys | None:
    """The configured keys, or `None` where there is nothing to do."""
    import config

    spec = config.get_settings().oauth_token_encryption_keys
    if spec is None:
        if needed:
            raise RuntimeError(
                f"Cannot {action} the stored reference-manager tokens: OAUTH_TOKEN_ENCRYPTION_KEYS "
                "is not set in this environment. Set it (see config/base.py) and run the "
                "migration again; nothing has been changed."
            )
        return None
    try:
        return _parse_keys(spec.get_secret_value())
    except ValueError as error:
        raise RuntimeError(f"OAUTH_TOKEN_ENCRYPTION_KEYS is malformed: {error}") from error


def upgrade() -> None:
    op.add_column(
        "reference_manager_connections",
        sa.Column("status", sa.Text(), server_default="connected", nullable=False),
    )
    op.add_column(
        "reference_manager_connections",
        sa.Column("last_sync_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "reference_manager_connections", sa.Column("last_sync_outcome", sa.Text(), nullable=True)
    )
    op.add_column(
        "reference_manager_connections",
        sa.Column("last_sync_imported", sa.Integer(), nullable=True),
    )
    op.add_column(
        "reference_manager_connections",
        sa.Column("last_sync_skipped", sa.Integer(), nullable=True),
    )

    if context.is_offline_mode():
        # A script cannot read rows, so it cannot encrypt them: reviewing the SQL is not running
        # the migration. The data step happens when it is run online, with the key.
        op.execute(
            "-- 0028: stored reference-manager tokens are encrypted when this migration runs "
            "online with OAUTH_TOKEN_ENCRYPTION_KEYS set; the application also seals any plain "
            "token it reads"
        )
        return
    bind = op.get_bind()
    rows = (
        bind.execute(
            sa.text(
                "SELECT id, user_id, vendor::text AS vendor, access_token, access_token_secret, "
                "refresh_token FROM reference_manager_connections"
            )
        )
        .mappings()
        .all()
    )
    if not rows:
        return
    pending = [
        row
        for row in rows
        if any(row[c] is not None and not _is_sealed(row[c]) for c in _TOKEN_COLUMNS)
    ]
    if not pending:
        return
    box = _box(needed=True, action="encrypt")
    assert box is not None
    for row in pending:
        sealed = {
            column: _seal(box, row[column], _context(row["user_id"], row["vendor"], column))
            if row[column] is not None and not _is_sealed(row[column])
            else row[column]
            for column in _TOKEN_COLUMNS
        }
        bind.execute(
            sa.text(
                "UPDATE reference_manager_connections SET access_token = :access_token, "
                "access_token_secret = :access_token_secret, refresh_token = :refresh_token "
                "WHERE id = :id"
            ),
            {**sealed, "id": row["id"]},
        )


def downgrade() -> None:
    if context.is_offline_mode():
        op.execute(
            "-- 0028 downgrade: sealed tokens are decrypted back to plain text only when this "
            "runs online with OAUTH_TOKEN_ENCRYPTION_KEYS set; run it that way, not from a script"
        )
        _drop_columns()
        return
    bind = op.get_bind()
    rows = (
        bind.execute(
            sa.text(
                "SELECT id, user_id, vendor::text AS vendor, access_token, access_token_secret, "
                "refresh_token FROM reference_manager_connections"
            )
        )
        .mappings()
        .all()
    )
    pending = [
        row
        for row in rows
        if any(row[c] is not None and _is_sealed(row[c]) for c in _TOKEN_COLUMNS)
    ]
    if pending:
        box = _box(needed=True, action="decrypt")
        assert box is not None
        for row in pending:
            try:
                opened = {
                    column: _open(box, row[column], _context(row["user_id"], row["vendor"], column))
                    if row[column] is not None and _is_sealed(row[column])
                    else row[column]
                    for column in _TOKEN_COLUMNS
                }
            except _UnopenableError as error:
                raise RuntimeError(
                    f"A stored token for connection {row['id']} cannot be opened with the "
                    f"configured keys ({error}); the rollback stops here rather than write "
                    "anything else in its place."
                ) from error
            bind.execute(
                sa.text(
                    "UPDATE reference_manager_connections SET access_token = :access_token, "
                    "access_token_secret = :access_token_secret, refresh_token = :refresh_token "
                    "WHERE id = :id"
                ),
                {**opened, "id": row["id"]},
            )

    _drop_columns()


def _drop_columns() -> None:
    op.drop_column("reference_manager_connections", "last_sync_skipped")
    op.drop_column("reference_manager_connections", "last_sync_imported")
    op.drop_column("reference_manager_connections", "last_sync_outcome")
    op.drop_column("reference_manager_connections", "last_sync_at")
    op.drop_column("reference_manager_connections", "status")
