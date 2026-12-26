"""Object storage: private buckets, presigned reads, content addressing (§4.3).

S3-compatible over `boto3`, on Cloudflare R2 (§32.5). The provider is an endpoint plus
credentials and nothing else — no Cloudflare SDK, no R2-specific call — so changing it is
configuration (§32.67).

**Three properties this module exists to hold, each the inverse of an easy default.**

*Buckets are private and every read is a short-lived presigned URL.* This is the
deliberate opposite of Track A's public-read policy: Track A stores marketing media and
needs crawlability, Eulen stores a student's own coursework, lecture recordings and
scanned notes. A durable public URL makes private material permanently reachable by URL
guess, and a long-lived signed one makes a link pasted into a shared document a
permanent leak. 300 seconds is the decided default (§4.3); the expiry is configuration,
but the fact that there is one is not.

*Objects are addressed by the SHA-256 of their content.* Two students uploading the same
PDF share one object, and a forked conversation references its parent's objects rather
than copying them (§32.22). Fork-on-edit (§7.3) makes conversation duplication routine,
so copy-on-fork would multiply a 200 MB lecture recording by the number of times a
student edited a question. The objects are immutable, which is what makes sharing safe
by construction rather than by policy.

*Lifecycle belongs to the bucket, not to this code.* §4.3 gives `exp/` seven days and
`tmp/` twenty-four hours, and those rules are configured on the bucket itself. That is
not an omission here: applying them over the S3 API needs bucket-configuration rights,
and the credential this backend runs with is deliberately scoped to reading and writing
objects in one bucket — it cannot create, delete or reconfigure a bucket, so a
compromised backend cannot destroy or expose the store. `RETENTION` below records what
the bucket is configured to do, so a reader of this module learns the retention of the
prefix they are about to write to without leaving it.

`boto3` is synchronous, and every call here is wrapped in `asyncio.to_thread`. An
S3 call inside an async request handler that is not moved off the loop blocks every
other request in the process for the duration of the round trip.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Final

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from config.base import AppSettings

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client

logger = logging.getLogger(__name__)


class StoragePrefix(StrEnum):
    """§4.3's four object classes, plus §25.4's and §16.6's, one key prefix each.

    The trailing slash is part of the value. It is what makes a prefix a folder to every
    S3 console, every lifecycle rule and every `list_objects_v2` call, and leaving it to
    the caller to remember is how `exp` and `exp/` end up as two different namespaces
    with one lifecycle rule between them.
    """

    ATTACHMENT = "att/"
    """User attachments: immutable, content-addressed (§7.6)."""

    PAGE_IMAGE = "page/"
    """Rendered page images from the book library and PDF uploads, for citation
    highlighting (§10.12)."""

    EXPORT = "exp/"
    """Generated exports — DOCX, PDF, XLSX, PPTX, CSV, BibTeX, RIS (§16.4)."""

    TEMPORARY = "tmp/"
    """Ingestion intermediates (§10.3)."""

    ACCOUNT_EXPORT = "acct/"
    """§25.4's platform-side full-account archives (§32.69).

    **Its own prefix rather than a corner of `exp/`, because §25.4 says so and because
    the two are not the same kind of object.** `exp/` holds artifacts a student asked for
    and may download through an ownership check; this holds a complete record of one
    person, assembled by an operator, which no student token may ever reach. One prefix
    for both would put a bulk-PII archive inside the namespace the product's own download
    path enumerates, and the separation is what keeps a mistake there from becoming a
    disclosure.

    Its lifecycle *matches* `exp/`'s seven days (§25.4), which is a different statement
    from sharing it: the source data is retained indefinitely and the extract is not.
    """

    PICTURE = "pic/"
    """Profile pictures, re-encoded into their fixed sizes (§16.6).

    **Named by the picture, never by its content**: one picture belongs to one account, and two
    students uploading the same photograph must not share an object that either could have
    deleted under the other. No lifecycle rule: an object goes when its picture does — replaced,
    removed, or its account deleted — and the code that ends the picture deletes it.
    """


RETENTION: Final[dict[StoragePrefix, timedelta | None]] = {
    StoragePrefix.ATTACHMENT: None,
    StoragePrefix.PAGE_IMAGE: None,
    StoragePrefix.EXPORT: timedelta(days=7),
    StoragePrefix.TEMPORARY: timedelta(days=1),
    StoragePrefix.ACCOUNT_EXPORT: timedelta(days=7),
    StoragePrefix.PICTURE: None,
}
"""What the bucket's lifecycle rules are configured to do, per prefix.

`None` means retained indefinitely, which is the decided posture for user content:
data retention is indefinite and there is no scheduled purge job anywhere in this
backend (§4.6). The three finite entries are regenerable artifacts, ingestion
temporaries and §25.4's short-lived account archives — none of them is the record
itself, which is exactly why they may expire.

§4.3 words the temporary rule as twenty-four hours. S3 object expiration is expressed in
whole days and evaluated at a day boundary, so the configured rule is one day and an
object may outlive twenty-four hours by up to a day before collection. That is the
storage layer's granularity, not a decision taken here, and nothing depends on the
tighter reading — `tmp/` holds files waiting to be read, not anything whose disclosure is
time-bounded.
"""


def sha256_digest(data: bytes) -> str:
    """The lowercase hex SHA-256 of `data` — an object's content address (§32.22)."""
    return hashlib.sha256(data).hexdigest()


def content_addressed_key(prefix: StoragePrefix, digest: str) -> str:
    """The storage key for content with this digest under this prefix.

    The key is the digest alone, with no user or thread segment. That is the point: two
    students who upload the same file, and a fork that inherits its parent's
    attachments, must arrive at the same key or the object is not shared. Ownership
    lives on the `attachments` row (§4.2), where it can be checked before a presigned
    URL is issued — the key itself is not an authorization boundary and is never treated
    as one.
    """
    if len(digest) != 64 or not all(character in "0123456789abcdef" for character in digest):
        raise ValueError(f"{digest!r} is not a lowercase hex SHA-256 digest.")
    return f"{prefix.value}{digest}"


_VARIANT: Final = re.compile(r"[a-z0-9]{1,16}")
"""What may follow a named object's identifier: a short lowercase token the code chose, such as
a picture's pixel size. Never text a student chose."""


def named_key(prefix: StoragePrefix, name: str, *, variant: str | None = None) -> str:
    """The storage key for an object named by an identifier rather than by its content.

    `name` must be a UUID the caller generated, and anything else is refused, so a key can
    never be built from text a student chose. **For an object that belongs to one request or
    one row**, where `content_addressed_key`'s sharing would be the defect: an object two
    students' requests both name is one either of them can overwrite or have deleted under them.

    `variant` names one of several objects that belong to the same row — a profile picture's
    sizes (§16.6) — as `<prefix><name>/<variant>`. It is refused unless it is a short lowercase
    token, for the reason `name` must be an identifier.
    """
    try:
        uuid.UUID(name)
    except ValueError as error:
        raise ValueError(f"{name!r} is not an identifier.") from error
    if variant is None:
        return f"{prefix.value}{name}"
    if _VARIANT.fullmatch(variant) is None:
        raise ValueError(f"{variant!r} is not a variant token.")
    return f"{prefix.value}{name}/{variant}"


class ObjectStorageNotConfiguredError(RuntimeError):
    """An object-storage call was attempted with no storage configured."""

    def __init__(self) -> None:
        super().__init__(
            "Object storage is not configured. OBJECT_STORAGE_ENDPOINT, the two "
            "credentials and OBJECT_STORAGE_BUCKET are all required to reach it."
        )


DELETE_BATCH: Final = 1000
"""How many keys one multi-object delete carries — S3's own ceiling for the request.

A prefix that accumulated orphaned objects has thousands, not one, and 1,000 is the most a
single `POST ?delete` accepts; `delete_many` chunks past it rather than refusing."""


@dataclass(frozen=True, slots=True)
class StoredObject:
    """One object as the bucket describes it: its key, and when it was last written.

    `written_at` is the bucket's `LastModified`, and it is the age that decides whether an
    object is old enough to be swept or young enough to belong to an ingestion still running
    (`knowledge/lifecycle.sweep_orphaned_page_images`). Nothing about a content-addressed key
    says which row, if any, names the object — only the bucket can enumerate it and only the
    database can say whether anything references it, which is why reconciliation needs both.
    """

    key: str
    written_at: datetime


class ObjectStorage:
    """The process's S3-compatible client.

    One client per process. `botocore` clients are thread-safe for the calls made here
    and hold their own connection pool, so building one per request would discard that
    pool on every request.
    """

    def __init__(self, settings: AppSettings) -> None:
        self._bucket = settings.object_storage_bucket
        self._presigned_ttl = settings.object_storage_presigned_ttl_seconds
        self._client: S3Client | None = None

        if (
            settings.object_storage_endpoint is None
            or settings.object_storage_access_key_id is None
            or settings.object_storage_secret_access_key is None
            or settings.object_storage_bucket is None
        ):
            return

        self._client = boto3.client(
            "s3",
            endpoint_url=settings.object_storage_endpoint,
            region_name=settings.object_storage_region,
            aws_access_key_id=settings.object_storage_access_key_id,
            aws_secret_access_key=settings.object_storage_secret_access_key,
            config=Config(
                signature_version="s3v4",
                retries={"max_attempts": 3, "mode": "standard"},
                # botocore computes and sends a CRC32 checksum on every upload by
                # default, and asks for one back on every download. S3-compatible
                # providers are not uniformly ready for that, and this backend already
                # verifies integrity with the SHA-256 it addresses the object by --
                # which is a stronger guarantee than the default and is the one thing
                # that must be right, because a corrupted upload under a content address
                # is an object whose name lies about its contents.
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    def is_configured(self) -> bool:
        """Whether an endpoint, credentials and a bucket were all supplied.

        A callable rather than a property because `/health/ready` registers it as one
        (§25.5), and because "configured" here means four variables agreeing rather than
        one being present.
        """
        return self._client is not None

    @property
    def bucket(self) -> str:
        """The single private bucket holding all four prefixes."""
        if self._client is None or self._bucket is None:
            raise ObjectStorageNotConfiguredError
        return self._bucket

    @property
    def client(self) -> S3Client:
        """The `boto3` client. Raises rather than returning `None`."""
        if self._client is None:
            raise ObjectStorageNotConfiguredError
        return self._client

    async def probe(self) -> None:
        """Readiness probe: `HeadBucket` (§25.5).

        The cheapest call that proves all four things readiness cares about at once —
        the endpoint resolves, the credentials authenticate, the bucket exists, and this
        token is allowed to reach it.
        """
        await asyncio.to_thread(self.client.head_bucket, Bucket=self.bucket)

    async def exists(self, key: str) -> bool:
        """Whether an object is already stored under `key`."""
        return await asyncio.to_thread(self._exists, key)

    def _exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                return False
            raise
        return True

    async def written_at(self, key: str) -> datetime | None:
        """When the object under `key` was last written, or `None` where there is none."""
        try:
            found = await asyncio.to_thread(self.client.head_object, Bucket=self.bucket, Key=key)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                return None
            raise
        return found["LastModified"]

    async def put(
        self,
        prefix: StoragePrefix,
        data: bytes,
        *,
        content_type: str,
    ) -> str:
        """Store `data` under its content address, and return the key (§32.22).

        An attachment that is already stored is not sent again. The check costs one
        `HeadObject` and saves the transfer, which is the whole economics of content
        addressing: the second student to upload a 200 MB lecture recording pays for a head
        request. Everything else is written again, because its date is what keeps it: a page
        render nothing names yet goes after a fortnight
        (`knowledge/lifecycle.sweep_orphaned_page_images`), and an archive after its seven days.

        Two callers racing on the same new object both upload, and both write byte-
        identical content to the same key. That is benign by construction — the key is
        derived from the content, so there is no interleaving in which the object ends
        up holding something other than `data`.
        """
        return await asyncio.to_thread(self.put_here, prefix, data, content_type=content_type)

    def put_here(self, prefix: StoragePrefix, data: bytes, *, content_type: str) -> str:
        """`put`, on the thread that calls it.

        For work already on one of the pool's threads. Were it to wait for the loop to `put` on
        another, enough of it at once would hold every thread and wait for good.
        """
        key = content_addressed_key(prefix, sha256_digest(data))
        if prefix is StoragePrefix.ATTACHMENT and self._exists(key):
            return key
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type)
        return key

    async def put_named(
        self,
        prefix: StoragePrefix,
        name: str,
        data: bytes,
        *,
        content_type: str,
        variant: str | None = None,
    ) -> str:
        """Store `data` under `prefix` + `name`, replacing whatever is there, and return the key.

        **For an object that belongs to one row rather than to its content**, which is what a
        generated export is. `put` addresses by content, so two exports of the same bytes share
        an object, a re-render of an unchanged document finds it already there and writes
        nothing — and the bucket's seven-day clock, which runs from when the object was
        *written*, is never restarted. The student's fresh export would then expire with the old
        one's last hours, and deleting either row's object would break the other. Named by the
        row, each export has its own object and its own lifetime.

        `name` is a UUID the caller generated; it is refused if it is anything else
        (`named_key`), so a key can never be built from text a student chose. `variant` names one
        of several objects belonging to that row (`named_key`).
        """
        key = named_key(prefix, name, variant=variant)
        await asyncio.to_thread(
            self.client.put_object,
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
        )
        return key

    async def get(self, key: str) -> bytes:
        """Read one object's bytes.

        The ingestion worker's only way to reach an upload (§7.7): with a presigned upload the
        API never sees the bytes, so magic-byte re-validation and the digest check both happen
        on what this returns. Raises `ClientError` for a missing key rather than returning
        empty bytes — an absent object and an empty one are different facts, and a parser
        handed `b""` would report a document with no content.
        """
        response = await asyncio.to_thread(self.client.get_object, Bucket=self.bucket, Key=key)
        body: bytes = await asyncio.to_thread(response["Body"].read)
        return body

    async def presigned_write_url(self, key: str, *, content_type: str, content_length: int) -> str:
        """Issue a short-lived signed URL a client may `PUT` one object to (§26.2, §4.3).

        **Why an upload does not go through the API.** A 200 MB lecture recording streamed
        through a request handler occupies an API worker for the whole transfer and puts a
        student's slowest link on the busiest process in the product. A presigned `PUT` sends
        the bytes straight to the bucket, and the two things the API would have checked —
        that the content is what it claims and that its type is accepted — are checked by the
        ingestion job on what actually landed, which is the only point at which either claim
        can be checked against the thing it describes (§7.6).

        `content_type` is bound into the signature, so the object cannot be stored under a
        type other than the one the row was created for. It is a *declaration* and not a
        guarantee — the sniffer is the guarantee — but binding it means the stored object's
        metadata and the row agree.

        **`content_length` is bound into the signature too, and that one is a guarantee.** A
        `PUT` of any other length fails the signature, so the size the endpoint checked —
        against the type's cap and the student's storage quota — is the size that lands.
        Unbound, a client could declare a kilobyte and store gigabytes: every check before
        the upload would have been made against a number the bucket never enforced, and the
        storage bill would have been the one thing nothing bounded (§18.9).

        **This function performs no ownership check and must never be called before one**, the
        same rule `presigned_read_url` carries: it signs whatever key it is given, and the
        check that this student may write this row belongs to the endpoint, where the identity
        is known and where §32.21 puts every tenant filter.
        """
        return await asyncio.to_thread(
            self.client.generate_presigned_url,
            "put_object",
            Params={
                "Bucket": self.bucket,
                "Key": key,
                "ContentType": content_type,
                "ContentLength": content_length,
            },
            ExpiresIn=self._presigned_ttl,
        )

    async def presigned_read_url(self, key: str, *, content_disposition: str | None = None) -> str:
        """Issue a short-lived signed URL for one object (§4.3).

        The expiry is `OBJECT_STORAGE_PRESIGNED_TTL_SECONDS` and takes no per-call
        override. One expiry, set where the rest of the storage configuration is, is
        what makes "300 seconds" a property of the system rather than of whichever
        caller happened to issue the URL.

        `content_disposition`, where given, is the `Content-Disposition` the store answers this
        URL with — S3's `response-content-disposition` override, which R2 honours — signed into
        the URL so it cannot be changed. What a download is saved as is a fact about the read,
        not the object: an object is content-addressed or named by a row id, never by what the
        student called it.

        **This function performs no ownership check and must never be called before
        one.** It signs whatever key it is given; the check that the requesting student
        owns the row referencing that key belongs to the endpoint, where the identity is
        known and where §32.21 puts every tenant filter.
        """
        params = {"Bucket": self.bucket, "Key": key}
        if content_disposition is not None:
            params["ResponseContentDisposition"] = content_disposition
        return await asyncio.to_thread(
            self.client.generate_presigned_url,
            "get_object",
            Params=params,
            ExpiresIn=self._presigned_ttl,
        )

    async def list_objects(self, prefix: StoragePrefix) -> AsyncIterator[StoredObject]:
        """Every object under `prefix`, one bucket page at a time, in key order.

        **The reconciliation half of content addressing.** A key is the digest of the content
        it holds, so nothing in the key says which row — if any — names the object; the only
        way to find objects no row names is to enumerate the prefix and compare
        (`knowledge/lifecycle.sweep_orphaned_page_images`). One page at a time because a
        corpus's worth of page renders is hundreds of thousands of objects (13.7 KiB per page
        at 25,000 pages, and `page/` is kept indefinitely), and nothing needs them all at once.

        Deliberately unfiltered: the bucket can list by prefix and nothing else, so age is
        decided by the caller from `StoredObject.written_at`.
        """
        token: str | None = None
        while True:
            if token is None:
                response = await asyncio.to_thread(
                    self.client.list_objects_v2,
                    Bucket=self.bucket,
                    Prefix=prefix.value,
                    MaxKeys=DELETE_BATCH,
                )
            else:
                response = await asyncio.to_thread(
                    self.client.list_objects_v2,
                    Bucket=self.bucket,
                    Prefix=prefix.value,
                    MaxKeys=DELETE_BATCH,
                    ContinuationToken=token,
                )
            for entry in response.get("Contents", ()):
                yield StoredObject(key=entry["Key"], written_at=entry["LastModified"])
            if not response.get("IsTruncated"):
                return
            token = response.get("NextContinuationToken")

    async def delete(self, key: str) -> None:
        """Remove one object.

        Used for the regenerable classes and by tests. User content is retained
        indefinitely and is not deleted through this path (§4.6), with one exception: an
        operator's erasure for a legitimate deletion request (`eulen.workspace.erase`), which
        deletes an upload only once no row names it.
        """
        await asyncio.to_thread(self.client.delete_object, Bucket=self.bucket, Key=key)

    async def delete_many(self, keys: Sequence[str]) -> int:
        """Remove up to a batch of objects in one request, and say how many the bucket removed.

        `delete` is one object and one round trip; a reconciliation pass over a prefix that
        accumulated orphans has thousands. The count is the bucket's own `Deleted` list rather
        than the number asked for: an object that was already gone is not a deletion, and a
        sweep that reported it as one would overstate what it did.

        No ownership check, like `delete` — the caller owns the question of what nothing names
        (`knowledge/lifecycle.unnamed_page_objects`), because only the database can answer it.
        """
        removed = 0
        for start in range(0, len(keys), DELETE_BATCH):
            batch = list(keys[start : start + DELETE_BATCH])
            if not batch:
                continue
            response = await asyncio.to_thread(
                self.client.delete_objects,
                Bucket=self.bucket,
                Delete={"Objects": [{"Key": key} for key in batch], "Quiet": False},
            )
            removed += len(response.get("Deleted", ()))
        return removed
