"""The operations staff may carry out, and how each is signed and sent to the Eulen API.

**The table below is the whole of what the console can do.** A request is matched against it
segment by segment, and the address sent upstream is built from the matching row and the
ids it names. Nothing the browser typed is copied into it. So no encoding of a path can
reach an operator route the table does not list: the account export and the events feed sit
on the same signed surface and are deliberately absent.

**The console signs exactly the bytes it sends.** The operator signature (§19.6,
`eulen/security/signed_requests.py`) covers the method, the address with its query, and
the body. The body is parsed, has `operator` set to the signed-in address, and is written
out again; those bytes are both what is signed and what is sent, and the address signed is
read back from the request as the HTTP client will put it on the wire. A body's own
`operator` is overwritten, so a record of who acted can only ever name the session.

**Every operation forwarded is one line at `info`, a read as much as a change**: the staff
member, the operation, the id it acted on and the API's status. Which staff member looked at
which account is what the line is for, so a read is not logged lower than the level a
deployment writes at. No line holds a body or a query: a lookup's line names no id and never
the address searched for.

**Nothing is retried, and no redirect is followed.** A changing request that failed may have
been carried out, so sending it again is the staff member's decision, with the account in
front of them. A redirect would move a signed request to an address nobody listed.
"""

from __future__ import annotations

import hmac
import json
import logging
import time
import uuid
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Final
from urllib.parse import quote, urlencode

import httpx2
from fastapi import Request, Response, status

from config.console import ConsoleSettings
from eulen.console.errors import (
    ConsoleError,
    api_refused,
    api_unreachable,
    invalid_request,
    unknown_operation,
)
from eulen.console.session import SAFE_METHODS, Session
from eulen.security.body_limit import INTERNAL_BODY_BYTES
from eulen.security.signed_requests import OPERATOR_SIGNATURE_HEADER, material

logger = logging.getLogger(__name__)

CONSOLE_PREFIX: Final = "/api"
"""Where the dashboard reaches the console: the same origin, under this path."""

UPSTREAM_PREFIX: Final = "/internal/v1/admin"
"""The Eulen API's signed operator surface, and the only part of it the console calls."""

ID: Final = "{id}"
"""A path segment that must be a UUID."""

API_TIMEOUT: Final = httpx2.Timeout(connect=5.0, read=60.0, write=10.0, pool=5.0)
"""How long the API may take. The address is on the private network, so a connection that
has not opened in five seconds will not. A minute to answer is generous on purpose:
provisioning an institution mints up to ten thousand keys in one request, and a console
that gave up first would report a failure for a change that then completes."""


@dataclass(frozen=True, slots=True)
class Operation:
    """One row of the table: a method, a path under both prefixes, and its query parameters."""

    method: str
    path: str
    query: tuple[str, ...] = ()

    @property
    def name(self) -> str:
        """How the operation is written in the audit log: `POST /accounts/{id}/standing/close`."""
        return f"{self.method} {self.path}"


OPERATIONS: Final[tuple[Operation, ...]] = (
    Operation("GET", "/accounts", query=("email",)),
    Operation("GET", "/accounts/{id}"),
    Operation("GET", "/accounts/{id}/standing"),
    Operation("POST", "/accounts/{id}/standing/suspend"),
    Operation("POST", "/accounts/{id}/standing/close"),
    Operation("POST", "/accounts/{id}/standing/reopen"),
    Operation("GET", "/accounts/{id}/picture"),
    Operation("POST", "/accounts/{id}/picture/remove"),
    Operation("POST", "/accounts/{id}/picture/suspend"),
    Operation("POST", "/accounts/{id}/picture/restore"),
    Operation("POST", "/accounts/{id}/plan/grant"),
    Operation("POST", "/accounts/{id}/plan/grant/revoke"),
    Operation("POST", "/accounts/{id}/plan/renewal/stop"),
    Operation("GET", "/institutions"),
    Operation("POST", "/institutions"),
    Operation("GET", "/institutions/quote", query=("seats", "tier")),
    Operation("GET", "/institutions/{id}"),
    Operation("POST", "/institutions/{id}/lapse"),
    Operation("POST", "/institutions/{id}/renew"),
    Operation("PUT", "/institutions/{id}/admin"),
    Operation("PUT", "/institutions/{id}/seats"),
    Operation("POST", "/institutions/{id}/keys"),
    Operation("GET", "/announcements"),
    Operation("POST", "/announcements"),
    Operation("POST", "/announcements/{id}/withdraw"),
)
"""Every operation the console forwards. `/api` + `path` here is `/internal/v1/admin` + `path`
there."""


def _canonical_id(segment: str) -> str | None:
    """`segment` as a UUID in the one form sent upstream, or `None` if it is not written as
    one. Only the hyphenated form is taken: `uuid.UUID` also reads braces, a URN and bare hex,
    and an id with several spellings is several addresses for one audit line."""
    try:
        canonical = str(uuid.UUID(segment))
    except ValueError:
        return None
    return canonical if canonical == segment.lower() else None


def _match(method: str, path: str) -> tuple[Operation, str, str | None] | None:
    """The operation `method` and `path` name, with the upstream path and the id it acts on."""
    segments = path.split("/")
    for operation in OPERATIONS:
        expected = operation.path.split("/")
        if operation.method != method or len(expected) != len(segments):
            continue
        built: list[str] = []
        target: str | None = None
        for wanted, given in zip(expected, segments, strict=True):
            if wanted == ID:
                target = _canonical_id(given)
                if target is None:
                    break
                built.append(target)
            elif wanted == given:
                built.append(given)
            else:
                break
        else:
            return operation, "/".join(built), target
    return None


def _query(operation: Operation, request: Request) -> str:
    """The query sent upstream: the operation's own parameters, each at most once, encoded
    here. Any other parameter, or a repeated one, refuses the request rather than being
    dropped: a filter silently ignored would show staff an answer to a question they did not
    ask."""
    given = request.query_params.multi_items()
    names = [name for name, _value in given]
    if len(set(names)) != len(names) or not set(names) <= set(operation.query):
        raise unknown_operation()
    values = dict(given)
    return urlencode(
        [(name, values[name]) for name in operation.query if name in values], quote_via=quote
    )


def _too_large() -> ConsoleError:
    """The refusal of a body over the cap the API sets for its operator surface."""
    return invalid_request(
        status.HTTP_413_CONTENT_TOO_LARGE,
        f"The request is larger than {INTERNAL_BODY_BYTES // 1024} KiB.",
    )


async def _received(request: Request) -> bytes:
    """A changing request's body, read no further than the cap."""
    declared = request.headers.get("content-length", "")
    if declared.isdecimal() and int(declared) > INTERNAL_BODY_BYTES:
        raise _too_large()
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > INTERNAL_BODY_BYTES:
            raise _too_large()
    return bytes(body)


def _not_a_constant(_name: str) -> Any:
    """Refuse `NaN` and the infinities, which `json` reads though JSON has no such values."""
    raise ValueError("not a JSON value")


async def _signed_body(request: Request, operator: str) -> bytes:
    """The body sent upstream for a changing request: the JSON object received, with
    `operator` set to the signed-in address."""
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type != "application/json":
        raise invalid_request(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            "Send the request as JSON, with Content-Type: application/json.",
        )
    received = await _received(request)
    malformed = invalid_request(
        status.HTTP_400_BAD_REQUEST, "The request body must be a JSON object."
    )
    # `ValueError` covers a body that is not JSON or not UTF-8, and text that cannot be encoded
    # again; `RecursionError`, one nested too deeply to read or to write.
    try:
        payload = json.loads(received, parse_constant=_not_a_constant)
    except (ValueError, RecursionError) as error:
        raise malformed from error
    if not isinstance(payload, dict):
        raise malformed
    payload["operator"] = operator
    try:
        # Written out again rather than passed through, so what is signed holds one `operator`
        # whatever the bytes received repeated.
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError) as error:
        raise malformed from error
    if len(body) > INTERNAL_BODY_BYTES:
        # Setting `operator` can carry a body that was just under the cap over it, and the API
        # would refuse that with less to say.
        raise _too_large()
    return body


class Forwarder:
    """Carries one operation to the Eulen API as the signed-in staff member."""

    def __init__(self, client: httpx2.AsyncClient, settings: ConsoleSettings) -> None:
        self._client = client
        self._base = settings.console_api_url + UPSTREAM_PREFIX
        self._secret = settings.admin_api_secret

    async def forward(self, request: Request, session: Session, path: str) -> Response:
        """Send the operation `request` names, and answer with what the API answered.

        `path` is the request's path below `/api`. The API's status and body are returned as
        they came, so its own validation and its own refusals reach the dashboard unchanged,
        with one exception: a `401` means the API refused the console, not the staff member.
        """
        matched = _match(request.method, path)
        if matched is None:
            raise unknown_operation()
        operation, upstream_path, target = matched
        query = _query(operation, request)
        changing = request.method not in SAFE_METHODS
        body = await _signed_body(request, session.email) if changing else b""

        url = self._base + upstream_path + (f"?{query}" if query else "")
        headers = {"Content-Type": "application/json"} if changing else {}
        upstream = self._client.build_request(
            operation.method, url, content=body, headers=headers, timeout=API_TIMEOUT
        )
        # Signed over the address as the client will send it, so the two cannot differ.
        timestamp = str(int(time.time()))
        signed = material(timestamp, operation.method, upstream.url.raw_path.decode("ascii"), body)
        digest = hmac.new(self._secret.encode("utf-8"), signed, sha256).hexdigest()
        upstream.headers[OPERATOR_SIGNATURE_HEADER] = f"t={timestamp},v1={digest}"

        outcome = {"staff": session.email, "operation": operation.name, "target": target}
        try:
            answer = await self._client.send(upstream)
        except httpx2.RequestError as error:
            logger.warning(
                "The Eulen API did not answer an operation",
                extra={**outcome, "failure": type(error).__name__},
            )
            raise api_unreachable() from error
        if answer.status_code == status.HTTP_401_UNAUTHORIZED:
            logger.error(
                "The Eulen API refused the console's signature: ADMIN_API_SECRET differs "
                "between the two services, or their clocks do",
                extra=outcome,
            )
            raise api_refused()

        logger.info(
            "An operation was forwarded", extra={**outcome, "upstream_status": answer.status_code}
        )
        return Response(
            content=answer.content,
            status_code=answer.status_code,
            media_type=answer.headers.get("content-type"),
        )
