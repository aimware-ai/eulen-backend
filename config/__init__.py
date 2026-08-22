"""Settings loading. This package holds configuration only, never domain code.

One variable selects the profile: **`EULEN_ENV`**, one of `local`, `test` or
`production`. It is the only variable resolved outside `AppSettings`, because it
decides which `AppSettings` subclass to construct. Its own handling follows the same
two rules as every declared variable (§32.66):

- **Absent falls back to `local`**, so a fresh checkout runs (§30.3). A deployed
  environment sets it explicitly; `railway.json` does so for the `api` service.
- **Blank is an error, never a fallback.** `EULEN_ENV=""` names itself in the failure
  rather than quietly booting the local profile in production.
- **An unrecognised value is an error**, naming the three valid profiles. Silently
  treating a typo as `local` would be the same silent-fallback failure one layer up.

`get_settings()` is cached, so the environment is read once per process and the
resulting object -- frozen -- is shared. Tests that need a different profile call
`load_settings()` directly, or `get_settings.cache_clear()` between cases.
"""

from __future__ import annotations

import os
from functools import lru_cache

from config.base import (
    AppSettings,
    BlankConfigurationValueError,
    Environment,
    LogLevel,
    ServiceRole,
    WebSearchProvider,
)
from config.local import LocalSettings
from config.production import REQUIRED_IN_PRODUCTION, ProductionSettings
from config.test import TestSettings

ENVIRONMENT_VARIABLE = "EULEN_ENV"

_PROFILES: dict[Environment, type[AppSettings]] = {
    Environment.LOCAL: LocalSettings,
    Environment.TEST: TestSettings,
    Environment.PRODUCTION: ProductionSettings,
}


class UnknownEnvironmentError(ValueError):
    """`EULEN_ENV` holds a value that is not one of the three profiles."""

    def __init__(self, value: str) -> None:
        self.value = value
        valid = ", ".join(profile.value for profile in Environment)
        super().__init__(
            f"{ENVIRONMENT_VARIABLE}={value!r} is not a known profile. Valid values: {valid}."
        )


def resolve_environment() -> Environment:
    """Resolve `EULEN_ENV` to a profile, defaulting to `local` when it is absent."""
    raw = os.environ.get(ENVIRONMENT_VARIABLE)
    if raw is None:
        return Environment.LOCAL
    if not raw.strip():
        raise BlankConfigurationValueError(ENVIRONMENT_VARIABLE)
    try:
        return Environment(raw.strip())
    except ValueError as exc:
        raise UnknownEnvironmentError(raw) from exc


def load_settings(environment: Environment | None = None) -> AppSettings:
    """Construct the settings object for `environment`, reading it from `EULEN_ENV`.

    Uncached: every call re-reads the environment. `get_settings()` is the entry point
    application code uses.
    """
    profile = environment if environment is not None else resolve_environment()
    return _PROFILES[profile]()


@lru_cache(maxsize=1)
def get_settings() -> AppSettings:
    """Return the process-wide settings object, constructing it on first use."""
    return load_settings()


__all__ = [
    "ENVIRONMENT_VARIABLE",
    "REQUIRED_IN_PRODUCTION",
    "AppSettings",
    "BlankConfigurationValueError",
    "Environment",
    "LocalSettings",
    "LogLevel",
    "ProductionSettings",
    "ServiceRole",
    "TestSettings",
    "UnknownEnvironmentError",
    "WebSearchProvider",
    "get_settings",
    "load_settings",
    "resolve_environment",
]
