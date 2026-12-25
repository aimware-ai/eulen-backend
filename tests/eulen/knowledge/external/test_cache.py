"""§10.10's shared scraped-content cache, against real Postgres (§29.3).

**The property that makes cross-user sharing safe is a property of the schema**, so it is
asserted against the table rather than against a query: `web_cache` has no `user_id` column,
which means there is no query in this backend that could scope an entry to whoever fetched it
even by mistake. §4.10.2 decides the sharing and §10.10 makes it content-scoped; the second is
what makes the first safe.

The freshness tests carry §10.10's `changeTracking` contract, and the `removed` case is the
one worth reading twice: the entry is **kept and refused** rather than deleted, because
deleting it would make the next descent report `empty` — *we looked and there is nothing* —
for a page that demonstrably had something and has been taken down.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.data.engine import Database
from eulen.knowledge.external.boundary import ExtractedDocument, chunk_text
from eulen.knowledge.external.cache import GONE_TTL, ChangeStatus, WebCache, url_hash
from eulen.knowledge.external.models import WebCacheEntry
from tests.conftest import until_waiting_on_a_lock

NOW = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)
BODY = "Photosynthesis converts light energy into chemical energy in chloroplasts. " * 8


def document(url: str, text: str, *, change_status: str | None = None) -> ExtractedDocument:
    return ExtractedDocument(
        url=url,
        title="A page",
        text=text,
        chunks=chunk_text(text),
        rung="impersonate",
        change_status=change_status,
    )


def cache(hours: int = 168) -> WebCache:
    return WebCache(ttl=timedelta(hours=hours))


async def keep(
    store: WebCache, session: AsyncSession, page: ExtractedDocument, *, now: datetime
) -> WebCacheEntry:
    """Store a page that was read at the address that was asked for."""
    return await store.store(session, page.url, page, now=now)


# ------------------------------------------------------------ content-scoped by schema ---


def test_the_cache_table_has_no_user_column() -> None:
    """**§10.10's safety property, asserted where it actually lives.**

    §4.2's convention puts an indexed `user_id` on every user-scoped table. This is not one:
    §4.10.2 reuses fetched content *across* users, and §10.10 makes that safe by storing
    nothing user-identifying. A `user_id` here would be a column no query could honestly use
    and a claim about ownership the design explicitly refuses.
    """
    columns = {column.name for column in inspect(WebCacheEntry).columns}

    assert "user_id" not in columns
    assert "owner_user_id" not in columns


def test_the_key_is_the_hash_of_the_normalised_url() -> None:
    """Two spellings of one page must be one entry.

    Without normalisation the cache would still be correct and would miss constantly, which is
    the failure mode where a cache costs money instead of saving it.
    """
    assert url_hash("HTTPS://Example.COM:443/a?b=1#frag") == url_hash("https://example.com/a?b=1")
    assert url_hash("https://example.com/a") != url_hash("https://example.com/b")


# --------------------------------------------------------------------------- storage ---


async def test_a_page_is_stored_and_read_back(session: AsyncSession) -> None:
    store = cache()
    await keep(store, session, document("https://example.org/a", BODY), now=NOW)

    hit = await store.get(session, "https://example.org/a", now=NOW)

    assert hit is not None
    assert hit.text == BODY
    assert hit.usable


async def test_only_post_pipeline_text_is_stored(session: AsyncSession) -> None:
    """**A security property rather than a storage choice.**

    §21.4 requires every externally fetched byte to pass one function before becoming
    model-consumable, and a cache of raw HTML would be a second route to the model that skips
    the choke point — precisely what §32.60 exists to make impossible. The type enforces it:
    `store` takes an `ExtractedDocument`, which only `boundary.extract` can construct.
    """
    store = cache()
    await keep(store, session, document("https://example.org/a", BODY), now=NOW)

    entry = await session.get(WebCacheEntry, url_hash("https://example.org/a"))

    assert entry is not None
    assert "<html" not in entry.extracted_text
    assert "<script" not in entry.extracted_text


async def test_an_expired_entry_is_a_miss_rather_than_a_deletion(session: AsyncSession) -> None:
    """Deleting on read would put a write inside every miss, and the row is still worth
    keeping: a re-fetch that comes back `same` refreshes it in place."""
    store = cache(hours=1)
    await keep(store, session, document("https://example.org/a", BODY), now=NOW)

    assert await store.get(session, "https://example.org/a", now=NOW + timedelta(hours=2)) is None
    assert await session.get(WebCacheEntry, url_hash("https://example.org/a")) is not None


# ------------------------------------------------------------------------ freshness ---


async def test_a_same_verdict_refreshes_the_ttl_without_rewriting(
    session: AsyncSession,
) -> None:
    """**The whole saving** (§10.10).

    The expensive part of a fetch is the fetch and the extraction, and a page that has not
    moved needs neither. Rewriting identical text would cost a write per turn on the
    most-visited pages in the corpus — which are exactly the pages a shared cache exists for.
    """
    store = cache(hours=1)
    await keep(store, session, document("https://example.org/a", BODY), now=NOW)
    first = await session.get(WebCacheEntry, url_hash("https://example.org/a"))
    assert first is not None
    original_hash = first.content_hash
    original_expiry = first.expires_at

    later = NOW + timedelta(minutes=30)
    await keep(
        store,
        session,
        document("https://example.org/a", BODY, change_status=ChangeStatus.SAME.value),
        now=later,
    )

    refreshed = await session.get(WebCacheEntry, url_hash("https://example.org/a"))
    assert refreshed is not None
    assert refreshed.content_hash == original_hash
    # Against the *first* expiry rather than against `created_at`: the latter is a server
    # default filled from the database's wall clock, and comparing it to an instant this
    # test chose would make the assertion depend on what time of day the suite ran.
    assert refreshed.expires_at == original_expiry + timedelta(minutes=30)


async def test_a_changed_page_replaces_its_text(session: AsyncSession) -> None:
    store = cache()
    await keep(store, session, document("https://example.org/a", BODY), now=NOW)

    updated = BODY + " A new paragraph was added to the page."
    await keep(
        store,
        session,
        document("https://example.org/a", updated, change_status=ChangeStatus.CHANGED.value),
        now=NOW,
    )

    hit = await store.get(session, "https://example.org/a", now=NOW)
    assert hit is not None
    assert "A new paragraph" in hit.text


async def test_a_removed_page_is_kept_and_refused(session: AsyncSession) -> None:
    """**The distinction §10.11 makes, applied to a page that has gone away.**

    Deleting the row would make the next turn's descent report `empty` — *we looked and there
    is nothing* — for a page that demonstrably had something and was taken down. Keeping it
    and refusing to serve it lets the caller say the true thing.
    """
    store = cache()
    await keep(store, session, document("https://example.org/a", BODY), now=NOW)

    assert await store.mark_removed(session, "https://example.org/a", now=NOW)

    hit = await store.get(session, "https://example.org/a", now=NOW)
    assert hit is not None
    assert not hit.usable
    assert hit.change_status == ChangeStatus.REMOVED.value


async def test_marking_an_unknown_url_removed_reports_that_nothing_changed(
    session: AsyncSession,
) -> None:
    assert not await cache().mark_removed(session, "https://example.org/never-seen", now=NOW)


async def test_a_removed_page_is_honoured_for_a_bounded_time_and_then_asked_for_again(
    session: AsyncSession,
) -> None:
    """**The defect this replaces: a removal was permanent, and shared.**

    `get` returned a removed row before it looked at the clock and the search rung skipped any
    row that was not usable, so one transient `404` withdrew a page from every student for
    good. Absence is a fact about a moment: inside `GONE_TTL` the row is returned (so the
    caller can say the page is gone), and at `GONE_TTL` it is an ordinary miss.
    """
    store = cache()
    await keep(store, session, document("https://example.org/a", BODY), now=NOW)
    await store.mark_removed(session, "https://example.org/a", now=NOW)

    just_inside = NOW + GONE_TTL - timedelta(seconds=1)
    assert (await store.get(session, "https://example.org/a", now=just_inside)) is not None
    assert await store.get(session, "https://example.org/a", now=NOW + GONE_TTL) is None


async def test_a_removal_recorded_before_removals_expired_lapses_at_once(
    session: AsyncSession,
) -> None:
    """A tombstone written by the old code carries a live-page `expires_at`, days away. The
    row's own `fetched_at` bounds it, so it lapses `GONE_TTL` after the origin last answered
    rather than lingering for the page TTL — the migration is the read, not a data fix."""
    store = cache(hours=168)
    await keep(store, session, document("https://example.org/a", BODY), now=NOW)
    entry = await session.get(WebCacheEntry, url_hash("https://example.org/a"))
    assert entry is not None
    entry.firecrawl_change_status = ChangeStatus.REMOVED.value  # as the old code left it
    await session.flush()

    assert await store.get(session, "https://example.org/a", now=NOW + timedelta(hours=1))
    assert await store.get(session, "https://example.org/a", now=NOW + GONE_TTL) is None


async def test_a_page_that_comes_back_clears_its_removal(session: AsyncSession) -> None:
    """Fetched again by a rung that reports no verdict — which is every rung but Firecrawl's —
    the page is back, and the stored `removed` is gone with it. It used to survive, because
    only a non-null status was ever written."""
    store = cache()
    await keep(store, session, document("https://example.org/a", BODY), now=NOW)
    await store.mark_removed(session, "https://example.org/a", now=NOW)

    later = NOW + GONE_TTL + timedelta(minutes=1)
    await keep(store, session, document("https://example.org/a", BODY), now=later)

    hit = await store.get(session, "https://example.org/a", now=later)
    assert hit is not None
    assert hit.usable
    assert hit.change_status is None


async def test_a_removed_verdict_arriving_with_a_document_is_stored_short_lived(
    session: AsyncSession,
) -> None:
    """Firecrawl's own `removed` is honoured for `GONE_TTL` too, not for the week a live page
    is kept: the vendor's verdict is exactly as perishable as the origin's `404`."""
    store = cache(hours=168)
    await keep(
        store,
        session,
        document("https://example.org/a", BODY, change_status=ChangeStatus.REMOVED.value),
        now=NOW,
    )

    entry = await session.get(WebCacheEntry, url_hash("https://example.org/a"))
    assert entry is not None
    assert entry.expires_at == NOW + GONE_TTL


async def test_a_content_hash_match_is_treated_as_unchanged(session: AsyncSession) -> None:
    """§10.10 uses Firecrawl's `changeTracking` for the upstream signal; this is the local
    confirmation of it, and it is what catches a `changed` that changed only an
    advertisement."""
    store = cache()
    await keep(store, session, document("https://example.org/a", BODY), now=NOW)
    before = await session.get(WebCacheEntry, url_hash("https://example.org/a"))
    assert before is not None

    await keep(
        store,
        session,
        document("https://example.org/a", BODY, change_status=ChangeStatus.CHANGED.value),
        now=NOW + timedelta(minutes=5),
    )

    after = await session.get(WebCacheEntry, url_hash("https://example.org/a"))
    assert after is not None
    assert after.content_hash == before.content_hash


async def test_a_page_is_found_by_the_address_that_was_asked_for(session: AsyncSession) -> None:
    """A redirect leads somewhere else, and the next search names the same address again."""
    store = cache()
    await store.store(
        session, "http://example.org/a", document("https://www.example.org/a", BODY), now=NOW
    )

    hit = await store.get(session, "http://example.org/a", now=NOW)

    assert hit is not None
    assert hit.url == "https://www.example.org/a"
    assert await store.mark_removed(session, "http://example.org/a", now=NOW)


async def test_two_turns_caching_one_page_at_once_both_succeed(database: Database) -> None:
    """**A shared cache is written concurrently by construction.** Two turns that fetched
    one uncached page both find no entry; the second waits on the key until the first
    commits, and must then refresh that entry — not fail the web rung and discard every page
    it had already read."""
    store = cache()
    url = "https://example.org/popular"

    async def second_turn() -> WebCacheEntry:
        async with database.session() as session:
            return await keep(store, session, document(url, BODY), now=NOW + timedelta(minutes=1))

    async with database.session() as first:
        await keep(store, first, document(url, BODY), now=NOW)
        racing = asyncio.create_task(second_turn())
        await until_waiting_on_a_lock(database)
    refreshed = await racing

    assert refreshed.url_hash == url_hash(url)
    async with database.session() as session:
        entry = await session.get(WebCacheEntry, url_hash(url))
    assert entry is not None
    assert entry.fetched_at == NOW + timedelta(minutes=1)
