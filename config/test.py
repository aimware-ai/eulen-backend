"""Automated-test profile (§30.3).

Identical in shape to the local profile: every external dependency is optional, so the
test suite runs on a fresh checkout with no environment configured. §29.3 requires
Postgres and Redis to be *real* services rather than stubs in CI from Phase 2 onward;
that is supplied by setting `DATABASE_URL` and `REDIS_URL` in the CI environment, not
by a default here. A default pointing at a service that may not exist would produce the
worst outcome available -- a test that silently exercises the wrong thing.

`log_level` defaults to `WARNING` so a passing run is quiet and a failing one is
readable. Tests that assert on log output configure the logger directly rather than
relying on this threshold.

**`credential_encryption_key` *is* given a default here, and that is the one exception to
"every external dependency is optional".** It is not a dependency: it is the key that
`eulen/security/secrets.py` encrypts a stored vendor credential with (§21.6), and with no key
configured the reference-manager connection is deliberately unavailable (§32.44) — so a suite
without one would exercise the *unconfigured* path in every test and never the one that ships.
The value below is a fixed, published, non-secret constant, and this class is only ever built
for `Environment.TEST`.
"""

from __future__ import annotations

from typing import ClassVar

from config.base import AppSettings, Environment, LogLevel


class TestSettings(AppSettings):
    """Settings for the automated test suite."""

    environment: ClassVar[Environment] = Environment.TEST

    log_level: LogLevel = LogLevel.WARNING

    credential_encryption_key: str | None = (
        # base64 of `b"eulen-test-credential-key-000000"` — 32 bytes, and not a secret.
        "ZXVsZW4tdGVzdC1jcmVkZW50aWFsLWtleS0wMDAwMDA="
    )
