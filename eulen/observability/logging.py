"""Structured JSON logging with a correlation id and boundary redaction (§25.1).

One line of JSON per record on stdout, which is what a container platform collects. The
formatter is the redaction boundary: every record, from Eulen's own modules and from
every third-party library alike, passes through `Redactor` before it reaches a handler.
No call site is trusted to redact, and none has to remember to (§25.1, §21.1).

A second boundary applies to rendering. `ensure_ascii=False` keeps Arabic readable, and
it also lets invisible Unicode *format* characters through raw: U+202E and U+200F can
reorder how the line displays, and U+2028 can split it in a consumer that treats it as a
newline. After serialization those code points are re-escaped losslessly
(`escaping.py`), so the line renders as the record it contains.

Every line carries the same four context fields, so one aggregated stream stays
separable without a parser per producer:

| Field | Why it is on every line |
|---|---|
| `correlation_id` | The unit of work the line belongs to (§25.1); `null` outside one |
| `service_role` | Which of §30.1's four processes emitted it, or the staff console |
| `environment` | Which profile is running |
| `logger` | The module, so a noisy dependency is silenceable without code changes |

`uvicorn`'s own loggers are re-pointed at this handler rather than left with their
default text formatters. A deployment where the application logs JSON and the server
logs unparseable text is a deployment where half the log stream is invisible to the
aggregator.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any, Final

from pydantic import SecretStr

from config.base import ProcessSettings
from eulen.observability.correlation import current_correlation_id
from eulen.observability.escaping import escape_unsafe_characters
from eulen.observability.redaction import Redactor, is_credential_field

_HANDLER_NAME: Final = "eulen-json"
"""Names the handler this module installs, so `configure_logging` is idempotent -- a
second call replaces the handler rather than adding a duplicate that would double every
line."""

_ALWAYS_SENSITIVE_SETTINGS: Final[frozenset[str]] = frozenset(
    {"database_url", "redis_url", "browser_cdp_url", "diagram_render_browser_url"}
)
"""Settings whose names carry no credential marker but whose values do.

A Postgres or Redis connection string embeds its own password in userinfo, which
`_TEXT_PATTERNS` also catches. `browser_cdp_url` and `diagram_render_browser_url` are here
for a reason that pattern does *not* catch: a browser endpoint carries its credential in the
**query string** (`wss://host?apiKey=...`) or, for Eulen's diagram browser, as the **path**
itself, which no userinfo rule sees — and a failed connection's exception, which both
browser clients log, quotes the endpoint it tried. §21.1
makes a credential written into an indefinitely retained log a permanent record, so the
whole value is scrubbed by identity rather than by shape."""

_UVICORN_LOGGERS: Final = ("uvicorn", "uvicorn.error", "uvicorn.access")

_RESERVED_RECORD_ATTRIBUTES: Final[frozenset[str]] = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "message",
        "module",
        "msecs",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)
"""Attributes `logging` puts on every record. Anything else on a record was supplied by
a call site as `extra=` and is emitted as a structured field."""


def collect_secret_values(settings: ProcessSettings) -> tuple[str, ...]:
    """Return the live configured secret values, for scrubbing out of free text.

    Read once at configuration time. The settings object is frozen for the life of the
    process, so re-reading per record would put a lookup on the hot path and return the
    same answer every time.
    """
    values: list[str] = []
    for name in type(settings).model_fields:
        if not (is_credential_field(name) or name in _ALWAYS_SENSITIVE_SETTINGS):
            continue
        value = getattr(settings, name)
        # A `SecretStr` is not a `str`: it never prints, which is why a setting is declared as
        # one, and that is exactly why its value has to be unwrapped here. The redactor is the
        # one place that must know a secret in order to remove it from free text, and until this
        # branch existed `OAUTH_TOKEN_ENCRYPTION_KEYS` was the one credential it did not know.
        if isinstance(value, SecretStr):
            values.append(value.get_secret_value())
        elif isinstance(value, str):
            values.append(value)
            # A rotating secret is configured as `new|old`; either entry can reach a line alone.
            values.extend(entry for entry in value.split("|") if entry != value)
    return tuple(values)


def build_redactor(settings: ProcessSettings) -> Redactor:
    """Build the redactor shared by the log formatter and Sentry's `before_send` hook."""
    return Redactor(secret_values=collect_secret_values(settings))


class JsonFormatter(logging.Formatter):
    """Renders one log record as a single JSON object, redacted and escaped."""

    def __init__(self, redactor: Redactor, settings: ProcessSettings) -> None:
        super().__init__()
        self._redactor = redactor
        self._environment = settings.environment.value
        self._service_role = settings.service_role.value

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": self._redactor.text(self._render_message(record)),
            "correlation_id": current_correlation_id(),
            "service_role": self._service_role,
            "environment": self._environment,
            "source": f"{record.module}:{record.lineno}",
        }

        extra = {
            name: value
            for name, value in record.__dict__.items()
            if name not in _RESERVED_RECORD_ATTRIBUTES and not name.startswith("_")
        }
        if extra:
            payload["extra"] = self._redactor.mapping(extra)

        if record.exc_info:  # `False` from asyncio, for a failure that carries no exception
            exc_type, exc_value, _ = record.exc_info
            payload["exception"] = {
                "type": exc_type.__name__ if exc_type is not None else None,
                "message": self._redactor.text(str(exc_value)) if exc_value is not None else None,
                "traceback": self._redactor.text(self.formatException(record.exc_info)),
            }
        if record.stack_info is not None:
            payload["stack"] = self._redactor.text(self.formatStack(record.stack_info))

        return escape_unsafe_characters(
            json.dumps(payload, ensure_ascii=False, default=self._unserializable)
        )

    def _unserializable(self, value: object) -> str:
        """Stringify a value `json` cannot encode, through the redactor.

        `default=str` would put this path outside the boundary: the redactor walks only
        values it recognises as text, so an object whose `__str__` quotes a credential
        would be serialized verbatim. Text produced here is redacted like any other.
        """
        return self._redactor.text(str(value))

    def _render_message(self, record: logging.LogRecord) -> str:
        """Interpolate `%`-style arguments after redacting them.

        Redacting the arguments before interpolation rather than the interpolated
        string afterwards is what makes `log.info("user %s", email)` safe: a value that
        would be unrecognisable once embedded in prose is still an identifiable
        argument at this point.
        """
        if not record.args:
            return str(record.msg)
        redacted_args = self._redactor.arguments(record.args)
        try:
            return str(record.msg) % redacted_args
        except (TypeError, ValueError):
            # A malformed format string must not lose the record. Emit both parts.
            return f"{record.msg!s} {redacted_args!r}"


def configure_logging(settings: ProcessSettings, redactor: Redactor) -> None:
    """Install the JSON handler on the root logger. Safe to call more than once."""
    handler = logging.StreamHandler(sys.stdout)
    handler.set_name(_HANDLER_NAME)
    handler.setFormatter(JsonFormatter(redactor, settings))

    root = logging.getLogger()
    for existing in [h for h in root.handlers if h.get_name() == _HANDLER_NAME]:
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(settings.log_level.value)

    for name in _UVICORN_LOGGERS:
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
