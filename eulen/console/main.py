"""The staff console's application factory.

    uvicorn eulen.console.main:create_app --factory

There is no module-level application, as there is none in `eulen/main.py`: importing this
module constructs nothing, and the settings are validated when the server calls the factory,
so a console missing a variable stops before it listens.

The console is its own service. It imports the logging, the security headers and the
operator signature this codebase already has, and nothing of the Eulen API's: no application
factory, no runtime, no database, storage, payment or mail client, and no `AppSettings`
(`config/console.py`). The routes and what each answers are the package's docstring.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime

import httpx2
from fastapi import FastAPI, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict
from starlette.middleware.errors import ServerErrorMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from config.console import ConsoleSettings, load_console_settings
from eulen.console.errors import ConsoleError, handle_console_error, handle_unrouted
from eulen.console.forwarding import CONSOLE_PREFIX, Forwarder
from eulen.console.google import CALLBACK_PATH, GoogleSignIn, SignInFailedError
from eulen.console.session import Sessions, SignIn
from eulen.observability import configure_observability
from eulen.observability.middleware import CorrelationIdMiddleware
from eulen.observability.router import liveness
from eulen.security.headers import SecurityHeadersMiddleware

logger = logging.getLogger(__name__)

STATE_ATTRIBUTE = "console"
"""Where the lifespan leaves the console's runtime on `app.state`."""

SIGN_IN_PARAMETER = "sign_in"
"""The query parameter a sign-in that did not succeed returns the browser with: `not_allowed`
for a verified Google account that is not on the allowlist, `failed` for everything else."""


@dataclass(frozen=True, slots=True)
class Console:
    """What a request needs: the session rules, the Google client and the forwarder."""

    public_url: str
    sessions: Sessions
    google: GoogleSignIn
    forwarder: Forwarder


def _console(request: Request) -> Console:
    console: Console = getattr(request.app.state, STATE_ATTRIBUTE)
    return console


class SessionResponse(BaseModel):
    """`GET /api/session`: who is signed in, the token every changing request must send back
    in `X-CSRF-Token`, and when the session ends."""

    model_config = ConfigDict(frozen=True)

    email: str
    csrf_token: str
    expires_at: datetime


class NoStoreMiddleware:
    """Marks every answer `Cache-Control: no-store`.

    Everything the console answers is either about one staff member's session or a customer's
    account, and neither belongs in a browser's cache or a proxy's. A raw ASGI middleware, as
    the others here are, so that it also covers the answers no route wrote.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_uncached(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() != b"cache-control"
                ]
                headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_uncached)


def _redirect(url: str) -> RedirectResponse:
    """Send the browser to `url` with a `GET`, whatever method brought it here."""
    return RedirectResponse(url, status.HTTP_303_SEE_OTHER)


async def sign_in(request: Request) -> RedirectResponse:
    """`GET /api/auth/login`: start a sign-in and send the browser to Google."""
    console = _console(request)
    started = SignIn.new()
    response = _redirect(
        console.google.authorization_url(
            state=started.state, nonce=started.nonce, verifier=started.verifier
        )
    )
    console.sessions.begin_sign_in(response, started)
    return response


async def complete_sign_in(request: Request) -> RedirectResponse:
    """`GET /api/auth/callback`: Google returns the browser here. Open a session for a staff
    member, and for anybody else say only which of two things happened.

    A sign-in that fails opens no session and leaves an existing one alone: this address can
    be requested by any page, and it must not be a way to sign a staff member out.
    """
    console = _console(request)
    started = console.sessions.sign_in_of(request, request.query_params.get("state"))
    code = request.query_params.get("code")
    try:
        if started is None:
            raise SignInFailedError("state_mismatch")
        if not code:
            # Google returns `error` in place of `code` when the staff member cancels.
            raise SignInFailedError("no_code")
        address = await console.google.verified_address(
            code, verifier=started.verifier, nonce=started.nonce
        )
    except SignInFailedError as error:
        logger.warning("A sign-in failed", extra={"reason": error.reason})
        response = _redirect(f"{console.public_url}/?{SIGN_IN_PARAMETER}=failed")
    else:
        if console.sessions.admits(address):
            response = _redirect(f"{console.public_url}/")
            console.sessions.open(response, address)
            logger.info("A staff member signed in", extra={"staff": address})
        else:
            logger.warning(
                "A sign-in was refused: the Google account is not on the allowlist",
                extra={"account": address},
            )
            response = _redirect(f"{console.public_url}/?{SIGN_IN_PARAMETER}=not_allowed")
    console.sessions.end_sign_in(response)
    return response


async def sign_out(request: Request) -> Response:
    """`POST /api/auth/logout`: drop the session. A changing request like any other, so
    another site cannot sign a staff member out."""
    console = _console(request)
    session = console.sessions.authorize(request)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    console.sessions.close(response)
    logger.info("A staff member signed out", extra={"staff": session.email})
    return response


async def read_session(request: Request) -> SessionResponse:
    """`GET /api/session`: the signed-in staff member, or `401`."""
    session = _console(request).sessions.authorize(request)
    return SessionResponse(
        email=session.email, csrf_token=session.csrf_token, expires_at=session.expires_at
    )


async def forward(request: Request, operation: str) -> Response:
    """Everything else under `/api`: an operation on the Eulen API, or `404`.

    The session is checked before the path is looked at, so somebody who is not signed in
    learns nothing about which operations exist.
    """
    console = _console(request)
    session = console.sessions.authorize(request)
    return await console.forwarder.forward(request, session, f"/{operation}")


def _build_lifespan(
    settings: ConsoleSettings, transport: httpx2.AsyncBaseTransport | None
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """Build the lifespan that owns the console's one HTTP client.

    One client for Google and for the Eulen API, opened at startup and closed at shutdown.
    It follows no redirect, for either: a signed request, or a sign-in's code and client
    secret, goes to the address it was written for or nowhere. Each call states its own
    timeout.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with httpx2.AsyncClient(transport=transport, follow_redirects=False) as client:
            setattr(
                app.state,
                STATE_ATTRIBUTE,
                Console(
                    public_url=settings.console_public_url,
                    sessions=Sessions(settings),
                    google=GoogleSignIn(client, settings),
                    forwarder=Forwarder(client, settings),
                ),
            )
            yield

    return lifespan


def create_app(
    settings: ConsoleSettings | None = None,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Build the console. Pass `settings` to build against specific values, and `transport`
    to answer its outbound requests from somewhere other than the network."""
    resolved = settings if settings is not None else load_console_settings()
    configure_observability(resolved)

    # No schema and no Swagger page: the routes' docstrings name modules and files, and the
    # dashboard is this surface's only reader. No redirect to add or drop a trailing slash
    # either: Starlette builds that one from the request's `Host`, and no redirect here is
    # built from a request.
    app = FastAPI(
        title="Eulen staff console",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
        lifespan=_build_lifespan(resolved, transport),
    )
    # Registered innermost first, as in `eulen/main.py`: the `500` for a failure nothing
    # handled is written inside the other three, so it too carries the correlation id, the
    # security headers and `no-store`. There is no CORS middleware and there must not be one:
    # the dashboard is served from the console's own origin, and no other origin may read an
    # answer.
    app.add_middleware(ServerErrorMiddleware)
    app.add_middleware(CorrelationIdMiddleware)
    app.add_middleware(SecurityHeadersMiddleware, documentation_paths=frozenset())
    app.add_middleware(NoStoreMiddleware)
    app.add_exception_handler(ConsoleError, handle_console_error)
    # A path or a method no route takes is the framework's `404` or `405`.
    app.add_exception_handler(status.HTTP_404_NOT_FOUND, handle_unrouted)
    app.add_exception_handler(status.HTTP_405_METHOD_NOT_ALLOWED, handle_unrouted)

    app.add_api_route("/health", liveness, methods=["GET"])
    app.add_api_route(f"{CONSOLE_PREFIX}/auth/login", sign_in, methods=["GET"])
    app.add_api_route(CALLBACK_PATH, complete_sign_in, methods=["GET"])
    app.add_api_route(f"{CONSOLE_PREFIX}/auth/logout", sign_out, methods=["POST"])
    app.add_api_route(f"{CONSOLE_PREFIX}/session", read_session, methods=["GET"])
    # Last, so the four above are matched first. Every method that can change something is
    # routed here, listed in the table or not, so that each is refused in the console's own
    # order: no session, then no proof of origin, then no such operation.
    app.add_api_route(
        f"{CONSOLE_PREFIX}/{{operation:path}}",
        forward,
        methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    )

    logger.info(
        "Console configured",
        extra={"staff_count": len(resolved.staff), "public_url": resolved.console_public_url},
    )
    return app
