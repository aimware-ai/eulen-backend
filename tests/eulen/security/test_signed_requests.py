"""`X-Eulen-Admin-Signature`: the whole-request verifier, at its edges (§19.6, §23.4, §29.2).

One verifier serves both machine surfaces now — the operator surfaces (§19.6, §25.4) and
Track A's reconciliation read (§23.4, bound to the whole request on 2026-10-25). These are
the properties that must hold for either, and they are the reason a second, body-only
verifier was removed rather than left beside it: two implementations of one check is two
things to get right and one of them unused.

The first case is a defect this suite caught: verification compared digests as `str`, and
`hmac.compare_digest` raises `TypeError` on two non-ASCII strings — so a caller-supplied
`v1=` was a 500 out of a routine whose contract is one `False` for every failure.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from eulen.security.signed_requests import (
    OPERATOR_SIGNATURE_HEADER,
    TOLERANCE_SECONDS,
    material,
    operator_signature,
    verify_operator,
)

SECRET = "a-shared-secret-for-the-suite"
BODY = b'{"event_id":"e-1"}'
TARGET = "/internal/v1/events?since=2026-09-01T00:00:00Z"


def header(
    secret: str = SECRET,
    *,
    method: str = "GET",
    target: str = TARGET,
    body: bytes = BODY,
    at: int | None = None,
) -> str:
    """A correct header, written out here rather than imported from the verifier.

    The signer under test is `signed_requests.material`; computing it again here is what
    makes a wrong signer fail rather than pass with its own twin.
    """
    issued = int(time.time()) if at is None else at
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{issued}.{method.upper()} {target}.".encode() + body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={issued},v1={digest}"


def _header(**fields: object) -> str:
    """A header assembled field by field, for the shapes the signer never writes."""
    return ",".join(f"{name}={value}" for name, value in fields.items())


def test_a_non_ascii_signature_is_refused_rather_than_raising() -> None:
    """The defect: a caller-supplied byte string is not constrained to ASCII, and
    `compare_digest` refuses two non-ASCII `str`s with `TypeError`.

    An exception here is not a refused request. It is a 500 out of a verification routine
    whose docstring promises one outcome for every failure — and on these surfaces the
    request that produced it needed no credential at all.
    """
    now = int(time.time())

    assert (
        verify_operator(
            SECRET, _header(t=now, v1="héllo"), method="GET", target=TARGET, body=BODY, now=now
        )
        is False
    )


def test_a_malformed_value_beside_a_valid_one_does_not_hide_it() -> None:
    """Every `v1=` value is tried, so a value that cannot be compared must not end the
    search before the real signature is reached — in either order."""
    now = int(time.time())
    valid = header(at=now).partition("v1=")[2]

    for order in (("héllo", valid), (valid, "héllo")):
        assembled = f"t={now}," + ",".join(f"v1={value}" for value in order)
        assert (
            verify_operator(SECRET, assembled, method="GET", target=TARGET, body=BODY, now=now)
            is True
        )


def test_one_of_several_v1_values_matching_is_enough() -> None:
    """The contract's §5 verification step: more than one `v1=` is legal during a rotation
    window, and a receiver that read only the last would refuse a request the contract
    accepts."""
    now = int(time.time())
    rotating = "0" * 64
    valid = header(at=now).partition("v1=")[2]

    assert (
        verify_operator(
            SECRET,
            f"t={now},v1={rotating},v1={valid}",
            method="GET",
            target=TARGET,
            body=BODY,
            now=now,
        )
        is True
    )


def test_the_exact_request_is_what_is_signed() -> None:
    """Method, target and body are all inside the material, so a header means one request.

    This is the property that makes a captured header stop being useful to anyone but the
    caller it was issued to: a different verb, a different path, a different query or
    different bytes is a different signature.
    """
    now = int(time.time())
    issued = header(at=now)

    def verifies(**changed: object) -> bool:
        fields: dict[str, object] = {
            "method": "GET",
            "target": TARGET,
            "body": BODY,
            "now": now,
        }
        fields.update(changed)
        return verify_operator(SECRET, issued, **fields)  # type: ignore[arg-type]

    assert verifies() is True
    assert verifies(body=BODY + b" ") is False
    assert verifies(method="POST") is False
    assert verifies(target="/internal/v1/events?since=2026-09-02T00:00:00Z") is False
    assert verifies(target="/internal/v1/events?until=2026-09-02T00:00:00Z") is False
    assert verifies(target=TARGET.replace("/internal/v1/events", "/internal/v1/other")) is False


def test_a_query_the_caller_did_not_sign_is_not_covered() -> None:
    """The `GET` defect stated directly: body-only material signed nothing, so one header
    read any range. The target is in the material, so it does not."""
    now = int(time.time())
    signed_for_one_range = header(at=now)

    assert (
        verify_operator(
            SECRET,
            signed_for_one_range,
            method="GET",
            target="/internal/v1/events?since=2026-08-01T00:00:00Z&until=2026-08-08T00:00:00Z",
            body=BODY,
            now=now,
        )
        is False
    )


def test_every_refusal_is_the_same_false() -> None:
    """The surface's own rule: absent secret, absent header, stale timestamp, malformed
    header and wrong signature are one answer. The caller is a machine, and the differences
    between them are useful only to someone attacking the surface."""
    now = int(time.time())
    stale = header(at=now - TOLERANCE_SECONDS - 1)

    def verifies(secret: str | None, given: str | None) -> bool:
        return verify_operator(secret, given, method="GET", target=TARGET, body=BODY, now=now)

    assert verifies(None, header(at=now)) is False
    assert verifies(SECRET, None) is False
    assert verifies(SECRET, stale) is False
    assert verifies(SECRET, "not a signature") is False
    assert verifies(SECRET, _header(t=now)) is False
    assert verifies(SECRET, "t=not-a-timestamp,v1=" + "0" * 64) is False
    assert verifies(SECRET, header("another-secret", at=now)) is False


def test_the_material_is_the_documented_bytes() -> None:
    """`material` is the one place the shape is written down, and the signer above has an
    independent copy of it: if the two disagree, every test here fails."""
    assert material("1000", "get", TARGET, BODY) == (f"1000.GET {TARGET}.".encode() + BODY)


# ------------------------------------------------- the dependency every surface declares ---

PROTECTED = "/internal/v1/protected"


class _Payload(BaseModel):
    """A body the route would validate, so a refusal can be shown to come before validation."""

    count: int


def _client(secret: str | None) -> tuple[TestClient, list[int]]:
    """An application with one route behind `operator_signature`, and the calls it ran."""
    ran: list[int] = []
    app = FastAPI()
    require = operator_signature(lambda _request: secret, surface="suite")

    @app.post(PROTECTED, dependencies=[Depends(require)])
    async def protected(payload: _Payload) -> dict[str, int]:
        ran.append(payload.count)
        return {"count": payload.count}

    return TestClient(app), ran


def _signed(body: bytes, secret: str = SECRET, *, at: int | None = None) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        OPERATOR_SIGNATURE_HEADER: header(
            secret, method="POST", target=PROTECTED, body=body, at=at
        ),
    }


def test_a_request_signed_over_itself_reaches_the_route() -> None:
    client, ran = _client(SECRET)
    body = b'{"count": 3}'

    response = client.post(PROTECTED, content=body, headers=_signed(body))

    assert response.status_code == 200
    assert ran == [3]


def test_every_refusal_is_a_bare_401_that_never_reaches_the_route(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The factory's refusal path: an absent header, a malformed one, a stale timestamp, the
    wrong secret, a signature over another body, and a surface with no secret configured are
    all the same bare `401`, logged once with the surface's name, and the handler never runs."""
    body = b'{"count": 3}'
    now = int(time.time())
    refused = [
        (SECRET, {"Content-Type": "application/json"}),
        (SECRET, {"Content-Type": "application/json", OPERATOR_SIGNATURE_HEADER: "garbled"}),
        (SECRET, _signed(body, at=now - TOLERANCE_SECONDS - 1)),
        (SECRET, _signed(body, "another-secret")),
        (SECRET, _signed(b'{"count": 4}')),
        (None, _signed(body)),
    ]

    for secret, headers in refused:
        client, ran = _client(secret)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="eulen.security.signed_requests"):
            response = client.post(PROTECTED, content=body, headers=headers)

        assert response.status_code == 401, headers
        assert response.json() == {"detail": "Unauthorized"}
        assert ran == []
        [record] = caplog.records
        assert record.getMessage() == "Signed request refused"
        assert record.__dict__["surface"] == "suite"


def test_an_unsigned_request_is_refused_before_its_body_is_validated() -> None:
    """A dependency resolves before FastAPI validates the body, so an unsigned caller sending
    a malformed payload learns nothing about the schema from a `422`."""
    client, ran = _client(SECRET)

    response = client.post(
        PROTECTED,
        content=b'{"count": "not a number"}',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 401
    assert ran == []
