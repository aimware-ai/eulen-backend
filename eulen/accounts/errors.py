"""Typed, honest, bilingual API errors (§26.3, §22.1).

**Errors are typed and honest. Never a generic 500 where a specific truth exists.** §26.3
enumerates the distinctions that must survive to the client — not entitled, window
exhausted, unverified email, queued, provider failure, retrieval-source degraded — and
this module carries the ones Phase 3 can raise. Later phases extend `ErrorCode`; they do
not invent a second error shape, because a client that has to recognise two failure
envelopes recognises neither reliably.

**Two fields, and the split matters.** `code` is stable, machine-readable and never
translated: it is what a client branches on. `message` is authored, bilingual, and never
parsed: it is what a student reads. Conflating them produces the familiar failure where
a client string-matches an error message and breaks when the copy is improved.

**Nothing here discloses internals** (§21.2, §26.3). No model name, no retrieval tier, no
silo identity, no tool name, no vendor, and no distinction between rejection causes that
would only be useful to someone probing the boundary.
"""

from __future__ import annotations

import logging
from enum import StrEnum
from typing import Final

from fastapi import Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from eulen.accounts.copy import (
    ACCOUNT_DELETED,
    ACCOUNT_RESTRICTED,
    CAPTCHA_REQUIRED,
    EMAIL_UNVERIFIED,
    UNAUTHENTICATED,
    LocalisedText,
    language_from_accept,
)
from eulen.accounts.models import Language

logger = logging.getLogger(__name__)


class ErrorCode(StrEnum):
    """The typed codes this phase can return (§26.3).

    Values are stable API surface. Renaming one is a breaking change to every client
    that branches on it, which is the point of enumerating them here rather than writing
    string literals at raise sites.
    """

    UNAUTHENTICATED = "unauthenticated"
    """No bearer token, or one that did not verify (§5.3)."""

    EMAIL_UNVERIFIED = "email_unverified"
    """§6.2's gate. Distinct from a usage block by decision, not by accident."""

    CAPTCHA_REQUIRED = "captcha_required"
    """§6.3's first rung: a correlation threshold was crossed and the request carried no
    verified Turnstile token."""

    ACCOUNT_RESTRICTED = "account_restricted"
    """§6.3's second rung: the soft block."""

    ACCOUNT_DELETED = "account_deleted"
    """§4.6: the account was soft-deleted and is hidden from its own view."""

    RATE_LIMITED = "rate_limited"
    """§6.4's infrastructure control. Carries no message — see `ApiError.message`."""


class ErrorBody(BaseModel):
    """The `error` object every failure carries."""

    model_config = ConfigDict(frozen=True)

    code: ErrorCode
    message: str | None
    """Authored copy in the caller's language, or `null` where there is deliberately
    none — §6.4 specifies a **bare** `429`, because a limit a real student cannot reach
    has nothing honest to say to the student who somehow did."""


class ErrorResponse(BaseModel):
    """The response body of every typed failure."""

    model_config = ConfigDict(frozen=True)

    error: ErrorBody


class ApiError(Exception):
    """A failure with a typed code and, usually, authored bilingual copy.

    Raised anywhere in the request path and rendered by `handle_api_error` below, so a
    raise site never builds a response and cannot get the envelope subtly wrong.
    """

    def __init__(
        self,
        code: ErrorCode,
        status_code: int,
        *,
        copy: LocalisedText | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.code = code
        self.status_code = status_code
        self.copy = copy
        self.headers = headers
        super().__init__(code.value)

    def render(self, language: Language) -> ErrorResponse:
        """The response body, with the message resolved to `language`."""
        return ErrorResponse(
            error=ErrorBody(
                code=self.code,
                message=self.copy.resolve(language) if self.copy is not None else None,
            )
        )


REQUEST_LANGUAGE_ATTRIBUTE: Final = "eulen_language"
"""Where the authorization dependency parks the resolved language on the request.

The error handler runs after the dependency has been unwound, so it cannot re-resolve
`users.preferred_language` itself — the account may not even exist. Stashing the
language as soon as it is known means an error raised deep in a handler is still
rendered in the student's own language rather than falling back to English (§22.1).
"""


async def handle_api_error(request: Request, exc: Exception) -> JSONResponse:
    """Render an `ApiError` in the caller's language.

    The signature is Starlette's — `Exception` rather than `ApiError` — because that is
    what `add_exception_handler` types its callbacks as. The narrowing below is
    therefore a real check, not a formality.

    Language resolution has two sources and prefers the account's own: the dependency
    stashes `users.preferred_language` the moment the user is resolved, and
    `Accept-Language` covers everything before that point.
    """
    if not isinstance(exc, ApiError):  # pragma: no cover — registered for ApiError only
        raise exc

    language = getattr(request.state, REQUEST_LANGUAGE_ATTRIBUTE, None)
    if not isinstance(language, Language):
        language = language_from_accept(request.headers.get("accept-language"))

    logger.info(
        "Request refused",
        extra={"error_code": exc.code.value, "http_status": exc.status_code},
    )
    return JSONResponse(
        status_code=exc.status_code,
        content=exc.render(language).model_dump(mode="json"),
        headers=exc.headers,
    )


UNAUTHENTICATED_HEADERS: Final[dict[str, str]] = {"WWW-Authenticate": "Bearer"}
"""RFC 6750's challenge header on a `401`.

Included because a `401` without one is not a well-formed challenge, and omitting it is
the sort of detail that makes a client's generic HTTP layer retry rather than
re-authenticate. It names the scheme and nothing else — no realm, which would be an
internal name on an unauthenticated response.
"""


def unauthenticated() -> ApiError:
    """§5.3's deny-by-default rejection."""
    return ApiError(
        ErrorCode.UNAUTHENTICATED,
        status.HTTP_401_UNAUTHORIZED,
        copy=UNAUTHENTICATED,
        headers=UNAUTHENTICATED_HEADERS,
    )


def email_unverified() -> ApiError:
    """§6.2's hard entitlement block on credit consumption.

    `403` rather than `402` or `429`: the account is authenticated and the request is
    understood, and what is missing is a step the student can complete — which is
    exactly what "forbidden, and here is why" is for. It must not share a status code
    with a usage block for the same reason it must not share copy.
    """
    return ApiError(
        ErrorCode.EMAIL_UNVERIFIED,
        status.HTTP_403_FORBIDDEN,
        copy=EMAIL_UNVERIFIED,
    )


def captcha_required() -> ApiError:
    """§6.3's first rung."""
    return ApiError(
        ErrorCode.CAPTCHA_REQUIRED,
        status.HTTP_403_FORBIDDEN,
        copy=CAPTCHA_REQUIRED,
    )


def account_restricted() -> ApiError:
    """§6.3's second rung, the soft block."""
    return ApiError(
        ErrorCode.ACCOUNT_RESTRICTED,
        status.HTTP_403_FORBIDDEN,
        copy=ACCOUNT_RESTRICTED,
    )


def account_deleted() -> ApiError:
    """§4.6: a request carrying a soft-deleted account's token."""
    return ApiError(
        ErrorCode.ACCOUNT_DELETED,
        status.HTTP_403_FORBIDDEN,
        copy=ACCOUNT_DELETED,
    )


def rate_limited() -> ApiError:
    """§6.4's bare `429`.

    No copy, by decision. Rate limiting is an infrastructure control and is never
    conflated with credit metering, which has honest user-visible exhaustion copy naming
    the binding window and its reset instant (§18.8). A message here would be the first
    step toward a student reading an infrastructure hiccup as a billing wall.
    """
    return ApiError(ErrorCode.RATE_LIMITED, status.HTTP_429_TOO_MANY_REQUESTS)
