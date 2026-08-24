"""Object storage against the real private bucket (§4.3, §32.5, §32.22).

Three of these are the Phase 2 verification items, and each guards a property that is
invisible until it has already failed:

- **A bucket-level public-read attempt fails.** A bucket that quietly became readable
  looks identical from inside the application, where every read is signed anyway. The
  only way to know is to ask for an object without a signature and be refused.
- **Presigned URL expiry is asserted**, not assumed. A signed URL whose expiry silently
  failed to apply works perfectly, forever, which is the failure.
- **The same bytes uploaded twice produce one object.** Content addressing is what makes
  a fork share its parent's attachments instead of copying them (§32.22), and a second
  upload that produced a second object would be indistinguishable from a working one
  until the storage bill arrived.

Every object these tests write is removed afterwards, and each is written under a digest
of bytes unique to the run, so two concurrent runs cannot collide.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from botocore.exceptions import ClientError

from config import Environment, load_settings
from config.base import AppSettings
from eulen.data.objects import (
    RETENTION,
    ObjectStorage,
    ObjectStorageNotConfiguredError,
    StoragePrefix,
    content_addressed_key,
    sha256_digest,
)

TEXT_PLAIN = "text/plain"


@pytest.fixture
async def written(storage: ObjectStorage) -> AsyncIterator[list[str]]:
    """Keys to remove when the test ends, whether it passed or not."""
    keys: list[str] = []
    try:
        yield keys
    finally:
        for key in keys:
            await storage.delete(key)


def _unique_bytes() -> bytes:
    return f"eulen phase 2 verification {uuid.uuid4()}".encode()


# ------------------------------------------------------------------- pure functions ---


def test_the_four_prefixes_of_section_4_3_are_four() -> None:
    assert {prefix.name for prefix in StoragePrefix} == {
        "ATTACHMENT",
        "PAGE_IMAGE",
        "EXPORT",
        "TEMPORARY",
    }


def test_every_prefix_ends_in_a_slash() -> None:
    """The slash is what makes a prefix a folder to a lifecycle rule and to every S3
    listing. Leaving it to the caller is how `exp` and `exp/` become two namespaces with
    one lifecycle rule between them."""
    assert all(prefix.value.endswith("/") for prefix in StoragePrefix)


def test_every_prefix_declares_its_retention() -> None:
    """§4.3 gives all four a lifecycle, and two of them are `None` on purpose.

    Data retention is indefinite and there is no scheduled purge job anywhere in this
    backend (§4.6); the two finite entries are regenerable artifacts and ingestion
    temporaries, neither of which is user content.
    """
    assert set(RETENTION) == set(StoragePrefix)
    assert RETENTION[StoragePrefix.ATTACHMENT] is None
    assert RETENTION[StoragePrefix.PAGE_IMAGE] is None

    export = RETENTION[StoragePrefix.EXPORT]
    temporary = RETENTION[StoragePrefix.TEMPORARY]
    assert export is not None and export.days == 7
    assert temporary is not None and temporary.days == 1


def test_a_key_is_its_prefix_and_nothing_but_the_digest() -> None:
    """No user or thread segment, deliberately: two students who upload the same file
    must arrive at the same key or the object is not shared (§32.22)."""
    digest = sha256_digest(b"grounded")

    assert content_addressed_key(StoragePrefix.ATTACHMENT, digest) == f"att/{digest}"


@pytest.mark.parametrize(
    "invalid",
    ["", "abc", "A" * 64, f"{'a' * 63}z!", "g" * 64],
    ids=["empty", "short", "uppercase", "punctuation", "non-hex"],
)
def test_a_key_refuses_anything_that_is_not_a_digest(invalid: str) -> None:
    """The key is the integrity claim. A key built from something that is not a digest is
    a name that does not describe its contents."""
    with pytest.raises(ValueError, match="SHA-256"):
        content_addressed_key(StoragePrefix.ATTACHMENT, invalid)


def test_an_unconfigured_storage_refuses_to_be_used() -> None:
    storage = ObjectStorage(load_settings(Environment.TEST))

    assert not storage.is_configured()
    with pytest.raises(ObjectStorageNotConfiguredError):
        _ = storage.client
    with pytest.raises(ObjectStorageNotConfiguredError):
        _ = storage.bucket


def test_partial_configuration_counts_as_unconfigured() -> None:
    """An endpoint without credentials is not "nearly configured" — it is a deployment
    that would fail on its first upload, and readiness must say `not_configured`."""
    settings = load_settings(Environment.TEST).model_copy(
        update={"object_storage_endpoint": "https://example.invalid"}
    )

    assert not ObjectStorage(settings).is_configured()


# ----------------------------------------------------------------- the real bucket ---


async def test_the_probe_reaches_the_bucket(storage: ObjectStorage) -> None:
    """`HeadBucket` proves four things at once: the endpoint resolves, the credentials
    authenticate, the bucket exists, and this token may reach it."""
    await storage.probe()


async def test_the_same_bytes_uploaded_twice_produce_one_object(
    storage: ObjectStorage, written: list[str]
) -> None:
    """§32.22's whole claim, asserted end to end.

    Both the key and the object count are checked. Equal keys alone would be satisfied by
    an implementation that re-uploaded over the top, which is one object but not the
    saving; the listing is what shows there is exactly one.
    """
    data = _unique_bytes()

    first = await storage.put(StoragePrefix.ATTACHMENT, data, content_type=TEXT_PLAIN)
    written.append(first)
    second = await storage.put(StoragePrefix.ATTACHMENT, data, content_type=TEXT_PLAIN)

    assert first == second == content_addressed_key(StoragePrefix.ATTACHMENT, sha256_digest(data))

    listing = storage.client.list_objects_v2(Bucket=storage.bucket, Prefix=first)
    assert listing["KeyCount"] == 1


async def test_different_bytes_produce_different_objects(
    storage: ObjectStorage, written: list[str]
) -> None:
    """The other half of content addressing: sharing must not extend to files that only
    happen to be uploaded together."""
    first = await storage.put(StoragePrefix.ATTACHMENT, _unique_bytes(), content_type=TEXT_PLAIN)
    written.append(first)
    second = await storage.put(StoragePrefix.ATTACHMENT, _unique_bytes(), content_type=TEXT_PLAIN)
    written.append(second)

    assert first != second


async def test_a_presigned_url_reads_the_object_back(
    storage: ObjectStorage, written: list[str]
) -> None:
    data = _unique_bytes()
    key = await storage.put(StoragePrefix.ATTACHMENT, data, content_type=TEXT_PLAIN)
    written.append(key)

    url = await storage.presigned_read_url(key)
    async with httpx2.AsyncClient() as http:
        response = await http.get(url)

    assert response.status_code == 200
    assert response.content == data


async def test_a_presigned_url_carries_the_configured_expiry(
    storage: ObjectStorage, written: list[str]
) -> None:
    """§4.3's 300-second default, read off the signature rather than assumed.

    A signed URL whose expiry silently failed to apply works perfectly and forever, which
    is exactly the leak the short expiry exists to prevent: a link pasted into a shared
    document outliving the reason it was issued.
    """
    key = await storage.put(StoragePrefix.ATTACHMENT, _unique_bytes(), content_type=TEXT_PLAIN)
    written.append(key)

    url = await storage.presigned_read_url(key)
    query = parse_qs(urlsplit(url).query)

    assert query["X-Amz-Expires"] == ["300"]


async def test_a_presigned_url_stops_working_once_it_has_expired(
    storage_settings: AppSettings, storage: ObjectStorage, written: list[str]
) -> None:
    """The expiry is enforced by the server, not merely stated in the URL.

    The URL is signed by an `ObjectStorage` configured with a one-second expiry and then
    allowed to elapse. Two alternatives were rejected: signing with a negative expiry
    tests the storage provider's argument validation rather than its enforcement -- it
    refuses the URL as malformed, which is a different refusal for a different reason --
    and waiting out the real 300-second default would be a test nobody runs. Configuring
    the expiry rather than passing it exercises the same path production uses.

    The wait is several times the expiry rather than a second past it, because a
    presigned URL's window is measured from the **signing** clock: a developer machine
    running a few seconds ahead of the storage provider extends the window by exactly
    that much, and a one-second margin here would make this a detector of local clock
    skew rather than of server-side enforcement.
    """
    key = await storage.put(StoragePrefix.ATTACHMENT, _unique_bytes(), content_type=TEXT_PLAIN)
    written.append(key)

    brief = ObjectStorage(
        storage_settings.model_copy(update={"object_storage_presigned_ttl_seconds": 1})
    )
    url = await brief.presigned_read_url(key)
    await asyncio.sleep(8)

    async with httpx2.AsyncClient() as http:
        response = await http.get(url)

    assert response.status_code >= 400
    assert b"probe" not in response.content


async def test_an_unsigned_read_is_refused(storage: ObjectStorage, written: list[str]) -> None:
    """The Phase 2 verification item: a bucket-level public-read attempt fails.

    This is the inverse of Track A's policy and the reason §32.5 exists. A bucket that
    quietly became public looks identical from inside the application, where every read
    is signed anyway; the only way to know is to ask without a signature.
    """
    data = _unique_bytes()
    key = await storage.put(StoragePrefix.ATTACHMENT, data, content_type=TEXT_PLAIN)
    written.append(key)

    signed = await storage.presigned_read_url(key)
    unsigned = urlsplit(signed)._replace(query="").geturl()

    async with httpx2.AsyncClient() as http:
        response = await http.get(unsigned)

    assert response.status_code >= 400, (
        "an unsigned request read the object back, so the bucket is publicly readable"
    )
    assert response.content != data

    # The exact code is the storage provider's to choose and is deliberately not pinned:
    # R2 answers an unsigned request with `400 InvalidArgument: Authorization` where AWS
    # answers `403 AccessDenied`. Asserting one of them would make this test a statement
    # about the current vendor rather than about the property §32.5 decides, which is
    # that the object is not readable without a signature.


async def test_a_deleted_object_is_gone(storage: ObjectStorage) -> None:
    key = await storage.put(StoragePrefix.TEMPORARY, _unique_bytes(), content_type=TEXT_PLAIN)
    assert await storage.exists(key)

    await storage.delete(key)

    assert not await storage.exists(key)


async def test_an_error_that_is_not_a_missing_object_is_raised(
    storage_settings: AppSettings,
) -> None:
    """`exists` answers "is it there", and must not answer it for any other failure.

    A 404 is the question being asked. A 403 -- here, a bucket this token is not scoped
    to -- means the answer is unknown, and returning `False` would make `put` upload over
    a bucket it cannot see, or make a caller conclude an object was lost. The token being
    scoped to one bucket is what makes this reachable without arranging anything.
    """
    elsewhere = ObjectStorage(
        storage_settings.model_copy(update={"object_storage_bucket": "aimware-media-dev"})
    )

    with pytest.raises(ClientError):
        await elsewhere.exists("att/" + "0" * 64)
