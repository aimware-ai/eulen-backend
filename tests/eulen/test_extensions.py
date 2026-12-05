"""The config-gated extensions on the manifest (`EULEN_MODULAR_MONOLITH.md` §3.3, §5.3, WP-E).

A manifest declares the implementations behind the extension points its block owns, and the
roles report the ones they built, each answered by the implementation itself. Two things hold
that together. The names the roles report, across both roles built for real, are exactly the
names the manifests declare, so neither list can drift from the other. And D5 is applied where
the extension is built: an extension that cannot run degrades, while production refuses to start
without one it cannot honestly run without — hosted OCR, today the only one.

Building the roles opens no socket — the database and the broker connect lazily — so the
addresses given are ones nothing listens on.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

import eulen.main
import eulen.worker
from config import REQUIRED_IN_PRODUCTION, Environment, get_settings, load_settings
from config.base import AppSettings
from eulen.blocks import JobQueue, RequiredExtensionError, Unavailable, assess_extensions
from eulen.knowledge.ingestion.runtime import IngestionRuntime
from eulen.main import create_app
from eulen.observability.health import registry as health
from eulen.registry import MANIFESTS
from eulen.worker import on_shutdown, on_startup

UNREACHABLE_DATABASE = "postgresql+asyncpg://eulen:eulen@127.0.0.1:9/eulen"
UNREACHABLE_BROKER = "redis://127.0.0.1:9/0"

DECLARED = {
    extension.name: extension for manifest in MANIFESTS for extension in manifest.extensions
}


@pytest.fixture
def unreachable_services(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("DATABASE_URL", UNREACHABLE_DATABASE)
    monkeypatch.setenv("REDIS_URL", UNREACHABLE_BROKER)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def reported(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, bool]]:
    """What each role's `assess_extensions` answered, in the order the roles started. The real
    function runs; a role's own logging replaces any handler a test could attach."""
    answers: list[dict[str, bool]] = []

    def recording(*arguments: Any) -> dict[str, bool]:
        states = assess_extensions(*arguments)
        answers.append(states)
        return states

    monkeypatch.setattr(eulen.main, "assess_extensions", recording)
    monkeypatch.setattr(eulen.worker, "assess_extensions", recording)
    return answers


def _production_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every variable a production `api` needs to start, the account emails' included, with
    addresses nothing listens on."""
    for name in REQUIRED_IN_PRODUCTION:
        monkeypatch.setenv(name.upper(), f"value-for-{name}")
    monkeypatch.setenv("DATABASE_URL", UNREACHABLE_DATABASE)
    # Production refuses an unencrypted broker before anything is built.
    monkeypatch.setenv("REDIS_URL", UNREACHABLE_BROKER.replace("redis://", "rediss://"))
    for name, value in ACCOUNT_EMAIL_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    # A production process with a mail provider can sign notification email's unsubscribe
    # links (§32.117), or it does not start.
    monkeypatch.setenv("NOTIFICATION_UNSUBSCRIBE_SECRETS", base64.b64encode(b"u" * 32).decode())
    monkeypatch.setenv("API_ORIGIN", "https://api.eulen.test")


ACCOUNT_EMAIL_ENVIRONMENT = {
    "ACCOUNT_EMAIL_HOOK_SECRETS": "v1,whsec_" + base64.b64encode(b"k" * 32).decode(),
    "CLIENT_ORIGIN": "https://eulen.test",
    "EMAIL_API_KEY": "re_test_key_value",
    "EMAIL_FROM_ADDRESS": "Eulen <no-reply@eulen.test>",
}


def _start_api(settings: AppSettings) -> None:
    try:
        with TestClient(create_app(settings)):
            pass
    finally:
        logging.getLogger().handlers.clear()
        health.clear()


def _start_worker() -> None:
    async def run() -> None:
        ctx: dict[str, Any] = {}
        await on_startup(ctx, tuple(JobQueue))
        await on_shutdown(ctx)

    asyncio.run(run())


@pytest.mark.usefixtures("unreachable_services")
def test_the_roles_report_exactly_the_extensions_the_manifests_declare(
    reported: list[dict[str, bool]],
) -> None:
    """Both roles, every queue served: each reports what it built, and together they report every
    declared extension and nothing else. The API offers the reference managers and draws the
    diagram pictures a client shows; a worker draws an export's diagrams; both read documents,
    retrieve and send mail."""
    _start_api(load_settings(Environment.LOCAL).model_copy(update={"redis_url": None}))
    _start_worker()
    api, worker = reported

    assert set(api) | set(worker) == set(DECLARED)
    assert {
        "reference.zotero",
        "reference.mendeley",
        "ocr",
        "mail",
        "diagrams",
        "account_email",
    } <= set(api)
    assert {"diagrams", "ocr", "mail", "academic.openalex"} <= set(worker)
    assert "account_email" not in worker, "only the API serves the identity provider's hook"


def test_hosted_ocr_and_the_account_emails_are_what_production_refuses_to_run_without() -> None:
    """D5, decided under the founder's delegation of 2026-10-30: (b) for everything else, because
    each degrades honestly by a decided design (§32.44, §32.71, the mailer's and the renderer's
    own rules), and (a) for hosted OCR, which keeps failing closed — and, since founder decision
    D20 of 2026-11-23, for the account emails (§32.115), which have no second channel: without
    them no student can confirm an address or reset a password."""
    assert {name for name, it in DECLARED.items() if it.unavailable is Unavailable.REFUSES} == {
        "ocr",
        "account_email",
    }


def test_production_stops_before_serving_when_it_cannot_read_a_scan(
    monkeypatch: pytest.MonkeyPatch, unreachable_services: None
) -> None:
    """The refusal reaches the role: an API whose OCR engine cannot run — its SDK missing from the
    image, say — never serves, rather than accepting a scanned PDF it would refuse once a student
    was waiting. Settings alone cannot catch this: the endpoint and key are present."""
    _production_environment(monkeypatch)
    states = IngestionRuntime.extension_states

    def without_ocr(self: IngestionRuntime) -> dict[str, bool]:
        return {**states(self), "ocr": False}

    async def no_queue(_settings: AppSettings) -> None:
        return None

    monkeypatch.setattr(IngestionRuntime, "extension_states", without_ocr)
    monkeypatch.setattr(eulen.main, "_open_queue", no_queue)

    with pytest.raises(RequiredExtensionError, match="ocr"):
        _start_api(load_settings(Environment.PRODUCTION))


def test_a_checkout_without_ocr_starts_and_says_so(
    unreachable_services: None, reported: list[dict[str, bool]]
) -> None:
    """The same gap outside production: the process starts (§30.3) and reports OCR as unavailable;
    `test_blocks.py` holds the warning that names what production would refuse."""
    _start_api(
        load_settings(Environment.LOCAL).model_copy(
            update={"redis_url": None, "ingestion_ocr_engine": None}
        )
    )

    [api] = reported
    assert api["ocr"] is False


@pytest.mark.parametrize("missing", sorted(ACCOUNT_EMAIL_ENVIRONMENT))
def test_production_stops_before_serving_when_it_cannot_send_account_emails(
    monkeypatch: pytest.MonkeyPatch, unreachable_services: None, missing: str
) -> None:
    """D20 reaches the role: an API with no hook secret, no client origin or no mail provider would
    accept sign-ups whose confirmation could never be sent, so it never serves (§32.115)."""
    _production_environment(monkeypatch)
    monkeypatch.delenv(missing)

    async def no_queue(_settings: AppSettings) -> None:
        return None

    monkeypatch.setattr(eulen.main, "_open_queue", no_queue)

    with pytest.raises(RequiredExtensionError, match="account_email"):
        _start_api(load_settings(Environment.PRODUCTION))


def test_a_checkout_without_account_email_settings_starts_and_says_so(
    unreachable_services: None, reported: list[dict[str, bool]]
) -> None:
    """Outside production the API starts (§30.3) and reports the account emails as unavailable;
    the hook then refuses every message rather than pretending to send it."""
    _start_api(load_settings(Environment.LOCAL).model_copy(update={"redis_url": None}))

    [api] = reported
    assert api["account_email"] is False
