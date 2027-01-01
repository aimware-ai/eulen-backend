"""Pictures in a study group: who may see whose, and the identity provider's picture (§16.6).

Storing, re-encoding and ending pictures is the kernel's (`accounts.pictures`). Two parts live
here instead, because both need what only this block has.

**Who may see a picture** (`may_see`): its owner, and the people who share a live study group with
them — the same people who see their name in a member list (§16.5) — while the viewer's plan
includes study groups, under §16.5's live gate. Anyone else is answered exactly as for a picture
that does not exist, so an id reveals nothing about whose it is.

**The identity provider's picture** (`ProviderPictures`, `ingest_provider_picture`). When a verified
token names a picture address the account has not taken before, the kernel arranges a job; the
job fetches the picture and stores it re-encoded exactly as an upload is. **A client is never sent
the provider's address**: hotlinking it would tell a third party who is looking at whom, and the
client's content policy admits images only from itself (`img-src 'self' data: blob:`). The address
is a URL somebody else chose, so the fetch is held to everything §21.4 holds an outbound fetch to,
and more:

- `https` only, and only from `provider_picture_hosts` — every hop, redirects included;
- resolved, validated and **pinned** by the SSRF guard (`knowledge.external.guard`), so the
  connection goes to the address that was checked and never to a private, loopback, link-local or
  metadata address, however the name answers a second time;
- redirects followed by hand, at most `MAX_REDIRECTS`, each re-admitted and re-pinned;
- no proxy, a byte ceiling enforced by the transport on the decoded body, and one time limit for
  the whole fetch;
- the bytes then go through the same decode-and-re-encode as an upload, so nothing the provider
  served is kept but pixels.

A fetch that fails for a reason that may pass (a timeout, a refused connection, a `5xx`) is retried
by the queue; one that can never succeed (a host not admitted, an image that will not decode) is
logged and given up, and the student keeps their initials or their own upload.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urljoin, urlsplit

from arq.worker import Retry
from curl_cffi import CurlECode, CurlError, CurlOpt
from curl_cffi.requests import AsyncSession
from sqlalchemy.ext.asyncio import AsyncSession as DatabaseSession

from config.base import AppSettings
from eulen.accounts import pictures
from eulen.accounts.models import PictureSource, User
from eulen.agent import study_groups
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.knowledge.external.guard import (
    PinnedUrl,
    Resolver,
    SSRFRejectedError,
    resolve_and_pin_async,
    system_resolver,
)

logger = logging.getLogger(__name__)

INGEST_PROVIDER_PICTURE: Final = "ingest_provider_picture"
"""The job's name in the queue registry."""

CONTEXT_PICTURES: Final = "provider_pictures"
"""Where the worker parks `ProviderPictures`."""

MAX_REDIRECTS: Final = 3
"""Redirects one picture fetch may follow. Facebook's and Google's picture addresses answer
directly or after one; three leaves room without letting a chain wander."""

MAX_PROVIDER_PICTURE_BYTES: Final = 5_000_000
"""The most a provider's picture may weigh. Providers serve these at a few hundred kilobytes; the
ceiling is the transport's, counted on the decoded body, so a server that streams without end or a
compressed body that inflates is cut off rather than held."""

RETRY_DELAY_SECONDS: Final = 60
"""How long the queue waits before trying a fetch that failed for a reason that may pass."""

_REDIRECTS: Final = frozenset({301, 302, 303, 307, 308})


async def may_see(
    session: DatabaseSession, *, viewer: uuid.UUID, owner: uuid.UUID, participating: bool
) -> bool:
    """Whether `viewer` may see `owner`'s picture: their own always; someone else's only while the
    viewer's plan includes study groups and the two share a live group (§16.5, §16.6)."""
    if viewer == owner:
        return True
    return participating and await study_groups.shares_a_group(session, viewer, owner)


# ----------------------------------------------------------- the provider's picture ---


class PictureFetchRefusedError(RuntimeError):
    """The address cannot be fetched and never will be: not `https`, a host not admitted, an
    address the SSRF guard refuses, too many redirects, or a body too large. Not retried."""


class PictureFetchFailedError(RuntimeError):
    """The fetch failed for a reason that may pass: the network, a timeout, a `5xx`. Retried."""


@dataclass(frozen=True, slots=True)
class Fetched:
    """One response to one pinned request."""

    status: int
    location: str | None
    body: bytes


Transport = Callable[[PinnedUrl, float, int], Awaitable[Fetched]]
"""How one pinned `GET` is sent, given the time left and the byte ceiling. Injected so the guard's
behaviour — every hop admitted, pinned and bounded — is testable without the network."""


def admitted_host(host: str, hosts: Sequence[str]) -> bool:
    """Whether `host` is one of `hosts` or a subdomain of one. Exact labels only: `evilfbcdn.net`
    is not `fbcdn.net`, and neither is `fbcdn.net.example.com`."""
    host = host.lower().rstrip(".")
    return any(host == allowed or host.endswith(f".{allowed}") for allowed in hosts)


def _admit(url: str, hosts: Sequence[str]) -> None:
    try:
        parts = urlsplit(url)
    except ValueError as error:
        raise PictureFetchRefusedError("not an address") from error
    if parts.scheme != "https":
        raise PictureFetchRefusedError("not https")
    if parts.username is not None or parts.password is not None:
        raise PictureFetchRefusedError("credentials in the address")
    if not parts.hostname or not admitted_host(parts.hostname, hosts):
        raise PictureFetchRefusedError("host not admitted")


async def curl_transport(pinned: PinnedUrl, timeout: float, max_bytes: int) -> Fetched:
    """One `GET` to the pinned address, never through a proxy, cut off at `max_bytes`.

    The same transport settings the fetch ladder's first rung uses, for the same reasons
    (`knowledge.external.fetch.ImpersonatingFetcher`): `RESOLVE` connects to the validated
    address while TLS still verifies the name; an empty `PROXY` and `NOPROXY "*"` keep libcurl
    from reading a proxy from the environment, which would make the pin decorative; and
    `MAXFILESIZE_LARGE` is counted on the decoded body, so a compression bomb is stopped by the
    transport rather than in memory.
    """
    session = AsyncSession(
        curl_options={
            CurlOpt.RESOLVE: [pinned.resolve_directive],
            CurlOpt.PROXY: "",
            CurlOpt.NOPROXY: "*",
            CurlOpt.MAXFILESIZE_LARGE: max_bytes,
        },
        trust_env=False,
        verify=True,
    )
    try:
        chunks: list[bytes] = []
        size = 0
        async with session.stream(
            "GET", pinned.url, timeout=timeout, allow_redirects=False
        ) as response:
            status = int(response.status_code)
            location = response.headers.get("location")
            if status in _REDIRECTS:
                return Fetched(status=status, location=location, body=b"")
            pieces = response.aiter_content()  # type: ignore[no-untyped-call]
            async for chunk in pieces:
                size += len(chunk)
                if size > max_bytes:
                    raise PictureFetchRefusedError("body too large")
                chunks.append(chunk)
        return Fetched(status=status, location=None, body=b"".join(chunks))
    except CurlError as error:
        if getattr(error, "code", None) == CurlECode.FILESIZE_EXCEEDED:
            raise PictureFetchRefusedError("body too large") from error
        raise PictureFetchFailedError(type(error).__name__) from error
    finally:
        await session.close()


async def fetch_picture(
    address: str,
    *,
    hosts: Sequence[str],
    timeout: float,
    max_bytes: int = MAX_PROVIDER_PICTURE_BYTES,
    transport: Transport = curl_transport,
    resolver: Resolver = system_resolver,
) -> bytes:
    """The bytes at `address`, fetched under every rule in the module docstring."""
    deadline = time.monotonic() + timeout
    url = address
    for _hop in range(MAX_REDIRECTS + 1):
        _admit(url, hosts)
        try:
            pinned = await resolve_and_pin_async(url, resolver=resolver)
        except SSRFRejectedError as error:
            # The guard's message names the address, which is the provider's and may carry a
            # signature; only the kind of refusal is kept.
            raise PictureFetchRefusedError(
                f"refused by the guard: {type(error).__name__}"
            ) from error
        except OSError as error:
            raise PictureFetchFailedError("the name did not resolve") from error
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PictureFetchFailedError("out of time")
        try:
            fetched = await asyncio.wait_for(transport(pinned, remaining, max_bytes), remaining)
        except TimeoutError as error:
            raise PictureFetchFailedError("out of time") from error
        if fetched.status in _REDIRECTS:
            if not fetched.location:
                raise PictureFetchRefusedError("a redirect to nowhere")
            url = urljoin(pinned.url, fetched.location.strip())
            continue
        if fetched.status >= 500 or fetched.status == 429:
            raise PictureFetchFailedError(f"status {fetched.status}")
        if fetched.status != 200:
            raise PictureFetchRefusedError(f"status {fetched.status}")
        return fetched.body
    raise PictureFetchRefusedError("too many redirects")


@dataclass(slots=True)
class ProviderPictures:
    """What the ingestion job needs, built once per worker process."""

    database: Database
    storage: ObjectStorage
    settings: AppSettings
    transport: Transport = curl_transport
    resolver: Resolver = system_resolver

    async def ingest(self, user_id: uuid.UUID, address: str) -> PictureSource | None:
        """Fetch, re-encode and store the provider's picture at `address` for `user_id`.

        Returns the source stored, or `None` where nothing was: the account is gone, the student
        removed the provider's picture, or a newer address has since been offered. Raises
        `PictureFetchFailedError` for a failure worth retrying; every other failure is logged and
        ends here."""
        digest = pictures.provider_address_digest(address)
        async with self.database.session() as session:
            user = await session.get(User, user_id)
            if (
                user is None
                or user.deleted_at is not None
                or user.provider_picture_removed_at is not None
                or user.picture_suspended_at is not None
                or user.provider_picture_digest != digest
            ):
                return None
        if not self.storage.is_configured():
            logger.warning("A provider's picture was not fetched: no object storage is configured")
            return None
        try:
            data = await fetch_picture(
                address,
                hosts=self.settings.provider_picture_hosts,
                timeout=self.settings.provider_picture_fetch_timeout_seconds,
                transport=self.transport,
                resolver=self.resolver,
            )
            renditions = await pictures.render_async(data)
            await pictures.store(
                self.database,
                self.storage,
                user_id=user_id,
                source=PictureSource.PROVIDER,
                renditions=renditions,
                provider_digest=digest,
            )
        except (PictureFetchRefusedError, pictures.PictureRejectedError) as error:
            logger.warning(
                "A provider's picture could not be used",
                extra={"picture_refusal": str(error)},
            )
            return None
        except (
            pictures.ProviderPictureSupersededError,
            pictures.PictureOwnerGoneError,
            pictures.PictureSuspendedError,
        ):
            return None
        except pictures.PictureStorageError as error:
            raise PictureFetchFailedError("storage") from error
        return PictureSource.PROVIDER


def _pictures(ctx: dict[str, Any]) -> ProviderPictures:
    collaborators = ctx[CONTEXT_PICTURES]
    if not isinstance(collaborators, ProviderPictures):  # pragma: no cover — wiring defect
        raise RuntimeError("The worker context carries no provider-picture collaborators.")
    return collaborators


async def ingest_provider_picture(ctx: dict[str, Any], user_id: str, address: str) -> str:
    """The queued job: `ProviderPictures.ingest`, retried while the failure may pass."""
    try:
        stored = await _pictures(ctx).ingest(uuid.UUID(user_id), address)
    except PictureFetchFailedError as error:
        logger.info("A provider's picture fetch failed; retrying", extra={"reason": str(error)})
        raise Retry(defer=RETRY_DELAY_SECONDS) from error
    return "stored" if stored is not None else "skipped"


def enqueuer(
    queue: Any, queue_of: Callable[[str], str]
) -> Callable[[uuid.UUID, str], Awaitable[None]]:
    """The kernel's `ProviderPictureIngest`, filled with this job (`accounts.pictures`).

    The job id is the account and the address's digest, so two requests racing to offer the same
    address queue one fetch."""

    async def ingest(user_id: uuid.UUID, address: str) -> None:
        await queue.enqueue_job(
            INGEST_PROVIDER_PICTURE,
            str(user_id),
            address,
            _job_id=f"{INGEST_PROVIDER_PICTURE}:{user_id}:{pictures.provider_address_digest(address)}",
            _queue_name=queue_of(INGEST_PROVIDER_PICTURE),
        )

    return ingest
