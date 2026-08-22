"""Cloudflare Turnstile, verified server-side (§6.1, §32.16).

Turnstile is chosen over hCaptcha and reCAPTCHA because it is free at Eulen's scale,
requires no user interaction in the common case — which is what "genuinely unobtrusive"
demands (§12.5) — and is natively supported by Supabase Auth's own signup path.

**Signup and password reset are therefore verified by the identity provider, not here.**
§6.1 is explicit that the check is enforced *by* the provider rather than bolted on in
front of it, and this backend hosts neither endpoint (§5.2). What *is* here is the third
of §6.1's three placements: **the suspicious-activity checkpoint of §6.3**, which is
Eulen's own and which no identity provider knows about.

**An unconfigured verifier fails the challenge rather than passing it.** A challenge
that cannot be verified has not been answered, and treating "no secret configured" as
"the human proved themselves" would silently disarm the one rung of §6.3's ladder that
stands between correlation and a block. This is §32.44's rule in its smallest form:
configuration is not availability, and neither is its absence a pass.

Nothing here ever names the secret in an error, per §21.1 — a failure logs the Turnstile
error codes Cloudflare returns and nothing else.
"""

from __future__ import annotations

import logging
from typing import Final

import httpx2

logger = logging.getLogger(__name__)

VERIFY_URL: Final = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
"""Cloudflare's server-side verification endpoint.

A constant rather than configuration: Turnstile is an architecturally-decided single
provider (§32.16), so its endpoint is a fact about that decision rather than a knob. The
credential is configuration; the vendor's URL is not.
"""

TOKEN_HEADER: Final = "X-Turnstile-Token"
"""Header carrying the widget's response token.

A header rather than a body field, because the checkpoint applies to *any* request that
crosses a correlation threshold, and a body field would mean every endpoint's request
schema grew a field for a control that is not about that endpoint.
"""

VERIFY_TIMEOUT_SECONDS: Final = 5.0
"""How long verification waits on Cloudflare.

Short: this sits on a request a student is waiting on. A timeout is a failed
verification, not a pass — see the module docstring.
"""

MAX_TOKEN_LENGTH: Final = 2048
"""Ceiling on an accepted token.

Cloudflare's tokens are a few hundred characters. Rejecting anything implausible before
making an outbound request means a caller cannot use this endpoint as an amplifier by
posting megabytes through it.
"""


class TurnstileVerifier:
    """Verifies a Turnstile token against Cloudflare.

    Takes the process's shared HTTP client rather than building its own, so connection
    reuse, timeouts and the outbound TLS posture are configured in one place.
    """

    def __init__(self, client: httpx2.AsyncClient, secret_key: str | None) -> None:
        self._client = client
        self._secret_key = secret_key

    @property
    def is_configured(self) -> bool:
        """Whether a verification secret exists. Costs no I/O, and says nothing about
        whether Cloudflare answers."""
        return self._secret_key is not None

    async def verify(self, token: str | None, remote_ip: str | None = None) -> bool:
        """Whether `token` is a genuine, unspent Turnstile response.

        `remote_ip` is passed through when known: Cloudflare validates the token against
        the address that solved it, which is what stops a token harvested from one
        client being replayed from another.

        Every failure mode returns `False` rather than raising. A challenge is a
        yes-or-no question and the caller's ladder (§6.3) already has a rung for "no";
        an exception escaping here would turn an unreachable Cloudflare into a 500 on a
        student's first request instead of into the challenge it actually is.
        """
        if self._secret_key is None:
            logger.warning("Turnstile challenge could not be verified: no secret configured")
            return False
        if not token or len(token) > MAX_TOKEN_LENGTH:
            return False

        form = {"secret": self._secret_key, "response": token}
        if remote_ip:
            form["remoteip"] = remote_ip

        try:
            response = await self._client.post(
                VERIFY_URL, data=form, timeout=VERIFY_TIMEOUT_SECONDS
            )
            response.raise_for_status()
            body = response.json()
        except Exception:
            # Deliberately broad: a transport error, a non-2xx, and a body that is not
            # JSON are the same answer to the caller, and enumerating the exception
            # types a third-party client can raise is a list that goes stale silently.
            logger.warning("Turnstile verification did not complete", exc_info=True)
            return False

        succeeded = bool(body.get("success")) if isinstance(body, dict) else False
        if not succeeded:
            codes = body.get("error-codes") if isinstance(body, dict) else None
            logger.info("Turnstile verification failed", extra={"turnstile_errors": codes})
        return succeeded
