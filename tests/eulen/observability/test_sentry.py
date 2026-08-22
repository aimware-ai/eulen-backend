"""Sentry: scrubbing configured before the first deploy, not after (§21.7, §32.17).

Every assertion here is about a control being in place *at initialisation*. That framing
is the point: Eulen retains conversations indefinitely (§4.6), so an error monitor
switched on before its scrubbing has already captured whatever the unscrubbed window
caught, and no later change removes it.

The `before_send` hook is read back off the initialised client rather than tested as a
loose function, so these cover the wiring as well as the logic -- a correct scrubber
that was never passed to `init` protects nothing.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
import sentry_sdk

from config import Environment, load_settings
from config.base import AppSettings
from eulen.observability.logging import build_redactor
from eulen.observability.redaction import REDACTED, Redactor
from eulen.observability.sentry import EULEN_DENYLIST, _scrub, configure_sentry

DSN = "https://public-key@sentry.invalid/1"
PROVIDER_KEY = "di-key-4f9c2a7b1e8d6035"


@pytest.fixture(autouse=True)
def shut_sentry_down() -> Iterator[None]:
    """Leave no initialised client behind for the next test, or the next test file."""
    yield
    sentry_sdk.init(dsn=None)


@pytest.fixture
def redactor() -> Redactor:
    return Redactor(secret_values=[PROVIDER_KEY])


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> AppSettings:
    monkeypatch.setenv("SENTRY_DSN", DSN)
    monkeypatch.setenv("SENTRY_RELEASE", "phase-1")
    return load_settings(Environment.LOCAL)


def _options() -> dict[str, Any]:
    client = sentry_sdk.get_client()
    return dict(client.options)


# ------------------------------------------------------------------ initialisation ---


def test_without_a_dsn_nothing_is_initialised() -> None:
    """The correct local and test default: silence rather than a pretence of reporting."""
    settings = load_settings(Environment.LOCAL)

    assert configure_sentry(settings, build_redactor(settings)) is False


def test_with_a_dsn_the_client_is_initialised(configured: AppSettings) -> None:
    assert configure_sentry(configured, build_redactor(configured)) is True
    assert sentry_sdk.get_client().is_active()


def test_the_environment_and_release_are_attached(configured: AppSettings) -> None:
    configure_sentry(configured, build_redactor(configured))

    options = _options()

    assert options["environment"] == "local"
    assert options["release"] == "phase-1"


# --------------------------------------------------------------- the four controls ---


def test_default_pii_is_never_sent(configured: AppSettings) -> None:
    configure_sentry(configured, build_redactor(configured))
    assert _options()["send_default_pii"] is False


def test_request_bodies_are_never_attached(configured: AppSettings) -> None:
    """A request body is a student's message (§25.1)."""
    configure_sentry(configured, build_redactor(configured))
    assert _options()["max_request_body_size"] == "never"


def test_an_event_scrubber_is_installed_with_eulen_names(configured: AppSettings) -> None:
    configure_sentry(configured, build_redactor(configured))

    scrubber = _options()["event_scrubber"]

    assert scrubber is not None
    assert scrubber.recursive is True
    for name in EULEN_DENYLIST:
        assert name in scrubber.denylist
    assert "password" in scrubber.denylist, "Sentry's own defaults are kept, not replaced"


def test_both_hooks_are_installed(configured: AppSettings) -> None:
    configure_sentry(configured, build_redactor(configured))

    options = _options()

    assert callable(options["before_send"])
    assert callable(options["before_breadcrumb"])


# -------------------------------------------------------------- the same scrubbing ---


def test_the_installed_hook_scrubs_a_live_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    """§25.1: Sentry receives errors with the same scrubbing the logs get."""
    monkeypatch.setenv("SENTRY_DSN", DSN)
    monkeypatch.setenv("INFERENCE_API_KEY", PROVIDER_KEY)
    settings = load_settings(Environment.LOCAL)
    configure_sentry(settings, build_redactor(settings))

    before_send = _options()["before_send"]
    event = {
        "exception": {"values": [{"type": "RuntimeError", "value": f"401 using {PROVIDER_KEY}"}]}
    }

    scrubbed = before_send(event, {})

    assert scrubbed["exception"]["values"][0]["value"] == f"401 using {REDACTED}"


def test_credential_keys_are_redacted_anywhere(redactor: Redactor) -> None:
    event = {"request": {"headers": {"Authorization": "Bearer abcdefghijkl"}}}

    assert _scrub(event, redactor, in_eulen_section=False) == {
        "request": {"headers": {"Authorization": REDACTED}}
    }


def test_content_keys_are_redacted_inside_eulen_sections(redactor: Redactor) -> None:
    event = {"extra": {"content": "شرح قوانين نيوتن", "thread_id": "abc"}}

    assert _scrub(event, redactor, in_eulen_section=False) == {
        "extra": {"content": REDACTED, "thread_id": "abc"}
    }


def test_content_keys_are_redacted_below_an_eulen_section(redactor: Redactor) -> None:
    event = {"contexts": {"turn": {"prompt": "explain Newton's laws"}}}

    assert _scrub(event, redactor, in_eulen_section=False) == {
        "contexts": {"turn": {"prompt": REDACTED}}
    }


def test_sentrys_own_structure_survives(redactor: Redactor) -> None:
    """Redacting Sentry's `message` key would erase the error while protecting nothing.

    §25.1 already forbids putting content into a log message or an exception string, so
    there is nothing there to protect -- and an event whose title is `[redacted]` is an
    error monitor that reports that something went wrong and refuses to say what.
    """
    event = {"logentry": {"message": "Readiness probe failed"}}

    assert _scrub(event, redactor, in_eulen_section=False) == {
        "logentry": {"message": "Readiness probe failed"}
    }


def test_the_walk_is_bounded(redactor: Redactor) -> None:
    node: dict[str, Any] = {"leaf": PROVIDER_KEY}
    for _ in range(40):
        node = {"nested": node}

    assert PROVIDER_KEY not in repr(_scrub(node, redactor, in_eulen_section=False))


def test_lists_are_walked(redactor: Redactor) -> None:
    event = {"exception": {"values": [{"value": PROVIDER_KEY}]}}

    scrubbed = _scrub(event, redactor, in_eulen_section=False)

    assert scrubbed["exception"]["values"][0]["value"] == REDACTED
