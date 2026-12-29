"""The one shape every refusal the console itself makes is answered in.

    {"console_error": {"code": "<stable_snake_case>", "message": "<plain English>"}}

`code` is what the dashboard branches on and never changes; `message` is for the person
reading it and may. The key is `console_error` so that the dashboard can tell the console's
own refusal from an answer the Eulen API gave, which is passed through untouched and has
shapes of its own (`eulen/console/forwarding.py`). The codes are listed in the package's
docstring, which is the contract.
"""

from __future__ import annotations

from fastapi import Request, status
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException


class ConsoleError(Exception):
    """A refusal the console makes itself, as its status, stable code and message."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(code)


def not_signed_in() -> ConsoleError:
    """No session, or one that is expired, tampered with or signed with another secret."""
    return ConsoleError(status.HTTP_401_UNAUTHORIZED, "not_signed_in", "Sign in to continue.")


def not_allowed() -> ConsoleError:
    """A valid session whose address is no longer on the staff allowlist."""
    return ConsoleError(
        status.HTTP_403_FORBIDDEN,
        "not_allowed",
        "This account no longer has access to the staff console.",
    )


def csrf_failed() -> ConsoleError:
    """A changing request without the session's CSRF token, or from another origin."""
    return ConsoleError(
        status.HTTP_403_FORBIDDEN,
        "csrf_failed",
        "This request did not come from the staff console. Reload the page and try again.",
    )


def unknown_operation() -> ConsoleError:
    """A path, method or query the console does not offer, or an id that is not one."""
    return ConsoleError(
        status.HTTP_404_NOT_FOUND,
        "unknown_operation",
        "The staff console has no such operation.",
    )


def invalid_request(status_code: int, message: str) -> ConsoleError:
    """A body the console will not sign: not JSON, not an object, or too large."""
    return ConsoleError(status_code, "invalid_request", message)


def api_unreachable() -> ConsoleError:
    """The Eulen API did not answer. What was sent may still have been carried out."""
    return ConsoleError(
        status.HTTP_502_BAD_GATEWAY,
        "api_unreachable",
        "Eulen did not answer. A change may or may not have been made: check before trying again.",
    )


def api_refused() -> ConsoleError:
    """The Eulen API refused the console's signature: its secret or its clock is wrong."""
    return ConsoleError(
        status.HTTP_502_BAD_GATEWAY,
        "api_refused",
        "Eulen refused the staff console itself. Nothing was changed, and it needs an "
        "engineer before it will work.",
    )


async def handle_console_error(_request: Request, exc: Exception) -> JSONResponse:
    """Render a `ConsoleError` in the one shape."""
    if not isinstance(exc, ConsoleError):  # pragma: no cover — registered for these only
        raise exc
    return JSONResponse(
        {"console_error": {"code": exc.code, "message": exc.message}}, exc.status_code
    )


async def handle_unrouted(request: Request, exc: Exception) -> JSONResponse:
    """The framework's own refusal of a path or a method no route takes, in the one shape."""
    if not isinstance(exc, HTTPException):  # pragma: no cover — registered for these only
        raise exc
    return await handle_console_error(request, unknown_operation())
