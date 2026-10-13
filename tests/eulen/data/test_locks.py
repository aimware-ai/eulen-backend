"""`data/locks.py`: the advisory key that serialises one content address (§32.22).

Pure, and deliberately so: the key is derived here rather than by Postgres's own `hashtext`, so
what it must guarantee can be checked without a server — the same parts always name the same lock,
different parts never do, and the number fits the `bigint` the lock function takes.
"""

from __future__ import annotations

import hashlib

from eulen.data.locks import NAMESPACE, content_address_key


def test_the_same_parts_always_produce_the_same_key() -> None:
    """The whole requirement: two requests naming one upload must land on one lock."""
    assert content_address_key("student", "abc") == content_address_key("student", "abc")


def test_different_parts_produce_different_keys() -> None:
    """A lock shared too widely would serialise unrelated uploads; one shared too narrowly would
    not serialise anything."""
    assert content_address_key("student", "abc") != content_address_key("student", "abd")
    assert content_address_key("student", "abc") != content_address_key("other", "abc")


def test_the_parts_cannot_be_smuggled_across_the_separator() -> None:
    """`("a", "bc")` and `("ab", "c")` are two different uploads, so they must be two keys — a
    naive concatenation would make them one."""
    assert content_address_key("a", "bc") != content_address_key("ab", "c")


def test_the_key_fits_the_bigint_the_lock_function_takes() -> None:
    """`pg_advisory_xact_lock`'s single-argument form, which is why there is one namespace here
    rather than the two an int4 pair would need."""
    for parts in (("a",), ("", ""), ("x" * 500, "y" * 64)):
        key = content_address_key(*parts)
        assert -(2**63) <= key < 2**63


def test_the_namespace_separates_this_application_from_any_other_lock_holder() -> None:
    """Advisory locks share one 64-bit space with everything else connected to the server, so a
    bare digest must not be what this application asks for."""
    bare = int.from_bytes(hashlib.blake2b(b"abc", digest_size=8).digest(), "big", signed=True)
    assert content_address_key("abc") != bare
    assert content_address_key("abc") == int.from_bytes(
        hashlib.blake2b(f"{NAMESPACE}\x1fabc".encode(), digest_size=8).digest(),
        "big",
        signed=True,
    )
