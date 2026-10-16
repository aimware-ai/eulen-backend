"""Encryption of a stored secret: what is bound to what, what fails closed, and how keys rotate.

Pure. The properties that matter are negative ones — a value that must *not* open — so most
of these assert a refusal.
"""

from __future__ import annotations

import base64
import secrets

import pytest

from eulen.security import secretbox
from eulen.security.secretbox import SecretBox, SecretBoxError, is_sealed, parse_keys


def _key() -> bytes:
    return secrets.token_bytes(secretbox.KEY_BYTES)


def _box(**keys: bytes) -> SecretBox:
    identifiers = list(keys)
    return SecretBox(keys=keys, primary=identifiers[0])


CONTEXT = "reference_manager_connections:11111111:zotero:access_token"


def test_a_secret_round_trips() -> None:
    box = _box(k1=_key())

    sealed = box.seal("a-vendor-token", context=CONTEXT)

    assert box.open(sealed, context=CONTEXT) == "a-vendor-token"


def test_what_is_stored_does_not_contain_the_secret() -> None:
    box = _box(k1=_key())

    sealed = box.seal("super-secret-token-value", context=CONTEXT)

    assert is_sealed(sealed)
    assert "super-secret-token-value" not in sealed
    assert sealed.startswith(secretbox.PREFIX + "k1:")


def test_sealing_the_same_value_twice_gives_different_envelopes() -> None:
    """A fresh nonce per seal: two students with the same token, or one student re-saving it, are
    not recognisable as equal."""
    box = _box(k1=_key())

    assert box.seal("t", context=CONTEXT) != box.seal("t", context=CONTEXT)


def test_arabic_and_long_secrets_round_trip() -> None:
    box = _box(k1=_key())

    for value in ("رمز-الوصول", "x" * 10_000, "", "tab\tnewline\n"):
        assert box.open(box.seal(value, context=CONTEXT), context=CONTEXT) == value


def test_a_sealed_value_moved_to_another_row_or_column_does_not_open() -> None:
    """The context is authenticated: copying ciphertext around the table is not a way to use it."""
    box = _box(k1=_key())
    sealed = box.seal("t", context=CONTEXT)

    for elsewhere in (
        CONTEXT.replace("11111111", "22222222"),
        CONTEXT.replace("zotero", "mendeley"),
        CONTEXT.replace("access_token", "refresh_token"),
        "",
    ):
        with pytest.raises(SecretBoxError):
            box.open(sealed, context=elsewhere)


def test_a_tampered_value_does_not_open() -> None:
    box = _box(k1=_key())
    sealed = box.seal("t", context=CONTEXT)
    head, _, payload = sealed.rpartition(":")
    flipped = payload[:-2] + ("AA" if payload[-2:] != "AA" else "BB")

    with pytest.raises(SecretBoxError):
        box.open(f"{head}:{flipped}", context=CONTEXT)


def test_a_truncated_or_malformed_envelope_does_not_open() -> None:
    box = _box(k1=_key())
    sealed = box.seal("t", context=CONTEXT)

    for broken in (
        sealed[:-10],
        secretbox.PREFIX,
        secretbox.PREFIX + "k1",
        secretbox.PREFIX + "k1:",
        secretbox.PREFIX + "k1:!!!not-base64!!!",
        secretbox.PREFIX + "k1:" + base64.urlsafe_b64encode(b"short").decode(),
        "plain-vendor-token",
        "",
    ):
        with pytest.raises(SecretBoxError):
            box.open(broken, context=CONTEXT)


def test_a_value_sealed_under_another_key_does_not_open() -> None:
    sealed = _box(k1=_key()).seal("t", context=CONTEXT)

    with pytest.raises(SecretBoxError):
        _box(k1=_key()).open(sealed, context=CONTEXT)  # same id, different key
    with pytest.raises(SecretBoxError):
        _box(other=_key()).open(sealed, context=CONTEXT)  # id not held


def test_an_error_never_carries_the_secret_or_the_envelope() -> None:
    box = _box(k1=_key())
    sealed = box.seal("the-secret", context=CONTEXT)

    with pytest.raises(SecretBoxError) as refused:
        box.open(sealed, context="elsewhere")

    assert "the-secret" not in str(refused.value)
    assert sealed not in str(refused.value)


def test_a_key_is_rotated_by_adding_one_in_front() -> None:
    old, new = _key(), _key()
    before = _box(old=old).seal("t", context=CONTEXT)

    rotated = SecretBox(keys={"new": new, "old": old}, primary="new")

    assert rotated.open(before, context=CONTEXT) == "t"  # still opens
    assert rotated.needs_rotation(before)
    resealed = rotated.seal(rotated.open(before, context=CONTEXT), context=CONTEXT)
    assert not rotated.needs_rotation(resealed)
    assert resealed.startswith(secretbox.PREFIX + "new:")
    assert SecretBox(keys={"new": new}, primary="new").open(resealed, context=CONTEXT) == "t"


def test_a_legacy_plain_value_needs_rotation_and_is_not_sealed() -> None:
    box = _box(k1=_key())

    assert not is_sealed("a1b2c3d4e5f6")
    assert box.needs_rotation("a1b2c3d4e5f6")


@pytest.mark.parametrize(
    "keys",
    [
        {"k1": b"short"},
        {"k1": b"x" * 33},
        {"bad id": b"x" * 32},
        {"a:b": b"x" * 32},
        {"": b"x" * 32},
    ],
)
def test_a_box_refuses_a_malformed_key(keys: dict[str, bytes]) -> None:
    with pytest.raises(SecretBoxError):
        SecretBox(keys=keys, primary=next(iter(keys)))


def test_the_primary_must_be_one_of_the_keys() -> None:
    with pytest.raises(SecretBoxError):
        SecretBox(keys={"k1": _key()}, primary="k2")


def _spec(*identifiers: str) -> str:
    return ",".join(
        f"{identifier}:{base64.urlsafe_b64encode(_key()).decode()}" for identifier in identifiers
    )


def test_the_setting_is_read_first_key_seals_all_open() -> None:
    box = parse_keys(_spec("k2", "k1"))

    assert box.primary == "k2"
    assert set(box.keys) == {"k1", "k2"}


def test_the_setting_tolerates_whitespace_and_standard_base64() -> None:
    raw = _key()
    standard = base64.b64encode(raw).decode()  # may contain + and /

    box = parse_keys(f"  k1 : {standard} , ")

    assert box.keys["k1"] == raw


@pytest.mark.parametrize(
    "spec",
    [
        "",
        "   ",
        "novalue",
        "k1:",
        "k1:not-base64!!",
        "k1:" + base64.urlsafe_b64encode(b"x" * 16).decode(),
    ],
)
def test_a_malformed_setting_is_refused(spec: str) -> None:
    with pytest.raises(SecretBoxError):
        parse_keys(spec)


def test_a_repeated_key_id_is_refused() -> None:
    key = base64.urlsafe_b64encode(_key()).decode()

    with pytest.raises(SecretBoxError, match="twice"):
        parse_keys(f"k1:{key},k1:{key}")
