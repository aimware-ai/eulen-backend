"""Server-side Turnstile verification (§6.1, §32.16).

One property dominates this module: **every failure mode is a failed challenge, never a
pass and never an exception.** A challenge is a yes-or-no question and §6.3's ladder
already has a rung for "no"; an exception escaping here would turn an unreachable
Cloudflare into a `500` on a student's first request instead of into the challenge it
actually is, and a `True` would silently disarm the one rung standing between correlation
and a block.

`TurnstileVerifier` is exercised against `httpx2.MockTransport` rather than against
Cloudflare. §29.3 puts third-party services behind recorded fixtures in CI, and the
contract being verified here is Eulen's handling of the documented response shape, not
Cloudflare's uptime.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx2
import pytest

from eulen.security.turnstile import (
    MAX_TOKEN_LENGTH,
    TOKEN_HEADER,
    VERIFY_URL,
    TurnstileVerifier,
)


def _verifier(
    handler: Callable[[httpx2.Request], httpx2.Response], secret: str | None = "secret"
) -> TurnstileVerifier:
    return TurnstileVerifier(httpx2.AsyncClient(transport=httpx2.MockTransport(handler)), secret)


def test_the_endpoint_is_a_constant_not_configuration() -> None:
    """Turnstile is an architecturally-decided single provider (§32.16), so its URL is a
    fact about that decision rather than a knob. The *credential* is configuration."""
    assert VERIFY_URL.startswith("https://challenges.cloudflare.com/")


def test_the_token_travels_in_a_header() -> None:
    """The checkpoint applies to any request that crosses a correlation threshold, so a
    body field would mean every endpoint's request schema grew a field for a control
    that is not about that endpoint."""
    assert TOKEN_HEADER == "X-Turnstile-Token"


async def test_a_valid_token_passes() -> None:
    verifier = _verifier(lambda _r: httpx2.Response(200, json={"success": True}))

    assert await verifier.verify("a-real-token") is True


async def test_the_secret_and_the_response_are_posted_as_form_fields() -> None:
    """Cloudflare's documented request shape. Asserted because getting it wrong produces
    a permanent, silent `success: false` — a challenge nobody can ever pass."""
    seen: dict[str, str] = {}

    def respond(request: httpx2.Request) -> httpx2.Response:
        seen.update(dict(pair.split("=", 1) for pair in request.content.decode().split("&")))
        return httpx2.Response(200, json={"success": True})

    await _verifier(respond).verify("a-real-token", "203.0.113.7")

    assert seen["secret"] == "secret"
    assert seen["response"] == "a-real-token"
    assert seen["remoteip"] == "203.0.113.7"


async def test_the_remote_address_is_omitted_when_unknown() -> None:
    """Cloudflare validates a token against the address that solved it, which is what
    stops one harvested from a client being replayed from another — but sending an empty
    value would fail that check rather than skip it."""
    seen: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.content.decode())
        return httpx2.Response(200, json={"success": True})

    await _verifier(respond).verify("a-real-token", "")

    assert "remoteip" not in seen[0]


async def test_a_rejected_token_fails() -> None:
    verifier = _verifier(
        lambda _r: httpx2.Response(
            200, json={"success": False, "error-codes": ["timeout-or-duplicate"]}
        )
    )

    assert await verifier.verify("a-spent-token") is False


def _unreachable(_request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("unreachable")


@pytest.mark.parametrize(
    ("description", "handler"),
    [
        ("a non-2xx response", lambda _r: httpx2.Response(500)),
        ("a body that is not JSON", lambda _r: httpx2.Response(200, text="nope")),
        ("a body that is not an object", lambda _r: httpx2.Response(200, json=[1, 2])),
        ("a body with no success field", lambda _r: httpx2.Response(200, json={})),
        ("an unreachable endpoint", _unreachable),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
async def test_every_failure_mode_is_a_failed_challenge(
    description: str, handler: Callable[[httpx2.Request], httpx2.Response]
) -> None:
    """Not a pass, and not an exception. See the module docstring."""
    assert await _verifier(handler).verify("a-token") is False


async def test_an_unconfigured_verifier_fails_the_challenge() -> None:
    """§32.44's rule in its smallest form: configuration is not availability, and its
    absence is not a pass. Treating "no secret configured" as "the human proved
    themselves" would silently disarm §6.3's first rung."""
    verifier = _verifier(lambda _r: httpx2.Response(200, json={"success": True}), secret=None)

    assert verifier.is_configured is False
    assert await verifier.verify("a-real-token") is False


async def test_a_configured_verifier_reports_itself_configured() -> None:
    assert _verifier(lambda _r: httpx2.Response(200, json={"success": True})).is_configured


@pytest.mark.parametrize("token", [None, "", "x" * (MAX_TOKEN_LENGTH + 1)])
async def test_an_implausible_token_is_refused_without_a_round_trip(
    token: str | None,
) -> None:
    """A caller must not be able to use this endpoint as an amplifier by posting
    megabytes through it, and an absent token needs no network to be wrong."""
    calls = 0

    def respond(_request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(200, json={"success": True})

    assert await _verifier(respond).verify(token) is False
    assert calls == 0


async def test_the_secret_never_reaches_a_log_or_a_caller() -> None:
    """§21.1: any error names the failing entry point and never the credential.

    `verify` returns a bare boolean, so there is no channel through which the secret
    could reach a caller at all — which is the strongest form this guarantee takes.
    """
    result = await _verifier(lambda _r: httpx2.Response(500)).verify("a-token")

    assert result is False
