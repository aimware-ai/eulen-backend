"""§10.10's shared scraped-content cache: keyed by URL hash, content-scoped, never
user-scoped (§4.10.2, §10.10, §21.4, §32.60).

**Shared across users by decision, and safe to share by construction.** §4.10.2 decides that
fetched content is cached and reused across users rather than re-fetched per user per query;
§10.10 adds that the cache is content-scoped, so *"nothing user-identifying is stored in it,
and cross-user sharing leaks nothing."* The second is what makes the first safe, and it is a
property of the schema rather than of the queries: `web_cache` has no `user_id` column, so
there is no query that could scope an entry to whoever fetched it even by mistake.

**Freshness is Firecrawl's `changeTracking`, not a hand-rolled differ** (§10.10). It returns
`new | same | changed | removed` per URL with snapshots that persist indefinitely, at no
extra credit cost for the basic mode — so Eulen reads a verdict rather than computing one:

- **`same`** refreshes the TTL **without re-extracting**. That is the whole saving: the
  expensive part of a fetch is the fetch and the extraction, and a page that has not moved
  needs neither.
- **`changed`** is re-extracted and re-chunked.
- **`removed`** marks the entry **unusable for grounding, surfaced honestly rather than
  served stale**.
- **`new`** is an ordinary first fetch.

**A `removed` entry is not deleted, and that distinction is §10.11's.** Deleting it would
make the next turn's descent report `empty` — *we looked and there is nothing* — for a page
that demonstrably had something and has been taken down. Keeping the row and refusing to
serve it lets the caller say the true thing.

**What is stored is post-pipeline text, never raw HTML**, and that is a security property
rather than a storage choice. §21.4 requires every externally fetched byte to pass one
function before becoming model-consumable, and a cache of raw HTML would be a second route
to the model that skips the choke point — precisely what §32.60 exists to make impossible.
The corollary is that a change to the sanitiser or the extractor does not retroactively
clean what is already cached; the TTL is what bounds that, which is one more reason it is
finite.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.knowledge.external.boundary import ExtractedDocument
from eulen.knowledge.external.guard import normalise_url
from eulen.knowledge.external.models import WebCacheEntry

logger = logging.getLogger(__name__)


class ChangeStatus(StrEnum):
    """Firecrawl's `changeTracking` verdicts (§10.10).

    Stored as text on the row rather than as a native enum, because the vocabulary is a
    vendor's and §32.42 already fixes the vendor without fixing its response schema — a
    native enum would make a new verdict an `ALTER TYPE` on the retrieval path.
    """

    NEW = "new"
    SAME = "same"
    CHANGED = "changed"
    REMOVED = "removed"


def url_hash(url: str) -> str:
    """§10.10's cache key: SHA-256 of the normalised URL, hex.

    Normalised first, so two spellings of one page are one entry — a fragment, a redundant
    `:443`, an upper-cased host. Without that the cache would still be correct and would
    miss constantly, which is the failure mode where a cache costs money instead of saving
    it.
    """
    return hashlib.sha256(normalise_url(url).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class CachedPage:
    """A cache hit, as a caller sees it."""

    url: str
    text: str
    content_hash: str
    fetched_at: datetime
    change_status: str | None = None

    @property
    def usable(self) -> bool:
        """Whether this entry may ground an answer (§10.10).

        `removed` means the page is gone. The entry stays so the caller can say so; it does
        not ground anything, because grounding an answer in a page that no longer exists is
        a citation a student cannot follow.
        """
        return self.change_status != ChangeStatus.REMOVED.value


class WebCache:
    """§10.10's cache, over `web_cache`.

    Takes a session per call rather than holding one: a cache read happens inside a rung
    that already owns its transaction, and a cache that opened its own would put a second
    connection inside every fetch.
    """

    def __init__(self, *, ttl: timedelta) -> None:
        self._ttl = ttl

    async def get(self, session: AsyncSession, url: str, *, now: datetime) -> CachedPage | None:
        """A fresh entry for `url`, or `None`.

        An expired entry returns `None` rather than being deleted. Deleting on read would
        put a write inside every miss, and the row is still worth keeping: a re-fetch that
        comes back `same` refreshes it in place, which is cheaper than the insert it would
        otherwise have to do.
        """
        entry = await session.get(WebCacheEntry, url_hash(url))
        if entry is None:
            return None
        page = CachedPage(
            url=entry.url,
            text=entry.extracted_text,
            content_hash=entry.content_hash,
            fetched_at=entry.fetched_at,
            change_status=entry.firecrawl_change_status,
        )
        if not page.usable:
            # A removed page is returned so the caller can be honest about it, and
            # `usable` is what stops it grounding anything.
            return page
        if entry.expires_at <= now:
            return None
        return page

    async def store(
        self, session: AsyncSession, document: ExtractedDocument, *, now: datetime
    ) -> WebCacheEntry:
        """Write or refresh the entry for an extracted page (§10.10).

        **A `same` verdict, or an unchanged content hash, refreshes the TTL and leaves the
        text alone.** Rewriting identical text would touch a row, invalidate nothing useful
        and cost a write per turn on the most-visited pages in the corpus — which are exactly
        the pages a shared cache exists for.

        **Two turns can fetch one uncached page at the same moment**, and both find no entry.
        The insert is therefore a SAVEPOINT: the second waits on the primary key until the
        first commits, loses that insert, and refreshes the entry that won — rather than
        failing the rung and discarding every page it had already read.
        """
        key = url_hash(document.url)
        digest = document.content_hash
        entry = await session.get(WebCacheEntry, key)
        expires = now + self._ttl

        if entry is None:
            created = WebCacheEntry(
                url_hash=key,
                url=normalise_url(document.url),
                content_hash=digest,
                extracted_text=document.text,
                fetched_at=now,
                firecrawl_change_status=document.change_status,
                expires_at=expires,
            )
            try:
                async with session.begin_nested():
                    session.add(created)
            except IntegrityError:
                entry = await session.get(WebCacheEntry, key)
                if entry is None:
                    # Not the race: whatever was violated is not a row this key can find.
                    raise
            else:
                return created

        unchanged = (
            entry.content_hash == digest or document.change_status == ChangeStatus.SAME.value
        )
        if not unchanged:
            entry.content_hash = digest
            entry.extracted_text = document.text
        entry.fetched_at = now
        entry.expires_at = expires
        if document.change_status is not None:
            entry.firecrawl_change_status = document.change_status
        await session.flush()
        return entry

    async def mark_removed(self, session: AsyncSession, url: str) -> bool:
        """Record that a page has gone away (§10.10).

        Returns whether an entry existed to mark. The row is kept — see this module's
        docstring: deleting it would make the next descent report `empty` for a page that
        was taken down, and §10.11 does not permit that substitution.
        """
        entry = await session.get(WebCacheEntry, url_hash(url))
        if entry is None:
            return False
        entry.firecrawl_change_status = ChangeStatus.REMOVED.value
        await session.flush()
        return True

    async def expired(self, session: AsyncSession, *, now: datetime, limit: int) -> tuple[str, ...]:
        """URLs whose entries have lapsed, oldest first.

        Read rather than deleted, because expiry is a revalidation trigger rather than a
        deletion: §10.10's `same` path exists precisely so a lapsed entry can be confirmed
        rather than re-extracted.
        """
        rows = await session.execute(
            select(WebCacheEntry.url)
            .where(WebCacheEntry.expires_at <= now)
            .order_by(WebCacheEntry.expires_at)
            .limit(limit)
        )
        return tuple(rows.scalars())


__all__ = ["CachedPage", "ChangeStatus", "WebCache", "url_hash"]
