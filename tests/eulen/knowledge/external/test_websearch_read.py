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
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from eulen.accounts.credits import CallClearance
from eulen.accounts.pricing.vendors import Vendor
from eulen.knowledge.external import materialise, websearch
from eulen.knowledge.external.boundary import ExtractedDocument, RawResponse
from eulen.knowledge.external.cache import CachedPage
from eulen.knowledge.external.fetch import ThrottledError
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.providers import ProviderError
from eulen.knowledge.external.websearch import WebSearchSource
from eulen.knowledge.passages import Passage
from eulen.knowledge.sources import SourceRequest

PAGE = (
    "<html><body><article><p>"
    + ("Photosynthesis converts light energy into chemical energy in chloroplasts. " * 30)
    + "</p></article></body></html>"
)
NOW = datetime(2026, 10, 10, tzinfo=UTC)


@dataclass
class _Session:
    documents: bool

    async def get(self, model: object, identity: object) -> SimpleNamespace | None:
        return SimpleNamespace(title="Its own title") if self.documents else None


@dataclass
class _Database:
    documents: bool = True
    """Whether a page in the cache has its document."""

    @asynccontextmanager
    async def session(self) -> AsyncIterator[_Session]:
        yield _Session(self.documents)


@dataclass
class _Cache:
    cached: dict[str, CachedPage] = field(default_factory=dict)
    stored: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    async def get(self, session: object, url: str, *, now: datetime) -> CachedPage | None:
        return self.cached.get(url)

    async def store(
        self, session: object, url: str, document: ExtractedDocument, *, now: datetime
    ) -> None:
        self.stored.append(url)
        self.cached[url] = CachedPage(
            url=document.url, text=document.text, content_hash="h", fetched_at=now
        )

    async def mark_removed(self, session: object, url: str, *, now: datetime) -> bool:
        self.removed.append(url)
        return True


@dataclass
class _Ladder:
    """A ladder whose reads wait on whatever a test arranges."""

    gates: dict[str, asyncio.Event] = field(default_factory=dict)
    raises: dict[str, Exception] = field(default_factory=dict)
    leads: dict[str, str] = field(default_factory=dict)
    """Where an address redirects to, for the ones that do."""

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
        return RawResponse(
            url=self.leads.get(url, url), status=200, headers={}, body=PAGE, rung="impersonate"
        )


def source(ladder: _Ladder, cache: _Cache, *, database: _Database | None = None) -> WebSearchSource:
    return WebSearchSource(
        providers=(),
        ladder=ladder,  # type: ignore[arg-type]
        cache=cache,  # type: ignore[arg-type]
        database=database or _Database(),  # type: ignore[arg-type]
        reranker=_InOrder(),
        metering=None,  # type: ignore[arg-type]
        pacer=None,  # type: ignore[arg-type]
        english_configuration="english",
        arabic_configuration="arabic",
    )


def results(*names: str) -> list[str]:
    return [f"https://{name}.example.edu/p" for name in names]


def hosts(documents: tuple[ExtractedDocument, ...]) -> list[str]:
    return [document.url.split("//")[1].split(".")[0] for document in documents]


async def read(
    web: WebSearchSource, found: list[str], *, budget: float = 5.0
) -> tuple[ExtractedDocument, ...]:
    return await web._read(
        found,
        now=NOW,
        meter=None,  # type: ignore[arg-type]
        background=False,
        budget_seconds=budget,
    )


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[ExternalCandidate]:
    """What the rung hands the corpus, kept here instead of written."""
    kept: list[ExternalCandidate] = []

    async def nothing(_: str) -> None:
        return None

    _writes(monkeypatch, nothing, kept)
    return kept


async def consult(
    web: WebSearchSource, found: list[str], *, seconds: float = 5.0, language: str = "en"
) -> None:
    """Everything after discovery, under the rung's own deadline, as `search` runs it."""
    request = SourceRequest(
        query="q",
        language=language,
        embedding=None,
        wanted=3,
        deadline_seconds=seconds,
        user_id=uuid.uuid4(),
    )
    await asyncio.wait_for(
        web._consult(
            request,
            None,  # type: ignore[arg-type]
            tuple(found),
            deadline=time.monotonic() + seconds,
        ),
        timeout=seconds,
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


async def test_with_under_a_second_left_the_pages_that_finished_are_used(
    written: list[ExternalCandidate],
) -> None:
    """The read is given a share of what is left and never more: past that the rung's own
    deadline falls first, and takes the finished pages with it."""
    ladder = _Ladder(gates={"https://b.example.edu/p": asyncio.Event()})

    await consult(source(ladder, _Cache()), results("a", "b"), seconds=0.8)

    assert [candidate.url for candidate in written] == ["https://a.example.edu/p"]


async def test_a_read_that_is_stopped_leaves_no_fetch_running() -> None:
    """A Stop cancels the descent. A fetch that outlived it could still reach the paid rung, for
    a search that has already been settled."""
    never = asyncio.Event()
    ladder = _Ladder(gates={f"https://{name}.example.edu/p": never for name in "ab"})
    reading = asyncio.create_task(read(source(ladder, _Cache()), results("a", "b")))
    await asyncio.sleep(0.05)  # both are in flight

    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading

    assert sorted(ladder.cancelled) == ["https://a.example.edu/p", "https://b.example.edu/p"]


async def test_a_page_behind_a_redirect_is_fetched_once() -> None:
    """The next search names the same address, so that is what the cache has to know it by."""
    asked, led = "https://a.example.edu/p", "https://www.a.example.edu/p"
    ladder = _Ladder(leads={asked: led})
    web = source(ladder, _Cache())

    first = await read(web, results("a"))
    second = await read(web, results("a"))

    assert [document.url for document in (*first, *second)] == [led, led]
    assert ladder.started == [asked]


async def test_two_results_that_lead_to_one_page_are_one_document() -> None:
    ladder = _Ladder(leads={"https://a.example.edu/p": "https://b.example.edu/p"})

    documents = await read(source(ladder, _Cache()), results("a", "b", "c"))

    assert hosts(documents) == ["b", "c"]


async def test_a_page_is_filed_under_the_language_it_is_written_in(
    written: list[ExternalCandidate],
) -> None:
    """An English page an Arabic question found is indexed for everyone as English (§10.7.1)."""
    await consult(source(_Ladder(), _Cache()), results("a"), language="ar")

    assert [candidate.language for candidate in written] == ["en"]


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
    # The title its document has: the search vendor's is not the page's.
    assert documents[0].title == "Its own title"
    assert ladder.started == ["https://b.example.edu/p"]
    assert cache.stored == ["https://b.example.edu/p"]


async def test_a_cached_page_whose_document_was_never_written_is_read_again() -> None:
    """A turn can end between keeping a page and writing its document. The cache has no title to
    write one under, and its address would then be the page's title for everyone."""
    cache, ladder = _Cache(), _Ladder()
    await read(source(ladder, cache), results("a"))

    [page] = await read(source(ladder, cache, database=_Database(documents=False)), results("a"))

    assert page.rung == "impersonate"
    assert ladder.started == ["https://a.example.edu/p"] * 2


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


# ------------------------------------------------- the pages, once they are written ---


@dataclass
class _InOrder:
    """A reranker that leaves the passages as they came."""

    given: list[Passage] = field(default_factory=list)

    async def rerank(
        self, query: str, passages: Sequence[Passage], **_: object
    ) -> tuple[Passage, ...]:
        self.given.extend(passages)
        return tuple(passages)


def _writes(
    monkeypatch: pytest.MonkeyPatch,
    before: Callable[[str], Awaitable[None]],
    kept: list[ExternalCandidate] | None = None,
) -> None:
    async def materialise_alone(
        _: object, candidate: ExternalCandidate, **__: object
    ) -> tuple[Passage, ...]:
        await before(candidate.title)
        if kept is not None:
            kept.append(candidate)
        return (
            Passage(
                chunk_id=uuid.uuid4(),
                document_id=uuid.uuid4(),
                document_title=candidate.url or "",
                text=candidate.text,
                disclosure="d",
                score=1.0,
            ),
        )

    monkeypatch.setattr(materialise, "materialise_alone", materialise_alone)


async def test_pages_that_were_read_and_could_not_be_written_are_not_an_empty_web(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§10.11: `search` records what this raises as an error."""

    async def refused(_: str) -> None:
        raise ConnectionResetError("the connection was lost")

    _writes(monkeypatch, refused)

    with pytest.raises(ConnectionResetError):
        await consult(source(_Ladder(), _Cache()), results("a"))


async def test_the_pages_written_before_the_time_ran_out_are_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**The defect, one stage on**: the pages were written in one transaction, so one the
    corpus kept waiting took with it the ones already written."""
    monkeypatch.setattr(websearch, "RERANK_SECONDS", 0.2)
    begun: list[str] = []

    async def third_waits(_: str) -> None:
        begun.append("page")
        if len(begun) == 3:
            await asyncio.Event().wait()

    _writes(monkeypatch, third_waits)
    ranked = _InOrder()
    web = source(_Ladder(), _Cache())
    web._reranker = ranked

    await consult(web, results("a", "b", "c"), seconds=1.5)

    assert [p.document_title for p in ranked.given] == results("a", "b")


async def test_pages_read_in_the_little_time_a_slow_discovery_left_are_still_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One page uses all the time for reading. What is left after it is shared by the writing and
    the ranking, not kept whole for the ranking."""
    kept: list[ExternalCandidate] = []

    async def takes_a_moment(_: str) -> None:
        await asyncio.sleep(0.2)

    _writes(monkeypatch, takes_a_moment, kept)
    ladder = _Ladder(gates={"https://b.example.edu/p": asyncio.Event()})

    await consult(source(ladder, _Cache()), results("a", "b"), seconds=2.9)

    assert [candidate.url for candidate in kept] == results("a")


async def test_with_no_page_written_in_time_the_rung_did_not_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(websearch, "RERANK_SECONDS", 0.2)

    async def waits(_: str) -> None:
        await asyncio.Event().wait()

    _writes(monkeypatch, waits)

    with pytest.raises(TimeoutError):
        await consult(source(_Ladder(), _Cache()), results("a"), seconds=1.0)


async def test_a_provider_that_does_not_answer_leaves_the_next_one_its_time() -> None:
    @dataclass
    class Silent:
        name: str = "unbilled"
        bills_unanswered: bool = False

        async def search(self, query: str, **_: object) -> tuple[str, ...]:
            await asyncio.Event().wait()
            return ()

    request = SourceRequest(
        query="q", language="en", embedding=None, wanted=3, deadline_seconds=1.0
    )
    started = time.monotonic()

    with pytest.raises(ProviderError):
        await source(_Ladder(), _Cache())._discover(
            Silent(),  # type: ignore[arg-type]
            request,
            None,  # type: ignore[arg-type]
            started + 1.0,
        )

    assert time.monotonic() - started < 0.7


# ----------------------------------------------- what a billed read is asked for ---


@dataclass
class _Fuse:
    reached: set[str] = field(default_factory=set)
    """The vendor accounts that have reached their daily spend ceiling."""

    async def closed(self, vendor: str, at: datetime) -> bool:
        return vendor in self.reached


@dataclass
class _Credits:
    """The two things a billed read is asked of: its vendor's daily ceiling, and the room the
    student's cost ceiling has left — remembering what the ceiling was asked for, and counting
    what it cleared against whatever asks next, as the real one does."""

    room: Decimal
    fuse: _Fuse = field(default_factory=_Fuse)
    asked: list[Decimal] = field(default_factory=list)
    flying: list[Decimal] = field(default_factory=list)

    def vendor_credits(self, vendor: object, units: int, at: datetime) -> Decimal:
        return Decimal(units)

    async def open_call(
        self,
        subscription: object,
        *,
        reservation_id: uuid.UUID,
        bound: Decimal,
        absorbed: bool,
        now: datetime,
    ) -> CallClearance:
        self.asked.append(bound)
        if sum(self.flying) + bound > self.room:
            return CallClearance(allowed=False)
        self.flying.append(bound)
        return CallClearance(allowed=True, exposure=uuid.uuid4())


def _meter(ceiling: _Credits, monkeypatch: pytest.MonkeyPatch) -> websearch.SearchMeter:
    async def resolve(session: object, user_id: object) -> object:
        return object()

    monkeypatch.setattr("eulen.knowledge.external.websearch.subscriptions.resolve", resolve)
    request = SourceRequest(
        query="q",
        language="en",
        embedding=None,
        wanted=1,
        deadline_seconds=5.0,
        user_id=uuid.uuid4(),
    )
    return websearch.SearchMeter(
        credits=ceiling,  # type: ignore[arg-type]
        database=_Database(),  # type: ignore[arg-type]
        request=request,
        reservation=SimpleNamespace(id=uuid.uuid4()),  # type: ignore[arg-type]
    )


async def test_a_billed_read_is_cleared_at_its_bound_and_counted_until_the_search_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing is taken for a read before it is made (§18.5), but one that is approved counts
    against the next (§32.108): two reads asking at once for room only one fits in are not
    both made, and the search keeps the clearance to close with what the read cost."""
    ceiling = _Credits(room=Decimal(5))
    meter = _meter(ceiling, monkeypatch)
    action = meter.reservation

    approved = await asyncio.gather(
        meter.approve(Vendor.FIRECRAWL, 5), meter.approve(Vendor.FIRECRAWL, 5)
    )

    assert sorted(approved) == [False, True]
    assert ceiling.asked == [Decimal(5), Decimal(5)]
    assert len(meter.cleared) == 1
    assert meter.reservation is action
    assert meter.uses == []


async def test_a_billed_read_the_cost_ceiling_has_no_room_for_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§32.108: the ladder stops beneath a read whose bound does not fit."""
    ceiling = _Credits(room=Decimal(4))

    assert not await _meter(ceiling, monkeypatch).approve(Vendor.FIRECRAWL, 5)
    assert ceiling.asked == [Decimal(5)]


async def test_a_billed_read_from_an_account_past_its_daily_ceiling_is_refused_unasked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`eulen.accounts.fuse`: the vendor is not asked for the rest of the UTC day, and the
    student's cost ceiling is not consulted about a read that will not be made."""
    ceiling = _Credits(room=Decimal(100), fuse=_Fuse({Vendor.FIRECRAWL.value}))

    assert not await _meter(ceiling, monkeypatch).approve(Vendor.FIRECRAWL, 5)
    assert ceiling.asked == []
