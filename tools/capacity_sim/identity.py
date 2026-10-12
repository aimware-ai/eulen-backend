"""Signed tokens for simulated students, verified by the backend's unmodified OIDC verifier.

The load generator authenticates the way a real client does: a bearer token signed with a
private key whose public half is published as a JWKS document (served by the provider process,
on loopback). `eulen/accounts/identity.py` fetches that document, checks the signature, expiry,
issuer and audience, and resolves the account — so the cost of verifying a token is part of
every simulated request, exactly as it is part of every production one.

ES256 because it is one of the two algorithms the verifier accepts (`SIGNING_ALGORITHMS`) and
the one the launch identity service signs with.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm

ISSUER: Final = "http://127.0.0.1/capacity-sim/auth/v1"
AUDIENCE: Final = "authenticated"
TOKEN_LIFETIME_SECONDS: Final = 6 * 60 * 60
"""Longer than any scenario, so no simulated student's token expires mid-run — a refresh flow is
the identity service's load, not this backend's."""


@dataclass(frozen=True, slots=True)
class SigningKey:
    """One ES256 key pair and the id it is published under."""

    kid: str
    private: ec.EllipticCurvePrivateKey

    @classmethod
    def generate(cls) -> SigningKey:
        return cls(kid=uuid.uuid4().hex, private=ec.generate_private_key(ec.SECP256R1()))

    def save(self, path: Path) -> None:
        """Write the key where the provider process and the load generator both read it.

        A throwaway key for one run on one runner, never a credential of anything real.
        """
        pem = self.private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        path.write_text(json.dumps({"kid": self.kid, "pem": pem.decode("ascii")}), "utf-8")

    @classmethod
    def load(cls, path: Path) -> SigningKey:
        stored = json.loads(path.read_text("utf-8"))
        private = serialization.load_pem_private_key(stored["pem"].encode("ascii"), None)
        if not isinstance(private, ec.EllipticCurvePrivateKey):
            raise TypeError(f"{path} does not hold an elliptic-curve private key.")
        return cls(kid=str(stored["kid"]), private=private)

    def jwks(self) -> dict[str, Any]:
        """The JWKS document the verifier fetches: the public key only."""
        public: dict[str, Any] = json.loads(ECAlgorithm.to_jwk(self.private.public_key()))
        public.update({"kid": self.kid, "alg": "ES256", "use": "sig"})
        return {"keys": [public]}

    def token(self, subject: str, email: str, *, now: float | None = None) -> str:
        """A token for `subject`, with a verified address (§6.2's gate is not under test)."""
        issued = int(time.time() if now is None else now)
        claims = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": subject,
            "email": email,
            "email_verified": True,
            "iat": issued,
            "exp": issued + TOKEN_LIFETIME_SECONDS,
        }
        return jwt.encode(claims, self.private, algorithm="ES256", headers={"kid": self.kid})


__all__ = ["AUDIENCE", "ISSUER", "TOKEN_LIFETIME_SECONDS", "SigningKey"]
