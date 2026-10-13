"""Reference-manager connections: sync status columns, and the stored tokens encrypted

Revision ID: 0025
Revises: 0024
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
- **The associated data is repeated here, not imported**, because a migration must mean the same
  thing after the application has changed. `tests/eulen/workspace/reference_manager/
  test_connection_migration.py` opens what this seals with the application's own code, which is
  what keeps the two honest.

The rollback opens every sealed value back to plain text — it needs the key too — and drops the
columns. It refuses, saying why, if a sealed value cannot be opened, rather than writing
something else in its place.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from eulen.security.secretbox import SecretBox, SecretBoxError, is_sealed, parse_keys

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TOKEN_COLUMNS = ("access_token", "access_token_secret", "refresh_token")


def _context(user_id: object, vendor: str, column: str) -> str:
    """What the application binds each value to. Must equal `connections.context_for`."""
    return f"reference_manager_connections:{user_id}:{vendor}:{column}"


def _box(*, needed: bool, action: str) -> SecretBox | None:
    """The configured `SecretBox`, or `None` where there is nothing to do."""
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
        return parse_keys(spec.get_secret_value())
    except SecretBoxError as error:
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
        if any(row[c] is not None and not is_sealed(row[c]) for c in _TOKEN_COLUMNS)
    ]
    if not pending:
        return
    box = _box(needed=True, action="encrypt")
    assert box is not None
    for row in pending:
        sealed = {
            column: box.seal(row[column], context=_context(row["user_id"], row["vendor"], column))
            if row[column] is not None and not is_sealed(row[column])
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
        row for row in rows if any(row[c] is not None and is_sealed(row[c]) for c in _TOKEN_COLUMNS)
    ]
    if pending:
        box = _box(needed=True, action="decrypt")
        assert box is not None
        for row in pending:
            try:
                opened = {
                    column: box.open(
                        row[column], context=_context(row["user_id"], row["vendor"], column)
                    )
                    if row[column] is not None and is_sealed(row[column])
                    else row[column]
                    for column in _TOKEN_COLUMNS
                }
            except SecretBoxError as error:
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

    op.drop_column("reference_manager_connections", "last_sync_skipped")
    op.drop_column("reference_manager_connections", "last_sync_imported")
    op.drop_column("reference_manager_connections", "last_sync_outcome")
    op.drop_column("reference_manager_connections", "last_sync_at")
    op.drop_column("reference_manager_connections", "status")
