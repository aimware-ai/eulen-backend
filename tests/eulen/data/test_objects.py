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
from datetime import UTC, datetime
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


def test_the_four_prefixes_of_section_4_3_are_four_plus_section_25_4s_and_16_6s() -> None:
    """§4.3's four, the fifth §25.4 asks for by name, and §16.6's profile pictures.

    The fifth is not a convenience: §25.4 requires the platform-side account archive to
    land "in its own storage prefix", separate from the `exp/` namespace the product's own
    download path enumerates, and only its *lifecycle* is shared. The sixth holds pictures
    named by their row rather than their content, which no other prefix does for user data.
    """
    assert {prefix.name for prefix in StoragePrefix} == {
        "ATTACHMENT",
        "PAGE_IMAGE",
        "EXPORT",
        "TEMPORARY",
        "ACCOUNT_EXPORT",
        "PICTURE",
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
    # Deleted by the code that ends a picture, never by a lifecycle rule (§16.6).
    assert RETENTION[StoragePrefix.PICTURE] is None

    export = RETENTION[StoragePrefix.EXPORT]
    temporary = RETENTION[StoragePrefix.TEMPORARY]
    account = RETENTION[StoragePrefix.ACCOUNT_EXPORT]
    assert export is not None and export.days == 7
    assert temporary is not None and temporary.days == 1
    # §25.4: "deleted after 7 days, matching §4.3's `exp/` lifecycle."
    assert account is not None and account.days == 7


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


# ------------------------------------------------ Phase 9: the presigned upload path ---


async def test_an_object_reads_back_byte_for_byte(
    storage: ObjectStorage, written: list[str]
) -> None:
    """The ingestion worker's only way to reach an upload (§7.7).

    With a presigned upload the API never sees the bytes, so magic-byte re-validation and
    the digest check both happen on what this returns — and a `get` that returned anything
    but the exact bytes would make both checks meaningless.
    """
    data = _unique_bytes()
    key = await storage.put(StoragePrefix.ATTACHMENT, data, content_type=TEXT_PLAIN)
    written.append(key)

    assert await storage.get(key) == data


async def test_a_presigned_put_uploads_and_a_presigned_get_reads_it_back(
    storage: ObjectStorage, written: list[str]
) -> None:
    """§26.2's presigned upload, end to end against the real bucket.

    **Why an upload does not go through the API**: a 200 MB lecture recording streamed
    through a request handler occupies an API worker for the whole transfer. What is
    asserted here is that the URL this backend issues is one a client can actually `PUT`
    to, which is the only part of that claim the backend owns.
    """
    data = _unique_bytes()
    key = content_addressed_key(StoragePrefix.ATTACHMENT, sha256_digest(data))
    written.append(key)

    url = await storage.presigned_write_url(key, content_type=TEXT_PLAIN, content_length=len(data))
    async with httpx2.AsyncClient() as http:
        upload = await http.put(url, content=data, headers={"Content-Type": TEXT_PLAIN})

    assert upload.status_code < 300
    assert await storage.get(key) == data


async def test_a_presigned_put_binds_the_content_type_it_was_signed_for(
    storage: ObjectStorage, written: list[str]
) -> None:
    """The type is bound into the signature, so the stored object's metadata and the
    `attachments` row agree.

    It is a *declaration* rather than a guarantee — the sniffer is the guarantee (§7.6) —
    but a `PUT` that could store the bytes under any type at all would let the row and the
    object disagree from the moment it landed.
    """
    data = _unique_bytes()
    key = content_addressed_key(StoragePrefix.ATTACHMENT, sha256_digest(data))

    url = await storage.presigned_write_url(key, content_type=TEXT_PLAIN, content_length=len(data))
    async with httpx2.AsyncClient() as http:
        response = await http.put(url, content=data, headers={"Content-Type": "application/pdf"})

    assert response.status_code >= 400
    assert not await storage.exists(key)


async def test_a_presigned_put_binds_the_length_it_was_signed_for(
    storage: ObjectStorage, written: list[str]
) -> None:
    """The declared size is bound into the signature, and that one is a guarantee: the size
    the endpoint checked against the type's cap and the student's storage allowance is the
    size that lands. A client that declared a kilobyte cannot store a gigabyte (§18.9)."""
    data = _unique_bytes()
    key = content_addressed_key(StoragePrefix.ATTACHMENT, sha256_digest(data))
    written.append(key)

    url = await storage.presigned_write_url(key, content_type=TEXT_PLAIN, content_length=len(data))
    async with httpx2.AsyncClient() as http:
        larger = await http.put(
            url, content=data + b"more than was declared", headers={"Content-Type": TEXT_PLAIN}
        )

    assert larger.status_code >= 400
    assert not await storage.exists(key)


async def test_an_unsigned_put_is_refused(storage: ObjectStorage) -> None:
    """The write-side counterpart of §32.5's private-bucket property.

    A bucket that quietly accepted unsigned writes would let anyone put anything under any
    content address, which would make the address a claim about nothing.
    """
    data = _unique_bytes()
    key = content_addressed_key(StoragePrefix.ATTACHMENT, sha256_digest(data))

    signed = await storage.presigned_write_url(
        key, content_type=TEXT_PLAIN, content_length=len(data)
    )
    unsigned = urlsplit(signed)._replace(query="").geturl()

    async with httpx2.AsyncClient() as http:
        response = await http.put(unsigned, content=data)

    assert response.status_code >= 400
    assert not await storage.exists(key)


# ------------------------------------------------------ listing and batch deletion ---


async def test_listing_a_prefix_reports_what_is_stored_under_it(
    storage: ObjectStorage, written: list[str]
) -> None:
    """The reconciliation half of content addressing, against the real bucket.

    A content address says nothing about which row — if any — names the object, so finding one
    nothing names means enumerating the prefix and asking the database
    (`knowledge/lifecycle.sweep_orphaned_page_images`). What this pins is the enumeration: every
    key under the prefix, and a write time the caller can decide age from — the age that keeps
    a sweep away from an ingestion still in flight.
    """
    key = await storage.put(StoragePrefix.TEMPORARY, _unique_bytes(), content_type=TEXT_PLAIN)
    written.append(key)

    listing = {
        stored.key: stored.written_at
        async for stored in storage.list_objects(StoragePrefix.TEMPORARY)
    }

    assert key in listing
    assert abs((datetime.now(UTC) - listing[key]).total_seconds()) < 300


async def test_listing_a_prefix_does_not_reach_another_prefix(
    storage: ObjectStorage, written: list[str]
) -> None:
    """A sweep over `page/` must not see — let alone delete — anything else: the prefixes are
    the namespaces the bucket's own lifecycle rules are written against (§4.3)."""
    elsewhere = await storage.put(
        StoragePrefix.ATTACHMENT, _unique_bytes(), content_type=TEXT_PLAIN
    )
    written.append(elsewhere)

    listed = {stored.key async for stored in storage.list_objects(StoragePrefix.TEMPORARY)}

    assert elsewhere not in listed


async def test_a_batch_delete_removes_every_key_and_says_how_many(
    storage: ObjectStorage, written: list[str]
) -> None:
    """A reconciliation pass has thousands of keys to remove, not one, and S3's multi-object
    delete is what makes that affordable. Removed keys are asserted gone by asking for each
    again, not by trusting the count."""
    first = await storage.put(StoragePrefix.TEMPORARY, _unique_bytes(), content_type=TEXT_PLAIN)
    second = await storage.put(StoragePrefix.TEMPORARY, _unique_bytes(), content_type=TEXT_PLAIN)
    written.extend([first, second])

    removed = await storage.delete_many([first, second])

    assert removed == 2
    assert not await storage.exists(first)
    assert not await storage.exists(second)
