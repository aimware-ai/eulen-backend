"""§14.3's honest failure state: "a monitoring task whose target vanishes reports a
degraded state, never 'nothing new'" (§29.2's non-optional verification).

A check is a fetch down the same ladder as everything else Eulen reads, so these tests build the
real `FetchLadder` and script only what is outside the process: the cheap rung's answer and the
hosted API's. The guard, the boundary, the fingerprint and every decision after the fetch are
the real code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

import pytest

from eulen.accounts.pricing.vendors import Vendor
from eulen.agent import monitoring
from eulen.knowledge.external.boundary import RawResponse
from eulen.knowledge.external.fetch import BrowserFetcher, FetchLadder, FetchPolicy
from eulen.knowledge.external.firecrawl import ScrapedPage
from eulen.knowledge.external.guard import PinnedUrl
from eulen.knowledge.external.reader import ReaderUnavailableError
from eulen.knowledge.external.throttle import ThrottleDecision
from tests.eulen.knowledge.external.inline_reader import InlineReader

URL = "https://example.edu/syllabus"
# Past the ladder's unrendered-content floor (400 readable characters), or rung 1 escalates it.
PAGE = "<html><body><p>" + ("Course policy text. " * 40) + "</p></body></html>"
POLICY = FetchPolicy(
    user_agent="Eulen/1.0 (+https://eulen.ai)", timeout_seconds=5.0, max_bytes=1_000_000
)


@dataclass
class _Hosted:
    """The hosted API: configured or not, and answering with whatever it was given."""

    page: ScrapedPage | None = None
    configured: bool = True
    calls: list[str] = field(default_factory=list)

    @property
    def is_configured(self) -> bool:
        return self.configured

    @property
    def scrape_credit_bound(self) -> int:
        return 5

    async def scrape(
        self, url: str, *, track_changes: bool = False, unconfirmed: object = None
    ) -> ScrapedPage | None:
        self.calls.append(url)
        return self.page


@dataclass
class _Cheap:
    """Rung 1, scripted."""

    body: str = ""
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)

    async def fetch(self, pinned: PinnedUrl) -> RawResponse:
        return RawResponse(
            url=pinned.url,
            status=self.status,
            headers=self.headers,
            body=self.body,
            rung="impersonate",
        )


@dataclass
class _Throttle:
    allowed: bool = True

    async def acquire(self, url: str) -> ThrottleDecision:
        return ThrottleDecision(allowed=self.allowed, reason="" if self.allowed else "cooling")

    async def penalise(self, url: str, *, retry_after: str | None = None) -> timedelta:
        return timedelta(0)


class _Fuse:
    def __init__(self, *, closed: bool = False) -> None:
        self._closed = closed

    async def closed(self, account: str, at: datetime) -> bool:
        return self._closed


def ladder(
    cheap: _Cheap,
    hosted: _Hosted | None = None,
    *,
    throttle: _Throttle | None = None,
    resolver: object = None,
) -> FetchLadder:
    built = FetchLadder(
        policy=POLICY,
        host_throttle=throttle or _Throttle(),  # type: ignore[arg-type]
        firecrawl=hosted or _Hosted(configured=False),  # type: ignore[arg-type]
        browser=BrowserFetcher(None, policy=POLICY),
        reader=InlineReader(),  # type: ignore[arg-type]
        resolver=resolver or (lambda host, port: ("93.184.216.34",)),  # type: ignore[arg-type]
    )
    built._impersonating = cheap  # type: ignore[assignment]
    return built


def meter(*, ceiling: int = 5, closed: bool = False) -> monitoring.MonitoringMeter:
    return monitoring.MonitoringMeter(_Fuse(closed=closed), ceiling=ceiling)  # type: ignore[arg-type]


async def check(
    walk: FetchLadder, *, known: str | None = None, used: monitoring.MonitoringMeter | None = None
) -> monitoring.CheckResult:
    return await monitoring.check(walk, URL, known_fingerprint=known, meter=used or meter())


# ------------------------------------------------------------- a target that is gone ---


async def test_a_page_too_large_to_read_is_target_lost_with_that_reason() -> None:
    """A page refused for its size (BLK-3) is reported as what it is, not as a restyled page
    and not as a block, and the hosted rung is not paid to fetch it again."""
    flood = "<html><body><p>" + "word<br>" * 80_000 + "</p></body></html>"
    hosted = _Hosted(page=ScrapedPage(url=URL, html=flood))

    result = await check(ladder(_Cheap(body=flood), hosted))

    assert result.outcome is monitoring.CheckOutcome.TARGET_LOST
    assert result.failure_reason == "The page is too large or too complex to read."
    assert hosted.calls == []


class _NoReader:
    """A reader that cannot be had: the process is shutting down, or a child did not start."""

    async def run(self, function: object, argument: object) -> object:
        raise ReaderUnavailableError("the reader is closed")


async def test_a_check_that_could_not_read_the_page_was_not_attempted() -> None:
    """No reader is no fact about the page: the check says it did not look, rather than
    failing the job or reporting the target lost."""
    walk = ladder(_Cheap(body=PAGE))
    walk._reader = _NoReader()  # type: ignore[assignment]

    result = await check(walk, known="anything")

    assert result.outcome is monitoring.CheckOutcome.NOT_ATTEMPTED
    assert result.failure_reason is not None and "skipped" in result.failure_reason


async def test_a_page_the_site_reports_gone_is_target_lost_not_unchanged() -> None:
    """The origin's own answer is the signal the cheap rung can see. A `404` or `410` is the
    page saying it no longer exists, and must never read as 'nothing new'."""
    stub = "<html><body>" + ("Page not found. " * 40) + "</body></html>"
    for status in (404, 410):
        result = await check(ladder(_Cheap(body=stub, status=status)))

        assert result.outcome is monitoring.CheckOutcome.TARGET_LOST
        assert result.failure_reason is not None and "no longer exists" in result.failure_reason


async def test_firecrawls_own_removed_verdict_is_target_lost_not_unchanged() -> None:
    """The exact failure §32.48 names: a restyled or removed page must never read as
    'searched, and it genuinely had nothing on this' — that would be `UNCHANGED`, the wrong
    answer for a task that has actually lost its target. Where the hosted rung supplied the
    verdict, it is still honoured."""
    hosted = _Hosted(ScrapedPage(url=URL, html=PAGE, change_status="removed"))

    result = await check(ladder(_Cheap(status=503), hosted), known="anything")

    assert result.outcome is monitoring.CheckOutcome.TARGET_LOST
    assert result.failure_reason is not None and "removed" in result.failure_reason


async def test_a_page_yielding_no_extractable_text_is_target_lost() -> None:
    """A page that fetches fine but no longer extracts to anything readable — the
    'restyled beyond recognition' case §14.3 names explicitly — must not silently become
    `UNCHANGED` either."""
    result = await check(ladder(_Cheap(body="<html><body></body></html>")))

    assert result.outcome is monitoring.CheckOutcome.TARGET_LOST
    assert result.failure_reason is not None and "no longer extracts" in result.failure_reason


async def test_a_page_the_hosted_rung_cannot_read_either_is_target_lost() -> None:
    result = await check(ladder(_Cheap(status=503), _Hosted(page=None)))

    assert result.outcome is monitoring.CheckOutcome.TARGET_LOST


async def test_a_login_or_payment_wall_is_target_lost_and_never_gone_past() -> None:
    """§21.4: an authentication boundary is terminal. The page is not gone, it is locked, and
    the student is told which."""
    hosted = _Hosted(ScrapedPage(url=URL, html=PAGE))

    result = await check(ladder(_Cheap(status=401), hosted))

    assert result.outcome is monitoring.CheckOutcome.TARGET_LOST
    assert result.failure_reason is not None and "login or a payment" in result.failure_reason
    assert hosted.calls == []


async def test_an_address_that_is_not_a_public_page_is_target_lost_and_never_fetched() -> None:
    """The guard runs at the occurrence. A host that now answers with an internal address is
    refused before any rung is reached."""
    hosted = _Hosted(ScrapedPage(url=URL, html=PAGE))

    result = await check(
        ladder(_Cheap(body=PAGE), hosted, resolver=lambda host, port: ("10.0.0.7",))
    )

    assert result.outcome is monitoring.CheckOutcome.TARGET_LOST
    assert result.failure_reason is not None and "public web page" in result.failure_reason
    assert hosted.calls == []


# --------------------------------------------------------------- a check that did not run ---


async def test_a_host_that_asked_to_be_left_alone_is_not_attempted_rather_than_lost() -> None:
    """§14.3: 'we did not look' is not 'the page is gone'. A throttled host is Eulen choosing
    not to ask."""
    result = await check(ladder(_Cheap(body=PAGE), throttle=_Throttle(allowed=False)))

    assert result.outcome is monitoring.CheckOutcome.NOT_ATTEMPTED
    assert not result.outcome.completed


async def test_a_page_whose_hosted_read_was_refused_is_not_attempted_rather_than_lost() -> None:
    """The rung that could read this page said no — the check's hosted reads were already
    spent — so the check did not happen, and the student is not told their page vanished."""
    hosted = _Hosted(ScrapedPage(url=URL, html=PAGE))

    result = await check(ladder(_Cheap(status=503), hosted), used=meter(ceiling=0))

    assert result.outcome is monitoring.CheckOutcome.NOT_ATTEMPTED
    assert hosted.calls == []


def test_a_check_is_complete_exactly_when_it_could_state_its_targets_condition() -> None:
    """§18.9, §32.78: the whole of the billing rule. "Nothing new" is an answer — the page
    was read and reads the same — so it is a completed check and is charged; a target that
    could not be read, or a check that never ran, is no answer, so it is not."""
    outcomes = {outcome: outcome.completed for outcome in monitoring.CheckOutcome}

    assert outcomes == {
        monitoring.CheckOutcome.UNCHANGED: True,
        monitoring.CheckOutcome.CHANGED: True,
        # A baseline is setup, not the watched service: it read its target but has nothing to
        # report and nothing to charge (founder, 2026-10-13).
        monitoring.CheckOutcome.BASELINE: False,
        monitoring.CheckOutcome.TARGET_LOST: False,
        monitoring.CheckOutcome.NOT_ATTEMPTED: False,
    }


# ------------------------------------------------------------------- what a check found ---


async def test_the_first_check_establishes_a_baseline_rather_than_reporting_a_change() -> None:
    """The regression: the first successful check read as `CHANGED` was a false alert by
    construction — nothing can have changed since a check that never ran — and it charged the
    student a digest for a page they had only just started watching (founder, 2026-10-13)."""
    walk = ladder(_Cheap(body=PAGE))

    # The first reading is the baseline (§14.3): the page is recorded as it is now, and
    # nothing is reported as changed — there is no previous reading to be a change from.
    first = await check(walk)

    assert first.outcome is monitoring.CheckOutcome.BASELINE
    assert not first.outcome.completed
    assert first.fingerprint is not None
    assert first.excerpt is None


async def test_identical_content_is_unchanged_and_a_new_fingerprint_is_changed() -> None:
    walk = ladder(_Cheap(body=PAGE))

    baseline = await check(walk)
    assert baseline.outcome is monitoring.CheckOutcome.BASELINE
    assert baseline.fingerprint is not None

    same = await check(walk, known=baseline.fingerprint)
    assert same.outcome is monitoring.CheckOutcome.UNCHANGED

    changed = await check(
        ladder(_Cheap(body=PAGE.replace("</body>", "<p>and a new paragraph</p></body>", 1))),
        known=baseline.fingerprint,
    )
    assert changed.outcome is monitoring.CheckOutcome.CHANGED
    assert changed.excerpt

    # A stored fingerprint the page does not match is a change, with the excerpt to digest.
    # The change is made by the *stored* value, not by serving different HTML: a page's
    # fingerprinted text is the extractor's own main-content choice, and a test should not
    # depend on which paragraph that is.
    changed = await check(walk, known="a-fingerprint-no-real-page-produces")
    assert changed.outcome is monitoring.CheckOutcome.CHANGED
    assert changed.excerpt
    assert changed.fingerprint == baseline.fingerprint


async def test_a_page_the_cheap_rung_reads_costs_no_hosted_credits() -> None:
    hosted = _Hosted(ScrapedPage(url=URL, html=PAGE, credits=1))
    used = meter()

    result = await check(ladder(_Cheap(body=PAGE), hosted), used=used)

    assert result.credits == 0
    assert hosted.calls == []


async def test_a_page_that_needs_the_hosted_rung_reports_what_it_billed() -> None:
    hosted = _Hosted(ScrapedPage(url=URL, html=PAGE, credits=1))

    result = await check(ladder(_Cheap(status=503), hosted), known="a-previous-fingerprint")

    assert result.outcome is monitoring.CheckOutcome.CHANGED
    assert result.credits == 1
    assert hosted.calls == [URL]


# ------------------------------------------------------------------ the check's meter ---


async def test_the_meter_approves_one_hosted_read_within_the_hold_and_no_more() -> None:
    used = meter(ceiling=5)

    assert await used.approve(Vendor.FIRECRAWL, 5)
    used.record(Vendor.FIRECRAWL, 1)
    assert used.credits == 1
    assert await used.approve(Vendor.FIRECRAWL, 4)
    assert not await used.approve(Vendor.FIRECRAWL, 5)


async def test_the_meter_never_opens_a_browser_for_a_check() -> None:
    assert not await meter().approve(Vendor.HOSTED_BROWSER, 1)


async def test_the_meter_refuses_a_vendor_whose_daily_ceiling_has_closed() -> None:
    assert not await meter(closed=True).approve(Vendor.FIRECRAWL, 1)


@pytest.mark.parametrize("vendor", [Vendor.BRAVE, Vendor.HOSTED_BROWSER])
def test_the_meter_records_only_what_the_hosted_scraper_billed(vendor: Vendor) -> None:
    used = meter()

    used.record(vendor, 3)
    used.record(vendor, 3, estimated=True)

    assert (used.credits, used.unconfirmed) == (0, 0)


def test_an_unanswered_scrape_is_kept_apart_from_what_the_check_is_charged() -> None:
    """§32.110: it may have been billed, so it is Eulen's estimate, never the check's credits."""
    used = meter()

    used.record(Vendor.FIRECRAWL, 1)
    used.record(Vendor.FIRECRAWL, 5, estimated=True)

    assert (used.credits, used.unconfirmed) == (1, 5)
