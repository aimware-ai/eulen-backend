"""The correlation id threaded through every layer, including worker jobs (§25.1).

One id per unit of work, carried in a `ContextVar` so it follows the work rather than
being passed as an argument through every signature. Three properties make that the
right mechanism here:

- **It survives `await`.** A `ContextVar` is copied into each task context, so an id
  bound at the start of a request is still readable inside anything that request
  awaits, without threading a parameter through the call graph.
- **It does not leak between concurrent requests.** Two requests handled concurrently
  by one process each see their own value, which a module-level global would not give.
- **It works identically off the request path.** A worker job (§24) binds the
  `generation_id` or job id it is processing through the same call, so one log stream
  correlates an HTTP turn with the asynchronous work it spawned (§2.2 step 11).

The value is deliberately one field rather than a request id plus a generation id: what
a reader needs is the identifier of the unit of work a line belongs to, and a line that
carried both would still be filtered on one of them.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Final

CORRELATION_ID_HEADER: Final = "X-Correlation-ID"
"""Response header carrying the id, so a client can quote it when reporting a problem.

It is a response header only. An inbound value is not honoured: accepting one would let
a caller choose what Eulen's logs are keyed on, and a client that needs the id for a
request that never completed cannot supply one it has not been given anyway.
"""

_correlation_id: ContextVar[str | None] = ContextVar("eulen_correlation_id", default=None)


def new_correlation_id() -> str:
    """Mint an id for a fresh unit of work."""
    return str(uuid.uuid4())


def current_correlation_id() -> str | None:
    """Return the id bound to the current context, or `None` outside any unit of work."""
    return _correlation_id.get()


@contextmanager
def correlation_scope(correlation_id: str | None = None) -> Iterator[str]:
    """Bind `correlation_id` for the duration of the block, minting one if absent.

    The previous value is restored on exit, so nesting a scope -- a worker job that
    processes several items under one outer id, for instance -- leaves the outer
    context exactly as it was.
    """
    value = correlation_id if correlation_id is not None else new_correlation_id()
    token = _correlation_id.set(value)
    try:
        yield value
    finally:
        _correlation_id.reset(token)
