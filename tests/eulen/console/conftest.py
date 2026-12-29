"""The console under test, with Google and the Eulen API answered by `world.py`."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from config.console import ConsoleSettings
from eulen.console.main import create_app
from tests.eulen.console.world import (
    Api,
    Google,
    World,
    console_settings,
    sign_in,
    signing_key,
)

type Launch = Callable[[ConsoleSettings], AbstractContextManager[TestClient]]


@pytest.fixture(autouse=True)
def no_console_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove the console's own variables, as `isolated_environment` removes the backend's:
    a developer's shell must not decide what these tests see."""
    for name in ConsoleSettings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.fixture(scope="session")
def google_key() -> rsa.RSAPrivateKey:
    """One RSA key for the run: generating one per test is most of what a test would cost."""
    return signing_key()


@pytest.fixture
def google(google_key: rsa.RSAPrivateKey) -> Google:
    return Google(google_key)


@pytest.fixture
def api() -> Api:
    return Api()


@pytest.fixture
def launch(google: Google, api: Api) -> Launch:
    """Start a console with the given settings, as a browser at its public address sees it."""

    @contextmanager
    def started(settings: ConsoleSettings) -> Iterator[TestClient]:
        app = create_app(settings, transport=World(google, api))
        with TestClient(
            app, base_url=settings.console_public_url, follow_redirects=False
        ) as client:
            yield client

    return started


@pytest.fixture
def console(launch: Launch) -> Iterator[TestClient]:
    """A console with one staff member on its allowlist, and nobody signed in."""
    with launch(console_settings()) as client:
        yield client


@pytest.fixture
def signed_in(console: TestClient, google: Google) -> TestClient:
    """That console, with its staff member signed in."""
    sign_in(console, google)
    return console
