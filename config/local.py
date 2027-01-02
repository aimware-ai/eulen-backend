"""Local development profile (§30.3).

Every external dependency is optional here, so a fresh checkout runs with no
environment configured at all: `uv sync && uv run uvicorn eulen.main:create_app --factory`
boots, serves `/health`, and reports every dependency as `not_configured` on `/health/ready`
rather than failing. §25.5 is explicit that a not-configured dependency is not a fault in a
development environment -- only in production, where it is a boot failure.

The documented fallbacks are exactly two, and both are development ergonomics rather
than substitutes for a real value:

- `log_level` defaults to `DEBUG` instead of `INFO`.
- Every credential and endpoint stays `None`, inherited from `AppSettings`.

A blank value is still a configuration error here, not a fallback (§32.66). The
fallback applies to an *absent* variable; setting `DATABASE_URL=""` locally is the same
mistake it would be in production and is reported as one.
"""

from __future__ import annotations

from typing import ClassVar

from config.base import AppSettings, Environment, LogLevel


class LocalSettings(AppSettings):
    """Settings for a developer machine."""

    environment: ClassVar[Environment] = Environment.LOCAL

    log_level: LogLevel = LogLevel.DEBUG

    kit_enabled: bool = True
