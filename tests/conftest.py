"""Shared fixtures.

Two of these are autouse and both exist to stop one test's state reaching another:

- `isolated_environment` removes every declared variable from `os.environ` before each
  test. Without it the suite's result would depend on the developer's own shell -- a
  machine with `DATABASE_URL` exported would silently pass a test asserting that an
  unset variable falls back, which is precisely the assertion that must not be faked.
- `isolated_registry` empties the health registry, which is process-wide by design
  (§25.5) and would otherwise carry registrations between cases.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from config import ENVIRONMENT_VARIABLE, Environment, load_settings
from config.base import AppSettings
from eulen.main import create_app
from eulen.observability.health import registry

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent

_DECLARED_VARIABLES = tuple(name.upper() for name in AppSettings.model_fields)


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove every variable the backend declares, plus the profile selector."""
    for name in (*_DECLARED_VARIABLES, ENVIRONMENT_VARIABLE):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def isolated_registry() -> Iterator[None]:
    """Empty the process-wide dependency registry around each test."""
    registry.clear()
    yield
    registry.clear()


@pytest.fixture
def settings() -> AppSettings:
    """Settings for the `test` profile, built from a cleaned environment."""
    return load_settings(Environment.TEST)


@pytest.fixture
def client(settings: AppSettings) -> Iterator[TestClient]:
    """A client against an application built from the `test` profile."""
    with TestClient(create_app(settings)) as test_client:
        yield test_client
