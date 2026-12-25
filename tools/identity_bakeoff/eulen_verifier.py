"""Eulen's own `OidcIdentityProvider`, exactly as the application runs it.

Nothing is copied or re-implemented, so a change to the verifier changes what this measures.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import time
from collections.abc import Iterator
from typing import Any
from unittest import mock

import httpx2
import jwt

from eulen.accounts import identity


def build_provider(
    client: httpx2.AsyncClient,
    *,
    provider: str,
    issuer: str,
    jwks_url: str,
    audience: str,
    cache_seconds: int = 600,
) -> identity.OidcIdentityProvider:
    """A fresh verifier with its own (empty) key cache."""
    return identity.OidcIdentityProvider(
        client,
        provider=provider,
        issuer=issuer,
        jwks_url=jwks_url,
        audience=audience,
        cache_seconds=cache_seconds,
    )


async def verify(provider: identity.OidcIdentityProvider, token: str) -> dict[str, Any]:
    """Run a token through the verifier; the result is a plain dict either way.

    `{"ok": True, "subject": …, "email": …, "email_verified": …}` or
    `{"ok": False, "reason": …}` where the reason is the verifier's own code.
    """
    try:
        verified = await provider.verify(token)
    except identity.IdentityVerificationError as error:
        return {"ok": False, "reason": error.reason}
    return {
        "ok": True,
        "provider": verified.provider,
        "subject": verified.subject,
        "email": verified.email,
        "email_verified": verified.email_verified,
    }


def decode_unverified(token: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """`(header, claims)` without checking anything: for describing a token, never trusting one."""
    header: dict[str, Any] = jwt.get_unverified_header(token)
    claims: dict[str, Any] = jwt.decode(token, options={"verify_signature": False})
    return header, claims


class _Shifted(dt.datetime):
    """A `datetime` whose `now()` runs ahead, for exercising expiry without waiting for it."""

    shift = dt.timedelta(0)

    @classmethod
    def now(cls, tz: dt.tzinfo | None = None) -> _Shifted:
        base = dt.datetime.now(tz)
        return cls.fromtimestamp(base.timestamp() + cls.shift.total_seconds(), tz)


@contextlib.contextmanager
def clock_ahead(seconds: float) -> Iterator[None]:
    """Run the verifier with PyJWT's clock — and the verifier's own — `seconds` in the future."""
    _Shifted.shift = dt.timedelta(seconds=seconds)

    class _Time:
        @staticmethod
        def monotonic() -> float:
            return time.monotonic() + seconds

    with (
        mock.patch.object(jwt.api_jwt, "datetime", _Shifted),
        mock.patch.object(identity, "time", _Time),
    ):
        yield
