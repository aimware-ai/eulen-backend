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
"""

from __future__ import annotations

from typing import ClassVar

from config.base import AppSettings, Environment, LogLevel


class TestSettings(AppSettings):
    """Settings for the automated test suite."""

    environment: ClassVar[Environment] = Environment.TEST

    log_level: LogLevel = LogLevel.WARNING

    kit_enabled: bool = True
