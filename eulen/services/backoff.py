"""`Retry-After` as a duration — the one parser for the header every outbound call obeys.

**Why it is on the platform tier** (`EULEN_MODULAR_MONOLITH.md` §3.4, B4). The header is not
one package's dialect: the fetch ladder obeys it (`knowledge.external.throttle`), the Azure OCR
engine obeys it (`knowledge.ingestion.azure_ocr`), the reference managers obey it
(`workspace.reference_manager.mendeley`, `zotero`), and notification email obeys it
(`services.mail`). Parsing it in the package that happened to hold the first caller made every
other caller reach *up* into `knowledge` for a nine-line function with no knowledge-specific
dependency — and a second copy of the parser is how one caller ends up reading only the delta
spelling and hammering a host that asked, explicitly, to be left alone.

**Both spellings are in the specification and both appear in the wild**: a delta in seconds,
and an HTTP-date (§21.4). A function that handled only the first would silently ignore the
second, which is the one thing §21.4 undertakes not to do.

Nothing here reads configuration, a clock beyond the injected `now`, or any block's rows, so
the tier's admission rule holds: two or more blocks need it and it needs nothing from one.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime


def retry_after_delay(value: str | None, *, now: datetime | None = None) -> timedelta | None:
    """`Retry-After` as a duration, in either form the header permits (§21.4).

    Both spellings are in the specification and both appear in the wild: a delta in seconds,
    and an HTTP-date. A parser that handled only the first would silently ignore the second
    and keep hammering a host that had asked, explicitly and correctly, to be left alone —
    which is exactly the instruction §21.4 undertakes to obey.

    A value in the past, a negative delta, an unparseable string or a number too large to be a
    duration yields `None`, which the caller reads as "overloaded, duration unstated" and answers
    with the configured penalty.
    """
    if value is None:
        return None
    candidate = value.strip()
    if not candidate:
        return None
    instant = now if now is not None else datetime.now(UTC)
    try:
        seconds = int(candidate)
    except ValueError:
        try:
            when = parsedate_to_datetime(candidate)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        delta = when - instant
        return delta if delta > timedelta(0) else None
    try:
        return timedelta(seconds=seconds) if seconds > 0 else None
    except OverflowError:
        return None


__all__ = ["retry_after_delay"]
