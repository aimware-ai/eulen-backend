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

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta

import pytest

from eulen.analytics.vendors import Vendor
from eulen.knowledge.external.boundary import RawResponse
from eulen.knowledge.external.fetch import (
    AuthenticationWallError,
    BrowserFetcher,
    BrowserSessionError,
    FetchError,
    FetchLadder,
    FetchPolicy,
    NoBilledRungs,
    Rung,
    ThrottledError,
    needs_escalation,
)
from eulen.knowledge.external.firecrawl import ScrapedPage
from eulen.knowledge.external.guard import PinnedUrl, SSRFRejectedError
from eulen.knowledge.external.pacing import PacingDecision, PacingRefusal
from eulen.knowledge.external.throttle import ThrottleDecision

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
    [(ARTICLE, 403), (ARTICLE, 429), (ARTICLE, 503), (CHALLENGE, 200), (SHELL, 200), ("", 200)],
    ids=["403", "429", "503", "challenge", "client-rendered-shell", "empty"],
)
def test_a_defined_failure_signal_escalates(body: str, status: int) -> None:
    """Each of §32.43's escalation signals, and each is a thing the rung above can fix.

    A refusal or an overload means the origin declined *this transport*; a challenge means
    there is no content here to accept; an unrendered page means the article is in JavaScript
    this rung does not run.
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

    fails: bool = False

    async def scrape(self, url: str, *, track_changes: bool = False) -> ScrapedPage | None:
        self.calls.append(url)
        if self.fails:
            raise ConnectionError("the hosted API went away")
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

    async def approve(self, vendor: Vendor, bound: int) -> bool:
        self.asked.append((vendor, bound))
        return self.approves

    def record(self, vendor: Vendor, units: int) -> None:
        self.used.append((vendor, units))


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
        )


@dataclass
class StubPacer:
    """The vendor-ceiling gate, admitting or refusing and recording what the ladder asked of it."""

    allowed: bool = True
    reserved: list[dict[str, object]] = field(default_factory=list)
    refunded: list[tuple[str, int]] = field(default_factory=list)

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
        yield PacingDecision(
            allowed=self.allowed, refusal=None if self.allowed else PacingRefusal.CONCURRENCY
        )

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


async def test_a_scrape_that_raised_keeps_its_hold() -> None:
    """A call the client abandoned may still have been billed, so its credits stay counted."""
    firecrawl = StubFirecrawl(fails=True)
    pacer = StubPacer()
    walk, _ = ladder(answers=[response(CHALLENGE)], firecrawl=firecrawl, pacer=pacer)

    await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert len(pacer.reserved) == 1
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
    [StubFirecrawl(fails=True), StubFirecrawl(page=None)],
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

    result = await walk.fetch("https://example.org/p", meter=RecordingMeter())

    assert browser.calls == ["https://example.org/p"]
    assert result.rung == Rung.FIRECRAWL.value
    assert result.body == SHELL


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
    import asyncio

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
