"""Authenticated encryption for a secret that must be stored and later used — an OAuth token.

**Why this exists.** A reference-manager connection holds a student's long-lived grant to their
Zotero or Mendeley library. A hash would be useless (the token must be presented to the vendor),
so the only protection at rest is encryption; kept as plain text, a database backup, a replica or
a stray `SELECT` is a working credential for every connected student's library.

**AES-256-GCM, from `cryptography`'s primitives, not a hand-rolled scheme and not a higher-level
recipe with weaker parameters.** An AEAD gives confidentiality and integrity in one operation: a
token altered in the database fails to open instead of decrypting to something. Each seal draws a
fresh 96-bit random nonce, which is safe for the number of values one key will ever seal here
(NIST SP 800-38D bounds random-nonce use at 2^32 messages per key; this stores thousands).

**The ciphertext is bound to where it lives.** The caller passes a `context` — which user's row,
which vendor, which column — and it is authenticated as associated data. A sealed value copied
into another student's row, or from the access-token column into the refresh-token column, fails
to open: moving ciphertext around the table is not a way to use it.

**Keys rotate without a flag day.** The envelope names the key that sealed it
(`sealed:v1:<key id>:<payload>`). A `SecretBox` holds every key still needed to *open* and one
primary to *seal* with, so a new key is added first, then made primary, and the old one dropped
once nothing is sealed under it (`needs_rotation`).

**Nothing here logs, prints or formats a secret**, and an error never carries one: a failure says
which part of the envelope was wrong, not what it contained.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PREFIX: Final = "sealed:v1:"
"""What every sealed value begins with. Vendor tokens (hex, or base64 without a colon) never do,
which is what lets a legacy plain-text value be told apart from a sealed one."""

KEY_BYTES: Final = 32
"""AES-256."""

NONCE_BYTES: Final = 12
"""GCM's recommended 96-bit nonce."""

_KEY_ID: Final = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class SecretBoxError(ValueError):
    """A sealed value could not be opened, or a key could not be read.

    Deliberately says only what was structurally wrong. The cause of a failed open is
    indistinguishable between a wrong key, a wrong context and a tampered value, and the error
    must not help an attacker tell them apart.
    """


def is_sealed(value: str) -> bool:
    """Whether `value` is an envelope this module produced (as opposed to a legacy plain token)."""
    return value.startswith(PREFIX)


def _b64decode(text: str) -> bytes:
    """Base64, URL-safe or standard alphabet, strictly: a character outside the alphabet is an
    error, where `urlsafe_b64decode` would drop it and decode what is left."""
    standard = text.replace("-", "+").replace("_", "/")
    try:
        return base64.b64decode(standard + "=" * (-len(standard) % 4), validate=True)
    except (binascii.Error, ValueError) as error:
        raise SecretBoxError("not valid base64") from error


@dataclass(frozen=True, slots=True)
class SecretBox:
    """The keys a process can open with, and the one it seals with."""

    keys: Mapping[str, bytes]
    primary: str

    def __post_init__(self) -> None:
        if self.primary not in self.keys:
            raise SecretBoxError("the primary key is not among the keys")
        for identifier, key in self.keys.items():
            if not _KEY_ID.match(identifier):
                raise SecretBoxError("a key id is 1-32 letters, digits, '-' or '_'")
            if len(key) != KEY_BYTES:
                raise SecretBoxError(f"key {identifier!r} is not {KEY_BYTES} bytes")

    def seal(self, plaintext: str, *, context: str) -> str:
        """`plaintext` as an envelope bound to `context`."""
        nonce = os.urandom(NONCE_BYTES)
        sealed = AESGCM(self.keys[self.primary]).encrypt(
            nonce, plaintext.encode("utf-8"), context.encode("utf-8")
        )
        payload = base64.urlsafe_b64encode(nonce + sealed).decode("ascii").rstrip("=")
        return f"{PREFIX}{self.primary}:{payload}"

    def open(self, envelope: str, *, context: str) -> str:
        """The plaintext `envelope` holds, if sealed under one of these keys for `context`."""
        if not is_sealed(envelope):
            raise SecretBoxError("not a sealed value")
        identifier, separator, payload = envelope[len(PREFIX) :].partition(":")
        if not separator:
            raise SecretBoxError("malformed envelope")
        key = self.keys.get(identifier)
        if key is None:
            raise SecretBoxError("sealed under a key this process does not hold")
        raw = _b64decode(payload)
        if len(raw) <= NONCE_BYTES:
            raise SecretBoxError("malformed envelope")
        try:
            plaintext = AESGCM(key).decrypt(
                raw[:NONCE_BYTES], raw[NONCE_BYTES:], context.encode("utf-8")
            )
        except InvalidTag as error:
            raise SecretBoxError("could not be opened") from error
        return plaintext.decode("utf-8")

    def needs_rotation(self, envelope: str) -> bool:
        """Whether `envelope` was sealed under a key other than the current primary."""
        if not is_sealed(envelope):
            return True
        return envelope[len(PREFIX) :].partition(":")[0] != self.primary


def parse_keys(spec: str) -> SecretBox:
    """A box from `kid:base64key[,kid:base64key...]` — the first key seals, all of them open.

    The format of the `OAUTH_TOKEN_ENCRYPTION_KEYS` setting. A key is 32 random bytes,
    URL-safe base64 (`python -c "import secrets,base64;
    print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"`).
    """
    keys: dict[str, bytes] = {}
    primary: str | None = None
    for entry in (part.strip() for part in spec.split(",") if part.strip()):
        identifier, separator, encoded = entry.partition(":")
        identifier = identifier.strip()
        if not separator:
            raise SecretBoxError("each key is written id:base64key")
        if identifier in keys:
            raise SecretBoxError(f"key id {identifier!r} appears twice")
        keys[identifier] = _b64decode(encoded.strip())
        primary = primary or identifier
    if primary is None:
        raise SecretBoxError("no key was given")
    return SecretBox(keys=keys, primary=primary)


__all__ = [
    "KEY_BYTES",
    "NONCE_BYTES",
    "PREFIX",
    "SecretBox",
    "SecretBoxError",
    "is_sealed",
    "parse_keys",
]
