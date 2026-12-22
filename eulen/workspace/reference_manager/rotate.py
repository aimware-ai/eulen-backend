"""Seal every stored reference-manager token under the current primary key.

    python -m eulen.workspace.reference_manager.rotate

Run after putting a new key at the front of `OAUTH_TOKEN_ENCRYPTION_KEYS` (the old one stays in
the list so everything still opens). When it reports that nothing changed, no row is sealed under
the old key any more and it can be removed from the setting. Idempotent, and safe to run while the
application is serving: each row is rewritten under its own lock.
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


async def run() -> int:
    """Re-seal every row; the number of rows that changed."""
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
    changed = asyncio.run(run())
    logger.info("Reference-manager tokens re-sealed", extra={"connections_changed": changed})
    sys.exit(0)


if __name__ == "__main__":
    main()
