"""Encryption at rest for the third-party credentials Eulen stores on a student's behalf
(§16.1, §21.6).

**The one credential class this backend holds is an OAuth token, and a token is not the
student's content.** §4.6 keeps a deleted account's content indefinitely, but a live OAuth
grant is a standing authorization to read a student's reference library on their behalf —
it is a capability, not a record, and storing it in the clear means a database dump is a
set of working keys. So it is encrypted before it is written, and the key never lives in the
database.

**AES-256-GCM, not a hash and not a password KDF.** These values must be *read back*, so
they are encrypted rather than hashed, and GCM gives confidentiality and integrity in one
primitive: a token whose ciphertext was tampered with fails to open rather than decrypting
to something else. The key is a 32-byte secret supplied by configuration, not derived from
a password — there is no human-chosen passphrase here to stretch.

**A version prefix, so the scheme can change without a flag day.** A stored value is
`v1:<base64(nonce || ciphertext || tag)>`. `v1` names the whole construction — AES-256-GCM,
a fresh 96-bit random nonce per value, no associated data — so a later `v2` can be read
beside it and migrated on write rather than decided by a deployment-wide switch.

**A value with no prefix is read as plaintext, and that is deliberate.** Rows written before
this existed hold bare tokens, and a migration cannot run before the code that reads them.
Tolerating them on *read* means a rollout in either order is safe; the write path never
produces one, and the migration (`0024`) encrypts what is already stored. The tolerance is a
transition, not a second format — `is_encrypted` is what a reader checks to know which it
has, and `decrypt` returning it unchanged is the honest answer for a legacy row rather than
a `None` every caller would have to branch on.
"""

from __future__ import annotations

import base64
import binascii
import os
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

VERSION: Final = "v1"
"""The construction's name, stored as the value's prefix. See this module's docstring."""

_PREFIX: Final = f"{VERSION}:"

_NONCE_BYTES: Final = 12
"""96 bits, the size AES-GCM is specified for and the size that needs no nonce derivation.

A fresh random nonce per value: the same key encrypting twice must not reuse one, and at
these volumes (a token per student per vendor) collision risk from a random 96-bit nonce is
negligible — the birthday bound is around 2^32 encryptions under one key.
"""

KEY_BYTES: Final = 32
"""AES-256's key size. Anything else is refused rather than stretched or truncated."""


class CredentialCipherError(RuntimeError):
    """A credential could not be encrypted or decrypted."""


class CredentialKeyMissingError(CredentialCipherError):
    """A credential operation was attempted with no key configured.

    Raised where a *writer* would otherwise store a secret in the clear. The routes that
    hold a vendor credential treat this as the vendor being unavailable (§32.44) rather
    than as a failure — an unconfigured key is a deployment that does not offer the
    capability, exactly as an unset client id is.
    """


class SecretBox:
    """AES-256-GCM over the credentials this backend stores.

    Constructed from the configured key (`from_base64`) and held once per process, the way
    every other collaborator here is. Deliberately carries no settings dependency: it takes
    bytes, so it is exercised in tests without a configuration surface.
    """

    __slots__ = ("_cipher",)

    def __init__(self, key: bytes) -> None:
        if len(key) != KEY_BYTES:
            raise CredentialCipherError(
                f"the credential key must be {KEY_BYTES} bytes, not {len(key)}."
            )
        self._cipher = AESGCM(key)

    @classmethod
    def from_base64(cls, encoded: str) -> SecretBox:
        """The box for a base64 key, as configuration supplies it.

        Base64 rather than a raw string so the key is an opaque blob a deployment can
        generate and rotate, not something a human is tempted to choose. `validate=True`
        so a key with stray characters is refused here rather than silently decoded to
        the wrong bytes.
        """
        try:
            key = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as error:
            raise CredentialCipherError("the credential key is not valid base64.") from error
        return cls(key)

    @staticmethod
    def is_encrypted(value: str) -> bool:
        """Whether a stored value is one of ours, rather than a pre-encryption legacy row."""
        return value.startswith(_PREFIX)

    def encrypt(self, plaintext: str) -> str:
        """`plaintext` as the versioned, authenticated value to store."""
        nonce = os.urandom(_NONCE_BYTES)
        sealed = self._cipher.encrypt(nonce, plaintext.encode("utf-8"), None)
        return _PREFIX + base64.b64encode(nonce + sealed).decode("ascii")

    def decrypt(self, stored: str) -> str:
        """The plaintext of a stored value, or the value itself where it is not encrypted.

        A legacy value is returned unchanged (see this module's docstring). A `v1` value
        that will not open raises: a tampered or truncated ciphertext is a fact a caller
        must not mistake for "no credential", because acting on it would mean using a token
        that is not the one that was stored.
        """
        if not self.is_encrypted(stored):
            return stored
        try:
            raw = base64.b64decode(stored[len(_PREFIX) :], validate=True)
        except (binascii.Error, ValueError) as error:
            raise CredentialCipherError("the stored credential is not valid base64.") from error
        if len(raw) <= _NONCE_BYTES:
            raise CredentialCipherError("the stored credential is too short to hold a nonce.")
        nonce, sealed = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
        try:
            return self._cipher.decrypt(nonce, sealed, None).decode("utf-8")
        except InvalidTag as error:
            raise CredentialCipherError(
                "the stored credential did not authenticate — it was altered, or the key "
                "that wrote it is not the configured one."
            ) from error


__all__ = [
    "KEY_BYTES",
    "VERSION",
    "CredentialCipherError",
    "CredentialKeyMissingError",
    "SecretBox",
]
