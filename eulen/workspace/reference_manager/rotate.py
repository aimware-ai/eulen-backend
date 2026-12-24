"""Seal every stored reference-manager token under the current primary key.

    python -m eulen.workspace.reference_manager.rotate

Run after putting a new key at the front of `OAUTH_TOKEN_ENCRYPTION_KEYS` (the old one stays in
the list so everything still opens). When it reports that nothing changed, no row is sealed under
the old key any more and it can be removed from the setting. Idempotent, and safe to run while the
application is serving: the rows are locked until it finishes, so a sync waits for it.

A row that no key in the setting opens is left as it is, counted, and makes the command fail: its
key is missing, and until that is put back its student's syncs end as `tokens_unreadable`.
"""

from __future__ import annotations

import asyncio
import logging
import sys

from config import get_settings
from eulen.data.engine import Database
from eulen.observability import configure_observability
from eulen.security.secretbox import SecretBoxError, parse_keys
from eulen.workspace.reference_manager import connections

logger = logging.getLogger(__name__)


async def run() -> tuple[int, int]:
    """Re-seal every row; how many changed, and how many could not be opened."""
    settings = get_settings()
    spec = settings.oauth_token_encryption_keys
    if spec is None:
        raise SystemExit("OAUTH_TOKEN_ENCRYPTION_KEYS is not set; there is nothing to seal with.")
    try:
        box = parse_keys(spec.get_secret_value())
    except SecretBoxError as error:
        raise SystemExit(f"OAUTH_TOKEN_ENCRYPTION_KEYS is malformed: {error}") from error
    database = Database(settings)
    try:
        async with database.session() as session:
            return await connections.rotate(session, box)
    finally:
        await database.dispose()


def main() -> None:
    # The process's own JSON logging, so what the run reports — every field — is printed.
    configure_observability(get_settings())
    changed, unreadable = asyncio.run(run())
    logger.info(
        "Reference-manager tokens re-sealed",
        extra={"connections_changed": changed, "connections_unreadable": unreadable},
    )
    sys.exit(1 if unreadable else 0)


if __name__ == "__main__":
    main()
