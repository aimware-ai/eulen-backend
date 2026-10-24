"""`X-Aimware-Signature`, Track A's published scheme, at its edges (§23.2, §29.2).

**What was broken.** Verification compared the expected hex digest against each `v1=` value
with `hmac.compare_digest` on two `str`s. That call raises `TypeError` as soon as either
side is not ASCII-only, and a `v1=` value is whatever the caller wrote in the header — so
`v1=héllo` was a 500 on an endpoint reachable by nobody authenticated. Every failure of a
signature check is meant to be the same `False`, which is the property this module pins at
the input that used to be an exception.

The rest of the contract is here for the same reason: a fix that made the comparison
merely *tolerant* — `==`, a lowercased digest, a truncated one — would keep the regression
test green while accepting signatures the scheme does not. These are the properties that
must survive the fix rather than the ones it changes.
"""

from __future__ import annotations

import time

from eulen.analytics.signing import TOLERANCE_SECONDS, signature_header, verify

SECRET = "a-shared-secret-for-the-suite"
BODY = b'{"event_id":"e-1","event_type":"user.registered"}'


def _header(**fields: object) -> str:
    """A header assembled field by field, for the shapes `signature_header` never writes."""
    return ",".join(f"{name}={value}" for name, value in fields.items())


def test_a_non_ascii_signature_is_refused_rather_than_raising() -> None:
    """The defect: a caller-supplied byte string is not constrained to ASCII, and
    `compare_digest` refuses two non-ASCII `str`s with `TypeError`.

    An exception here is not a refused request. It is a 500 out of a verification routine
    whose docstring promises one outcome for every failure — and on this endpoint the
    request that produced it needed no credential at all.
    """
    now = int(time.time())

    assert verify(SECRET, _header(t=now, v1="héllo"), BODY, now=now) is False


def test_a_malformed_value_beside_a_valid_one_does_not_hide_it() -> None:
    """Every `v1=` value is tried, so a value that cannot be compared must not end the
    search before the real signature is reached — in either order."""
    now = int(time.time())
    valid = signature_header(SECRET, BODY, at=now).partition("v1=")[2]

    for order in (("héllo", valid), (valid, "héllo")):
        assembled = f"t={now}," + ",".join(f"v1={value}" for value in order)
        assert verify(SECRET, assembled, BODY, now=now) is True


def test_a_signature_over_the_exact_bytes_is_accepted_and_another_body_is_not() -> None:
    """§23.2's rule 1: the bytes that were signed are the bytes verified. A correct header
    over different bytes is a wrong header, not a near miss."""
    now = int(time.time())
    header = signature_header(SECRET, BODY, at=now)

    assert verify(SECRET, header, BODY, now=now) is True
    assert verify(SECRET, header, BODY + b" ", now=now) is False


def test_one_of_several_v1_values_matching_is_enough() -> None:
    """§5 of `docs/integration-eulen.md`: more than one value is legal during a rotation
    window, so a receiver that read only the last would refuse a request the contract
    accepts."""
    now = int(time.time())
    rotating = "0" * 64
    valid = signature_header(SECRET, BODY, at=now).partition("v1=")[2]

    assert verify(SECRET, f"t={now},v1={rotating},v1={valid}", BODY, now=now) is True


def test_every_refusal_is_the_same_false() -> None:
    """The surface's own rule: absent secret, absent header, stale timestamp, malformed
    header and wrong signature are one answer. The caller is a machine, and the
    differences between them are useful only to someone attacking the surface."""
    now = int(time.time())
    stale = signature_header(SECRET, BODY, at=now - TOLERANCE_SECONDS - 1)

    assert verify(None, signature_header(SECRET, BODY, at=now), BODY, now=now) is False
    assert verify(SECRET, None, BODY, now=now) is False
    assert verify(SECRET, stale, BODY, now=now) is False
    assert verify(SECRET, "not a signature", BODY, now=now) is False
    assert verify(SECRET, _header(t=now), BODY, now=now) is False
    assert verify(SECRET, "t=not-a-timestamp,v1=" + "0" * 64, BODY, now=now) is False
    assert verify(SECRET, signature_header("another-secret", BODY, at=now), BODY, now=now) is False
