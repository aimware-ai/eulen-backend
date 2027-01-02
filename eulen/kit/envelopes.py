"""Every failure under `/kit`, in the envelope the caller's own client reads.

**One translator rather than two error systems.** The application refuses a request the way it
always has (`accounts.errors.ApiError`, a failed model call, FastAPI's own `404`, `405` and `422`,
the body bound's plain `413`, an unhandled failure's `500`), and `KitEnvelopeMiddleware` rewrites
what leaves `/kit` into the protocol the caller speaks. A refusal added anywhere beneath therefore
reaches a caller in the right shape without knowing that the Kit exists. What the Kit itself
refuses, a parameter it cannot honour, is a `RefusedError`: it names the parameter and what to
change.

**Which protocol.** The Messages paths, and any request that carries `anthropic-version`, get that
protocol's envelope; everything else gets the other one. Both protocols meet at `GET /models` and
`/files`, where only the header can tell.

**What a failure may say.** Eulen's stable code, a sentence, and when to come back. Never a
provider, a model, a host, a library or a module: an unhandled failure says only that something
went wrong, and its reference (`X-Correlation-ID`, repeated under the two names the protocols'
clients read) is what a developer quotes to support.

**Whether to try again is said, not left to be guessed.** Both protocols' clients retry a `429` by
themselves, and a `409`. An allowance that refills in days is not worth three tries in a second, so
a refusal that waiting a moment cannot change carries `x-should-retry: false`. One that says to
send the request again never does: it says when, in `retry-after` (`headers`).
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from eulen.accounts.errors import ErrorCode
from eulen.observability.correlation import current_correlation_id

logger = logging.getLogger(__name__)

PREFIX: Final = "/kit"
"""Where the Kit's protocols live. `/v1/kit`, where a person manages keys, is the application's
own surface and keeps the application's envelope."""

VERSION_HEADER: Final = "anthropic-version"
REFERENCE_HEADERS: Final = ("x-request-id", "request-id")
"""The names each protocol's client reads a request's reference from."""

SHOULD_RETRY: Final = "x-should-retry"


class Protocol(StrEnum):
    """Whose envelope and shapes an answer takes."""

    OPENAI = "openai"
    ANTHROPIC = "anthropic"


def protocol_of(path: str, headers: Mapping[str, str]) -> Protocol:
    """The protocol a request speaks (see this module's docstring)."""
    if path.startswith(f"{PREFIX}/v1/messages") or VERSION_HEADER in headers:
        return Protocol.ANTHROPIC
    return Protocol.OPENAI


@dataclass(frozen=True, slots=True)
class Fault:
    """One failure, before it has a protocol."""

    status: int
    code: str
    """Stable and machine-readable: Eulen's own code (`accounts.errors.ErrorCode`), or one of the
    Kit's below."""

    message: str
    param: str | None = None
    """The request field at fault, as the caller wrote it."""

    retry_after: int | None = None
    """Whole seconds until trying again can succeed, where that is known."""


class RefusedError(Exception):
    """A request the Kit cannot honour as written. `message` tells its developer what to change."""

    def __init__(
        self,
        message: str,
        *,
        param: str | None = None,
        code: str = "invalid_request",
        status_code: int = status.HTTP_400_BAD_REQUEST,
        retry_after: int | None = None,
    ) -> None:
        self.fault = Fault(
            status=status_code, code=code, message=message, param=param, retry_after=retry_after
        )
        super().__init__(message)

    @classmethod
    def of(cls, found: Fault) -> RefusedError:
        """A failure already worded, as the whole answer to a request."""
        refused = cls(found.message)
        refused.fault = found
        return refused


INTERNAL: Final = "internal_error"
_INVALID: Final = "invalid_request"

_UNAVAILABLE: Final = "Eulen could not finish this. Nothing was charged for it. Try again."

MESSAGES: Final[Mapping[str, str]] = {
    ErrorCode.KIT_KEY_INVALID.value: (
        "This API key is missing or not valid. Send it as `Authorization: Bearer <key>` or "
        "`x-api-key: <key>`, and check that its owner has not ended it."
    ),
    ErrorCode.KIT_KEY_EXPIRED.value: (
        "This API key has reached its end date. Its owner can give it a later one, or make a new "
        "key, in Eulen."
    ),
    ErrorCode.KIT_KEY_PAUSED.value: (
        "This API key is paused, because its owner's plan does not include the Eulen Kit now. It "
        "works again by itself on a plan that does."
    ),
    **dict.fromkeys(
        (
            ErrorCode.ACCOUNT_RESTRICTED.value,
            ErrorCode.ACCOUNT_SUSPENDED.value,
            ErrorCode.ACCOUNT_CLOSED.value,
            ErrorCode.ACCOUNT_DELETED.value,
        ),
        "The key owner's account cannot use Eulen now. The owner can see why in Eulen.",
    ),
    ErrorCode.EMAIL_UNVERIFIED.value: (
        "The key owner's email is not verified yet. Verify it from the link in the inbox, then "
        "try again."
    ),
    **dict.fromkeys(
        (ErrorCode.CONSENT_REQUIRED.value, ErrorCode.CONSENT_VERSION_OUTDATED.value),
        "The key owner has not accepted the current Terms and Privacy Policy. Open Eulen, accept "
        "them, then try again.",
    ),
    ErrorCode.NOT_ENTITLED.value: (
        "The key owner's plan does not include this. `GET /kit/v1/models` lists what it does "
        "include."
    ),
    ErrorCode.RATE_LIMITED.value: "Too many requests in a short time. Slow down and try again.",
    ErrorCode.TOO_MANY_ACTIONS.value: (
        "This account already has several answers running. Try again when one of them finishes."
    ),
    ErrorCode.PROVIDER_UNAVAILABLE.value: _UNAVAILABLE,
    ErrorCode.EMPTY_RESPONSE.value: _UNAVAILABLE,
    ErrorCode.NOT_FOUND.value: "There is nothing here. Check the path and the id.",
    ErrorCode.CONTEXT_TOO_LARGE.value: (
        "The conversation is too long to answer. Send less text: a shorter last message, or fewer "
        "messages before it."
    ),
    ErrorCode.SCOPE_UNAVAILABLE.value: (
        "One of the files cannot be used with this key. Upload it again and use the new id."
    ),
    ErrorCode.UNKNOWN_SKILL.value: (
        "`eulen.skills` names a skill that does not exist. `GET /kit/v1/skills` lists them."
    ),
    ErrorCode.SKILL_CONFLICT.value: (
        "`eulen.skills` names two skills of one category. Keep one of them."
    ),
    ErrorCode.ATTACHMENT_REJECTED.value: (
        "This kind of file cannot be read. Send a document, an image or a recording."
    ),
    ErrorCode.ATTACHMENT_TOO_LARGE.value: "This file is larger than the limit for its kind.",
    ErrorCode.STORAGE_FULL.value: (
        "The key owner's storage is full. Delete files this key no longer needs "
        "(`GET /kit/v1/files` lists them, `DELETE /kit/v1/files/{id}` deletes one), or make room "
        "in Eulen."
    ),
    ErrorCode.DEEP_RESEARCH_ALLOWANCE_EXHAUSTED.value: (
        "The key owner's Deep Research allowance is used up for now. It comes back on a rolling "
        "basis, and the other models are unaffected."
    ),
    ErrorCode.FREE_ALLOWANCE_EXHAUSTED.value: "The key owner's plan does not include this.",
    INTERNAL: "Something went wrong in Eulen. Try again, and quote the request id if it repeats.",
}
"""The Kit's own words for a code, in place of the app's.

The app's copy speaks to a person looking at Eulen ("You're signed out", "the upload panel"), in
the language they chose there; a developer reading a log needs what to change in the request, and
the language its owner reads Eulen in is not the caller's to learn. So the app's sentence is never
passed on: a code not listed here gets a neutral one (`_unlisted`)."""

PARAMS: Final[Mapping[str, str]] = {
    ErrorCode.UNKNOWN_SKILL.value: "eulen.skills",
    ErrorCode.SKILL_CONFLICT.value: "eulen.skills",
}

_FINAL: Final = frozenset(
    {
        ErrorCode.WINDOW_EXHAUSTED.value,
        ErrorCode.COST_CEILING_REACHED.value,
        ErrorCode.DEEP_RESEARCH_ALLOWANCE_EXHAUSTED.value,
    }
)
"""`429`s that a client's own quick retries cannot get past."""

_COME_BACK: Final[Mapping[str, int]] = {ErrorCode.TOO_MANY_ACTIONS.value: 10}
"""When to try again, in seconds, where nothing says exactly. An answer in the app takes about as
long as this, and a client that came back at once would only be refused again."""

STREAM_STATUS: Final[Mapping[str, int]] = {
    ErrorCode.WINDOW_EXHAUSTED.value: status.HTTP_429_TOO_MANY_REQUESTS,
    ErrorCode.COST_CEILING_REACHED.value: status.HTTP_429_TOO_MANY_REQUESTS,
    ErrorCode.TOO_MANY_ACTIONS.value: status.HTTP_429_TOO_MANY_REQUESTS,
    ErrorCode.DEEP_RESEARCH_ALLOWANCE_EXHAUSTED.value: status.HTTP_429_TOO_MANY_REQUESTS,
    ErrorCode.FREE_ALLOWANCE_EXHAUSTED.value: status.HTTP_403_FORBIDDEN,
    ErrorCode.NOT_ENTITLED.value: status.HTTP_403_FORBIDDEN,
    ErrorCode.CONTEXT_TOO_LARGE.value: status.HTTP_413_CONTENT_TOO_LARGE,
    ErrorCode.SCOPE_UNAVAILABLE.value: status.HTTP_400_BAD_REQUEST,
    ErrorCode.QUEUE_FULL.value: status.HTTP_409_CONFLICT,
    ErrorCode.NOT_FOUND.value: status.HTTP_404_NOT_FOUND,
    ErrorCode.KIT_KEY_INVALID.value: status.HTTP_401_UNAUTHORIZED,
    ErrorCode.KIT_KEY_EXPIRED.value: status.HTTP_401_UNAUTHORIZED,
    ErrorCode.KIT_KEY_PAUSED.value: status.HTTP_403_FORBIDDEN,
}
"""The status a code an answer ended with would have had, had it been known before the answer
began. Anything else is a failure of Eulen's own, `503`."""

_CODES: Final[Mapping[str, str]] = {ErrorCode.PROVIDER_UNAVAILABLE.value: "unavailable"}
"""Codes the app's own clients know that would tell a stranger how Eulen is made."""

_ALLOWANCE: Final = "The key owner's allowance is used up for now."
_CEILING: Final = "The key owner has reached this month's limit for their plan."


def _seconds_until(instant: object) -> int | None:
    if not isinstance(instant, str):
        return None
    try:
        at = datetime.fromisoformat(instant)
    except ValueError:
        return None
    if at.tzinfo is None:
        return None
    return max(1, math.ceil((at - datetime.now(UTC)).total_seconds()))


def _unlisted(status_code: int) -> str:
    if status_code >= 500:
        return MESSAGES[INTERNAL]
    return (
        "Eulen cannot do this as it was asked. Change the request, and quote the request id if you "
        "need help with it."
    )


def fault(
    code: str,
    *,
    status_code: int | None = None,
    details: Mapping[str, Any] | None = None,
    retry_after: int | None = None,
) -> Fault:
    """The failure Eulen's own `code` stands for, in the Kit's words."""
    facts = details or {}
    known = (
        _plain(status_code)
        if status_code is not None
        else STREAM_STATUS.get(code, status.HTTP_503_SERVICE_UNAVAILABLE)
    )
    reset = facts.get("reset_at")
    if code in (ErrorCode.WINDOW_EXHAUSTED.value, ErrorCode.COST_CEILING_REACHED.value):
        said = _ALLOWANCE if code == ErrorCode.WINDOW_EXHAUSTED.value else _CEILING
        said += f" It opens again at {reset}." if isinstance(reset, str) else ""
        retry_after = retry_after if retry_after is not None else _seconds_until(reset)
    elif code == ErrorCode.ATTACHMENT_TOO_LARGE.value and "max_bytes" in facts:
        said = f"{MESSAGES[code]} The limit is {facts['max_bytes']} bytes."
    elif code == ErrorCode.UNKNOWN_SKILL.value and facts.get("skills"):
        names = ", ".join(str(name) for name in facts["skills"])
        said = f"{MESSAGES[code]} Unknown: {names}."
    else:
        said = MESSAGES.get(code) or _unlisted(known)
    if retry_after is None:
        retry_after = _COME_BACK.get(code)
    return Fault(
        status=known,
        code=_CODES.get(code, code),
        message=said,
        param=PARAMS.get(code),
        retry_after=retry_after,
    )


def _plain(status_code: int) -> int:
    """`422` as `400`: neither protocol documents a `422`, and both document `400` for a request
    whose values are refused."""
    if status_code == status.HTTP_422_UNPROCESSABLE_CONTENT:
        return status.HTTP_400_BAD_REQUEST
    return status_code


_ANTHROPIC_TYPES: Final[Mapping[int, str]] = {
    400: "invalid_request_error",
    401: "authentication_error",
    402: "billing_error",
    403: "permission_error",
    404: "not_found_error",
    409: "conflict_error",
    413: "request_too_large",
    429: "rate_limit_error",
    504: "timeout_error",
    529: "overloaded_error",
}


def _openai_type(found: Fault) -> str:
    if found.status == status.HTTP_401_UNAUTHORIZED:
        return "authentication_error"
    if found.status == status.HTTP_403_FORBIDDEN:
        return "permission_error"
    if found.status == status.HTTP_429_TOO_MANY_REQUESTS:
        return "insufficient_quota" if found.code in _FINAL else "rate_limit_error"
    return "server_error" if found.status >= 500 else "invalid_request_error"


def body(protocol: Protocol, found: Fault, reference: str | None) -> dict[str, Any]:
    """The failure as `protocol` writes it, on its own or inside a stream."""
    if protocol is Protocol.ANTHROPIC:
        error: dict[str, Any] = {
            "type": _ANTHROPIC_TYPES.get(found.status)
            or ("invalid_request_error" if found.status < 500 else "api_error"),
            "message": found.message if found.param is None else f"{found.param}: {found.message}",
            "code": found.code,
        }
        return {"type": "error", "error": error, "request_id": reference}
    return {
        "error": {
            "message": found.message,
            "type": _openai_type(found),
            "param": found.param,
            "code": found.code,
        }
    }


def headers(found: Fault) -> dict[str, str]:
    """When to come back, and whether not to. Only a failure of Eulen's own, a `429` and a refusal
    that knows when it will be over are worth sending again as they are."""
    sent: dict[str, str] = {}
    if found.retry_after is not None:
        sent["retry-after"] = str(found.retry_after)
    passing = found.status == status.HTTP_429_TOO_MANY_REQUESTS or found.retry_after is not None
    if found.status < 500 and (found.code in _FINAL or not passing):
        sent[SHOULD_RETRY] = "false"
    return sent


def _read(status_code: int, raw: bytes, sent: Headers) -> Fault:
    """What the application answered, understood again: its own envelope, FastAPI's `detail`, or a
    plain body whose words are a library's and are never repeated."""
    after = sent.get("retry-after")
    retry_after = int(after) if after is not None and after.isdigit() else None
    try:
        answer = json.loads(raw)
    except ValueError:
        answer = None
    if isinstance(answer, dict) and isinstance(error := answer.get("error"), dict):
        code = error.get("code")
        details = error.get("details")
        if isinstance(code, str):
            return fault(
                code,
                status_code=status_code,
                details=details if isinstance(details, dict) else None,
                retry_after=retry_after,
            )
    if status_code >= 500:
        return Fault(status_code, INTERNAL, MESSAGES[INTERNAL], retry_after=retry_after)
    if status_code == status.HTTP_404_NOT_FOUND:
        return Fault(
            status_code,
            ErrorCode.NOT_FOUND.value,
            MESSAGES[ErrorCode.NOT_FOUND.value],
        )
    if status_code == status.HTTP_405_METHOD_NOT_ALLOWED:
        allowed = sent.get("allow")
        return Fault(
            status_code,
            "method_not_allowed",
            f"This path takes {allowed}." if allowed else "This path does not take this method.",
        )
    if status_code == status.HTTP_413_CONTENT_TOO_LARGE:
        return Fault(
            status_code,
            "request_too_large",
            "The request is too large. Upload files with `POST /kit/v1/files` and send their ids.",
        )
    param, message = _invalid(answer)
    return Fault(_plain(status_code), _INVALID, message, param=param)


def _invalid(answer: object) -> tuple[str | None, str]:
    """FastAPI's own validation failure, as the first field at fault and what is wrong with it."""
    problems = answer.get("detail") if isinstance(answer, dict) else None
    if isinstance(problems, list) and problems and isinstance(first := problems[0], dict):
        place = first.get("loc")
        path = [str(part) for part in place[1:]] if isinstance(place, list) else []
        said = first.get("msg")
        return ".".join(path) or None, f"{said}." if isinstance(said, str) else "Not valid."
    return None, "The request is not valid."


async def _handle_refused(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RefusedError):  # pragma: no cover — registered for `RefusedError` only
        raise exc
    found = exc.fault
    logger.info(
        "Kit request refused", extra={"error_code": found.code, "http_status": found.status}
    )
    return JSONResponse(
        body(protocol_of(request.url.path, request.headers), found, current_correlation_id()),
        status_code=found.status,
        headers=headers(found) | {_RENDERED: "1"},
    )


_RENDERED: Final = "x-eulen-kit-rendered"
"""Set on a failure already in its protocol's envelope, and removed before it leaves."""


class KitEnvelopeMiddleware:
    """Puts every failure that leaves `/kit` in its caller's envelope, and every answer's reference
    where its caller's client looks for one.

    Inside the correlation id and the security headers, outside the body bound and the `500` for a
    failure nothing handled, so it sees all of them. A successful answer passes through untouched
    and unbuffered: only a failure's small body is held to be rewritten.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = str(scope.get("path", ""))
        if scope["type"] != "http" or not (path == PREFIX or path.startswith(f"{PREFIX}/")):
            await self.app(scope, receive, send)
            return
        reference = current_correlation_id()
        protocol = protocol_of(path, Headers(scope=scope))
        started: Message | None = None
        held: list[bytes] = []

        async def translating(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                sent = MutableHeaders(raw=list(message.get("headers", [])))
                if reference is not None:
                    for name in REFERENCE_HEADERS:
                        sent[name] = reference
                rendered = sent.get(_RENDERED) is not None
                if rendered:
                    del sent[_RENDERED]
                message = {**message, "headers": sent.raw}
                if message["status"] >= 400 and not rendered:
                    started = message
                    return
            elif started is not None and message["type"] == "http.response.body":
                held.append(message.get("body", b""))
                if message.get("more_body", False):
                    return
                sent = MutableHeaders(raw=list(started["headers"]))
                found = _read(started["status"], b"".join(held), Headers(raw=sent.raw))
                content = json.dumps(
                    body(protocol, found, reference), ensure_ascii=False, separators=(",", ":")
                ).encode()
                for name in ("content-language", "transfer-encoding"):
                    if name in sent:
                        del sent[name]
                sent["content-type"] = "application/json"
                sent["content-length"] = str(len(content))
                sent.update(headers(found))
                await send({**started, "status": found.status, "headers": sent.raw})
                started = None
                await send({"type": "http.response.body", "body": content})
                return
            await send(message)

        await self.app(scope, receive, translating)


def install(app: FastAPI) -> None:
    """Give `app` the Kit's failures. Called after `ServerErrorMiddleware` is added and before
    `CorrelationIdMiddleware` is, because the last one added runs first."""
    app.add_middleware(KitEnvelopeMiddleware)
    app.add_exception_handler(RefusedError, _handle_refused)


__all__ = [
    "INTERNAL",
    "PREFIX",
    "Fault",
    "KitEnvelopeMiddleware",
    "Protocol",
    "RefusedError",
    "body",
    "fault",
    "headers",
    "install",
    "protocol_of",
]
