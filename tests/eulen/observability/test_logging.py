"""Structured JSON logging: shape, context, redaction and escaping at the boundary (§25.1).

The boundary property is the one worth restating: these tests log through an ordinary
`logging.Logger` with no redaction at the call site, and assert that the *output* is
redacted anyway. That is what makes the rule hold for code nobody has written yet, and
for third-party libraries nobody controls.
"""

from __future__ import annotations

import io
import json
import logging
import uuid
from collections.abc import Iterator
from enum import Enum
from typing import Any

import httpx2
import pytest

from config import Environment, load_settings
from config.base import AppSettings
from eulen.observability.correlation import correlation_scope
from eulen.observability.logging import (
    JsonFormatter,
    build_redactor,
    collect_secret_values,
    configure_logging,
)
from eulen.observability.redaction import REDACTED

PROVIDER_KEY = "di-key-4f9c2a7b1e8d6035"


@pytest.fixture
def production_settings(monkeypatch: pytest.MonkeyPatch) -> AppSettings:
    for name, value in (
        ("DATABASE_URL", "postgresql://eulen:hunter2hunter2@db.internal:5432/eulen"),
        ("REDIS_URL", "rediss://default:AXbQm9ZkQ0NkYw@cache.internal:6379"),
        ("INFERENCE_API_KEY", PROVIDER_KEY),
        ("STRIPE_SECRET_KEY", "sk_live_51H8xKzABCDEFGH"),
        ("STRIPE_WEBHOOK_SECRET", "whsec_9f8a7b6c5d4e3f2a"),
        ("TRACK_A_SHARED_SECRET", "track-a-shared-secret-value"),
        ("INGESTION_OCR_ENDPOINT", "https://eulen.test.cognitiveservices.azure.com/"),
        ("INGESTION_OCR_API_KEY", "ocr-subscription-key-value"),
        ("LOG_LEVEL", "DEBUG"),
    ):
        monkeypatch.setenv(name, value)
    return load_settings(Environment.PRODUCTION)


@pytest.fixture
def emit(production_settings: AppSettings) -> Iterator[Any]:
    """Configure logging for real, then return a callable that emits and parses one line.

    The handler `configure_logging` installed is redirected to an in-memory buffer
    rather than replaced, so these assertions run against the real configured handler
    and the real formatter -- the boundary itself, not a stand-in for it.
    """
    configure_logging(production_settings, build_redactor(production_settings))
    handler = next(h for h in logging.getLogger().handlers if h.get_name() == "eulen-json")
    assert isinstance(handler, logging.StreamHandler)
    buffer = io.StringIO()
    handler.setStream(buffer)

    logger = logging.getLogger("eulen.tests.logging")
    logger.propagate = True

    def _emit(*args: object, **kwargs: object) -> dict[str, Any]:
        buffer.seek(0)
        buffer.truncate()
        logger.info(*args, **kwargs)  # type: ignore[arg-type]
        lines = [line for line in buffer.getvalue().splitlines() if line.strip()]
        assert len(lines) == 1, f"expected exactly one log line, got {lines}"
        parsed: dict[str, Any] = json.loads(lines[0])
        return parsed

    yield _emit

    logging.getLogger().handlers.clear()


# --------------------------------------------------------------------- line shape ---


def test_every_line_is_one_json_object(emit: Any) -> None:
    record = emit("Generation complete")
    assert record["message"] == "Generation complete"
    assert record["level"] == "INFO"
    assert record["logger"] == "eulen.tests.logging"


def test_every_line_carries_the_four_context_fields(emit: Any) -> None:
    record = emit("Generation complete")
    assert record["environment"] == "production"
    assert record["service_role"] == "api"
    assert "correlation_id" in record
    assert record["source"].startswith("test_logging:")


def test_the_timestamp_is_utc_and_machine_readable(emit: Any) -> None:
    record = emit("Generation complete")
    assert record["timestamp"].endswith("+00:00")


def test_arabic_is_not_escaped(emit: Any) -> None:
    """§22: the two languages are equals, and a log a reader cannot read is not a log."""
    record = emit("جاري التحميل")
    assert record["message"] == "جاري التحميل"


# ------------------------------------------------------------------- correlation ---


def test_correlation_id_is_null_outside_a_unit_of_work(emit: Any) -> None:
    assert emit("Startup")["correlation_id"] is None


def test_correlation_id_is_carried_inside_a_unit_of_work(emit: Any) -> None:
    with correlation_scope("11111111-2222-3333-4444-555555555555"):
        record = emit("Turn accepted")
    assert record["correlation_id"] == "11111111-2222-3333-4444-555555555555"


# -------------------------------------------------------------------- redaction ---


def test_a_configured_secret_in_a_message_is_redacted(emit: Any) -> None:
    """No call site redacted anything here. The boundary did."""
    record = emit("Provider rejected the request using %s", PROVIDER_KEY)
    assert PROVIDER_KEY not in json.dumps(record)
    assert REDACTED in record["message"]


def test_credential_extras_are_redacted(emit: Any) -> None:
    record = emit("Outbound call", extra={"inference_api_key": PROVIDER_KEY, "attempt": 2})
    assert record["extra"]["inference_api_key"] == REDACTED
    assert record["extra"]["attempt"] == 2


def test_content_extras_are_redacted(emit: Any) -> None:
    record = emit("Turn assembled", extra={"content": "شرح قوانين نيوتن", "content_chars": 16})
    assert record["extra"]["content"] == REDACTED
    assert record["extra"]["content_chars"] == 16, "a length is not content"


def test_token_counts_survive_redaction(emit: Any) -> None:
    """§25.2's ledger is reconciled against these numbers; redacting them blinds it."""
    record = emit(
        "Generation settled",
        extra={"usage_input_tokens": 812, "usage_cached_input_tokens": 640},
    )
    assert record["extra"]["usage_input_tokens"] == 812
    assert record["extra"]["usage_cached_input_tokens"] == 640


def test_percent_arguments_are_redacted_before_interpolation(emit: Any) -> None:
    """A credential passed as an argument is caught even though it was never a field."""
    record = emit("connecting to %s", "postgresql://other:s3cr3tp4ss@replica.internal:5432/eulen")

    assert "s3cr3tp4ss" not in json.dumps(record)
    assert "replica.internal:5432/eulen" in record["message"], (
        "redaction must leave the part that makes the error diagnosable"
    )


def test_a_configured_connection_string_is_replaced_whole(emit: Any) -> None:
    """The exact configured value goes entirely, host included -- it is a known secret."""
    record = emit("connecting to %s", "postgresql://eulen:hunter2hunter2@db.internal:5432/eulen")

    assert "hunter2hunter2" not in json.dumps(record)
    assert record["message"] == f"connecting to {REDACTED}"


def test_a_malformed_format_string_still_produces_a_line(
    production_settings: AppSettings,
) -> None:
    """A formatting mistake must not lose the record it was carrying.

    Exercised against the formatter directly rather than through a logger: `logging`
    raises inside the *first* handler that renders the record, so a second handler --
    pytest's own capture handler, here -- would fail before this one is reached.
    """
    formatter = JsonFormatter(build_redactor(production_settings), production_settings)
    record = logging.LogRecord(
        name="eulen.tests.logging",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="two placeholders %s %s",
        args=("only-one",),
        exc_info=None,
    )

    rendered = json.loads(formatter.format(record))

    assert "two placeholders" in rendered["message"]
    assert "only-one" in rendered["message"]


def test_exceptions_are_captured_and_redacted(emit: Any) -> None:
    try:
        raise RuntimeError(f"401 unauthorized for {PROVIDER_KEY}")
    except RuntimeError:
        record = emit("Provider call failed", exc_info=True)

    assert record["exception"]["type"] == "RuntimeError"
    assert PROVIDER_KEY not in json.dumps(record)
    assert "401 unauthorized" in record["exception"]["message"]
    assert "RuntimeError" in record["exception"]["traceback"]


# ------------------------------------------------------------------ configuration ---


def test_a_failure_that_carries_no_exception_is_still_a_line(emit: Any) -> None:
    """asyncio reports a task destroyed while pending with `exc_info=False`."""
    record = emit("Task was destroyed but it is pending!", exc_info=False)

    assert record["message"] == "Task was destroyed but it is pending!"
    assert "exception" not in record


def test_secret_collection_finds_credentials_and_connection_strings(
    production_settings: AppSettings,
) -> None:
    values = collect_secret_values(production_settings)
    assert PROVIDER_KEY in values
    assert "postgresql://eulen:hunter2hunter2@db.internal:5432/eulen" in values
    assert "rediss://default:AXbQm9ZkQ0NkYw@cache.internal:6379" in values


@pytest.mark.parametrize("variable", ["BROWSER_CDP_URL", "DIAGRAM_RENDER_BROWSER_URL"])
def test_a_hosted_browser_endpoint_is_collected_as_a_secret(
    monkeypatch: pytest.MonkeyPatch, production_settings: AppSettings, variable: str
) -> None:
    """Both browser endpoints carry their credential in the query string or the path,
    where no userinfo pattern looks, and a failed connection's exception quotes the
    endpoint."""
    endpoint = "wss://browser.example/chromium?token=cdp-query-string-token"
    monkeypatch.setenv(variable, endpoint)

    assert endpoint in collect_secret_values(load_settings(Environment.PRODUCTION))


def test_a_secret_declared_as_secret_str_is_collected_too(
    monkeypatch: pytest.MonkeyPatch, production_settings: AppSettings
) -> None:
    """A `SecretStr` never prints, which is no reason for the redactor not to know it: a value
    that reaches a message by any other route is scrubbed only if it was collected."""
    ring = "primary:" + "A" * 43 + "="
    monkeypatch.setenv("OAUTH_TOKEN_ENCRYPTION_KEYS", ring)

    assert ring in collect_secret_values(load_settings(Environment.PRODUCTION))


def test_configure_logging_is_idempotent(production_settings: AppSettings) -> None:
    """Called twice, a line must appear once -- not twice."""
    redactor = build_redactor(production_settings)
    configure_logging(production_settings, redactor)
    configure_logging(production_settings, redactor)

    named = [h for h in logging.getLogger().handlers if h.get_name() == "eulen-json"]
    assert len(named) == 1

    logging.getLogger().handlers.clear()


def test_uvicorn_logs_go_through_the_same_handler(production_settings: AppSettings) -> None:
    """Half a log stream in JSON and half in plain text is half a log stream."""
    uvicorn_logger = logging.getLogger("uvicorn.error")
    uvicorn_logger.addHandler(logging.NullHandler())

    configure_logging(production_settings, build_redactor(production_settings))

    assert uvicorn_logger.handlers == []
    assert uvicorn_logger.propagate is True

    logging.getLogger().handlers.clear()


def test_log_level_comes_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    settings = load_settings(Environment.LOCAL)

    configure_logging(settings, build_redactor(settings))

    assert logging.getLogger().level == logging.ERROR

    logging.getLogger().handlers.clear()


def test_a_stack_trace_is_captured_and_redacted(emit: Any) -> None:
    record = emit("Slow path taken", stack_info=True)

    assert "stack" in record
    assert PROVIDER_KEY not in json.dumps(record)


# -------------------------------------------------------------------- escaping ---


def _raw_output() -> str:
    """The raw line the configured handler last wrote, escapes and all.

    The `emit` fixture parses; these assertions are about what was written before any
    parser saw it — an escape that only exists after parsing would prove nothing.
    """
    handler = next(h for h in logging.getLogger().handlers if h.get_name() == "eulen-json")
    assert isinstance(handler, logging.StreamHandler)
    stream = handler.stream
    assert isinstance(stream, io.StringIO), "the fixture redirects the handler to a StringIO"
    return stream.getvalue()


class _Opaque:
    """An extra value `json` cannot encode, so only its `__str__` reaches the line."""

    def __str__(self) -> str:
        return f"ProviderClient(key={PROVIDER_KEY})"


def test_a_bidi_override_cannot_reorder_the_line_it_was_injected_into(emit: Any) -> None:
    """The message survives verbatim; the raw line names the override instead of obeying it."""
    record = emit("Rename %s", "report\u202elocked.txt")

    assert record["message"] == "Rename report\u202elocked.txt", "escaping must be lossless"
    assert "\u202e" not in _raw_output()
    assert "\\u202e" in _raw_output()


def test_a_bidi_path_in_a_uvicorn_access_line_is_escaped_not_dispatched(emit: Any) -> None:
    """`uvicorn.access` records reach this formatter by design, and the request path in
    them is attacker-controlled: the ASGI server hands it over percent-decoded, so
    `%E2%80%AE` arrives as U+202E and used to be written to the log as itself."""
    record = emit(
        '%s - "%s %s HTTP/%s" %d',
        "203.0.113.7:51900",
        "GET",
        "/\u202eetc/passwd",
        "1.1",
        404,
    )

    assert "GET /\u202eetc/passwd" in record["message"]
    assert "\u202e" not in _raw_output()
    assert "\\u202e" in _raw_output()


def test_a_line_separator_in_the_message_does_not_split_the_record(emit: Any) -> None:
    """U+2028 is a newline to some consumers; the fixture's one-line assertion is the check."""
    assert emit("first\u2028second")["message"] == "first\u2028second"


def test_a_format_character_in_an_extra_field_is_escaped(emit: Any) -> None:
    record = emit("Thread renamed", extra={"thread_title": "notes\u200f.txt"})

    assert record["extra"]["thread_title"] == "notes\u200f.txt"
    assert "\u200f" not in _raw_output()


def test_an_unserializable_extra_is_stringified_through_the_redactor(emit: Any) -> None:
    """`default=` used to be plain `str`, which bypassed the boundary on exactly this path."""
    record = emit("Provider call finished", extra={"client": _Opaque()})

    assert PROVIDER_KEY not in _raw_output()
    assert REDACTED in record["extra"]["client"]


class _Field(Enum):
    """An enum used as a mapping key, which is what a diagnostic payload may contain."""

    API_KEY = "api_key"
    SUMMARY = "summary"


def test_non_string_keys_in_a_nested_extra_do_not_break_the_line(emit: Any) -> None:
    """`is_credential_field` called `.lower()` on whatever key it was handed.

    A UUID, an integer or an enum key in a nested mapping raised `AttributeError` inside
    the formatter — the record was lost, and the exception replaced whatever was being
    reported. The line must be produced, with keys rendered the way JSON would render them.
    """
    identifier = uuid.UUID("01998f0e-0000-4000-8000-000000000001")

    record = emit(
        "Turn finished",
        extra={"detail": {identifier: "value", 7: "seven"}},
    )

    assert record["extra"]["detail"] == {str(identifier): "value", "7": "seven"}


def test_an_enum_key_is_classified_by_its_value(emit: Any) -> None:
    """A credential stored under an enum key is still a credential."""
    record = emit("Provider call finished", extra={"detail": {_Field.API_KEY: PROVIDER_KEY}})

    assert record["extra"]["detail"] == {"api_key": REDACTED}
    assert PROVIDER_KEY not in _raw_output()


def test_an_unsubscribe_token_in_a_uvicorn_access_line_is_redacted(emit: Any) -> None:
    """§32.117: the unsubscribe link carries its credential in the query string, and the access
    log writes the request line whole; the token is a year-long credential for one switch."""
    record = emit(
        '%s - "%s %s HTTP/%s" %d',
        "203.0.113.7:51900",
        "POST",
        "/v1/notifications/unsubscribe?token=8e3f6b0c2d1a4c5e9f701b2c3d4e5f60.billing.739588.c2ln",
        "1.1",
        200,
    )

    assert "unsubscribe?token=[redacted] HTTP/1.1" in record["message"]
    assert "c2ln" not in _raw_output() and "739588" not in _raw_output()


async def test_the_line_an_http_library_writes_for_a_request_holds_no_words(
    production_settings: AppSettings,
) -> None:
    """`httpx2` logs the address of every request it sends at `INFO`, the level production runs
    at, and for the paper and web indexes the address is what the student asked. It hands the
    formatter a `URL`, not a string, so the library writes the line here and not a copy of it."""
    configure_logging(production_settings, build_redactor(production_settings))
    handler = next(h for h in logging.getLogger().handlers if h.get_name() == "eulen-json")
    assert isinstance(handler, logging.StreamHandler)
    buffer = io.StringIO()
    handler.setStream(buffer)
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200))
    async with httpx2.AsyncClient(transport=transport) as client:
        await client.get("https://api.openalex.org/works", params={"search": "metformin mood"})

    line = next(
        record
        for record in map(json.loads, buffer.getvalue().splitlines())
        if record["logger"] == "httpx2"
    )
    assert line["message"].startswith(
        'HTTP Request: GET https://api.openalex.org/works?search=[redacted] "HTTP/1.1 200'
    )
    assert "metformin" not in buffer.getvalue()


def test_each_entry_of_a_rotating_secret_is_scrubbed_on_its_own() -> None:
    """A rotating secret is configured `new|old`; either half can reach a log line alone."""
    from config import Environment, load_settings
    from eulen.observability.logging import collect_secret_values

    new, old = "N" * 43 + "=", "O" * 43 + "="
    settings = load_settings(Environment.LOCAL).model_copy(
        update={"notification_unsubscribe_secrets": f"{new}|{old}"}
    )

    values = collect_secret_values(settings)

    assert {f"{new}|{old}", new, old} <= set(values)
