"""Observability: structured logging, redaction, error reporting and health (§25).

Not one of §1's eleven functional areas — it is the cross-cutting layer they all emit
through. It holds no domain code and imports from no functional-area package, so the
dependency direction is one-way: every package may log, and this package knows about
none of them.

`configure_observability` is the single entry point, and it builds **one** `Redactor`
shared by the log formatter and Sentry's `before_send` hook. That sharing is the point:
§25.1 requires Sentry to receive errors with the same scrubbing the logs get, and two
redactors configured separately are two things that can drift apart.
"""

from __future__ import annotations

from config.base import AppSettings
from eulen.observability.correlation import (
    CORRELATION_ID_HEADER,
    correlation_scope,
    current_correlation_id,
    new_correlation_id,
)
from eulen.observability.health import (
    Dependency,
    DependencyRegistry,
    DependencyState,
    ReadinessStatus,
    registry,
)
from eulen.observability.logging import build_redactor, configure_logging
from eulen.observability.middleware import CorrelationIdMiddleware
from eulen.observability.redaction import Redactor
from eulen.observability.sentry import configure_sentry


def configure_observability(settings: AppSettings) -> None:
    """Configure logging and error reporting for this process.

    Called before anything else in the process emits a log line, so no record escapes
    unstructured or unredacted, and Sentry is scrubbing from its first captured event
    rather than from a later configuration change (§21.7, §32.17).
    """
    redactor = build_redactor(settings)
    configure_logging(settings, redactor)
    configure_sentry(settings, redactor)


__all__ = [
    "CORRELATION_ID_HEADER",
    "CorrelationIdMiddleware",
    "Dependency",
    "DependencyRegistry",
    "DependencyState",
    "ReadinessStatus",
    "Redactor",
    "build_redactor",
    "configure_logging",
    "configure_observability",
    "configure_sentry",
    "correlation_scope",
    "current_correlation_id",
    "new_correlation_id",
    "registry",
]
