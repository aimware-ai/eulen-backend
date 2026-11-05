"""Settings loading. This package holds configuration only, never domain code.

One variable selects the profile: **`EULEN_ENV`**, one of `local`, `test` or
`production`. It is the only variable resolved outside `AppSettings`, because it
decides which `AppSettings` subclass to construct. Its own handling follows the same
two rules as every declared variable (§32.66):

- **Absent falls back to `local`**, so a fresh checkout runs (§30.3), **except in a hosted
  process**. Every deployed service sets it explicitly, and nothing in the repository can set it
  for them: `railway.json` carries no variables. So where the platform's own marker is present
  (`HOSTED_MARKER`), an absent value is an error naming itself. A service whose variables were
  never set refuses to start, instead of running the local profile behind a public address —
  without `REQUIRED_IN_PRODUCTION`, and with the API's internal documentation served.
- **A hosted process runs only `production`.** Where `HOSTED_MARKER` is present, a named
  `local` or `test` is refused by name as well: the marker identifies a deployed service, so
  any other profile would run it behind a public address without `REQUIRED_IN_PRODUCTION` and
  with the API's internal documentation served.
- **Blank is an error, never a fallback.** `EULEN_ENV=""` names itself in the failure
  rather than quietly booting the local profile in production.
- **An unrecognised value is an error**, naming the three valid profiles. Silently
  treating a typo as `local` would be the same silent-fallback failure one layer up.

`get_settings()` is cached, so the environment is read once per process and the
resulting object -- frozen -- is shared. Tests that need a different profile call
`load_settings()` directly, or `get_settings.cache_clear()` between cases.
"""

from __future__ import annotations

import logging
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

HOSTED_MARKER = "RAILWAY_ENVIRONMENT_ID"
"""A variable the hosting platform sets on every build and deployment it runs, and nothing sets on
a developer's machine or in CI. Railway provides it to every service
(docs.railway.com/reference/variables). The backend never acts on its value, only on its
presence, and it is not a setting: nothing an operator configures carries a vendor's name
(§32.66). A process carrying it is a deployed one, so `resolve_environment` accepts only
`production` there; every other profile, absent included, is refused. Moving platforms means
naming the new one's marker here; until then the guard is simply absent, never a false
refusal."""

logger = logging.getLogger(__name__)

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


class UnsetHostedEnvironmentError(RuntimeError):
    """A hosted process was started with no `EULEN_ENV`.

    Absent falls back to `local` so a fresh checkout runs (§30.3). A deployment falling back the
    same way would be the silent fallback §32.66 refuses: a public service running without the
    controls the production profile requires.
    """

    def __init__(self) -> None:
        super().__init__(
            f"{ENVIRONMENT_VARIABLE} is not set, and {HOSTED_MARKER} says this process is hosted. "
            f"Set {ENVIRONMENT_VARIABLE}=production on every service; a hosted process never "
            "falls back to the local profile."
        )


class NonProductionHostedEnvironmentError(RuntimeError):
    """A hosted process named a profile other than `production`.

    The marker says the process is deployed; `local` and `test` require none of the production
    variables and serve the API's internal documentation, so a public service running either is
    the silent fallback §32.66 refuses.
    """

    def __init__(self, environment: Environment) -> None:
        self.environment = environment
        super().__init__(
            f"{ENVIRONMENT_VARIABLE}={environment.value!r} names a profile that is not "
            f"production, and {HOSTED_MARKER} says this process is hosted. "
            f"Set {ENVIRONMENT_VARIABLE}=production on every service; a hosted process runs only "
            "the production profile."
        )


def resolve_environment() -> Environment:
    """Resolve `EULEN_ENV` to a profile, defaulting to `local` when it is absent outside a hosted
    process, and requiring `production` inside one."""
    raw = os.environ.get(ENVIRONMENT_VARIABLE)
    hosted = bool(os.environ.get(HOSTED_MARKER, "").strip())
    if raw is None:
        if hosted:
            raise UnsetHostedEnvironmentError
        return Environment.LOCAL
    if not raw.strip():
        raise BlankConfigurationValueError(ENVIRONMENT_VARIABLE)
    try:
        profile = Environment(raw.strip())
    except ValueError as exc:
        raise UnknownEnvironmentError(raw) from exc
    if hosted and profile is not Environment.PRODUCTION:
        raise NonProductionHostedEnvironmentError(profile)
    return profile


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


def inherited_environment(*, without_prefixes: tuple[str, ...] = ()) -> dict[str, str]:
    """This process's environment as a child process should inherit it, less every variable
    whose name begins with one of `without_prefixes`.

    For code that launches a process and must hand it the surroundings the launcher itself
    runs in (a `PATH`, a `HOME`). It is not a way to read a setting: a value this backend
    acts on is a field of `AppSettings`.
    """
    return {
        name: value for name, value in os.environ.items() if not name.startswith(without_prefixes)
    }


def described_environment(*, only_names: tuple[str, ...]) -> dict[str, str]:
    """This process's environment as a child process should inherit it, holding only the
    variables named in `only_names` that are actually set.

    The allowlist counterpart to `inherited_environment`, for a child that should hold
    *nothing* it was not explicitly granted: a strip-list enumerates what to remove and so
    grants the next variable added by default, while a name this function does not hold is
    simply absent. Prefer this whenever the child did not itself ask for its surroundings —
    in particular for one that runs code this process did not write.

    Like `inherited_environment` it is not a way to read a setting; it is a way to *not*
    hand one on. Keep `only_names` to what an interpreter needs to start (`PATH`,
    `SYSTEMROOT`), because a variable left in is one a child can act on.
    """
    return {name: os.environ[name] for name in only_names if name in os.environ}


def default_third_party_variable(name: str, value: str) -> str:
    """Point a library that reads its own environment variable at `value`, unless the
    operator set that variable already. Returns the value the library will read.

    For the variables a dependency documents and this backend does not own (`tiktoken`'s
    `TIKTOKEN_CACHE_DIR`), so the one place the process environment is touched stays `config/`.

    **Blank is treated as unset, not as an instruction.** `tiktoken` reads an empty value as
    "use no cache directory", and that branch returns before its own integrity check
    (`tiktoken/load.py`), so a deployed `TIKTOKEN_CACHE_DIR=` would turn every process into a
    downloader — the exact failure the packaged cache exists to prevent. A variable left
    empty or whitespace therefore gets the packaged directory and a warning. **Disabling the
    cache is not offered**: an operator who wants a different location names one, and it must
    contain the same verified file, while a process with no cache at all is the downloader
    this exists to prevent. The same reasoning applies to surrounding whitespace: a value of
    `" /data/cache "` names no directory either, so the value is stripped before it is used
    and written back in the stripped form.

    The effective value is returned rather than only written because the caller must check
    the file the library will read, and `config/` is the only package allowed to touch the
    environment — returning it keeps that rule true.
    """
    configured = os.environ.get(name)
    effective = configured.strip() if configured is not None else ""
    if not effective:
        if configured is not None:
            logger.warning(
                "A third-party variable was blank; using the packaged default instead",
                extra={"variable": name, "effective_value": value},
            )
        os.environ[name] = value
        return value
    if effective != configured:
        os.environ[name] = effective
    return effective


__all__ = [
    "ENVIRONMENT_VARIABLE",
    "HOSTED_MARKER",
    "REQUIRED_IN_PRODUCTION",
    "AppSettings",
    "BlankConfigurationValueError",
    "Environment",
    "LocalSettings",
    "LogLevel",
    "NonProductionHostedEnvironmentError",
    "ProductionSettings",
    "ServiceRole",
    "TestSettings",
    "UnknownEnvironmentError",
    "UnsetHostedEnvironmentError",
    "WebSearchProvider",
    "default_third_party_variable",
    "described_environment",
    "get_settings",
    "inherited_environment",
    "load_settings",
    "resolve_environment",
]
