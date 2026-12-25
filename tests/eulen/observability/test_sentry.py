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

import json
import uuid
from collections.abc import Iterator
from enum import Enum
from typing import Any

import httpx2
import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope

from config import Environment, load_settings
from config.base import AppSettings
from eulen.observability.logging import build_redactor
from eulen.observability.redaction import REDACTED, Redactor
from eulen.observability.sentry import EULEN_DENYLIST, _scrub, configure_sentry

DSN = "https://public-key@sentry.invalid/1"
PROVIDER_KEY = "di-key-4f9c2a7b1e8d6035"


class _Field(Enum):
    """A non-string key, which is what a diagnostic payload may carry."""

    API_KEY = "api_key"


def _shut_sentry_down() -> None:
    """Close the active client and install the SDK's non-recording client in its place.

    Not `init(dsn=None)`, which is not "no client": a `None` DSN falls back to the `SENTRY_DSN`
    environment variable, which a case's `monkeypatch` still holds while the fixture below tears
    down, so that reset built a live `sentry.invalid` client. The last one outlived the module and
    reported every later test on its xdist worker, until its exit flush wrote urllib3's retry
    warnings to streams pytest had already closed ("--- Logging error ---" at the end of every CI
    run)."""
    sentry_sdk.get_client().close(timeout=0)
    sentry_sdk.get_global_scope().set_client(None)


@pytest.fixture(autouse=True)
def shut_sentry_down() -> Iterator[None]:
    """Leave no initialised client behind for the next test, or the next test file."""
    yield
    _shut_sentry_down()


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


def test_the_reset_leaves_no_client_while_the_environment_still_names_a_dsn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The state every case that sets `SENTRY_DSN` hands its teardown."""
    monkeypatch.setenv("SENTRY_DSN", DSN)
    sentry_sdk.init(dsn=DSN)

    _shut_sentry_down()

    assert not sentry_sdk.get_client().is_active()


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


def test_a_non_string_key_is_classified_by_its_text(redactor: Redactor) -> None:
    """The same normalization the log formatter uses, so both paths agree.

    A non-string key used to be read as `""` — never matching a credential or content name
    and colliding with every other non-string key in the same mapping.
    """
    identifier = uuid.UUID("01998f0e-0000-4000-8000-000000000001")
    event = {"extra": {_Field.API_KEY: PROVIDER_KEY, identifier: "value", 7: "seven"}}

    assert _scrub(event, redactor, in_eulen_section=False) == {
        "extra": {"api_key": REDACTED, str(identifier): "value", "7": "seven"}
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


def test_tuples_are_walked(redactor: Redactor) -> None:
    """`logentry.params` and `extra` values are not all lists, and a tuple skipped the walk."""
    event = {"logentry": {"params": ("failed with", PROVIDER_KEY)}}

    scrubbed = _scrub(event, redactor, in_eulen_section=False)

    assert scrubbed["logentry"]["params"] == ["failed with", REDACTED]


def test_sets_are_walked(redactor: Redactor) -> None:
    """A breadcrumb's `data` is scrubbed before the SDK serialises it, and a set is a
    container it will send -- as a list, with every string in it unredacted, if the walk
    skips the type. The same gap the tuple branch closed, one container along."""
    event = {"logentry": {"params": {"failed with", PROVIDER_KEY}}}

    scrubbed = _scrub(event, redactor, in_eulen_section=False)

    assert set(scrubbed["logentry"]["params"]) == {"failed with", REDACTED}


# ------------------------------------------------- frames, breadcrumbs and their data ---


def test_stack_frame_locals_are_redacted_by_content_name(redactor: Redactor) -> None:
    """The SDK attaches a frame's local variables to a stack trace by default (§21.7).

    `vars` was outside every content-bearing section, so a local named `content` -- a
    student's message, in the frame that handled it -- was walked as a plain string and
    sent as it was.
    """
    event = {
        "exception": {
            "values": [
                {
                    "type": "ValueError",
                    "stacktrace": {
                        "frames": [
                            {
                                "function": "answer",
                                "vars": {"content": "شرح قوانين نيوتن", "thread_id": "abc"},
                            }
                        ]
                    },
                }
            ]
        }
    }

    scrubbed = _scrub(event, redactor, in_eulen_section=False)

    frame = scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0]
    assert frame["vars"] == {"content": REDACTED, "thread_id": "abc"}


def test_breadcrumb_data_is_redacted_by_content_name(redactor: Redactor) -> None:
    """A breadcrumb's `data` is what it recorded about its own operation, and it too was
    outside every section."""
    crumb = {
        "type": "http",
        "message": "GET https://provider.test/v1",
        "data": {"query": "what is mitosis?", "status_code": 200},
    }

    assert _scrub(crumb, redactor, in_eulen_section=False) == {
        "type": "http",
        "message": "GET https://provider.test/v1",
        "data": {"query": REDACTED, "status_code": 200},
    }


async def test_the_trail_of_requests_sent_holds_no_words_and_no_key(
    configured: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SDK records every request `httpx2` sends, twice: the library's log line and a crumb of
    its own, with the query under `http.query` and no `?` before it."""
    configure_sentry(configured, build_redactor(configured))
    envelopes: list[Envelope] = []
    monkeypatch.setattr(sentry_sdk.get_client().transport, "capture_envelope", envelopes.append)
    answered = httpx2.MockTransport(lambda request: httpx2.Response(200))
    with sentry_sdk.isolation_scope():
        async with httpx2.AsyncClient(transport=answered) as client:
            await client.get("https://api.openalex.org/works", params={"search": "metformin mood"})
            await client.delete("https://api.zotero.org/keys/P9NiFoyLeZu2bZNvvuQPDWsd")
        sentry_sdk.capture_message("something else failed")

    (event,) = [event for envelope in envelopes if (event := envelope.get_event()) is not None]
    sent = json.dumps(event)
    trail = [
        crumb for crumb in json.loads(sent)["breadcrumbs"]["values"] if crumb["type"] == "http"
    ]
    assert [crumb["data"]["url"] for crumb in trail] == [
        "https://api.openalex.org/works",
        f"https://api.zotero.org/keys/{REDACTED}",
    ]
    assert "metformin" not in sent and "P9NiFoy" not in sent


def test_a_failed_request_is_reported_without_what_it_searched_for(redactor: Redactor) -> None:
    """The SDK attaches the request an exception ended, its query decoded and under a name of its
    own."""
    event = {
        "request": {
            "method": "GET",
            "url": "https://api.eulen.test/v1/threads/search",
            "query_string": "q=what it was called&limit=20",
        }
    }

    scrubbed = _scrub(event, redactor, in_eulen_section=False)

    assert scrubbed["request"]["query_string"] == REDACTED
    assert scrubbed["request"]["url"] == "https://api.eulen.test/v1/threads/search"


def test_local_variable_capture_is_disabled(configured: AppSettings) -> None:
    """The first lock: the SDK never collects the locals the scrubber would have to catch."""
    configure_sentry(configured, build_redactor(configured))

    assert _options()["include_local_variables"] is False


def test_the_installed_hook_scrubs_frame_locals(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wiring as well as logic: the hook `init` actually received removes the value."""
    monkeypatch.setenv("SENTRY_DSN", DSN)
    settings = load_settings(Environment.LOCAL)
    configure_sentry(settings, build_redactor(settings))

    before_send = _options()["before_send"]
    event = {
        "exception": {
            "values": [{"stacktrace": {"frames": [{"vars": {"prompt": "explain Newton's laws"}}]}}]
        }
    }

    scrubbed = before_send(event, {})

    frame = scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0]
    assert frame["vars"]["prompt"] == REDACTED


def test_the_installed_hook_scrubs_a_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDK skips `before_send` for `type: "transaction"` and calls the other hook.

    A trace carries every span the SDK created, and a span's `data` is where an
    integration records what the call did -- so a sampled trace was the one event shape
    Eulen's redactor never saw.
    """
    monkeypatch.setenv("SENTRY_DSN", DSN)
    settings = load_settings(Environment.LOCAL)
    configure_sentry(settings, build_redactor(settings))

    before_send_transaction = _options()["before_send_transaction"]
    assert before_send_transaction is not None, "the only hook the SDK calls for a transaction"
    event = {
        "type": "transaction",
        "spans": [{"data": {"content": "explain Newton's laws", "query": "what is mitosis?"}}],
    }

    scrubbed = before_send_transaction(event, {})

    assert scrubbed["spans"][0]["data"]["content"] == REDACTED
    assert scrubbed["spans"][0]["data"]["query"] == REDACTED
