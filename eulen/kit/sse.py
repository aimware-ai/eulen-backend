"""Protocol events as the bytes a client reads."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Final

KEEP_ALIVE: Final = ": keep-alive\n\n"
"""A comment, which every event-stream client skips and every proxy counts as traffic."""


def data(payload: Mapping[str, Any], *, event: str | None = None) -> str:
    """One event. `payload` is on one line, so nothing in it can end the event early."""
    name = f"event: {event}\n" if event is not None else ""
    return f"{name}data: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"


__all__ = ["KEEP_ALIVE", "data"]
