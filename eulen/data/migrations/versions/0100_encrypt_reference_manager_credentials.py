"""Encrypt the vendor credentials already stored, in place

Revision ID: 0100
Revises: 0023
Created: 2026-10-13

**Numbered in a range no line in flight can reach, deliberately.** Five branches are being
reviewed together and every one of them adds migrations starting at `0024` — three of them claim
`0024` itself, and one has already reached `0030`. Two different migrations sharing a revision id
is not a cosmetic clash: each would be recorded as the same `alembic_version`, so whichever was
applied second would be silently considered already applied, its tables never created, and the
failure would arrive as a runtime error on a deployed database rather than at merge.

`0100`–`0102` are therefore this line's own ids, and the merge is left a question of *ordering* —
which reparenting has to settle anyway — rather than of identity. A reviewer integrating these
branches should keep it that way: renumber rather than reuse a neighbour's id.

**A data migration, and the only one in this set whose subject is rows rather than shape.**
`reference_manager_connections` has held a student's Zotero and Mendeley tokens as plaintext
since Phase 11. They are encrypted on write from the release that introduced
`eulen/security/secrets.py`; this encrypts what is already there, using the key in
`CREDENTIAL_ENCRYPTION_KEY`.

**No schema changes, so §30.4 is satisfied by the *code* rather than by the shape.**
`SecretBox.decrypt` reads both a `v1:` value and a bare legacy one, so a row this migration
has not yet reached is still usable and a run in either order is safe. The one place the
transition is visible is a rollback: the application version that predates encryption cannot
read an encrypted row, which is why the remedy for a rollback is reconnecting the vendor —
never decrypting the column back, because a downgrade that restores plaintext tokens would
re-introduce exactly the exposure this migration removes. `downgrade` is therefore a no-op
and says so.

**Unconfigured is a no-op, not a failure.** A deployment with no key does not offer the
reference-manager connection at all (§32.44 — the connect routes refuse), so there is
nothing to encrypt with and nothing that can read a new value.

**Idempotent**, which matters because the backfill is the kind of thing an operator re-runs
after adding the key to a deployment that started without one: a value that already carries
the version prefix is left exactly as it is.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from config import get_settings
from eulen.security.secrets import SecretBox

revision: str = "0100"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SELECT = sa.text(
    "SELECT id, access_token, access_token_secret, refresh_token FROM reference_manager_connections"
)
_UPDATE = sa.text(
    "UPDATE reference_manager_connections "
    "SET access_token = :access_token, "
    "access_token_secret = :access_token_secret, "
    "refresh_token = :refresh_token "
    "WHERE id = :id"
)


def upgrade() -> None:
    settings = get_settings()
    if settings.credential_encryption_key is None:
        return
    box = SecretBox.from_base64(settings.credential_encryption_key)

    connection = op.get_bind()
    rows = connection.execute(_SELECT).mappings().all()
    for row in rows:
        connection.execute(
            _UPDATE,
            {
                "id": row["id"],
                "access_token": _sealed(box, row["access_token"]),
                "access_token_secret": _sealed(box, row["access_token_secret"]),
                "refresh_token": _sealed(box, row["refresh_token"]),
            },
        )


def _sealed(box: SecretBox, value: str | None) -> str | None:
    """`value` encrypted, or left alone where it is absent or already encrypted."""
    if value is None or SecretBox.is_encrypted(value):
        return value
    return box.encrypt(value)


def downgrade() -> None:
    """Nothing, deliberately.

    Reversing this would write working credentials back to the database in the clear. A
    rollback of the application is served by reconnecting the vendor, not by re-exposing the
    tokens (§21.6).
    """
