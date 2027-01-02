"""The ASGI middleware that binds a correlation id to every request (§25.1).

Written against the raw ASGI interface rather than Starlette's `BaseHTTPMiddleware`
because `BaseHTTPMiddleware` runs the endpoint in a separate task with its own context,
which is precisely the thing that would break a `ContextVar` binding — the correlation
id would be set in the middleware's context and unreadable from the handler's. The
streaming API in §26 makes this worse rather than better: `BaseHTTPMiddleware` also
buffers, and an SSE generation stream (§7.5) must not be buffered.

Binding happens around the whole call, so a log line emitted while the response is still
streaming carries the same id as the line that opened the request.

A failure nothing handled is logged here for the same reason: the server logs it too, but only
after the id is gone, and the id is all a student has to quote (§26.3). A caller who goes while
their request is still arriving is no failure, and has nobody left to answer.
"""

from __future__ import annotations

import logging
from typing import Final

from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from eulen.observability.correlation import CORRELATION_ID_HEADER, correlation_scope

logger = logging.getLogger(__name__)

_HEADER_BYTES: Final = CORRELATION_ID_HEADER.encode("latin-1")


class CorrelationIdMiddleware:
    """Binds a fresh correlation id per request and echoes it on the response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        with correlation_scope() as correlation_id:
            header_value = correlation_id.encode("latin-1")

            async def send_with_header(message: Message) -> None:
                if message["type"] == "http.response.start":
                    headers = list(message.get("headers", []))
                    headers.append((_HEADER_BYTES, header_value))
                    message = {**message, "headers": headers}
                await send(message)

            try:
                await self.app(scope, receive, send_with_header)
            except ClientDisconnect:
                logger.info("The caller left before their whole request had arrived")
            except Exception:
                logger.exception("A request failed")
                raise
