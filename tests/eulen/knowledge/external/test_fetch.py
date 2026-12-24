"""§32.43's escalation ladder, and the two things it must never do.

The ladder's cost argument only holds if each rung is reached on a *defined failure signal*
rather than opportunistically, so the escalation tests are about which signals fire and which
do not — a `404` and a `301` are both cases where escalating would spend a paid rung to learn
nothing.

**The two prohibitions are §21.4's, and they are asserted as absences of capability rather
than as rules.** Authentication and paywall boundaries are never bypassed: a `401` raises
before any escalation is considered, so no rung can be reached by meeting a wall. And every
redirect hop is re-validated, because a guard applied only to the URL the router chose is
defeated by a `302` to `http://169.254.169.254/`.
"""

from __future__ import annotations

import asyncio
import tracemalloc
import zlib
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

from eulen.accounts.pricing.vendors import Vendor
from eulen.knowledge.external.boundary import (
    Disposition,
    RawResponse,
    UnreadablePageError,
    disposition,
    extract,
)
from eulen.knowledge.external.fetch import (
    TRANSFER_CEILING_HEADROOM,
    AuthenticationWallError,
    BrowserFetcher,
    BrowserRequestGuard,
    BrowserSessionError,
    FetchError,
    FetchLadder,
    FetchPolicy,
    ImpersonatingFetcher,
    NoBilledRungs,
    RedirectRefusedError,
    Rung,
    ThrottledError,
    needs_escalation,
)
from eulen.knowledge.external.firecrawl import ScrapedPage
from eulen.knowledge.external.guard import PinnedUrl, SSRFRejectedError
from eulen.knowledge.external.pacing import PacingDecision, PacingRefusal
from eulen.knowledge.external.providers import ProviderError, ProviderRateLimitedError
from eulen.knowledge.external.throttle import ThrottleDecision
from tests.eulen.knowledge.external.inline_reader import InlineReader
from tests.eulen.knowledge.external.pdf_fixtures import make_pdf, prose_page

ARTICLE = "<html><body><article><p>" + ("Real content here. " * 60) + "</p></article></body></html>"
CHALLENGE = (
    "<html><head><title>Just a moment...</title></head><body>"
    "<h1>Checking your browser</h1></body></html>"
)
SHELL = "<html><body><div id='root'></div><script>" + ("x=1;" * 3000) + "</script></body></html>"

POLICY = FetchPolicy(
    user_agent="Eulen/1.0 (+https://eulen.ai)",
    timeout_seconds=5.0,
    max_bytes=1_000_000,
)


def response(
    body: str,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
    rung: str = "impersonate",
) -> RawResponse:
    return RawResponse(
        url="https://example.org/p", status=status, headers=headers or {}, body=body, rung=rung
    )


# --------------------------------------------------------------- escalation signals ---


@pytest.mark.parametrize(
    ("body", "status"),
    [(ARTICLE, 403), (ARTICLE, 429), (ARTICLE, 503), (CHALLENGE, 200), (SHELL, 200)],
    ids=["403", "429", "503", "challenge", "client-rendered-shell"],
)
def test_a_defined_failure_signal_escalates(body: str, status: int) -> None:
    """Each of §32.43's escalation signals, and each is a thing the rung above can fix.

    A refusal or an overload means the origin declined *this transport*; a challenge means
    there is no content here to accept; a shell means the article is in JavaScript this rung
    does not run. (A page that is simply empty is the third signal read from the outcome, and
    is tested through the ladder below: `FetchLadder._judge`.)
    """
    assert needs_escalation(response(body, status=status)) is not None


def test_a_good_page_does_not_escalate() -> None:
    """The cheap rung handles roughly the common case, which is the whole cost argument."""
    assert needs_escalation(response(ARTICLE)) is None


def test_a_404_does_not_escalate() -> None:
    """An honest answer about a page. Escalating would spend the expensive rungs
    re-confirming that something is genuinely not there."""
    assert (
        needs_escalation(response("<html><body><p>Not found</p></body></html>", status=404)) is None
    )


def test_a_redirect_does_not_escalate() -> None:
    """**Found by testing, and it was a real defect.**

    A `301` body is a two-line stub, so the unrendered-content check reads it as a page that
    failed to render and escalates to a paid rung to re-fetch a `Location` header rung 1
    already has. The ladder follows the hop instead.
    """
    redirect = response("", status=301, headers={"Location": "https://example.org/moved"})

    assert needs_escalation(redirect) is None


# ------------------------------------------------------------------ the ladder walk ---


@dataclass
class StubThrottle:
    """A throttle that answers however a test needs it to."""

    allowed: bool = True
    penalised: list[tuple[str, str | None]] = field(default_factory=list)

    async def acquire(self, url: str) -> ThrottleDecision:
        return ThrottleDecision(allowed=self.allowed, reason="" if self.allowed else "cooling")

    async def penalise(self, url: str, *, retry_after: str | None = None) -> timedelta:
        self.penalised.append((url, retry_after))
        return timedelta(seconds=60)


@dataclass
class StubFirecrawl:
    """A Firecrawl client that is configured or not, and answers or not."""

    configured: bool = True
    page: ScrapedPage | None = None
    calls: list[str] = field(default_factory=list)

    @property
    def is_configured(self) -> bool:
        return self.configured

    @property
    def scrape_credit_bound(self) -> int:
        return 5

    raises: Exception | None = None
    unanswered: int = 0
    """Attempts the client reports as sent and never answered, before it answers or fails."""

    async def scrape(
        self,
        url: str,
        *,
        track_changes: bool = False,
        unconfirmed: Callable[[], None] = lambda: None,
    ) -> ScrapedPage | None:
        self.calls.append(url)
        for _ in range(self.unanswered):
            unconfirmed()
        if self.raises is not None:
            raise self.raises
        return self.page


@dataclass
class StubBrowser:
    """A CDP browser rung that is configured or not."""

    configured: bool = False
    body: str = ARTICLE
    calls: list[str] = field(default_factory=list)

    @property
    def is_configured(self) -> bool:
        return self.configured

    fails: bool = False

    session_fails: bool = False
    """Fails after the session opened — billed regardless."""

    async def fetch(self, pinned: PinnedUrl) -> tuple[RawResponse, int]:
        self.calls.append(pinned.url)
        if self.fails:
            raise TimeoutError("the hosted browser did not answer")
        if self.session_fails:
            raise BrowserSessionError(2)
        return response(self.body, rung=Rung.BROWSER.value), 1


@dataclass
class RecordingMeter:
    """A `LadderMeter` that approves or refuses every billed rung, and keeps what it was
    asked for and told."""

    approves: bool = True
    asked: list[tuple[Vendor, int]] = field(default_factory=list)
    used: list[tuple[Vendor, int]] = field(default_factory=list)
    estimated: list[tuple[Vendor, int]] = field(default_factory=list)

    async def approve(self, vendor: Vendor, bound: int) -> bool:
        self.asked.append((vendor, bound))
        return self.approves

    def record(self, vendor: Vendor, units: int, *, estimated: bool = False) -> None:
        (self.estimated if estimated else self.used).append((vendor, units))


@dataclass
class StubImpersonator:
    """Rung 1, scripted per call so a redirect chain can be expressed."""

    answers: list[RawResponse]
    seen: list[PinnedUrl] = field(default_factory=list)

    async def fetch(self, pinned: PinnedUrl) -> RawResponse:
        self.seen.append(pinned)
        answer = self.answers[min(len(self.seen) - 1, len(self.answers) - 1)]
        return RawResponse(
            url=pinned.url,
            status=answer.status,
            headers=answer.headers,
            body=answer.body,
            rung=answer.rung,
            payload=answer.payload,
        )


@dataclass
class StubPacer:
    """The vendor-ceiling gate, admitting or refusing and recording what the ladder asked of it."""

    allowed: bool = True
    reserved: list[dict[str, object]] = field(default_factory=list)
    refunded: list[tuple[str, int]] = field(default_factory=list)
    failures: list[Exception] = field(default_factory=list)
    """What was raised through the gate, which is all it can cool a vendor down for."""

    @asynccontextmanager
    async def reserve(
        self,
        vendor: str,
        *,
        timeout_seconds: float,
        background: bool = False,
        credit_hold: int = 0,
    ) -> AsyncIterator[PacingDecision]:
        self.reserved.append(
            {
                "vendor": vendor,
                "timeout_seconds": timeout_seconds,
                "background": background,
                "credit_hold": credit_hold,
            }
        )
        try:
            yield PacingDecision(
                allowed=self.allowed, refusal=None if self.allowed else PacingRefusal.CONCURRENCY
            )
        except Exception as error:
            self.failures.append(error)
            raise

    async def refund(self, vendor: str, unused: int) -> None:
        self.refunded.append((vendor, unused))


def ladder(
    *,
    answers: list[RawResponse],
    firecrawl: StubFirecrawl | None = None,
    browser: StubBrowser | None = None,
    throttle: StubThrottle | None = None,
    resolver: object = None,
    pacer: StubPacer | None = None,
) -> tuple[FetchLadder, StubImpersonator]:
    """A ladder whose rung 1 is scripted and whose rungs 2 and 3 are stubs."""
    impersonator = StubImpersonator(answers=answers)
    built = FetchLadder(
        policy=POLICY,
        host_throttle=throttle or StubThrottle(),  # type: ignore[arg-type]
        firecrawl=firecrawl or StubFirecrawl(configured=False),  # type: ignore[arg-type]
        browser=browser or StubBrowser(),  # type: ignore[arg-type]
        reader=InlineReader(),  # type: ignore[arg-type]
        resolver=resolver or (lambda host, port: ("93.184.216.34",)),  # type: ignore[arg-type]
        pacer=pacer,  # type: ignore[arg-type]
    )
    built._impersonating = impersonator  # type: ignore[assignment]
    return built, impersonator


async def test_the_cheap_rung_answers_and_nothing_above_it_runs() -> None:
    """Rung 1 handles the common case at milliseconds and negligible memory; the rungs above
    it cost real money per page (§18.9 Group F)."""
    firecrawl = StubFirecrawl(page=ScrapedPage(url="x", html=ARTICLE))
    browser = StubBrowser(configured=True)
    walk, _ = ladder(answers=[response(ARTICLE)], firecrawl=firecrawl, browser=browser)

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.rung == Rung.IMPERSONATE.value
    assert firecrawl.calls == []
    assert browser.calls == []


async def test_a_scrape_holds_its_worst_case_in_credits_and_gives_back_what_it_did_not_use() -> (
    None
):
    """Firecrawl's monthly ceiling is held in the vendor's own unit: the page and every parseable
    PDF page up front (`scrape_credit_bound`, 5 here), then the difference back once the response
    says what the scrape billed."""
    firecrawl = StubFirecrawl(
        page=ScrapedPage(url="https://example.org/p", html=ARTICLE, credits=1)
    )
    pacer = StubPacer()
    walk, _ = ladder(answers=[response(CHALLENGE)], firecrawl=firecrawl, pacer=pacer)

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.rung == Rung.FIRECRAWL.value
    assert pacer.reserved == [
        {
            "vendor": "firecrawl",
            "timeout_seconds": POLICY.timeout_seconds,
            "background": False,
            "credit_hold": 5,
        }
    ]
    assert pacer.refunded == [("firecrawl", 4)]


async def test_a_scrape_that_returned_no_document_gives_back_its_whole_hold() -> None:
    """Firecrawl does not bill a scrape that returned nothing, so none of the hold was used."""
    firecrawl = StubFirecrawl(page=None)
    pacer = StubPacer()
    walk, _ = ladder(answers=[response(CHALLENGE)], firecrawl=firecrawl, pacer=pacer)

    await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert pacer.refunded == [("firecrawl", 5)]


async def test_a_failure_firecrawl_reported_passes_the_gate_and_gives_its_hold_back() -> None:
    """The gate is what cools the vendor down, and Firecrawl bills no failure it reported."""
    refused = ProviderRateLimitedError("firecrawl", status=429, retry_after="30")
    pacer = StubPacer()
    walk, _ = ladder(
        answers=[response(CHALLENGE)], firecrawl=StubFirecrawl(raises=refused), pacer=pacer
    )

    await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert pacer.failures == [refused]
    assert pacer.refunded == [("firecrawl", 5)]


async def test_a_scrape_that_raised_for_no_known_reason_keeps_its_hold() -> None:
    """It may still have been billed, so its credits stay counted."""
    firecrawl = StubFirecrawl(raises=ValueError("an answer the SDK could not read"))
    pacer = StubPacer()
    walk, _ = ladder(answers=[response(CHALLENGE)], firecrawl=firecrawl, pacer=pacer)

    await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert len(pacer.reserved) == 1
    assert pacer.refunded == []


@pytest.mark.parametrize("raises", [None, ProviderError("firecrawl", "ReadTimeout")])
async def test_a_scrape_attempt_never_answered_is_recorded_at_its_bound_as_an_estimate(
    raises: Exception | None,
) -> None:
    """§32.110: Firecrawl may have finished it, and billed it, without the answer arriving.
    Recorded as Eulen's estimate whether the scrape then answers or fails, and its hold stays."""
    firecrawl = StubFirecrawl(
        page=ScrapedPage(url="https://example.org/p", html=ARTICLE, credits=1),
        raises=raises,
        unanswered=2,
    )
    pacer = StubPacer()
    meter = RecordingMeter()
    walk, _ = ladder(answers=[response(CHALLENGE)], firecrawl=firecrawl, pacer=pacer)

    await walk.fetch("https://example.org/p", meter=meter)

    assert meter.estimated == [(Vendor.FIRECRAWL, 5), (Vendor.FIRECRAWL, 5)]
    assert pacer.refunded == []


async def test_past_eulens_own_firecrawl_ceiling_the_hosted_rung_is_skipped_not_queued() -> None:
    """The scrape is not made, the browser rung is tried as it would be for a scrape that found
    nothing, and a refusal gives nothing back because it held nothing."""
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=ARTICLE))
    browser = StubBrowser(configured=True)
    pacer = StubPacer(allowed=False)
    walk, _ = ladder(
        answers=[response(CHALLENGE)], firecrawl=firecrawl, browser=browser, pacer=pacer
    )

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert firecrawl.calls == []
    assert browser.calls == ["https://example.org/p"]
    assert result.rung == Rung.BROWSER.value
    assert pacer.refunded == []


async def test_a_background_fetch_asks_for_the_background_class() -> None:
    """Deep Research's fetches must not spend the vendor token a turn needs."""
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=ARTICLE))
    pacer = StubPacer()
    walk, _ = ladder(answers=[response(CHALLENGE)], firecrawl=firecrawl, pacer=pacer)

    await walk.fetch("https://example.org/p", meter=RecordingMeter(), background=True)

    assert pacer.reserved[0]["background"] is True


async def test_a_challenge_escalates_to_the_hosted_api() -> None:
    """§32.43's rung 2: JS rendering, anti-bot handling and proxy rotation behind one call —
    the buy-rather-than-build layer, so none of that infrastructure is Eulen's to operate."""
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=ARTICLE))
    walk, _ = ladder(answers=[response(CHALLENGE)], firecrawl=firecrawl)

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.rung == Rung.FIRECRAWL.value
    assert firecrawl.calls == ["https://example.org/p"]


async def test_the_browser_rung_is_reached_only_when_the_hosted_api_also_fails() -> None:
    """Rung 3 exists for pages that need genuine interaction, and is the most expensive rung
    — so it is reached last and only on a signal the rung beneath it could not clear."""
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=SHELL))
    browser = StubBrowser(configured=True)
    walk, _ = ladder(answers=[response(SHELL)], firecrawl=firecrawl, browser=browser)

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.rung == Rung.BROWSER.value
    assert browser.calls == ["https://example.org/p"]


class _CountingReader(InlineReader):
    """The inline reader, recording the rung of every page it was asked to read."""

    def __init__(self) -> None:
        self.read: list[str] = []

    async def run[A, R](self, function: Callable[[A], R], argument: A) -> R:
        assert isinstance(argument, RawResponse)
        self.read.append(argument.rung)
        return function(argument)


async def test_a_page_the_browser_rendered_arrives_judged() -> None:
    """BLK-3: the browser's markup is the page's own, as hostile as any. Read in a reader
    process like every other page the ladder returns, so the boundary never reads it on the
    caller's loop."""
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=SHELL))
    browser = StubBrowser(configured=True)
    walk, _ = ladder(answers=[response(SHELL)], firecrawl=firecrawl, browser=browser)
    reader = _CountingReader()
    walk._reader = reader  # type: ignore[assignment]

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.rung == Rung.BROWSER.value
    assert result.judgement is not None
    assert reader.read[-1] == Rung.BROWSER.value


async def test_a_page_whose_rung_above_was_wanted_and_absent_arrives_judged() -> None:
    """A challenge with no rung configured to climb to is returned as it is — read, so the
    boundary's verdict on it is the reader's, not a read on the caller's loop."""
    walk, _ = ladder(answers=[response(CHALLENGE)])
    reader = _CountingReader()
    walk._reader = reader  # type: ignore[assignment]

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.judgement is not None
    assert result.judgement.blocked is not None
    assert reader.read == [Rung.IMPERSONATE.value]


async def test_an_unconfigured_browser_stops_the_ladder_honestly() -> None:
    """§32.44: configuration is not availability, and its absence is a state rather than a
    failure.

    With no `BROWSER_CDP_URL` the ladder stops at Firecrawl and returns the best response it
    got, which the boundary then judges on its merits.
    """
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=SHELL))
    walk, _ = ladder(
        answers=[response(SHELL)], firecrawl=firecrawl, browser=StubBrowser(configured=False)
    )

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.rung == Rung.FIRECRAWL.value


async def test_an_unconfigured_firecrawl_is_skipped_without_failing() -> None:
    """An unset key is a rung that is not there, not a ladder that is broken."""
    browser = StubBrowser(configured=True)
    walk, _ = ladder(
        answers=[response(CHALLENGE)],
        firecrawl=StubFirecrawl(configured=False),
        browser=browser,
    )

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.rung == Rung.BROWSER.value


# ------------------------------------------------------- §21.4's two hard prohibitions ---


@pytest.mark.parametrize("status", [401, 402, 407])
async def test_an_authentication_or_paywall_boundary_stops_the_ladder(status: int) -> None:
    """**Never bypassed** (§21.4).

    Terminal by construction rather than by rule: the wall raises *before* any escalation is
    considered, so no rung can be reached by meeting one. A ladder that climbed harder at a
    locked door would be detection evasion wearing a retrieval architecture.
    """
    firecrawl = StubFirecrawl(page=ScrapedPage(url="x", html=ARTICLE))
    browser = StubBrowser(configured=True)
    walk, _ = ladder(answers=[response("", status=status)], firecrawl=firecrawl, browser=browser)

    with pytest.raises(AuthenticationWallError):
        await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert firecrawl.calls == []
    assert browser.calls == []


async def test_every_redirect_hop_is_revalidated() -> None:
    """**The property a guard applied once to the original URL does not have.**

    A `302` to `http://169.254.169.254/` defeats a one-shot guard entirely, so the ladder
    follows redirects itself and calls back into `resolve_and_pin` for each hop.
    """
    hops = [
        response("", status=302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}),
    ]
    walk, _ = ladder(answers=hops)

    with pytest.raises(SSRFRejectedError):
        await walk.fetch("https://example.org/p", meter=RecordingMeter())


async def test_a_redirect_hop_that_cannot_be_parsed_is_a_refusal_not_a_crash() -> None:
    """`urljoin` — the hop's resolution — raises the same bare `ValueError` `urlsplit` does
    for a malformed bracketed host, and it runs before the guard sees the hop. A hostile
    `Location` must reach a caller's `except SSRFRejectedError`, not escape the ladder as an
    untyped parse error the callers' catches do not name."""
    hops = [response("", status=302, headers={"Location": "http://[::1"})]
    walk, _ = ladder(answers=hops)

    with pytest.raises(SSRFRejectedError) as raised:
        await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert "malformed" in raised.value.reason


async def test_a_relative_redirect_is_resolved_and_followed() -> None:
    """Relative redirects are ordinary and permitted; resolving them inside the ladder is
    what keeps every hop inside the guard."""
    answers = [
        response("", status=302, headers={"Location": "/moved"}),
        response(ARTICLE),
    ]
    walk, impersonator = ladder(answers=answers)

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.status == 200
    assert [pinned.url for pinned in impersonator.seen] == [
        "https://example.org/p",
        "https://example.org/moved",
    ]


async def test_a_redirect_loop_is_bounded() -> None:
    """A redirect chain is attacker-controlled once the router has chosen a URL, and an
    unbounded one is a cheap way to spend a turn's whole descent budget."""
    walk, _ = ladder(
        answers=[response("", status=302, headers={"Location": "https://example.org/again"})]
    )

    with pytest.raises(Exception, match="redirected more than"):
        await walk.fetch("https://example.org/p", meter=RecordingMeter())


# ------------------------------------------------------------------- the throttle ---


async def test_a_throttled_host_is_not_asked() -> None:
    """§10.11: Eulen declining to make a request is a different fact from a request that
    failed, so it carries its own exception type and becomes `not_checked`."""
    walk, impersonator = ladder(answers=[response(ARTICLE)], throttle=StubThrottle(allowed=False))

    with pytest.raises(ThrottledError):
        await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert impersonator.seen == []


async def test_a_429_penalises_the_host_with_its_own_retry_after() -> None:
    """§21.4 treats `Retry-After` as an operational instruction rather than a convention."""
    throttle = StubThrottle()
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=ARTICLE))
    walk, _ = ladder(
        answers=[response("", status=429, headers={"Retry-After": "120"})],
        throttle=throttle,
        firecrawl=firecrawl,
    )

    await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert throttle.penalised == [("https://example.org/p", "120")]


async def test_a_429_without_retry_after_still_penalises_the_host() -> None:
    """No header is no instruction about *how long*, not permission to ask again at once:
    the throttle applies its own default."""
    throttle = StubThrottle()
    walk, _ = ladder(
        answers=[response("", status=429, headers={"Content-Type": "text/html"})],
        throttle=throttle,
    )

    await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert throttle.penalised == [("https://example.org/p", None)]


@pytest.mark.parametrize(
    "firecrawl",
    [StubFirecrawl(raises=ProviderError("firecrawl", "HTTP 503")), StubFirecrawl(page=None)],
    ids=["raises", "answers-nothing"],
)
async def test_a_hosted_api_that_fails_or_answers_nothing_passes_to_the_browser(
    firecrawl: StubFirecrawl,
) -> None:
    """Rung 2 failing is a rung that did not help, never a failed fetch: the ladder climbs
    on the signal rung 1 already gave."""
    browser = StubBrowser(configured=True)
    walk, _ = ladder(answers=[response(CHALLENGE)], firecrawl=firecrawl, browser=browser)

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert firecrawl.calls == ["https://example.org/p"]
    assert result.rung == Rung.BROWSER.value


async def test_a_failing_browser_leaves_the_best_response_the_ladder_got() -> None:
    """§10.11: "the expensive rung was unavailable" must not become "the page had nothing" —
    the hosted API's response still reaches the boundary to be judged on its merits."""
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=SHELL))
    browser = StubBrowser(configured=True, fails=True)
    walk, _ = ladder(answers=[response(SHELL)], firecrawl=firecrawl, browser=browser)

    meter = RecordingMeter()
    result = await walk.fetch("https://example.org/p", meter=meter)

    assert browser.calls == ["https://example.org/p"]
    assert result.rung == Rung.FIRECRAWL.value
    assert result.body == SHELL
    # A session that failed to open may still be billed: filed at its bound (§32.110).
    assert meter.estimated == [(Vendor.HOSTED_BROWSER, walk.browser_bound)]


# ------------------------------------------------------------ what the rungs cost ---


async def test_each_billed_rung_is_approved_before_it_runs_and_reports_what_it_used() -> None:
    """§18.5: a billed read is held at its bound just before it is made, and §18.6 charges
    what it consumed — Firecrawl's reported credits, the browser session's minutes."""
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=SHELL, credits=3))
    browser = StubBrowser(configured=True)
    walk, _ = ladder(answers=[response(SHELL)], firecrawl=firecrawl, browser=browser)
    meter = RecordingMeter()

    await walk.fetch("https://example.org/p", meter=meter)

    assert meter.asked == [(Vendor.FIRECRAWL, 5), (Vendor.HOSTED_BROWSER, 1)]
    assert meter.used == [(Vendor.FIRECRAWL, 3), (Vendor.HOSTED_BROWSER, 1)]


async def test_a_rung_the_meter_refuses_is_never_reached() -> None:
    """A window that cannot hold a billed read stops the ladder beneath it: nothing is
    called, nothing consumed, and the best response so far is what the boundary judges."""
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=ARTICLE))
    browser = StubBrowser(configured=True)
    walk, _ = ladder(answers=[response(CHALLENGE)], firecrawl=firecrawl, browser=browser)
    meter = RecordingMeter(approves=False)

    result = await walk.fetch("https://example.org/p", meter=meter)

    assert firecrawl.calls == []
    assert browser.calls == []
    assert meter.used == []
    assert result.rung == Rung.IMPERSONATE.value


async def test_a_scrape_that_returned_no_html_is_still_charged_its_credits() -> None:
    """Firecrawl bills a document it returned whatever it held; the ladder climbs past it
    and still reports what it cost."""
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html="", credits=1))
    walk, _ = ladder(answers=[response(CHALLENGE)], firecrawl=firecrawl)
    meter = RecordingMeter()

    await walk.fetch("https://example.org/p", meter=meter)

    assert meter.used == [(Vendor.FIRECRAWL, 1)]


async def test_a_browser_session_that_failed_after_opening_is_still_charged() -> None:
    """The hosted browser bills a session from the moment it opens (§18.9)."""
    browser = StubBrowser(configured=True, session_fails=True)
    walk, _ = ladder(answers=[response(CHALLENGE)], browser=browser)
    meter = RecordingMeter()

    result = await walk.fetch("https://example.org/p", meter=meter)

    assert meter.used == [(Vendor.HOSTED_BROWSER, 2)]
    assert result.rung == Rung.IMPERSONATE.value


async def test_billed_reads_on_every_redirect_hop_are_all_reported() -> None:
    """A redirect re-enters the ladder, and a hop that climbed was billed like any other —
    reported as it happened, so a walk that ends in a raise has still recorded it."""
    firecrawl = StubFirecrawl(page=None)
    hop = response("", status=302, headers={"Location": "https://example.org/next"})
    walk, _ = ladder(answers=[response(CHALLENGE), hop], firecrawl=firecrawl)
    meter = RecordingMeter()

    await walk.fetch("https://example.org/p", meter=meter)

    assert meter.asked == [(Vendor.FIRECRAWL, 5)]


def test_the_refusing_meter_refuses_everything() -> None:
    """`NoBilledRungs`, for evaluation harnesses measuring the free ladder."""

    meter = NoBilledRungs()
    assert asyncio.run(meter.approve(Vendor.FIRECRAWL, 1)) is False
    with pytest.raises(AssertionError):
        meter.record(Vendor.FIRECRAWL, 1)


# ------------------------------------------------------------------- rung 3 wiring ---


def test_the_browser_rung_reports_unavailable_without_a_cdp_url() -> None:
    """`playwright` is a **client** here: with no endpoint there is no browser, and that is a
    skipped rung rather than a broken one."""
    assert not BrowserFetcher(None, policy=POLICY).is_configured
    assert BrowserFetcher("wss://connect.example/v1", policy=POLICY).is_configured


async def test_an_unconfigured_browser_refuses_to_fetch_rather_than_guessing() -> None:
    from eulen.knowledge.external.guard import resolve_and_pin

    pinned = resolve_and_pin(
        "https://example.org/p", resolver=lambda host, port: ("93.184.216.34",)
    )

    with pytest.raises(FetchError, match="No browser is configured"):
        await BrowserFetcher(None, policy=POLICY).fetch(pinned)


async def test_a_browser_that_cannot_be_reached_raises_for_the_ladder_to_absorb() -> None:
    """The rung raises rather than inventing a page; `_climb` keeps the best response the
    ladder already had (see the failing-browser test above)."""
    import socket

    from playwright.async_api import Error as PlaywrightError

    from eulen.knowledge.external.guard import resolve_and_pin

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    pinned = resolve_and_pin(
        "https://example.org/p", resolver=lambda host, port: ("93.184.216.34",)
    )
    policy = FetchPolicy(user_agent=POLICY.user_agent, timeout_seconds=10.0, max_bytes=1024)

    with pytest.raises(PlaywrightError):
        await BrowserFetcher(f"http://127.0.0.1:{port}", policy=policy).fetch(pinned)


def test_the_fetch_policy_carries_honest_identification() -> None:
    """§21.4's first operational constraint, and it has no honest "unset" state: a fetch
    without a `User-Agent` identifies itself as nobody."""
    headers = POLICY.headers

    assert "Eulen" in headers["User-Agent"]
    assert "eulen.ai" in headers["User-Agent"]


def test_every_rung_shares_one_identity() -> None:
    """A `User-Agent` that differed by rung would make Eulen several crawlers to an origin
    reading its own logs."""
    assert (
        POLICY.headers
        == FetchPolicy(user_agent=POLICY.user_agent, timeout_seconds=1.0, max_bytes=1).headers
    )


# ======================================================================================
# 2026-10-10: what a response is before it is read (F3), what each rung promises about the
# network (F5), and what the ladder reports about the rungs it was refused.
# ======================================================================================

PDF_BODY = "%PDF-1.5\n%binary\n1 0 obj\n<< /Filter /FlateDecode >>\nstream\n" + ("x\x01\x9c" * 300)
PDF = {"Content-Type": "application/pdf"}


# ---------------------------------------------------------------- a PDF escalates (F3) ---


def test_a_pdf_escalates_to_the_rung_that_can_read_it() -> None:
    """The cheap rung used to hand a PDF's bytes to the extractor as though they were markup,
    and `readable_text` measured one at over a million characters, so the unrendered-content
    check never fired. The type is what escalates it."""
    assert needs_escalation(response(PDF_BODY, headers=PDF)) is not None
    assert needs_escalation(response(PDF_BODY)) is not None  # mislabelled: judged by its bytes


@pytest.mark.parametrize(
    ("body", "status", "headers"),
    [
        ('{"text": "' + "x" * 600 + '"}', 200, {"Content-Type": "application/json"}),
        ("<urlset></urlset>", 200, {"Content-Type": "application/xml"}),
        ("\x89PNG" + "\x00" * 600, 200, {"Content-Type": "image/png"}),
        (ARTICLE, 500, {}),
        (ARTICLE, 410, {}),
        (ARTICLE, 204, {}),
    ],
    ids=["json", "xml", "image", "500", "410", "204"],
)
def test_a_response_that_is_not_a_page_does_not_escalate(
    body: str, status: int, headers: dict[str, str]
) -> None:
    """Nothing a higher rung does makes a JSON document, an image or an error page readable;
    escalating would spend the expensive rungs re-confirming it."""
    assert needs_escalation(response(body, status=status, headers=headers)) is None


async def test_a_pdf_is_read_by_the_hosted_rung_and_never_by_the_browser() -> None:
    firecrawl = StubFirecrawl(page=ScrapedPage(url="x", html=ARTICLE, credits=3))
    browser = StubBrowser(configured=True)
    walk, _ = ladder(
        answers=[response(PDF_BODY, headers=PDF)], firecrawl=firecrawl, browser=browser
    )
    meter = RecordingMeter()

    result = await walk.fetch("https://example.org/paper.pdf", meter=meter)

    assert result.rung == Rung.FIRECRAWL.value
    assert firecrawl.calls == ["https://example.org/paper.pdf"]
    assert browser.calls == []
    assert meter.used == [(Vendor.FIRECRAWL, 3)]


async def test_a_pdf_the_hosted_rung_could_not_parse_is_not_handed_to_a_browser() -> None:
    """A browser renders markup. Handing it a PDF would bill session minutes to be shown the
    browser's own PDF viewer, so the best response stays rung 1's — which the boundary then
    reports as empty."""
    browser = StubBrowser(configured=True)
    walk, _ = ladder(
        answers=[response(PDF_BODY, headers=PDF)],
        firecrawl=StubFirecrawl(page=None),
        browser=browser,
    )

    result = await walk.fetch("https://example.org/paper.pdf", meter=RecordingMeter())

    assert browser.calls == []
    assert result.rung == Rung.IMPERSONATE.value
    assert result.body == PDF_BODY


async def test_a_pdf_with_no_hosted_rung_is_returned_for_the_boundary_to_refuse() -> None:
    walk, _ = ladder(
        answers=[response(PDF_BODY, headers=PDF)],
        firecrawl=StubFirecrawl(configured=False),
        browser=StubBrowser(configured=True),
    )

    result = await walk.fetch("https://example.org/paper.pdf", meter=RecordingMeter())

    assert result.rung == Rung.IMPERSONATE.value
    assert extract(result) is None


async def test_json_is_not_escalated_by_the_ladder() -> None:
    firecrawl = StubFirecrawl(page=ScrapedPage(url="x", html=ARTICLE))
    walk, _ = ladder(
        answers=[response("{}", headers={"Content-Type": "application/json"})],
        firecrawl=firecrawl,
    )

    await walk.fetch("https://example.org/api", meter=RecordingMeter())

    assert firecrawl.calls == []


# ---------------------------------------------------- what the ladder was refused (F1) ---


async def test_a_hosted_rung_past_eulens_own_ceiling_is_reported_as_refused() -> None:
    """The only way a caller can tell 'the page has nothing' from 'the rung that could have
    read it said no' — which §10.11 and §14.3 both forbid conflating."""
    walk, _ = ladder(
        answers=[response(CHALLENGE)],
        firecrawl=StubFirecrawl(page=ScrapedPage(url="x", html=ARTICLE)),
        pacer=StubPacer(allowed=False),
    )

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.unavailable == (Rung.FIRECRAWL.value,)


async def test_a_hosted_rung_the_meter_refused_is_reported_as_refused() -> None:
    walk, _ = ladder(
        answers=[response(CHALLENGE)],
        firecrawl=StubFirecrawl(page=ScrapedPage(url="x", html=ARTICLE)),
    )

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter(approves=False))

    assert result.unavailable == (Rung.FIRECRAWL.value,)


async def test_a_browser_the_meter_refused_is_reported_as_refused() -> None:
    walk, _ = ladder(
        answers=[response(SHELL)],
        firecrawl=StubFirecrawl(configured=False),
        browser=StubBrowser(configured=True),
    )

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter(approves=False))

    assert result.unavailable == (Rung.BROWSER.value,)


async def test_a_rung_the_deployment_does_not_have_is_not_a_refusal() -> None:
    """A permanent fact about the deployment, not a transient 'no' — reporting it would turn
    every page a deployment without a hosted fetch cannot read into 'did not look'."""
    walk, _ = ladder(
        answers=[response(CHALLENGE)],
        firecrawl=StubFirecrawl(configured=False),
        browser=StubBrowser(configured=False),
    )

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.unavailable == ()


async def test_a_fetch_nothing_refused_reports_nothing() -> None:
    walk, _ = ladder(answers=[response(ARTICLE)])

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.unavailable == ()


# ------------------------------------------------ rung 2: where the vendor landed (F5) ---


async def test_a_scrape_that_landed_on_an_internal_address_is_discarded_but_still_charged() -> None:
    """The vendor follows redirects on its own network, where Eulen's private addresses do not
    exist — but a page that *landed* on one is not a page to ground an answer on. It was
    billed, and nothing it returned is used."""
    firecrawl = StubFirecrawl(
        page=ScrapedPage(
            url="https://example.org/p",
            html=ARTICLE,
            credits=2,
            landed_url="http://169.254.169.254/latest/meta-data/",
        )
    )
    meter = RecordingMeter()
    walk, _ = ladder(answers=[response(CHALLENGE)], firecrawl=firecrawl)

    result = await walk.fetch("https://example.org/p", meter=meter)

    assert result.rung == Rung.IMPERSONATE.value
    assert meter.used == [(Vendor.FIRECRAWL, 2)]


async def test_a_scrape_that_landed_somewhere_public_is_used() -> None:
    firecrawl = StubFirecrawl(
        page=ScrapedPage(
            url="https://example.org/p", html=ARTICLE, landed_url="https://www.example.org/p"
        )
    )
    walk, _ = ladder(answers=[response(CHALLENGE)], firecrawl=firecrawl)

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.rung == Rung.FIRECRAWL.value


# ------------------------------------------------------ rung 3: every request guarded ---


def public_resolver(host: str, port: int) -> tuple[str, ...]:
    """Every name is public except one that is not, as a split-horizon resolver would have it."""
    return ("10.0.0.5",) if host == "internal.example" else ("93.184.216.34",)


@dataclass
class FakeRequest:
    url: str
    resource_type: str = "document"


@dataclass
class FakeRoute:
    request: FakeRequest
    verdict: str = ""

    async def abort(self, code: str = "failed") -> None:
        self.verdict = f"abort:{code}"

    async def continue_(self) -> None:
        self.verdict = "continue"


async def test_the_browser_guard_lets_a_public_origin_through() -> None:
    guard = BrowserRequestGuard(resolver=public_resolver)
    route = FakeRoute(FakeRequest("https://cdn.example.org/app.js", "script"))

    await guard.route(route)

    assert route.verdict == "continue"
    assert guard.refused == []


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://internal.example/admin",
        "http://localhost:6379/",
        "http://redis.railway.internal:6379/",
        "http://[::1]/",
        "ftp://example.org/file",
    ],
)
async def test_the_browser_guard_aborts_a_request_to_an_address_eulen_will_not_reach(
    url: str,
) -> None:
    """**What the guard on the first URL cannot see:** a redirect hop, a script's `fetch`, an
    image tag. On a self-run Chromium inside Eulen's network each of these is a request from
    inside it."""
    guard = BrowserRequestGuard(resolver=public_resolver)
    route = FakeRoute(FakeRequest(url, "fetch"))

    await guard.route(route)

    assert route.verdict == "abort:blockedbyclient"
    assert guard.refused == [url]


async def test_the_browser_guard_refuses_a_url_it_cannot_parse() -> None:
    """A malformed bracketed URL from the page — an injected `fetch`, a redirect hop — is a
    refusal like any other address the session will not reach, not an exception: `permits`
    runs inside a Playwright route callback, where raising would fail the whole session
    instead of aborting the one request."""
    guard = BrowserRequestGuard(resolver=public_resolver)
    route = FakeRoute(FakeRequest("http://[::1", "fetch"))

    await guard.route(route)

    assert route.verdict == "abort:blockedbyclient"
    assert guard.refused == ["http://[::1"]


@pytest.mark.parametrize("kind", ["image", "media", "font", "websocket", "eventsource"])
async def test_the_browser_never_loads_what_a_rendered_dom_does_not_need(kind: str) -> None:
    """Pictures, audio and fonts add nothing to the DOM, bill session minutes, and are the
    channels an injected page would use to talk to something other than its own origin."""
    guard = BrowserRequestGuard(resolver=public_resolver)
    route = FakeRoute(FakeRequest("https://cdn.example.org/x", kind))

    await guard.route(route)

    assert route.verdict == "abort:blockedbyclient"


@pytest.mark.parametrize(
    "url", ["data:text/html,hi", "blob:https://example.org/abc", "about:blank"]
)
async def test_hostless_schemes_name_nowhere_and_are_allowed(url: str) -> None:
    guard = BrowserRequestGuard(resolver=public_resolver)
    route = FakeRoute(FakeRequest(url, "document"))

    await guard.route(route)

    assert route.verdict == "continue"


async def test_the_guard_resolves_an_origin_once_per_session() -> None:
    calls: list[str] = []

    def counting(host: str, port: int) -> tuple[str, ...]:
        calls.append(host)
        return ("93.184.216.34",)

    guard = BrowserRequestGuard(resolver=counting)
    for path in ("a.js", "b.css", "c.json"):
        await guard.permits(f"https://cdn.example.org/{path}")

    assert calls == ["cdn.example.org"]


async def test_a_websocket_is_closed_not_opened() -> None:
    closed: list[tuple[int, str]] = []

    class Socket:
        async def close(self, *, code: int, reason: str) -> None:
            closed.append((code, reason))

    await BrowserRequestGuard.refuse_websocket(Socket())

    assert closed == [(1008, "blocked")]


# --- the rung wires the guard in, against a stand-in for Playwright's own objects ---


@dataclass
class FakeResponse:
    status: int = 200
    headers: dict[str, str] = field(default_factory=lambda: {"content-type": "text/html"})


@dataclass
class FakePage:
    visited: list[str] = field(default_factory=list)
    hops: list[str] = field(default_factory=list)
    """Redirect hops the browser follows on its own, unseen by any route handler."""
    listeners: list[Callable[[object], None]] = field(default_factory=list)

    async def goto(self, url: str, *, timeout: float, wait_until: str) -> FakeResponse:
        self.visited.append(url)
        previous: object = FakeHop(url)
        for hop in self.hops:
            current = FakeHop(hop, redirected_from=previous)
            for listener in self.listeners:
                listener(current)
            previous = current
        return FakeResponse()

    async def content(self) -> str:
        return ARTICLE


@dataclass
class FakeContext:
    kwargs: dict[str, object]
    routes: list[tuple[str, object]] = field(default_factory=list)
    sockets: list[tuple[str, object]] = field(default_factory=list)
    page: FakePage = field(default_factory=FakePage)
    closed: bool = False
    events: list[str] = field(default_factory=list)

    async def route(self, pattern: str, handler: object) -> None:
        self.routes.append((pattern, handler))

    async def route_web_socket(self, pattern: str, handler: object) -> None:
        self.sockets.append((pattern, handler))

    def on(self, event: str, handler: Callable[[object], None]) -> None:
        self.events.append(event)
        self.page.listeners.append(handler)

    async def new_page(self) -> FakePage:
        return self.page

    async def close(self) -> None:
        self.closed = True


@dataclass
class FakeBrowser:
    contexts: list[FakeContext] = field(default_factory=list)

    async def new_context(self, **kwargs: object) -> FakeContext:
        self.contexts.append(FakeContext(kwargs))
        return self.contexts[-1]

    async def close(self) -> None:
        return None


async def test_the_browser_session_guards_every_request_and_refuses_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wiring, not the policy: a context is created with downloads and service workers
    refused, every request goes through the guard, and WebSockets are closed."""
    browser = FakeBrowser()

    class Chromium:
        async def connect_over_cdp(self, url: str, *, timeout: float) -> FakeBrowser:
            return browser

    class Driver:
        chromium = Chromium()

    @asynccontextmanager
    async def fake_playwright() -> AsyncIterator[Driver]:
        yield Driver()

    monkeypatch.setattr("playwright.async_api.async_playwright", fake_playwright)
    fetcher = BrowserFetcher("wss://connect.example/v1", policy=POLICY, resolver=public_resolver)
    pinned = PinnedUrl(
        url="https://example.org/p",
        host="example.org",
        addresses=("93.184.216.34",),
        port=443,
        scheme="https",
    )

    result, minutes = await fetcher.fetch(pinned)

    [context] = browser.contexts
    assert context.kwargs["accept_downloads"] is False
    assert context.kwargs["service_workers"] == "block"
    assert [pattern for pattern, _ in context.routes] == ["**/*"]
    assert [pattern for pattern, _ in context.sockets] == ["**/*"]
    assert context.events == ["request"], "every redirect hop is observed"
    assert context.page.visited == ["https://example.org/p"]
    assert context.closed
    assert result.rung == Rung.BROWSER.value
    assert minutes >= 1


# ------------------------------------------- the third signal is the outcome (§32.82) ---

# A feed of linked rows: the precision pass finds no article in it and the recall pass reads it,
# which is how a link aggregator and two Arabic news sites came back empty from the cheap rung.
LINK_LIST = (
    "<html><body><div id='feed'>"
    + "".join(
        f"<div class='row'><a class='t' href='/i{i}'>Photosynthesis converts light energy into "
        f"chemical energy in chloroplasts and algae and plants, number {i}</a>"
        f"<span class='meta'>{i} min</span></div>"
        for i in range(12)
    )
    + "</div></body></html>"
)

# A short real page: about 260 characters of prose. The crude count that used to decide this
# signal (400 characters of readable text) escalated it to a paid rung to learn it was short.
SHORT_PAGE = (
    "<html><body><article><p>"
    "Photosynthesis converts light energy into chemical energy in the chloroplasts of "
    "plants and algae, and it is the process that supports most of the life on earth, "
    "which is why every introductory biology course begins with it."
    "</p></article></body></html>"
)


async def test_a_page_the_pipeline_makes_no_document_of_escalates() -> None:
    """The outcome, not a proxy for it: a `200` whose article is in JavaScript is a page the
    extractor finds nothing in, after both passes."""
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=ARTICLE))
    walk, _ = ladder(answers=[response("<html><body><p>Hi</p></body></html>")], firecrawl=firecrawl)

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.rung == Rung.FIRECRAWL.value
    assert firecrawl.calls == ["https://example.org/p"]


async def test_a_page_only_the_recall_pass_reads_does_not_escalate() -> None:
    """The free second look is what makes the paid one unnecessary: this page used to come
    back empty and, with a hosted rung configured, was sent to it."""
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=ARTICLE))
    walk, _ = ladder(answers=[response(LINK_LIST)], firecrawl=firecrawl)

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.rung == Rung.IMPERSONATE.value
    assert firecrawl.calls == []
    document = extract(result)
    assert document is not None
    assert "Photosynthesis converts light energy" in document.text


async def test_a_short_real_page_is_accepted_not_sent_to_a_paid_rung() -> None:
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=ARTICLE))
    walk, _ = ladder(answers=[response(SHORT_PAGE)], firecrawl=firecrawl)

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.rung == Rung.IMPERSONATE.value
    assert firecrawl.calls == []


async def test_a_judged_response_is_not_extracted_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ladder had to extract to decide; the caller must not pay for it again."""
    walk, _ = ladder(answers=[response(ARTICLE)])
    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())
    assert result.judgement is not None

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("extracted a second time")

    monkeypatch.setattr("eulen.knowledge.external.boundary._run", fail)

    assert extract(result) is not None


@pytest.mark.parametrize(
    ("status", "headers", "body"),
    [
        (404, {}, "<html><body><p>Not found</p></body></html>"),
        (200, {"Content-Type": "application/json"}, '{"a": 1}'),
    ],
    ids=["gone", "not-markup"],
)
async def test_a_response_that_is_not_a_page_is_not_judged_or_escalated(
    status: int, headers: dict[str, str], body: str
) -> None:
    """No rung makes a `404` or a JSON document a page; escalating would spend credits to
    re-confirm it."""
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=ARTICLE))
    walk, _ = ladder(answers=[response(body, status=status, headers=headers)], firecrawl=firecrawl)

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.rung == Rung.IMPERSONATE.value
    assert firecrawl.calls == []


# ------------------------------------------------ a PDF the process reads itself (§32.82) ---

PDF_HEADERS = {"Content-Type": "application/pdf"}


def pdf_response(data: bytes) -> RawResponse:
    return RawResponse(
        url="https://example.org/p",
        status=200,
        headers=PDF_HEADERS,
        body=data[:1024].decode("latin-1"),
        rung="impersonate",
        payload=data,
    )


async def test_a_text_pdf_is_read_locally_and_costs_nothing() -> None:
    """Four pages was all the paid parser read; the whole text layer, to the character bound,
    takes milliseconds and no credit."""
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=ARTICLE))
    browser = StubBrowser(configured=True)
    walk, _ = ladder(
        answers=[
            pdf_response(make_pdf([prose_page(), prose_page()], title="Photosynthesis notes"))
        ],
        firecrawl=firecrawl,
        browser=browser,
    )
    meter = RecordingMeter()

    result = await walk.fetch("https://example.org/p", meter=meter)

    assert result.rung == Rung.IMPERSONATE.value
    assert result.payload == b""
    assert firecrawl.calls == [] and browser.calls == [] and meter.asked == []
    document = extract(result)
    assert document is not None
    assert document.title == "Photosynthesis notes"
    assert "chloroplasts of plants" in document.text


async def test_a_pdf_that_is_mostly_scan_climbs_to_the_parser_that_can_ocr_it() -> None:
    firecrawl = StubFirecrawl(page=ScrapedPage(url="https://example.org/p", html=ARTICLE))
    walk, _ = ladder(
        answers=[pdf_response(make_pdf([prose_page(), [], [], []]))], firecrawl=firecrawl
    )

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert result.rung == Rung.FIRECRAWL.value
    assert firecrawl.calls == ["https://example.org/p"]


@pytest.mark.parametrize("firecrawl", [StubFirecrawl(configured=False), StubFirecrawl(page=None)])
async def test_a_mostly_scanned_pdf_keeps_what_was_read_when_no_better_rung_answers(
    firecrawl: StubFirecrawl,
) -> None:
    """Ambiguity biases toward keeping content: a refused or failed OCR rung must not turn
    the one readable page into nothing."""
    walk, _ = ladder(
        answers=[pdf_response(make_pdf([prose_page(), [], [], []]))], firecrawl=firecrawl
    )

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    document = extract(result)
    assert document is not None
    assert "chloroplasts of plants" in document.text


async def test_a_pdf_that_cannot_be_opened_climbs_and_never_reaches_the_browser() -> None:
    firecrawl = StubFirecrawl(page=None)
    browser = StubBrowser(configured=True)
    walk, _ = ladder(
        answers=[pdf_response(b"%PDF-1.4 truncated")], firecrawl=firecrawl, browser=browser
    )

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert firecrawl.calls == ["https://example.org/p"]
    assert browser.calls == []
    assert extract(result) is None


@dataclass
class FakeHop:
    """A request the browser made, as Playwright's `request` event presents it."""

    url: str
    redirected_from: object | None = None


async def test_a_redirect_hop_to_an_internal_address_discards_the_page() -> None:
    """Playwright calls a route handler "only for the first url if the response is a
    redirect", so a public page's `302` to the metadata service is followed by the browser
    unasked. The hop is caught once the page has loaded, and nothing it returned is kept."""
    guard = BrowserRequestGuard(resolver=public_resolver)
    first = FakeHop("https://example.org/article")
    guard.observe(first)
    guard.observe(FakeHop("http://169.254.169.254/latest/meta-data/", redirected_from=first))

    with pytest.raises(RedirectRefusedError):
        await guard.vet_redirects()
    assert guard.redirects == ["http://169.254.169.254/latest/meta-data/"]


async def test_a_redirect_through_a_name_that_resolves_inside_is_refused_too() -> None:
    guard = BrowserRequestGuard(resolver=public_resolver)
    guard.observe(FakeHop("http://internal.example/admin", redirected_from=object()))

    with pytest.raises(RedirectRefusedError):
        await guard.vet_redirects()


async def test_a_redirect_between_public_pages_is_kept() -> None:
    guard = BrowserRequestGuard(resolver=public_resolver)
    guard.observe(FakeHop("https://example.org/old"))
    guard.observe(FakeHop("https://www.example.org/new", redirected_from=object()))

    await guard.vet_redirects()

    assert guard.refused == []


async def test_a_session_whose_page_redirected_inside_is_refused_and_billed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the real `fetch`: a public page that redirects to the metadata service fails the
    session (still billed), so the ladder keeps what the cheaper rungs found."""
    browser = FakeBrowser()

    class Chromium:
        async def connect_over_cdp(self, url: str, *, timeout: float) -> FakeBrowser:
            return browser

    class Driver:
        chromium = Chromium()

    @asynccontextmanager
    async def fake_playwright() -> AsyncIterator[Driver]:
        yield Driver()

    original = browser.new_context

    async def redirecting(**kwargs: object) -> FakeContext:
        context = await original(**kwargs)
        context.page.hops = ["http://169.254.169.254/latest/meta-data/"]
        return context

    monkeypatch.setattr(browser, "new_context", redirecting)
    monkeypatch.setattr("playwright.async_api.async_playwright", fake_playwright)
    fetcher = BrowserFetcher("wss://connect.example/v1", policy=POLICY, resolver=public_resolver)
    pinned = PinnedUrl(
        url="https://example.org/p",
        host="example.org",
        addresses=("93.184.216.34",),
        port=443,
        scheme="https",
    )

    with pytest.raises(BrowserSessionError) as failed:
        await fetcher.fetch(pinned)

    assert isinstance(failed.value.__cause__, RedirectRefusedError)
    assert failed.value.billed_minutes >= 1


# ---------------------------------------------------- the decoded body is bounded (F1) ---


def _gzip_bomb(decoded_bytes: int) -> bytes:
    """A gzip body whose decoded size is `decoded_bytes` and whose wire size is small."""
    return zlib.compress(b"A" * decoded_bytes, 9)


@dataclass
class _BombServer:
    """A loopback server that serves one gzip bomb. Stands in for an origin that lies by
    compression: nothing about the response says how large it becomes when decoded."""

    body: bytes
    server: HTTPServer


@contextmanager
def _served(handler: type[BaseHTTPRequestHandler]) -> Iterator[HTTPServer]:
    server = HTTPServer(("127.0.0.1", 0), handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def bomb_server() -> Iterator[_BombServer]:
    body = _gzip_bomb(40_000_000)

    class Bomb(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            for start in range(0, len(body), 256 * 1024):
                try:
                    self.wfile.write(body[start : start + 256 * 1024])
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    return

        def log_message(self, *args: object) -> None:
            return

    with _served(Bomb) as server:
        yield _BombServer(body=body, server=server)


def _loopback(server: HTTPServer) -> PinnedUrl:
    """The loopback address as an already-validated pin: the guard refuses loopback by
    design, and this is about the transfer, not the admission."""
    return PinnedUrl(
        url=f"http://127.0.0.1:{server.server_port}/",
        host="127.0.0.1",
        addresses=("127.0.0.1",),
        port=server.server_port,
        scheme="http",
    )


async def test_a_compression_bomb_is_bounded_at_the_transfer_not_by_the_read_loop(
    bomb_server: _BombServer,
) -> None:
    """**Measured defect.** A 1.9 MB gzip body decoded to 2 GB while `max_bytes` was 5 MB:
    the loop stopped *keeping* at the cap, but `curl-cffi` fed a queue with no bound, so the
    transfer ran to its end and the process grew by 1.9 GB. `MAXFILESIZE_LARGE` is libcurl's
    own ceiling on the decoded stream, so the transfer is aborted at it; the bytes read before
    the abort are exactly the bytes the loop's cap keeps, and the returned body is the one
    the cap promises either way.

    Peak allocation is the oracle, because it is the property the bug was about: measured
    through this test, a 40 MB-decoding bomb costs 2.0 MB with the ceiling and 41.4 MB
    without it. The bound is well above both the read-ahead and well below the bomb, so it
    cannot pass by the queue happening to be empty.
    """
    policy = FetchPolicy(
        user_agent="Eulen/1.0 (+https://eulen.ai)",
        timeout_seconds=10.0,
        max_bytes=400_000,
        pdf_max_bytes=600_000,
    )
    fetcher = ImpersonatingFetcher(policy, resolver=lambda host, port: ("127.0.0.1",))

    tracemalloc.start()
    try:
        response = await fetcher.fetch(_loopback(bomb_server.server))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert response.status == 200
    assert 0 < len(response.body) <= policy.pdf_max_bytes
    assert set(response.body) == {"A"}, "the decoded body, not the compressed bytes"
    assert peak < 10_000_000, (
        f"{peak / 1e6:.1f} MB was allocated for a {len(bomb_server.body):,}-byte bomb: "
        "the transfer is not bounded on the decoded stream"
    )


async def test_a_transfer_stopped_at_its_ceiling_keeps_what_it_read(
    bomb_server: _BombServer,
) -> None:
    """A cap that discarded the partial body would waste the bytes already paid for and
    report a page as empty. The body a `FILESIZE_EXCEEDED` abort leaves is the body the
    loop's own cap produces, and neither is an exception the ladder climbs on."""
    policy = FetchPolicy(
        user_agent="Eulen/1.0 (+https://eulen.ai)",
        timeout_seconds=10.0,
        max_bytes=400_000,
        # The transfer's own ceiling is the PDF cap, so a page is stopped by the read loop;
        # this value is what proves the ceiling itself is wired to the policy.
        pdf_max_bytes=600_000,
    )
    fetcher = ImpersonatingFetcher(policy, resolver=lambda host, port: ("127.0.0.1",))

    response = await fetcher.fetch(_loopback(bomb_server.server))

    assert response.body
    assert len(response.body) <= policy.pdf_max_bytes
    assert response.rung == Rung.IMPERSONATE.value


@pytest.mark.parametrize(
    ("status", "media", "kind"),
    [
        (200, "video/mp4", Disposition.UNSUPPORTED),
        (200, "application/pdf", Disposition.PDF),
        (404, "text/html", Disposition.GONE),
        (401, "text/html", Disposition.FAILED),
        (200, "text/plain", Disposition.READABLE),
    ],
)
async def test_a_file_too_large_to_transfer_is_what_its_origin_said_it_is(
    status: int, media: str, kind: Disposition
) -> None:
    """Refused on its declared length, before any of it is read. A wall is still a wall, a film
    is still no page, and a text is refused for its size rather than read as an empty page."""

    class Oversized(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(POLICY.pdf_max_bytes * 2))
            self.end_headers()

        def log_message(self, *args: object) -> None:
            return

    with _served(Oversized) as server:
        response = await ImpersonatingFetcher(POLICY).fetch(_loopback(server))

    assert (response.status, disposition(response)) == (status, kind)
    if kind is Disposition.READABLE:
        with pytest.raises(UnreadablePageError):
            extract(response)


async def test_the_transfer_carries_the_decoded_body_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The option is the fix; a refactor that dropped it would leave the queue unbounded
    again, and only a test that reads the session's own options would notice."""
    from curl_cffi import AsyncSession, CurlOpt

    policy = FetchPolicy(
        user_agent="Eulen/1.0 (+https://eulen.ai)",
        timeout_seconds=1.0,
        max_bytes=400_000,
        pdf_max_bytes=600_000,
    )
    captured: dict[str, object] = {}

    class Exploding(AsyncSession):
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)
            raise RuntimeError("stop here: the options are what is under test")

    monkeypatch.setattr("eulen.knowledge.external.fetch.AsyncSession", Exploding)
    fetcher = ImpersonatingFetcher(policy, resolver=lambda host, port: ("127.0.0.1",))
    pinned = PinnedUrl(
        url="https://example.org/p",
        host="example.org",
        addresses=("93.184.216.34",),
        port=443,
        scheme="https",
    )

    with pytest.raises(RuntimeError, match="stop here"):
        await fetcher.fetch(pinned)

    options = captured["curl_options"]
    assert isinstance(options, dict)
    assert options[CurlOpt.MAXFILESIZE_LARGE] == (policy.pdf_max_bytes + TRANSFER_CEILING_HEADROOM)
