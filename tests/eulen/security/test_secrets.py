"""§21.6's credential cipher: what it guarantees, and what it refuses to do.

The properties here are the ones an attacker with a copy of the database, or with the ability
to write to it, must not be able to defeat — confidentiality of the stored token, detection of
a tampered one, and no path that writes a credential back in the clear. None of these needs a
database, which is deliberate: the primitive is pure, so the tests that pin its guarantees run
everywhere.
"""

from __future__ import annotations

import base64
import os

import pytest

from eulen.security.secrets import (
    KEY_BYTES,
    VERSION,
    CredentialCipherError,
    SecretBox,
)

KEY = base64.b64encode(os.urandom(KEY_BYTES)).decode()
OTHER_KEY = base64.b64encode(os.urandom(KEY_BYTES)).decode()

TOKEN = "zotero-access-token-abc123"
SECRET = "zotero-token-secret-xyz789"


def box(encoded: str = KEY) -> SecretBox:
    return SecretBox.from_base64(encoded)


def test_a_credential_round_trips() -> None:
    sealed = box().encrypt(TOKEN)

    assert box().decrypt(sealed) == TOKEN


def test_the_stored_value_is_not_the_credential() -> None:
    """The whole point: a database dump must not hand anyone a working token."""
    sealed = box().encrypt(TOKEN)

    assert TOKEN not in sealed
    assert sealed.startswith(f"{VERSION}:")


def test_the_same_credential_encrypts_differently_every_time() -> None:
    """A fresh nonce per value, so two connections to one vendor are not distinguishable by
    their ciphertext — and so a nonce is never reused under one key."""
    first, second = box().encrypt(TOKEN), box().encrypt(TOKEN)

    assert first != second
    assert box().decrypt(first) == box().decrypt(second) == TOKEN


def test_a_tampered_value_is_refused_rather_than_decrypted() -> None:
    """AES-GCM authenticates. A flipped byte must raise, never open to something else — a
    caller that treated a wrong token as "no token" would send it to the vendor and act on
    whatever came back."""
    sealed = box().encrypt(TOKEN)
    tampered = sealed[:-4] + ("AAAA" if not sealed.endswith("AAAA") else "BBBB")

    with pytest.raises(CredentialCipherError):
        box().decrypt(tampered)


def test_the_wrong_key_is_refused_rather_than_silently_wrong() -> None:
    """A rotated key with no re-encryption is an operator error a student must not pay for by
    having their connection quietly stop working."""
    sealed = box().encrypt(TOKEN)

    with pytest.raises(CredentialCipherError):
        box(OTHER_KEY).decrypt(sealed)


def test_a_value_written_before_encryption_is_read_as_it_stands() -> None:
    """The rollout window: rows written by the version before this one hold bare tokens, and a
    migration cannot run before the code that reads them. Tolerated on read, never on write."""
    assert box().decrypt(TOKEN) == TOKEN
    assert not SecretBox.is_encrypted(TOKEN)


def test_a_truncated_value_is_refused() -> None:
    with pytest.raises(CredentialCipherError):
        box().decrypt(f"{VERSION}:")


def test_a_value_that_is_not_base64_is_refused() -> None:
    with pytest.raises(CredentialCipherError):
        box().decrypt(f"{VERSION}:not base64!!")


def test_a_key_of_the_wrong_length_is_refused() -> None:
    """Refused rather than stretched or truncated: a 16-byte key silently widened to 32 would
    be a weaker cipher than the one this module says it uses."""
    with pytest.raises(CredentialCipherError):
        SecretBox(os.urandom(16))


def test_a_key_that_is_not_base64_is_refused() -> None:
    with pytest.raises(CredentialCipherError):
        SecretBox.from_base64("not base64!!")


def test_a_legacy_value_is_left_alone_by_encryption() -> None:
    """Idempotence, which the backfill migration depends on: re-running it must not
    double-encrypt a row."""
    already = box().encrypt(TOKEN)

    assert SecretBox.is_encrypted(already)
    assert box().decrypt(already) == TOKEN


@pytest.mark.parametrize("value", ["", "x", "a" * 5000])
def test_edge_shaped_credentials_round_trip(value: str) -> None:
    assert box().decrypt(box().encrypt(value)) == value


def test_a_credential_holding_non_ascii_round_trips() -> None:
    """Nothing about a vendor token is guaranteed to be ASCII."""
    value = "tokén-密钥-🔐"

    assert box().decrypt(box().encrypt(value)) == value
