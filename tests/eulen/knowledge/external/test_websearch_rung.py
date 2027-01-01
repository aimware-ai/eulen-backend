"""Rung 5 end to end: the toggle, the quota, the cache, and the choke point (§29.3).

Split from `test_websearch.py` because everything here needs both real Postgres and real
Redis — the toggle is a `users` column, the quota is a token bucket, and the passages have to
become `corpus_chunks` rows before they can be cited.

The three properties, in the order a turn meets them:

1. **Consent** (§4.10.1, §32.160). A student who turned web search off, or has not agreed to the
   texts that turn it on, is `not_checked` with `not_entitled`, recorded rather than omitted.
2. **Budget** (§18.2). A spent web-search quota skips the rung and **never fails the turn** —
   the general pool paid for the turn, this pool paid for one optional source. A completed
   search is charged exactly its catalogued vendor price — the discovery call and every hosted
   read it made — and a failed one is released.
3. **The boundary** (§21.4). Whatever a discovery provider returns is a URL, and the only way
   it becomes text is down the ladder and through `boundary.extract`.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts import consent
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.events.tinybird import CostLedgerStream
from eulen.accounts.metering import Pool
from eulen.accounts.models import Consent, Language, User
from eulen.accounts.pricing.vendors import Vendor
from eulen.accounts.subscriptions import (
    SubscriptionStatus,
    Tier,
    TransitionReason,
    transition,
)
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.knowledge import retrieval
from eulen.knowledge.external.boundary import RawResponse
from eulen.knowledge.external.cache import GONE_TTL, WebCache, url_hash
from eulen.knowledge.external.credibility import CredibilitySignals, CredibilityStore, Linked
from eulen.knowledge.external.fetch import AuthenticationWallError, LadderMeter, ThrottledError
from eulen.knowledge.external.guard import SSRFRejectedError
from eulen.knowledge.external.models import WebCacheEntry, document_identity
from eulen.knowledge.external.pacing import POLICIES, ProviderPacer, ProviderPolicy
from eulen.knowledge.external.providers import ProviderError
from eulen.knowledge.external.websearch import WebSearchSource
from eulen.knowledge.models import CapabilityState, DocumentKind, NotCheckedReason
from eulen.knowledge.rerank import NoReranker
from eulen.knowledge.sources import DescentBudget, SourceKind, SourceRegistry, SourceRequest
from tests.conftest import catalog_pricing
from tests.eulen.chat import windows
from tests.eulen.knowledge.external.conftest import unpaced
from tests.eulen.knowledge.external.test_materialise import candidate, write_alone
from tests.eulen.knowledge.external.test_retracted_notice import _bookmark

pytestmark = pytest.mark.usefixtures("database", "redis")

ARTICLE = (
    "<html><head><title>Photosynthesis today</title></head><body>"
    "<nav>Home | Subscribe</nav><article><p>"
    + ("Chloroplasts convert light energy into chemical energy. " * 30)
    + "</p></article><footer>Cookie policy</footer></body></html>"
)
CHALLENGE = (
    "<html><head><title>Just a moment...</title></head><body>"
    "<h1>Checking your browser</h1></body></html>"
)


@dataclass
class StubSearch:
    """A discovery provider that bills as Brave, so the shipped catalog prices each search."""

    results: tuple[str, ...] = ()
    is_available: bool = True
    calls: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return "brave"

    @property
    def bills_unanswered(self) -> bool:
        return True

    def available(self) -> bool:
        return self.is_available

    async def search(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[str, ...]:
        self.calls.append(query)
        self.languages.append(language)
        return self.results

    async def aclose(self) -> None:
        return None


@dataclass
class StubLadder:
    """A fetch ladder scripted per URL, including the four honest refusals."""

    bodies: dict[str, str] = field(default_factory=dict)
    raises: dict[str, Exception] = field(default_factory=dict)
    statuses: dict[str, int] = field(default_factory=dict)
    """A status other than 200 for a URL — the origin's own answer, which the boundary judges."""

    fetched: list[str] = field(default_factory=list)
    scrapes_hosted: bool = False
    """Whether every read goes through the billed hosted scraper, as the real ladder does on
    a page rung 1 cannot read: approved by the search's meter first, one credit after."""

    hosted_bound: int = 5
    """The credit bound the hosted rung asks the meter to approve before it reads.

    Parameterised so a test can ask for a bound no cost ceiling has room for, which exercises
    the refusal without spending a real student up to their ceiling.
    """

    async def fetch(self, url: str, *, meter: LadderMeter, background: bool = False) -> RawResponse:
        self.fetched.append(url)
        if url in self.raises:
            raise self.raises[url]
        hosted = self.scrapes_hosted and await meter.approve(Vendor.FIRECRAWL, self.hosted_bound)
        if hosted:
            meter.record(Vendor.FIRECRAWL, 1)
        return RawResponse(
            url=url,
            status=self.statuses.get(url, 200),
            headers={},
            body=self.bodies.get(url, ARTICLE),
            rung="firecrawl" if hosted else "impersonate",
        )


@pytest.fixture
def metering(
    api_settings: AppSettings, redis: RedisConnection, database: Database
) -> CreditService:
    stream = CostLedgerStream(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused")
    return CreditService(
        api_settings, BucketEngine(redis), stream, database=database, overage_purchasable=False
    )


@pytest.fixture
async def enabled_student(database: Database) -> uuid.UUID:
    """A student with web search switched on, and a plan (§32.58 resolves none to Idle)."""
    async with database.session() as db:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo", web_search_enabled=True)
        db.add(user)
        await db.flush()
        await transition(
            db,
            user.id,
            tier=Tier.MAX,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
        )
        return user.id


@pytest.fixture
async def disabled_student(database: Database) -> uuid.UUID:
    async with database.session() as db:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo", web_search_enabled=False)
        db.add(user)
        await db.flush()
        return user.id


def stub_policies(*, rate: float = 1.0, burst: int = 2) -> dict[str, ProviderPolicy]:
    """§32.73's table, with the stub provider's vendor paced as a test needs.

    **The gate refuses an unknown vendor by design** — a provider added without a policy would
    silently be unpaced, which is the defect the table exists to close — so the stub's pace is
    declared here rather than assumed.
    """
    return {**POLICIES, "brave": ProviderPolicy(vendor="brave", rate_per_second=rate, burst=burst)}


def rung(
    *,
    database: Database,
    metering: CreditService,
    provider: StubSearch,
    ladder: StubLadder,
    pacer: ProviderPacer | None = None,
    ttl_hours: int = 168,
) -> WebSearchSource:
    return WebSearchSource(
        providers=(provider,),
        ladder=ladder,  # type: ignore[arg-type]
        cache=WebCache(ttl=timedelta(hours=ttl_hours)),
        database=database,
        reranker=NoReranker(),
        metering=metering,
        pacer=pacer or unpaced(policies=stub_policies()),
        english_configuration="english",
        arabic_configuration="arabic",
    )


def request(user_id: uuid.UUID | None, **overrides: object) -> SourceRequest:
    fields: dict[str, object] = {
        "query": "recent findings on photosynthesis",
        "language": "en",
        "embedding": None,
        "wanted": 8,
        "deadline_seconds": 5.0,
        "user_id": user_id,
    }
    fields.update(overrides)
    return SourceRequest(**fields)  # type: ignore[arg-type]


# ------------------------------------------------------------------- consent ---


async def test_a_student_who_has_not_enabled_web_search_is_recorded_not_omitted(
    database: Database, metering: CreditService, disabled_student: uuid.UUID
) -> None:
    """§4.10.1's toggle, and §10.11's discipline about how a skipped rung is reported.

    Recorded so an answer that could have been better with the web says so, rather than being
    quietly worse with nothing in `retrieval_events` to explain it.
    """
    provider = StubSearch(results=("https://a.test/1",))
    ladder = StubLadder()

    outcome = await rung(
        database=database, metering=metering, provider=provider, ladder=ladder
    ).search(request(disabled_student))

    assert outcome.state is CapabilityState.NOT_CHECKED
    assert outcome.not_checked_reason is NotCheckedReason.NOT_ENTITLED
    assert provider.calls == []
    assert ladder.fetched == []


@pytest.mark.parametrize(
    ("accepted", "chosen", "searched"),
    [
        (consent.WEB_SEARCH_DEFAULT_VERSION, False, True),
        (consent.WEB_SEARCH_DEFAULT_VERSION, True, False),
        (consent.WEB_SEARCH_DEFAULT_VERSION - timedelta(days=1), False, False),
    ],
    ids=["agreed-to-the-default", "turned-it-off", "agreed-to-the-texts-before-it"],
)
async def test_the_default_is_what_the_student_agreed_to(
    database: Database,
    metering: CreditService,
    disabled_student: uuid.UUID,
    accepted: date,
    chosen: bool,
    searched: bool,
) -> None:
    """§32.160: nobody's words go out on a default they have not accepted, or against their own
    choice."""
    async with database.session() as db:
        student = await db.get_one(User, disabled_student)
        student.web_search_chosen = chosen
        db.add(
            Consent(
                user_id=student.id,
                version=accepted,
                language=Language.EN,
                terms=True,
                privacy_policy=True,
                processing_abroad=True,
                adult=True,
                accepted_at=datetime.now(UTC),
            )
        )
    provider = StubSearch(results=("https://a.test/1",))

    await rung(database=database, metering=metering, provider=provider, ladder=StubLadder()).search(
        request(disabled_student)
    )

    assert bool(provider.calls) is searched


async def test_a_turn_with_no_principal_is_not_permitted(
    database: Database, metering: CreditService
) -> None:
    """The evaluation harness and anything that is not a student's turn carry no `user_id`,
    and the safe reading of a missing principal is that nobody consented to reaching the open
    web on their behalf."""
    outcome = await rung(
        database=database, metering=metering, provider=StubSearch(), ladder=StubLadder()
    ).search(request(None))

    assert outcome.not_checked_reason is NotCheckedReason.NOT_ENTITLED


def test_availability_is_about_configuration_rather_than_consent(
    database: Database, metering: CreditService
) -> None:
    """**A deliberate separation.**

    `available()` answers "can this deployment do web search at all", which is configuration;
    the toggle answers "may Eulen do it for this student", which is consent. Collapsing them
    would record a student's switched-off preference as `source_unavailable` — a claim about
    Eulen's plumbing rather than about their choice.
    """
    configured = rung(
        database=database, metering=metering, provider=StubSearch(), ladder=StubLadder()
    )
    unconfigured = rung(
        database=database,
        metering=metering,
        provider=StubSearch(is_available=False),
        ladder=StubLadder(),
    )

    assert configured.available()
    assert not unconfigured.available()


@pytest.mark.parametrize("spent", [False, True])
async def test_a_required_web_still_respects_the_switch_and_the_allowance(
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
    disabled_student: uuid.UUID,
    spent: bool,
) -> None:
    """§32.161 makes the web eligible on every turn, and a second attempt possible. Neither
    asks it for a student who switched it off or has none of it left."""
    if spent:
        await windows.overdraw(database, metering, enabled_student, pool=Pool.WEB_SEARCH)
    provider = StubSearch(results=("https://a.test/1",))
    registry = SourceRegistry()
    registry.register(
        rung(database=database, metering=metering, provider=provider, ladder=StubLadder())
    )

    grounding = await retrieval.descend(
        registry,
        request=request(enabled_student if spent else disabled_student, hint="photosynthesis"),
        budget=DescentBudget(rung_ceiling=5, seconds=5.0),
        eligible=None,
        top_k=8,
        required={SourceKind.WEB_SEARCH},
    )

    [outcome] = grounding.consultation.outcomes
    assert outcome.not_checked_reason is (
        NotCheckedReason.QUOTA_EXHAUSTED if spent else NotCheckedReason.NOT_ENTITLED
    )
    assert provider.calls == []


async def test_a_stopped_descent_releases_the_searchs_reservation(
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eulen.accounts import subscriptions

    asked = asyncio.Event()

    @dataclass
    class Waiting(StubSearch):
        async def search(
            self, query: str, *, language: str, limit: int, timeout: float
        ) -> tuple[str, ...]:
            asked.set()
            await asyncio.Event().wait()
            return ()

    released: list[object] = []
    release = metering.release

    async def recorded(*args: Any, **kwargs: Any) -> None:
        released.append(kwargs["reservation"])
        await release(*args, **kwargs)

    monkeypatch.setattr(metering, "release", recorded)

    async def left() -> Decimal:
        async with database.session() as db:
            subscription = await subscriptions.resolve(db, enabled_student)
            usage = await metering.usage(db, subscription, datetime.now(UTC))
            return Decimal(str(usage.web_search.remaining_5h))

    before = await left()
    registry = SourceRegistry()
    registry.register(
        rung(database=database, metering=metering, provider=Waiting(), ladder=StubLadder())
    )
    walking = asyncio.create_task(
        retrieval.descend(
            registry,
            request=request(enabled_student),
            budget=DescentBudget(rung_ceiling=5, seconds=30.0),
            eligible=None,
            top_k=8,
        )
    )
    await asyncio.wait_for(asked.wait(), timeout=10)

    walking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await walking

    assert len(released) == 1
    assert await left() == pytest.approx(before, rel=Decimal("1e-6"))


# --------------------------------------------------------------------- budget ---


async def test_an_enabled_student_gets_web_results(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    """The ordinary path: discovery, ladder, boundary, corpus, passages."""
    provider = StubSearch(results=("https://a.test/1",))

    outcome = await rung(
        database=database, metering=metering, provider=provider, ladder=StubLadder()
    ).search(request(enabled_student))

    assert outcome.state is CapabilityState.OK
    assert outcome.passages
    assert all(p.disclosure == SourceKind.WEB_SEARCH.disclosure for p in outcome.passages)


async def test_a_completed_search_spends_the_web_search_quota(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    """§18.5 admits before the work and §18.6 charges it exactly: one Brave request, at the
    catalogued price in force — no hosted read was made, so none is charged."""
    from eulen.accounts import subscriptions

    async with database.session() as db:
        subscription = await subscriptions.resolve(db, enabled_student)
        before = (await metering.usage(db, subscription, datetime.now(UTC))).web_search.remaining_5h

    await rung(
        database=database,
        metering=metering,
        provider=StubSearch(results=("https://a.test/1",)),
        ladder=StubLadder(),
    ).search(request(enabled_student))

    async with database.session() as db:
        subscription = await subscriptions.resolve(db, enabled_student)
        after = (await metering.usage(db, subscription, datetime.now(UTC))).web_search.remaining_5h

    one_search = metering.vendor_credits(Vendor.BRAVE, 1, datetime.now(UTC))
    assert Decimal(str(before)) - Decimal(str(after)) == pytest.approx(
        one_search, abs=Decimal("0.01")
    )


async def test_a_hosted_read_is_charged_beside_the_search(
    session: AsyncSession,
    database: Database,
    api_settings: AppSettings,
    redis: RedisConnection,
    enabled_student: uuid.UUID,
) -> None:
    """A page the ladder had to read through the hosted scraper was a billed request too, and
    it is the student's search that caused it (§18.9): charged beside the discovery call."""
    from eulen.accounts import subscriptions

    priced = CreditService(
        api_settings,
        BucketEngine(redis),
        CostLedgerStream(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused"),
        database=database,
        overage_purchasable=False,
        catalog=catalog_pricing(Vendor.FIRECRAWL, "1"),
    )
    async with database.session() as db:
        subscription = await subscriptions.resolve(db, enabled_student)
        before = (await priced.usage(db, subscription, datetime.now(UTC))).web_search.remaining_5h

    await rung(
        database=database,
        metering=priced,
        provider=StubSearch(results=("https://a.test/1",)),
        ladder=StubLadder(scrapes_hosted=True),
    ).search(request(enabled_student))

    async with database.session() as db:
        subscription = await subscriptions.resolve(db, enabled_student)
        after = (await priced.usage(db, subscription, datetime.now(UTC))).web_search.remaining_5h

    now = datetime.now(UTC)
    charged = priced.vendor_credits(Vendor.BRAVE, 1, now) + priced.vendor_credits(
        Vendor.FIRECRAWL, 1, now
    )
    assert Decimal(str(before)) - Decimal(str(after)) == pytest.approx(charged, abs=Decimal("0.01"))


async def test_a_read_the_cost_ceiling_has_no_room_for_is_never_billed(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    """§18.5: a billed read is asked for just before it is made, and a read whose bound the
    student's cost ceiling has no room for is never made — the ladder stops beneath it.

    The hosted rung asks for a bound no ceiling could fit, so `approve` refuses it
    (`CreditService.open_call`). The read falls back to the free rung and the student is
    charged only for the discovery call that actually happened.
    """
    from eulen.accounts import subscriptions

    async with database.session() as db:
        subscription = await subscriptions.resolve(db, enabled_student)
        before = (await metering.usage(db, subscription, datetime.now(UTC))).web_search.remaining_5h

    outcome = await rung(
        database=database,
        metering=metering,
        provider=StubSearch(results=("https://a.test/1",)),
        ladder=StubLadder(scrapes_hosted=True, hosted_bound=10**9),
    ).search(request(enabled_student))

    async with database.session() as db:
        subscription = await subscriptions.resolve(db, enabled_student)
        after = (await metering.usage(db, subscription, datetime.now(UTC))).web_search.remaining_5h

    assert outcome.state is CapabilityState.OK
    assert Decimal(str(before)) - Decimal(str(after)) == pytest.approx(
        metering.vendor_credits(Vendor.BRAVE, 1, datetime.now(UTC)), abs=Decimal("0.01")
    )


async def test_a_spent_quota_skips_the_rung_without_failing_the_turn(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    """**§18.2's two pools, and why the rung is skipped rather than failed.**

    The general pool paid for the turn; this pool paid for one optional source. §10.1.1's
    descent continues past a rung it could not afford exactly as it continues past one that was
    unavailable — so the state is `not_checked` with `quota_exhausted`, never `error`.
    """

    # Spend the separate pool without touching the general one.
    await windows.overdraw(database, metering, enabled_student, pool=Pool.WEB_SEARCH)

    provider = StubSearch(results=("https://a.test/1",))
    outcome = await rung(
        database=database, metering=metering, provider=provider, ladder=StubLadder()
    ).search(request(enabled_student))

    assert outcome.state is CapabilityState.NOT_CHECKED
    assert outcome.not_checked_reason is NotCheckedReason.QUOTA_EXHAUSTED
    assert provider.calls == []


async def test_a_provider_at_its_own_ceiling_is_recorded_and_not_billed(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
    redis: RedisConnection,
) -> None:
    """**§32.11's ceiling, and why it is checked before the reservation.**

    A discovery call Eulen paced itself out of is `not_checked` with `rate_limited` — not
    `error` (no vendor was asked) and not `empty` (Eulen never looked). And because the
    refusal happens before `_reserve`, the student's separate pool is untouched: a student is
    charged for calls that happened (§18.6), and this one did not.
    """
    from eulen.accounts import subscriptions

    pace = ProviderPacer(redis, policies=stub_policies(rate=0.001, burst=1))
    # The pacing state is Redis's and outlives a run; a rate this slow would still be
    # spent from the last one, so this test starts from a vendor that has made no call.
    await redis.client.delete(pace._key("brave"))
    async with pace.reserve("brave", timeout_seconds=1.0) as spent:
        assert spent.allowed

    async with database.session() as db:
        subscription = await subscriptions.resolve(db, enabled_student)
        before = (await metering.usage(db, subscription, datetime.now(UTC))).web_search.remaining_5h

    provider = StubSearch(results=("https://a.test/1",))
    outcome = await rung(
        database=database,
        metering=metering,
        provider=provider,
        ladder=StubLadder(),
        pacer=pace,
    ).search(request(enabled_student))

    async with database.session() as db:
        subscription = await subscriptions.resolve(db, enabled_student)
        after = (await metering.usage(db, subscription, datetime.now(UTC))).web_search.remaining_5h

    assert outcome.state is CapabilityState.NOT_CHECKED
    assert outcome.not_checked_reason is NotCheckedReason.RATE_LIMITED
    assert provider.calls == []
    assert after == before


async def test_a_failed_search_returns_its_reservation(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    """§18.5: "a cancelled or failed generation releases its reservation minus work actually
    performed", and a call that never reached a provider performed none."""
    from eulen.accounts import subscriptions

    @dataclass
    class BrokenSearch(StubSearch):
        async def search(
            self, query: str, *, limit: int, timeout: float, language: str | None
        ) -> tuple[str, ...]:
            raise RuntimeError("provider is down")

    async with database.session() as db:
        subscription = await subscriptions.resolve(db, enabled_student)
        before = (await metering.usage(db, subscription, datetime.now(UTC))).web_search.remaining_5h

    outcome = await rung(
        database=database, metering=metering, provider=BrokenSearch(), ladder=StubLadder()
    ).search(request(enabled_student))

    async with database.session() as db:
        subscription = await subscriptions.resolve(db, enabled_student)
        after = (await metering.usage(db, subscription, datetime.now(UTC))).web_search.remaining_5h

    assert outcome.state is CapabilityState.ERROR
    assert after == pytest.approx(Decimal(before), rel=Decimal("1e-6"))


@pytest.mark.parametrize(
    ("failure", "asked"),
    [
        (httpx2.ReadTimeout("slow"), 2),
        (ProviderError("brave", "HTTP 503", status=503), 2),
        (ProviderError("brave", "HTTP 422", status=422), 1),
    ],
)
async def test_the_only_provider_is_asked_once_more_when_it_did_not_answer(
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
    failure: Exception,
    asked: int,
) -> None:
    """Production has one provider and no other to turn to (2026-12-31), so its one timeout was
    the whole web. A request it refused would be refused again."""

    @dataclass
    class FailsOnce(StubSearch):
        async def search(
            self, query: str, *, language: str, limit: int, timeout: float
        ) -> tuple[str, ...]:
            self.calls.append(query)
            if len(self.calls) == 1:
                raise failure
            return ("https://a.test/1",)

    provider = FailsOnce()
    outcome = await rung(
        database=database, metering=metering, provider=provider, ladder=StubLadder()
    ).search(request(enabled_student))

    assert len(provider.calls) == asked
    assert outcome.state is (CapabilityState.OK if asked == 2 else CapabilityState.ERROR)


@pytest.mark.parametrize(
    ("failure", "recorded"),
    [
        (ProviderError("brave", "HTTP 503", status=503), True),
        (httpx2.ReadTimeout("slow"), True),
        (ProviderError("brave", "HTTP 422", status=422), False),
        (httpx2.ConnectError("refused"), False),
    ],
)
async def test_a_failed_search_that_may_have_been_billed_is_on_the_record_as_eulens(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
    failure: Exception,
    recorded: bool,
) -> None:
    """§32.110: Brave says nothing about failed searches, so one that reached it and ended
    without an answer is recorded at its one request, as Eulen's, flagged as an estimate: twice
    here, because a provider with no other behind it is asked once more."""
    from sqlalchemy import select

    from eulen.accounts.metering import LedgerLine

    @dataclass
    class FailingSearch(StubSearch):
        async def search(
            self, query: str, *, language: str, limit: int, timeout: float
        ) -> tuple[str, ...]:
            raise failure

    outcome = await rung(
        database=database, metering=metering, provider=FailingSearch(), ladder=StubLadder()
    ).search(request(enabled_student))

    async with database.session() as db:
        lines = (
            (await db.execute(select(LedgerLine).where(LedgerLine.user_id == enabled_student)))
            .scalars()
            .all()
        )
    assert outcome.state is CapabilityState.ERROR
    if recorded:
        assert [(line.vendor, line.units, line.estimated) for line in lines] == [
            ("brave", 1, True)
        ] * 2
        assert {line.attribution.value for line in lines} == {"platform"}
    else:
        assert lines == []


# ------------------------------------------------------------------ the boundary ---


async def test_a_challenge_page_never_becomes_a_passage(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    """§21.4: Eulen must never cite an interstitial as a grounded source.

    The other result answers, so this is not passing because the rung returned nothing.
    """
    provider = StubSearch(results=("https://blocked.test/1", "https://a.test/2"))
    ladder = StubLadder(bodies={"https://blocked.test/1": CHALLENGE})

    outcome = await rung(
        database=database, metering=metering, provider=provider, ladder=ladder
    ).search(request(enabled_student))

    assert outcome.state is CapabilityState.OK
    quoted = " ".join(p.text for p in outcome.passages)
    assert "Checking your browser" not in quoted
    assert "Chloroplasts convert" in quoted


async def test_a_page_too_large_to_read_costs_one_result_and_not_the_rung(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    """A page refused for its size (BLK-3) contributes nothing, like a block, and the other
    result still answers."""
    flood = "<html><body><p>" + "word<br>" * 80_000 + "</p></body></html>"
    provider = StubSearch(results=("https://flood.test/1", "https://a.test/2"))
    ladder = StubLadder(bodies={"https://flood.test/1": flood})

    outcome = await rung(
        database=database, metering=metering, provider=provider, ladder=ladder
    ).search(request(enabled_student))

    assert outcome.state is CapabilityState.OK
    quoted = " ".join(p.text for p in outcome.passages)
    assert "word word word" not in quoted
    assert "Chloroplasts convert" in quoted


@pytest.mark.parametrize(
    "failure",
    [
        AuthenticationWallError("behind a login"),
        ThrottledError("host is cooling"),
        SSRFRejectedError("http://169.254.169.254/", "not routable"),
        RuntimeError("transport failed"),
    ],
    ids=["auth-wall", "throttled", "ssrf", "transport"],
)
async def test_each_honest_refusal_costs_one_result_and_not_the_rung(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
    failure: Exception,
) -> None:
    """Four different reasons a URL contributes nothing, and none of them is the rung's
    failure.

    A wall is a page Eulen may not read, a throttle is a host Eulen chose not to ask, a
    rejection is a URL that should never have been fetched, and a transport error is a fetch
    that did not work.
    """
    provider = StubSearch(results=("https://bad.test/1", "https://a.test/2"))
    ladder = StubLadder(raises={"https://bad.test/1": failure})

    outcome = await rung(
        database=database, metering=metering, provider=provider, ladder=ladder
    ).search(request(enabled_student))

    assert outcome.state is CapabilityState.OK
    assert outcome.passages


async def test_every_result_failing_is_empty_rather_than_error(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    """The search itself succeeded and produced URLs; none of them yielded usable content."""
    provider = StubSearch(results=("https://blocked.test/1",))
    ladder = StubLadder(bodies={"https://blocked.test/1": CHALLENGE})

    outcome = await rung(
        database=database, metering=metering, provider=provider, ladder=ladder
    ).search(request(enabled_student))

    assert outcome.state is CapabilityState.EMPTY


async def test_discovery_returning_nothing_is_empty(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    outcome = await rung(
        database=database, metering=metering, provider=StubSearch(), ladder=StubLadder()
    ).search(request(enabled_student))

    assert outcome.state is CapabilityState.EMPTY


# --------------------------------------------------------------------- the cache ---


async def test_a_second_turn_reuses_the_cached_page(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    """**§4.10.2's saving, and §10.10's content-scoped sharing.**

    A page another turn already fetched costs nothing to reuse, and the text it stores has
    already been through §21.4's pipeline — which is why re-serving it is safe as well as
    cheap.
    """
    provider = StubSearch(results=("https://a.test/1",))
    ladder = StubLadder()
    source = rung(database=database, metering=metering, provider=provider, ladder=ladder)

    await source.search(request(enabled_student))
    again = await source.search(request(enabled_student))

    assert ladder.fetched == ["https://a.test/1"]
    # Still under the page's own title: the search vendor's is never stored.
    assert {passage.document_title for passage in again.passages} == {"Photosynthesis today"}


async def test_a_removed_page_is_not_served_stale(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    """§10.10: a `removed` entry is marked unusable for grounding and surfaced honestly rather
    than served stale — and it is not re-fetched while the removal is fresh, because the origin
    has just said the page is gone."""
    provider = StubSearch(results=("https://a.test/1",))
    ladder = StubLadder()
    source = rung(database=database, metering=metering, provider=provider, ladder=ladder)

    await source.search(request(enabled_student))

    async with database.session() as db:
        await WebCache(ttl=timedelta(hours=1)).mark_removed(
            db, "https://a.test/1", now=datetime.now(UTC)
        )

    outcome = await source.search(request(enabled_student))

    assert outcome.state is CapabilityState.EMPTY
    assert ladder.fetched == ["https://a.test/1"]


async def test_a_removed_page_is_asked_for_again_once_the_removal_has_lapsed(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    """**A removal is not permanent.** Past `GONE_TTL` the page is an ordinary miss: the next
    turn fetches it, and a page that has come back grounds the answer again."""
    provider = StubSearch(results=("https://a.test/1",))
    ladder = StubLadder()
    source = rung(database=database, metering=metering, provider=provider, ladder=ladder)

    await source.search(request(enabled_student))
    async with database.session() as db:
        await WebCache(ttl=timedelta(hours=1)).mark_removed(
            db, "https://a.test/1", now=datetime.now(UTC) - GONE_TTL - timedelta(minutes=1)
        )

    outcome = await source.search(request(enabled_student))

    assert outcome.state is CapabilityState.OK
    assert ladder.fetched == ["https://a.test/1", "https://a.test/1"]


async def _expire(database: Database, url: str) -> None:
    """Age a cached page past its TTL, as a week of real time would."""
    async with database.session() as db:
        entry = await db.get(WebCacheEntry, url_hash(url))
        assert entry is not None
        entry.expires_at = datetime.now(UTC) - timedelta(minutes=1)


async def test_an_origin_saying_a_cached_page_is_gone_withdraws_it_for_a_while(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    """**The only way a removal is recorded now is the origin saying so.**

    The page was cached, its TTL lapsed, and the refetch came back `404`. The error page is
    not a document (`boundary.disposition`), so nothing grounds the answer; and because Eulen
    held a copy, the copy is withdrawn — so the next turn does not ask again for `GONE_TTL`.
    """
    url = "https://a.test/1"
    provider = StubSearch(results=(url,))
    ladder = StubLadder()
    source = rung(database=database, metering=metering, provider=provider, ladder=ladder)
    await source.search(request(enabled_student))
    await _expire(database, url)

    ladder.statuses[url] = 404
    gone = await source.search(request(enabled_student))
    again = await source.search(request(enabled_student))

    assert gone.state is CapabilityState.EMPTY
    assert again.state is CapabilityState.EMPTY
    assert ladder.fetched == [url, url]  # the third turn did not ask
    async with database.session() as db:
        entry = await db.get(WebCacheEntry, url_hash(url))
    assert entry is not None
    assert entry.firecrawl_change_status == "removed"


async def test_a_gone_page_nobody_had_cached_leaves_nothing_behind(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    """There is nothing to withdraw from a cache that never held the page, and a row for every
    dead URL a search provider returns would be a table that grows with the web's rot."""
    url = "https://a.test/dead"
    provider = StubSearch(results=(url,))
    ladder = StubLadder(statuses={url: 410})
    source = rung(database=database, metering=metering, provider=provider, ladder=ladder)

    outcome = await source.search(request(enabled_student))

    assert outcome.state is CapabilityState.EMPTY
    async with database.session() as db:
        assert await db.get(WebCacheEntry, url_hash(url)) is None


@pytest.mark.parametrize("status", [500, 502, 504])
async def test_a_server_error_page_never_grounds_an_answer(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
    status: int,
) -> None:
    """A `5xx` with a paragraph of apology text used to be extracted, cached, shared across
    students and offered to the model. It is a failure to serve a page, not a page."""
    url = "https://a.test/broken"
    provider = StubSearch(results=(url,))
    ladder = StubLadder(statuses={url: status})
    source = rung(database=database, metering=metering, provider=provider, ladder=ladder)

    outcome = await source.search(request(enabled_student))

    assert outcome.state is CapabilityState.EMPTY
    assert not outcome.passages
    async with database.session() as db:
        assert await db.get(WebCacheEntry, url_hash(url)) is None


async def test_the_turns_language_reaches_the_provider(
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    """**§22.1 clause 2, at the seam where it was being dropped.**

    §10.2 detects the language of the turn and `SourceRequest` carries it down the descent,
    but the rung was discarding it at the one outbound call that could act on it — so an
    Arabic turn was searched exactly as an English one, and on Brave under an explicit
    English preference (`search_lang` defaults to `en`). The rung must hand the provider the
    turn's language and let the provider decide how its vendor spells it.
    """
    provider = StubSearch(results=("https://a.test/1",))
    source = rung(database=database, metering=metering, provider=provider, ladder=StubLadder())

    await source.search(request(enabled_student, language="ar"))

    assert provider.languages == ["ar"]


@pytest.mark.parametrize(
    ("asked", "searched"),
    [
        ({}, "how do plants make energy"),
        ({"hint": "photosynthesis"}, "photosynthesis"),
        ({"about": "BIO 101 Biology"}, "BIO 101 Biology how do plants make energy"),
        (
            {"hint": "exam dates", "about": "BIO 101", "place": "Northfield University"},
            "Northfield University BIO 101 exam dates",
        ),
    ],
)
async def test_a_course_or_a_university_never_replaces_the_question(
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
    asked: dict[str, str],
    searched: str,
) -> None:
    """A turn in a course with no hint from its classification was searched for the course's name
    alone, so every question asked there found the same pages."""
    provider = StubSearch(results=("https://a.test/1",))
    source = rung(database=database, metering=metering, provider=provider, ladder=StubLadder())

    await source.search(request(enabled_student, query="how do plants make energy", **asked))

    assert provider.calls == [searched]


# ---------------------------------------------------------- time and settlement ---


async def test_a_search_that_outlasts_the_rung_is_an_error_and_returns_its_reservation(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
) -> None:
    """A provider that never answers inside the deadline performed nothing a student should
    pay for, and nothing was learned about the web — so an error, never an empty."""
    import asyncio

    from eulen.accounts import subscriptions

    @dataclass
    class HangingSearch(StubSearch):
        async def search(
            self, query: str, *, limit: int, timeout: float, language: str | None
        ) -> tuple[str, ...]:
            await asyncio.sleep(30.0)
            return ()

    async with database.session() as db:
        subscription = await subscriptions.resolve(db, enabled_student)
        before = (await metering.usage(db, subscription, datetime.now(UTC))).web_search.remaining_5h

    outcome = await rung(
        database=database, metering=metering, provider=HangingSearch(), ladder=StubLadder()
    ).search(request(enabled_student, deadline_seconds=0.5))

    async with database.session() as db:
        subscription = await subscriptions.resolve(db, enabled_student)
        after = (await metering.usage(db, subscription, datetime.now(UTC))).web_search.remaining_5h

    assert outcome.state is CapabilityState.ERROR
    assert after == pytest.approx(Decimal(before), rel=Decimal("1e-6"))


async def test_a_settlement_that_fails_never_fails_a_search_that_ran(
    session: AsyncSession,
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§25.2's posture: measuring work is not allowed to gate it, and the passages the
    student's turn already has stay theirs."""

    async def unreachable(*_args: object, **_kwargs: object) -> None:
        raise ConnectionError("the bucket store went away")

    monkeypatch.setattr(metering, "settle", unreachable)
    provider = StubSearch(results=("https://a.test/1",))

    outcome = await rung(
        database=database, metering=metering, provider=provider, ladder=StubLadder()
    ).search(request(enabled_student))

    assert outcome.state is CapabilityState.OK
    assert outcome.passages


async def test_the_page_of_a_retracted_paper_reaches_no_answer(
    database: Database, metering: CreditService, enabled_student: uuid.UUID
) -> None:
    """§32.40 is about the paper, not about which source found it. The record here holds the DOI,
    and another one links it to the PMID that the second address carries."""
    store = CredibilityStore()
    async with database.session() as setup:
        linked = CredibilitySignals(doi="10.1000/withdrawn", external_ids={"pmid": "31"})
        await store.record(setup, [linked], now=datetime.now(UTC))
        await store.set_retracted(setup, ["10.1000/withdrawn"], now=datetime.now(UTC))
    pages = (
        "https://journal.test/doi/full/10.1000/withdrawn",
        "https://pubmed.ncbi.nlm.nih.gov/31/",
        "https://journal.test/doi/full/10.1000/sound",
    )
    web = rung(
        database=database,
        metering=metering,
        provider=StubSearch(results=pages),
        ladder=StubLadder(),
    )
    asked = request(enabled_student)

    outcome = await web.search(asked)

    sound = document_identity(f"url:{pages[2]}")
    assert outcome.state is CapabilityState.OK
    assert {p.document_id for p in outcome.passages} == {sound}
    # And one that another source of the same turn is told about afterwards.
    asked.papers.learn(Linked(), [CredibilitySignals(doi="10.1000/sound", retracted=True)])
    assert asked.papers.retracted() >= {sound}

    # A page the student saved is theirs to use, and the descent is told that it is (§32.166).
    withdrawn = document_identity(f"url:{pages[0]}")
    await write_alone(database, candidate(f"url:{pages[0]}", kind=DocumentKind.WEB))
    await _bookmark(database, enabled_student, withdrawn)
    again = request(enabled_student)
    kept = await web.search(again)
    assert withdrawn in {p.document_id for p in kept.passages}
    assert again.papers.saved & again.papers.known_retracted() == {withdrawn}
    group = await web.search(request(enabled_student, shared=True))
    assert withdrawn not in {p.document_id for p in group.passages}


@pytest.mark.parametrize(
    ("doi", "address"),
    [
        (
            "10.1371/journal.pone.0123456",
            "https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0123456",
        ),
        (
            "10.64898/2026.01.02.123456",
            "https://www.biorxiv.org/content/10.64898/2026.01.02.123456v1.full",
        ),
        (
            "10.1101/2020.01.30.927871",
            "https://www.biorxiv.org/content/10.1101/2020.01.30.927871v1.supplementary-material",
        ),
        (
            "10.1093/brain/awaa001",
            "https://academic.oup.com/brain/advance-article/doi/10.1093/brain/awaa001/5736064",
        ),
        ("10.1186/s1-2", "https://b.biomedcentral.com/articles/10.1186/s1-2/figures/1"),
    ],
)
async def test_a_retracted_paper_is_known_by_every_address_its_publisher_gives_it(
    database: Database,
    metering: CreditService,
    enabled_student: uuid.UUID,
    doi: str,
    address: str,
) -> None:
    async with database.session() as setup:
        await CredibilityStore().set_retracted(setup, [doi], now=datetime.now(UTC))
    web = rung(
        database=database,
        metering=metering,
        provider=StubSearch(results=(address,)),
        ladder=StubLadder(),
    )

    outcome = await web.search(request(enabled_student))

    assert outcome.passages == ()


async def test_a_shortened_doi_leaves_out_no_other_paper(
    database: Database, metering: CreditService, enabled_student: uuid.UUID
) -> None:
    """A DOI can begin with another paper's. Where the longer one is known it is the one the
    address names, and neither says anything of the other."""
    store = CredibilityStore()
    now = datetime.now(UTC)
    async with database.session() as setup:
        await store.set_retracted(setup, ["10.5000/a", "10.7000/b/2"], now=now)
        await store.record(setup, [CredibilitySignals(doi="10.5000/a/2")], now=now)
    pages = (
        "https://journal.test/doi/10.5000/a/2",  # good, and it begins with a retracted one
        "https://journal.test/doi/10.7000/b/2",  # retracted, and it begins with a good one
        "https://journal.test/doi/10.7000/b/3",
    )
    web = rung(
        database=database,
        metering=metering,
        provider=StubSearch(results=pages),
        ladder=StubLadder(),
    )
    asked = request(enabled_student)
    shorter = uuid.uuid4()
    asked.papers.give(shorter, CredibilitySignals(doi="10.7000/b"))

    outcome = await web.search(asked)

    assert {p.document_id for p in outcome.passages} == {
        document_identity(f"url:{pages[0]}"),
        document_identity(f"url:{pages[2]}"),
    }
    assert shorter not in asked.papers.retracted()
