"""Eulen's own `OidcIdentityProvider`, loaded from the repository file exactly as it is.

The module is imported by path rather than through the `eulen` package: `eulen.accounts`'s
`__init__` pulls in the rest of the application, which a measurement of an identity server
should not need installed, while `identity.py` itself imports only `httpx2`, `jwt` and the
standard library. Nothing is copied or re-implemented, so a change to the verifier changes what
this measures.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import sys
import time
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import jwt

REPOSITORY = Path(__file__).resolve().parents[2]
_MODULE_PATH = REPOSITORY / "eulen" / "accounts" / "identity.py"


def load_identity_module() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("eulen_identity_under_test", _MODULE_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {_MODULE_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


IDENTITY = load_identity_module()
IdentityVerificationError: type[Exception] = IDENTITY.IdentityVerificationError


def build_provider(
    client: httpx2.AsyncClient,
    *,
    provider: str,
    issuer: str,
    jwks_url: str,
    audience: str,
    cache_seconds: int = 600,
) -> Any:
    """A fresh verifier with its own (empty) key cache."""
    return IDENTITY.OidcIdentityProvider(
        client,
        provider=provider,
        issuer=issuer,
        jwks_url=jwks_url,
        audience=audience,
        cache_seconds=cache_seconds,
    )


async def verify(provider: Any, token: str) -> dict[str, Any]:
    """Run a token through the verifier; the result is a plain dict either way.

    `{"ok": True, "subject": …, "email": …, "email_verified": …}` or
    `{"ok": False, "reason": …}` where the reason is the verifier's own code.
    """
    try:
        identity = await provider.verify(token)
    except IdentityVerificationError as error:
        return {"ok": False, "reason": getattr(error, "reason", str(error))}
    return {
        "ok": True,
        "provider": identity.provider,
        "subject": identity.subject,
        "email": identity.email,
        "email_verified": identity.email_verified,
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
    original_datetime = jwt.api_jwt.datetime  # type: ignore[attr-defined]
    original_time = getattr(IDENTITY, "time")  # noqa: B009
    _Shifted.shift = dt.timedelta(seconds=seconds)

    class _Time:
        @staticmethod
        def monotonic() -> float:
            return time.monotonic() + seconds

    jwt.api_jwt.datetime = _Shifted  # type: ignore[attr-defined]
    setattr(IDENTITY, "time", _Time)  # noqa: B010
    try:
        yield
    finally:
        jwt.api_jwt.datetime = original_datetime  # type: ignore[attr-defined]
        setattr(IDENTITY, "time", original_time)  # noqa: B010
        _Shifted.shift = dt.timedelta(0)
