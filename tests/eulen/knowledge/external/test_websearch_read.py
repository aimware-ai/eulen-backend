"""How the web rung reads the pages it found: at the same time, under a deadline of its own
(§32.82).

Everything here is free of Postgres and Redis on purpose — the cache, the database and the
ladder are stubs — because what is under test is scheduling, and a scheduling test that needs a
database is one nobody runs. The database-backed behaviour of the rung is `test_websearch_rung.py`.

Concurrency is asserted with a barrier and not with a stopwatch. Three reads that each wait for
the other two can only finish if they are in flight together; if they run one after another the
first waits forever, the test times out, and it fails the same way on a slow machine as a fast
one. Over 284 real pages the sequential design lost the whole rung in 6.5% of searches at a
five-second read budget and 13% at four; these tests are what keep that from coming back.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast

import pytest

from eulen.knowledge.external.boundary import ExtractedDocument, RawResponse
from eulen.knowledge.external.cache import CachedPage
from eulen.knowledge.external.fetch import ThrottledError
from eulen.knowledge.external.websearch import SearchResult, WebSearchSource

PAGE = (
    "<html><body><article><p>"
    + ("Photosynthesis converts light energy into chemical energy in chloroplasts. " * 30)
    + "</p></article></body></html>"
)
NOW = datetime(2026, 10, 10, tzinfo=UTC)


class _Session:
    pass


class _Database:
    @asynccontextmanager
    async def session(self) -> AsyncIterator[_Session]:
        yield _Session()


@dataclass
class _Cache:
    cached: dict[str, CachedPage] = field(default_factory=dict)
    stored: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    async def get(self, session: object, url: str, *, now: datetime) -> CachedPage | None:
        return self.cached.get(url)

    async def store(self, session: object, document: ExtractedDocument, *, now: datetime) -> None:
        self.stored.append(document.url)

    async def mark_removed(self, session: object, url: str, *, now: datetime) -> bool:
        self.removed.append(url)
        return True


@dataclass
class _Ladder:
    """A ladder whose reads wait on whatever a test arranges."""

    gates: dict[str, asyncio.Event] = field(default_factory=dict)
    raises: dict[str, Exception] = field(default_factory=dict)
    started: list[str] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)
    rendezvous: asyncio.Barrier | None = None

    async def fetch(self, url: str, *, meter: object, background: bool = False) -> RawResponse:
        self.started.append(url)
        try:
            if self.rendezvous is not None:
                await self.rendezvous.wait()
            if url in self.gates:
                await self.gates[url].wait()
            if url in self.raises:
                raise self.raises[url]
        except asyncio.CancelledError:
            self.cancelled.append(url)
            raise
        return RawResponse(url=url, status=200, headers={}, body=PAGE, rung="impersonate")


def source(ladder: _Ladder, cache: _Cache) -> WebSearchSource:
    return WebSearchSource(
        provider=None,  # type: ignore[arg-type]
        ladder=ladder,  # type: ignore[arg-type]
        cache=cache,  # type: ignore[arg-type]
        database=_Database(),  # type: ignore[arg-type]
        reranker=None,  # type: ignore[arg-type]
        metering=None,  # type: ignore[arg-type]
        pacer=None,  # type: ignore[arg-type]
        english_configuration="english",
        arabic_configuration="arabic",
    )


def results(*names: str) -> list[SearchResult]:
    return [SearchResult(url=f"https://{name}.example.edu/p", title=name) for name in names]


def hosts(documents: tuple[ExtractedDocument, ...]) -> list[str]:
    return [document.url.split("//")[1].split(".")[0] for document in documents]


async def read(
    web: WebSearchSource, found: list[SearchResult], *, budget: float = 5.0
) -> tuple[ExtractedDocument, ...]:
    return await web._read(
        found,
        now=NOW,
        meter=None,  # type: ignore[arg-type]
        background=False,
        budget_seconds=budget,
    )


async def test_the_pages_are_read_at_the_same_time() -> None:
    """Three reads that wait for each other can only complete if all three are in flight."""
    ladder = _Ladder(rendezvous=asyncio.Barrier(3))
    web = source(ladder, _Cache())

    documents = await asyncio.wait_for(read(web, results("a", "b", "c")), timeout=10)

    assert hosts(documents) == ["a", "b", "c"]
    assert len(ladder.started) == 3


async def test_results_keep_the_providers_order_whatever_finishes_first() -> None:
    gate = asyncio.Event()
    ladder = _Ladder(gates={"https://a.example.edu/p": gate})
    web = source(ladder, _Cache())

    task = asyncio.create_task(read(web, results("a", "b", "c")))
    await asyncio.sleep(0.05)  # b and c have finished; a has not
    gate.set()
    documents = await asyncio.wait_for(task, timeout=10)

    assert [d.url for d in documents] == [
        "https://a.example.edu/p",
        "https://b.example.edu/p",
        "https://c.example.edu/p",
    ]


async def test_a_page_still_unread_at_the_deadline_is_dropped_and_the_others_are_kept() -> None:
    """**The defect: one deadline for everything.** A third page that ran long used to take the
    two already read with it, and the rung reported `error`."""
    never = asyncio.Event()
    ladder = _Ladder(gates={"https://c.example.edu/p": never})
    cache = _Cache()
    web = source(ladder, cache)

    documents = await read(web, results("a", "b", "c"), budget=0.5)

    assert hosts(documents) == ["a", "b"]
    assert ladder.cancelled == ["https://c.example.edu/p"]
    assert cache.stored == ["https://a.example.edu/p", "https://b.example.edu/p"]


async def test_one_page_failing_costs_that_page_and_not_the_rest() -> None:
    ladder = _Ladder(
        raises={
            "https://a.example.edu/p": ThrottledError("cooling"),
            "https://b.example.edu/p": ConnectionError("reset"),
        }
    )
    web = source(ladder, _Cache())

    documents = await read(web, results("a", "b", "c"))

    assert hosts(documents) == ["c"]


async def test_a_cached_page_is_not_fetched_and_the_rest_are() -> None:
    cache = _Cache(
        cached={
            "https://a.example.edu/p": CachedPage(
                url="https://a.example.edu/p",
                text="Cached text. " * 40,
                content_hash="h",
                fetched_at=NOW,
            )
        }
    )
    ladder = _Ladder()
    web = source(ladder, cache)

    documents = await read(web, results("a", "b"))

    assert [d.rung for d in documents] == ["cache", "impersonate"]
    assert ladder.started == ["https://b.example.edu/p"]
    assert cache.stored == ["https://b.example.edu/p"]


async def test_nothing_to_fetch_returns_at_once() -> None:
    web = source(_Ladder(), _Cache())

    assert await read(web, []) == ()


async def test_when_nothing_finishes_by_the_deadline_the_rung_did_not_finish() -> None:
    """An error and not an empty (§10.11): nothing was learned about the web, which is a
    different fact from a web with nothing on it."""
    never = asyncio.Event()
    ladder = _Ladder(gates={f"https://{name}.example.edu/p": never for name in "abc"})
    web = source(ladder, _Cache())

    with pytest.raises(TimeoutError):
        await read(web, results("a", "b", "c"), budget=0.3)

    assert sorted(ladder.cancelled) == [f"https://{name}.example.edu/p" for name in "abc"]


async def test_pages_that_answered_nothing_with_one_still_unread_is_still_unfinished() -> None:
    """What the sequential design reported for the same pages (the unread one hung the rung),
    kept: the unread page might have been the one with the answer."""
    never = asyncio.Event()
    ladder = _Ladder(
        gates={"https://c.example.edu/p": never},
        raises={
            "https://a.example.edu/p": ThrottledError("cooling"),
            "https://b.example.edu/p": ThrottledError("cooling"),
        },
    )
    web = source(ladder, _Cache())

    with pytest.raises(TimeoutError):
        await read(web, results("a", "b", "c"), budget=0.3)


# ------------------------------------------------- a hold taken by two reads at once ---


@dataclass
class _Hold:
    credits: int = 0


class _Fuse:
    async def closed(self, vendor: str, at: datetime) -> bool:
        return False


class _Credits:
    """Extends a hold the way `ledger.extend_hold` does — from the hold it is handed — and takes
    long enough about it for a second caller to start."""

    fuse = _Fuse()

    def vendor_credits(self, vendor: object, units: int, at: datetime) -> Decimal:
        return Decimal(units)

    async def top_up(
        self,
        subscription: object,
        *,
        reservation: _Hold,
        amount: Decimal,
        step: str,
        now: datetime,
    ) -> _Hold:
        await asyncio.sleep(0.05)
        return _Hold(reservation.credits + int(amount))


async def test_two_billed_reads_asking_at_once_both_extend_the_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**A race the concurrent read introduced, and the lock that closes it.** Each top-up
    extends the reservation it is handed and the result replaces the meter's own, so two at once
    would both extend the original and the first extension would be overwritten: a hold taken
    from the student's window and never settled."""
    import uuid

    from eulen.accounts.pricing.units import hold_credits, usd_of
    from eulen.accounts.pricing.vendors import Vendor
    from eulen.knowledge import sources
    from eulen.knowledge.external.websearch import SearchMeter

    async def resolve(session: object, user_id: object) -> object:
        return object()

    monkeypatch.setattr("eulen.knowledge.external.websearch.subscriptions.resolve", resolve)
    request = sources.SourceRequest(
        query="q",
        language="en",
        embedding=None,
        wanted=1,
        deadline_seconds=5.0,
        user_id=uuid.uuid4(),
    )
    meter = SearchMeter(
        credits=_Credits(),  # type: ignore[arg-type]
        database=_Database(),  # type: ignore[arg-type]
        request=request,
        reservation=_Hold(),  # type: ignore[arg-type]
    )

    approved = await asyncio.gather(
        meter.approve(Vendor.FIRECRAWL, 5), meter.approve(Vendor.FIRECRAWL, 5)
    )

    assert list(approved) == [True, True]
    held = cast(_Hold, meter.reservation).credits
    assert held == 2 * hold_credits(usd_of(Decimal(5)))
