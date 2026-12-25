"""§32.43's fetch escalation ladder: `curl-cffi` → Firecrawl hosted → hosted browser
(§10.9, §21.4, §32.43, §32.61).

**Cost per document differs by roughly two orders of magnitude across the rungs, which is
why the ladder is explicit rather than implicit** (§10.9). Each rung is tried only when the
one beneath it produced a defined failure signal, so the common case pays the cheapest price
and the hard case still gets an answer:

1. **`impersonate`** — `curl-cffi`, TLS-fingerprint impersonation, no browser.
   Milliseconds, negligible memory. Decodes a body as a browser does, reads a PDF's text
   layer itself (`pdf.py`), and escalates on `403`/`429`/`503`, on a challenge, on a PDF that is
   mostly scan, or on a page the pipeline made no document of after both extraction passes.
2. **`firecrawl`** — the hosted API: JS rendering, anti-bot handling and proxy rotation
   behind one call (§32.42), and the only rung that can OCR a scanned PDF. Reached on any escalation
   signal rung 1 raised.
3. **`browser`** — `playwright` as a **client**, driving a hosted Chromium over CDP. A second
   renderer, reached when rung 2 produced nothing acceptable (or is unavailable, or its
   ceiling is spent): it loads the URL and returns the rendered DOM. It does **not** click,
   fill or paginate — nothing here drives a page, and the earlier description of this rung as
   "for interaction" described a capability the code never had. It is **dormant in every
   deployment** until `BROWSER_CDP_URL` is set and `hosted_browser` is priced.

**Rung 3 launches no local browser.** `playwright` connects over CDP to a browser somebody
else runs (`BROWSER_CDP_URL`), so no browser binary and no OS-level dependency enters
Eulen's image. That is what lets §32.43's third rung exist at all without opening the
dependency, licence and runtime-provisioning gaps a bundled Chromium would open in §27, §28
and §30.

**What each rung can and cannot promise about the network** (rewritten 2026-10-10; the
earlier text said only that validation, not pinning, was the guard's job at rungs 2 and 3,
and stopped there). Rung 1 connects from inside Eulen's network, so it is pinned: the
validated addresses are the only ones libcurl may use, redirects are followed here rather than
by the transport, and the session is told to use no proxy whatever the environment says
(libcurl reads `HTTP_PROXY`/`ALL_PROXY` itself; an empty `CURLOPT_PROXY` is what stops it) —
a proxy resolves the name itself, which would make the pin decorative. Rung 2 connects from
the vendor's network, where Eulen's private addresses do not exist; what it owes Eulen is that
the URL it is asked for is public and that the page it *landed on* is too, which is checked.
Rung 3 connects from wherever the browser runs, and that may be somewhere Eulen's private
addresses *do* exist (the setting allows "a self-run Chromium in another container"), so
every request the browser starts — the navigation and each subresource — is validated by the
same guard before it is sent, and WebSockets, downloads, service workers and media are
refused. **A redirect hop is checked after it happens, not before**: Playwright calls a route
handler "only for the first url if the response is a redirect" (its `page.route`
documentation), so the browser follows a `302` on its own. Every hop is therefore recorded
and judged once the page has loaded, and a page any of whose hops reached an address Eulen
will not reach is discarded whole (`BrowserRequestGuard.vet_redirects`) — what came back from
an internal address is never read. The request itself has already been made by then, and a
browser resolves names itself, so rung 3 cannot be *pinned* either: a browser on a network
that can reach Eulen's internals still needs the network control §21.4 names (an egress
policy), and `OPERATIONS.md` says so.

**No LLM-driven browsing, at any rung** (§32.43, §27). `browser-use`-style per-step
navigation is rejected for MVP as the most expensive possible way to read a known URL: every
page becomes a vision or DOM-serialisation prompt plus a reasoning step plus an action, for
a task three deterministic rungs already solve. Its real use case — interactive sites
requiring multi-step form-filling — is not Eulen's.

**Two things the ladder never does, and they are the same rule from §21.4 seen twice.**
Authentication and paywall boundaries are never bypassed, and a challenge is never solved.
A `401`, `402` or `407` is *terminal*: the ladder stops, the caller records the block, and
retrieval falls through the hierarchy (§10.1.1). Escalation exists for pages that need
**rendering or interaction**, never for pages that need a credential Eulen does not have or
a CAPTCHA somebody put there on purpose. A ladder that climbed harder at a locked door would
be detection evasion wearing a retrieval architecture.

**Every hop is re-validated, and that is what makes the SSRF guard hold.** A guard applied
only to the URL the router chose is defeated by a `302` to `http://169.254.169.254/`, so
rung 1 follows redirects itself, calling `resolve_and_pin` and the throttle again for each
hop. Rungs 2 and 3 fetch from somebody else's network, where Eulen's private addresses are
not reachable, so the guard's job there is validation rather than pinning — stated because
the asymmetry is real and would otherwise look like an omission.

**Nothing here returns text.** Every rung produces a `boundary.RawResponse`, which carries no
route to prose. §32.60's single choke point is `boundary.extract`, and the type system is
what keeps it single.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, Final, Protocol
from urllib.parse import urlsplit

from curl_cffi import CurlOpt
from curl_cffi.const import CurlECode
from curl_cffi.requests import AsyncSession, Response
from curl_cffi.requests.exceptions import RequestException

from eulen.accounts.pricing.bounds import billed_minutes
from eulen.accounts.pricing.vendors import Vendor
from eulen.knowledge.external import antibot, throttle
from eulen.knowledge.external.boundary import (
    PDF_CONTENT_TYPES,
    PDF_MAGIC,
    Disposition,
    Judgement,
    ParsedText,
    RawResponse,
    assess,
    disposition,
    header_value,
    media_type,
)
from eulen.knowledge.external.decode import decode_body
from eulen.knowledge.external.firecrawl import NAME as FIRECRAWL
from eulen.knowledge.external.firecrawl import FirecrawlClient
from eulen.knowledge.external.guard import (
    PinnedUrl,
    Resolver,
    SSRFRejectedError,
    admissible_url,
    resolve_and_pin_async,
    system_resolver,
)
from eulen.knowledge.external.pacing import ProviderPacer
from eulen.knowledge.external.pdf import read_text_layer
from eulen.knowledge.external.providers import ProviderError
from eulen.knowledge.external.reader import MarkupReader, ReaderUnavailableError, ReadRefusedError
from eulen.knowledge.external.throttle import HostThrottle

logger = logging.getLogger(__name__)

IMPERSONATION_PROFILE: Final = "chrome"
"""The browser `curl-cffi` presents a TLS and HTTP/2 fingerprint for.

Not disguise for its own sake — a default Python TLS fingerprint is refused outright by a
large share of the academic and university hosts §10.7's stack has to reach, so without it
rung 1 would escalate to a paid rung on ordinary pages and the ladder's whole cost argument
would collapse. `identifying_headers` sends an honest `User-Agent` naming Eulen with a
contact URL over the top of it (§21.4), so the fingerprint says "a browser" while the
request says exactly who is asking.

A family name rather than a pinned version, so the library tracks the current fingerprint
without a release here.
"""

MAX_REDIRECTS: Final = 5
"""How many hops one fetch may follow.

Bounded because a redirect chain is attacker-controlled once the router has chosen a URL:
each hop costs a resolution, a validation and a request, and an unbounded chain is a cheap
way to spend a turn's whole descent budget on one URL. Five covers every legitimate
canonicalisation, `http`→`https` upgrade and country-redirect this stack meets.
"""

TRANSFER_CEILING_HEADROOM: Final = 1_000_000
"""How far past the body cap the transfer's own decoded-byte ceiling sits.

The ceiling exists to stop a decompression bomb, and it is *checked before the body is read*,
so sizing it at the cap itself would abort a body that merely reached the cap rather than
keeping it — the loop's own break is what is supposed to happen there, and on a gzip body it
cannot happen first because the transfer is aborted before a chunk arrives. The headroom is
what lets a legitimate body at the cap complete; a body that runs a megabyte past it is a
bomb or a page far larger than any cap, and loses only the bytes it would have discarded.
"""


class LadderMeter(Protocol):
    """How one fetch pays for the billed rungs it reaches (§18.5, §18.6).

    The ladder asks before each billed rung and reports what the rung consumed after it,
    in the vendor's own unit. Asking first is what keeps a search's hold equal to one
    discovery call rather than every read it might need: each billed read is held just
    before it is made, and a read the student's window cannot hold is never made — the
    ladder stops beneath it, which is the degradation §10.11 already has for an absent rung.
    """

    async def approve(self, vendor: Vendor, bound: int) -> bool:
        """Whether a call to `vendor` that can consume up to `bound` units may be made."""
        ...

    def record(self, vendor: Vendor, units: int, *, estimated: bool = False) -> None:
        """`units` of `vendor` were consumed — billed, whatever the call returned."""
        ...


class NoBilledRungs:
    """A `LadderMeter` for a caller that must never reach a billed rung — an evaluation
    harness measuring the free ladder. Every billed rung is refused before it is reached,
    so nothing is ever consumed and nothing needs recording."""

    async def approve(self, vendor: Vendor, bound: int) -> bool:
        return False

    def record(self, vendor: Vendor, units: int, *, estimated: bool = False) -> None:
        raise AssertionError("A refused rung consumed nothing, so nothing is recorded.")


class BrowserSessionError(RuntimeError):
    """A hosted-browser session failed after it was opened — and was billed regardless."""

    def __init__(self, billed_minutes: int) -> None:
        self.billed_minutes = billed_minutes
        super().__init__("The hosted browser session failed after it was opened.")


class Rung(StrEnum):
    """§32.43's three rungs, named rather than numbered.

    Recorded on every `RawResponse` so §25.3 can see which rung answered. A run of turns
    escalating to `firecrawl` on hosts that used to answer at `impersonate` is a fingerprint
    that has aged, which is a cost regression with no other symptom.
    """

    IMPERSONATE = "impersonate"
    FIRECRAWL = "firecrawl"
    BROWSER = "browser"


@dataclass(frozen=True, slots=True)
class FetchPolicy:
    """What every rung shares: identification, bounds, and the impersonation profile.

    One object rather than parameters threaded through three fetchers, because §21.4's
    constraints are properties of *Eulen's fetching* rather than of any one transport — and
    a `User-Agent` that differed by rung would make Eulen three crawlers to an origin
    reading its own logs.
    """

    user_agent: str
    timeout_seconds: float
    max_bytes: int
    impersonate: str = IMPERSONATION_PROFILE
    max_redirects: int = MAX_REDIRECTS
    pdf_max_bytes: int = 25_000_000
    """The byte cap for a PDF, which is higher than `max_bytes` because a PDF cannot be read
    truncated: its cross-reference table is at the end, and PDFium refuses a file cut anywhere
    (measured at 5, 3 and 1 megabytes of a 6.7-megabyte paper). A cap that is right for a page
    would send every PDF over five megabytes to the paid parser."""

    @property
    def headers(self) -> dict[str, str]:
        return throttle.identifying_headers(self.user_agent)


class FetchError(RuntimeError):
    """A fetch could not be completed. The caller records `error` (§10.11)."""


class RedirectRefusedError(FetchError):
    """The hosted browser followed a redirect to an address Eulen will not reach (§21.4)."""

    def __init__(self, url: str) -> None:
        self.url = url
        super().__init__("The page redirected to an address Eulen will not reach.")


class ThrottledError(FetchError):
    """The host is over its budget or in cooldown, so Eulen chose not to ask (§21.4).

    A distinct type because the honest capability state differs: this is `not_checked`, not
    `error`. Eulen declining to make a request is a different fact from a request that
    failed, and §10.11's whole discipline is that those stay apart.
    """


class AuthenticationWallError(FetchError):
    """The page is behind authentication or payment, and that boundary is never crossed
    (§21.4).

    Terminal by construction: it is raised in place of escalating, so no rung can be reached
    by meeting a wall. Named rather than folded into `FetchError` so the log line says what
    happened — "we stopped because it was locked" is an operational fact worth being able to
    count, and it is the one failure in this module that is not a failure at all.
    """


LOCAL_SCHEMES: Final[frozenset[str]] = frozenset({"data", "blob", "about"})
"""Schemes that name no host. A page uses them to embed what it already holds, and nothing
leaves the browser through one, so there is nothing for the guard to resolve."""

REFUSED_RESOURCE_TYPES: Final[frozenset[str]] = frozenset(
    {"image", "media", "font", "websocket", "eventsource"}
)
"""What rung 3 never loads. The rung exists to read a rendered DOM: pictures, audio, fonts and
long-lived sockets add nothing to it, cost session minutes (billed per minute, §18.9) and are
the channels an injected page would use to talk to something other than its own origin."""


class BrowserRequestGuard:
    """Rung 3's per-request policy: the same guard rung 1 applies, applied to everything the
    browser asks for (§21.4).

    **Why a browser needs this and the other rungs do not.** Rung 1 follows redirects by hand
    and rung 2 runs on the vendor's network; rung 3 hands a URL to a program that follows
    redirects, runs the page's scripts and fetches its subresources on its own. A guard applied
    to the URL Eulen chose stops at the first hop: a public page that redirects, or whose script
    requests, `http://169.254.169.254/` or `http://redis.railway.internal:6379/` is a request
    from wherever the browser sits. Where that is a hosted browser on somebody else's network
    the exposure is nil; where it is a self-run Chromium on Eulen's private network — which
    `BROWSER_CDP_URL` explicitly allows — it is the whole of the SSRF risk. So every request is
    judged before it is sent, and a refused one is aborted.

    **A verdict per origin, per session.** A page makes dozens of requests to a handful of
    hosts; resolving each one would cost more than the page. The memo is scoped to one session,
    so it never carries a decision from one student's fetch to another's.

    **What it cannot do**, and the module docstring says so too: the browser resolves names
    itself, so this checks an answer the browser may not receive, and the browser follows a
    redirect without asking the route handler again. Subresources and a hostile page that
    names an internal address outright are refused before they are sent; a redirect hop to one
    is caught after the fact and the page is discarded (`vet_redirects`), so its content never
    reaches Eulen. The hop's request, and a resolver that answers differently the second time,
    are the residue only a network control closes.
    """

    def __init__(self, *, resolver: Resolver = system_resolver) -> None:
        self._resolver = resolver
        self._verdicts: dict[tuple[str, str, int | None], bool] = {}
        self.refused: list[str] = []
        """Every URL the guard turned away this session, for the log line the fetch writes."""
        self.redirects: list[str] = []
        """Every redirect hop the browser followed this session (`observe`)."""

    async def permits(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
            scheme = parts.scheme.lower()
            if scheme in LOCAL_SCHEMES:
                return True
            origin = (scheme, (parts.hostname or "").casefold(), parts.port)
        except ValueError:
            # A URL the browser hands us that cannot be parsed at all — a malformed
            # bracketed host, a port that is not a number — names no origin this session
            # will send a request to. Refused like any other address the guard turns away
            # rather than raised: this runs inside a Playwright route callback, where an
            # exception would fail the whole session instead of aborting one request.
            self.refused.append(url)
            return False
        verdict = self._verdicts.get(origin)
        if verdict is None:
            try:
                await resolve_and_pin_async(url, resolver=self._resolver)
                verdict = True
            except SSRFRejectedError as error:
                logger.warning(
                    "The hosted browser asked for an address Eulen will not reach; aborted",
                    extra={"fetch_url": url, "ssrf_reason": error.reason},
                )
                verdict = False
            self._verdicts[origin] = verdict
        if not verdict:
            self.refused.append(url)
        return verdict

    async def route(self, route: Any) -> None:
        """The Playwright route handler: continue what is permitted, abort the rest."""
        request = route.request
        if request.resource_type in REFUSED_RESOURCE_TYPES or not await self.permits(request.url):
            await route.abort("blockedbyclient")
            return
        await route.continue_()

    def observe(self, request: Any) -> None:
        """Playwright's `request` event: record each redirect hop for `vet_redirects`.

        Every request fires the event, including the ones a redirect starts, which the route
        handler never sees; those are the ones carrying `redirected_from`.
        """
        if request.redirected_from is not None:
            self.redirects.append(request.url)

    async def vet_redirects(self) -> None:
        """Refuse the page if any redirect hop reached an address Eulen will not reach."""
        for url in self.redirects:
            if not await self.permits(url):
                raise RedirectRefusedError(url)

    @staticmethod
    async def refuse_websocket(socket: Any) -> None:
        """A socket is a channel the route handler cannot see into; none is opened."""
        await socket.close(code=1008, reason="blocked")


class BrowserFetcher:
    """Rung 3: a hosted Chromium, driven over CDP by `playwright` as a client (§32.43).

    **A second renderer, reached when rung 2 gave nothing acceptable.** It loads the URL,
    waits for `domcontentloaded` and returns the DOM. Nothing here clicks, fills a form or
    paginates, and this rung has no credential store and no challenge handling, which is
    §21.4's prohibition on bypassing authentication expressed as an absence of capability
    rather than as a rule somebody has to remember.

    **Unconfigured is an unavailable rung, never an error** (§32.44). With no
    `BROWSER_CDP_URL` the ladder stops at Firecrawl and records which rung answered. Today that
    is every deployment.

    **Every request is guarded** (`BrowserRequestGuard`), and the session refuses downloads,
    service workers, WebSockets and media.
    """

    def __init__(
        self, cdp_url: str | None, *, policy: FetchPolicy, resolver: Resolver = system_resolver
    ) -> None:
        self._cdp_url = cdp_url
        self._policy = policy
        self._resolver = resolver

    @property
    def is_configured(self) -> bool:
        return bool(self._cdp_url)

    async def fetch(self, pinned: PinnedUrl) -> tuple[RawResponse, int]:
        """Render `pinned` in the hosted browser and return its HTML, with the minutes the
        session was billed for.

        The connection is opened per fetch and closed after. A long-lived CDP session would
        share cookies and storage between two students' fetches, which is a cross-user leak
        in a cache §10.10 deliberately keeps content-scoped — and a browser context is
        exactly where such state accumulates invisibly.
        """
        if self._cdp_url is None:
            raise FetchError("No browser is configured for rung 3.")
        from playwright.async_api import async_playwright

        guard = BrowserRequestGuard(resolver=self._resolver)
        async with async_playwright() as driver:
            browser = await driver.chromium.connect_over_cdp(
                self._cdp_url, timeout=self._policy.timeout_seconds * 1000
            )
            # The session is billed from here, whatever happens next (§18.9).
            opened = time.monotonic()
            try:
                context = await browser.new_context(
                    user_agent=self._policy.headers["User-Agent"],
                    extra_http_headers=self._policy.headers,
                    accept_downloads=False,
                    service_workers="block",
                )
                await context.route("**/*", guard.route)
                await context.route_web_socket("**/*", guard.refuse_websocket)
                context.on("request", guard.observe)
                page = await context.new_page()
                response = await page.goto(
                    pinned.url,
                    timeout=self._policy.timeout_seconds * 1000,
                    # `domcontentloaded` rather than `networkidle`: the content this rung
                    # exists for is in the DOM once scripts have run, and waiting for the
                    # network to fall quiet waits on analytics beacons and long-poll
                    # connections that never fall quiet on a real page.
                    wait_until="domcontentloaded",
                )
                html = await page.content()
                # Inside the session's own handling: a refused redirect is a failed session,
                # billed, and the ladder keeps what the cheaper rungs found.
                await guard.vet_redirects()
                status = response.status if response is not None else 200
                headers = dict(response.headers) if response is not None else {}
                await context.close()
            except Exception as error:
                raise BrowserSessionError(billed_minutes(time.monotonic() - opened)) from error
            finally:
                await browser.close()
            minutes = billed_minutes(time.monotonic() - opened)

        if guard.refused:
            logger.warning(
                "The hosted browser was refused addresses during a fetch",
                extra={"fetch_url": pinned.url, "browser_refused_count": len(guard.refused)},
            )
        return (
            RawResponse(
                url=pinned.url,
                status=status,
                headers=headers,
                body=html[: self._policy.max_bytes],
                rung=Rung.BROWSER.value,
            ),
            minutes,
        )


class ImpersonatingFetcher:
    """Rung 1: `curl-cffi`, with the SSRF pin actually enforced (§21.4, §32.43).

    **The only rung that connects from inside Eulen's own network, and therefore the only
    one where pinning means anything.** The pin is applied through libcurl's own
    `CURLOPT_RESOLVE`, which pre-seeds its DNS cache for one `host:port` pair — so the
    connection goes to one of the validated addresses while SNI, the `Host` header and
    certificate verification all still use the hostname. Taking that from the transport rather than
    reimplementing it is what keeps the TLS half correct: an implementation that rewrote the
    URL to the IP literal would pin correctly and verify the certificate against the wrong
    name.

    A session per fetch, because `curl_options` is session-scoped in `curl-cffi` and the pin
    differs per URL. The lost connection reuse is worth it: sharing a session across hosts
    to save a handshake would mean sharing a DNS cache across pins, which is the thing being
    prevented.
    """

    def __init__(self, policy: FetchPolicy, *, resolver: Resolver = system_resolver) -> None:
        self._policy = policy
        self._resolver = resolver

    async def fetch(self, pinned: PinnedUrl) -> RawResponse:
        """One request to one pinned address, streamed under the byte cap.

        Streamed rather than read whole so `max_bytes` is a bound on what is *allocated*
        rather than on what is kept. A URL the model chose is an allocation chosen by
        somebody else (§21.3), and a server that streams indefinitely would otherwise be
        limited only by memory.

        **The bound is on the decoded body, and the loop alone cannot hold it** (measured
        2026-10-16). A `Content-Encoding` body arrives inflated: a 1.9-megabyte gzip body
        decodes to 2 gigabytes, and `curl-cffi` feeds a queue that is filled to the transfer's
        end whatever the loop reads. Stopping at `max_bytes` therefore bounded what was kept
        and nothing else — measured on the bomb below, the loop returned its 5 megabytes after
        the process had grown by 1.9 gigabytes. `MAXFILESIZE_LARGE` is libcurl's own ceiling,
        counted on the decoded stream, and libcurl aborts the transfer at it with error 63
        (`CurlECode.FILESIZE_EXCEEDED`): the same bomb returned the same 5 megabytes in 0.08 s
        with the growth gone.
        """
        session = AsyncSession(
            curl_options={
                CurlOpt.RESOLVE: [pinned.resolve_directive],
                # libcurl reads `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` itself, and
                # `curl-cffi`'s `trust_env=False` does not stop it — measured: with the
                # variable set, `trust_env=False` still connected through the proxy. An empty
                # `PROXY` is libcurl's documented way to disable it, and `NOPROXY "*"` is the
                # same statement from the other side. A proxy resolves the name itself and
                # connects to whatever it answers, which would make the pin above decorative:
                # the validated address is never the one used. This rung connects directly or
                # not at all.
                CurlOpt.PROXY: "",
                CurlOpt.NOPROXY: "*",
                # The decoded-body ceiling: libcurl's own bound, counted on the inflated
                # stream, so a body that decodes past it aborts with error 63 rather than
                # growing the process — the 2 GB a 1.9 MB gzip bomb decodes to is stopped at
                # this line. The headroom is what lets a body that merely *reaches* a cap be
                # kept rather than aborted (`TRANSFER_CEILING_HEADROOM`), and the largest cap
                # any body may have is `pdf_max_bytes`, because libcurl cannot be asked to
                # count one body against one cap and another against another.
                CurlOpt.MAXFILESIZE_LARGE: (self._policy.pdf_max_bytes + TRANSFER_CEILING_HEADROOM),
            },
            trust_env=False,
            verify=True,
        )
        try:
            # The ceiling is enforced while the transfer runs, so the abort can surface on the
            # way *into* the stream as well as during it — hence a handler around both.
            chunks: list[bytes] = []
            size = 0
            cap: int | None = None
            unread = False
            try:
                async with session.stream(
                    "GET",
                    pinned.url,
                    impersonate=self._policy.impersonate,
                    headers=self._policy.headers,
                    timeout=self._policy.timeout_seconds,
                    # Followed by hand in `FetchLadder`, so every hop is re-validated and
                    # re-pinned. Letting the transport follow them would put a redirect to an
                    # internal address outside the guard entirely.
                    allow_redirects=False,
                ) as response:
                    status, headers = _head(response)
                    cap = self._policy.pdf_max_bytes if _declares_pdf(headers) else None
                    # curl_cffi 0.17 types `stream()`'s response for the first time (0.16 gave
                    # `AsyncGenerator` three type arguments, so it read as `Any`), but leaves
                    # `aiter_content` unannotated. It yields the body as `bytes`.
                    pieces: AsyncIterator[bytes]
                    pieces = response.aiter_content()  # type: ignore[no-untyped-call]
                    async for chunk in pieces:
                        if cap is None:
                            # Decided on the first bytes: a PDF served as `application/octet-stream`
                            # or `text/html` is still a PDF, and is capped as one.
                            cap = (
                                self._policy.pdf_max_bytes
                                if chunk.lstrip().startswith(PDF_MAGIC.encode())
                                else self._policy.max_bytes
                            )
                        chunks.append(chunk)
                        size += len(chunk)
                        if size >= cap:
                            break
            except RequestException as error:
                if error.code != CurlECode.FILESIZE_EXCEEDED:
                    raise
                # The decoded body reached the transfer's own ceiling, or the length its origin
                # declared is past it and none of it was read. What was read is kept, for the
                # same reason the loop's own cap keeps what it read; `debug` because an abort at
                # the ceiling is not a failure.
                status, headers = _head(error.response)
                unread = not chunks
                logger.debug(
                    "The decoded body reached the byte ceiling; the transfer was stopped",
                    extra={"fetch_url": pinned.url, "fetch_bytes": size},
                )
        finally:
            await session.close()

        # Cut to the cap the loop decided on, because a chunk may carry the body past it —
        # and on an abort the transfer's own ceiling is all the loop saw. A page the caller
        # reads as text and a PDF it keeps as bytes are both cut by the same rule, so which
        # one a body is cannot change how many bytes of it exist.
        raw = b"".join(chunks)[: cap if cap is not None else self._policy.pdf_max_bytes]
        if raw.lstrip().startswith(PDF_MAGIC.encode()) or _declares_pdf(headers):
            # Not decoded: bytes of a compressed stream are not text, and decoding them (with
            # detection, which reads the whole of it) is the cost of finding that out. The
            # first kilobyte survives as text so `disposition` can still see `%PDF-`.
            return RawResponse(
                url=pinned.url,
                status=status,
                headers=headers,
                body=raw[:1024].decode("latin-1"),
                rung=Rung.IMPERSONATE.value,
                payload=raw[: self._policy.pdf_max_bytes],
            )
        body = decode_body(
            raw[: self._policy.max_bytes], content_type=header_value(headers, "content-type")
        )
        page = RawResponse(
            url=pinned.url,
            status=status,
            headers=headers,
            body=body,
            rung=Rung.IMPERSONATE.value,
        )
        if unread and disposition(page) is Disposition.READABLE:
            return replace(page, judgement=Judgement(refused="larger than the transfer ceiling"))
        return page


def _head(response: Response) -> tuple[int, dict[str, str]]:
    headers = {str(name): str(value) for name, value in response.headers.items()}
    return int(response.status_code), headers


def _declares_pdf(headers: dict[str, str]) -> bool:
    return media_type(headers) in PDF_CONTENT_TYPES


def needs_escalation(response: RawResponse) -> str | None:
    """Whether the rung above should be tried, and why — or `None` to accept (§32.43).

    The signals that can be read from the response without reading the page, each naming a
    failure the next rung can actually fix:

    - **A refusal or an overload** (`403`, `429`, `503`): the origin declined this transport.
    - **A challenge**: `antibot` saw an interstitial, so there is no content here to accept.
    - **A PDF this process could not read** (below).

    The third signal of §32.43 — *unrendered content*, a `200 OK` with a skeleton whose article is
    in JavaScript this rung does not run — is not in this function and is no longer a count of
    characters in the markup. It is `FetchLadder._judge`: whether the pipeline made a document of
    the page, after both extraction passes. The count it replaced (400 characters of crude text)
    escalated nine of 282 measured pages and none of them gained a document by it; the outcome
    escalates four, and two of those gain one (§32.82).

    A `401`, `402` or `407` is deliberately **not** an escalation signal — the caller raises
    `AuthenticationWallError` before reaching this — because no rung of this ladder is
    permitted to get past a credential or a paywall (§21.4).

    A `404` is not one either: it is an honest answer about a page, and escalating would
    spend the expensive rungs re-confirming that something is genuinely not there. The same
    holds for every other status that is not a page and not a block, and for a body that is
    not markup (`boundary.disposition`): a JSON document or an image is not made readable by
    rendering it.

    **A PDF is the exception among non-pages**, because a rung can read it: this process reads a
    text layer (`FetchLadder._read_pdf`), and the hosted API parses and OCRs PDFs
    (`FirecrawlClient.scrape` asks for them to be). What reaches this function as a PDF is one
    this process could not read, or read only in part — it used to hand the PDF's bytes to the
    extractor as though they were markup, and `readable_text` measured a real PDF at over a
    million "characters", so a count of characters could never have flagged it; the type does.

    **A redirect is never an escalation signal**, and testing is what put this line here: a
    `301` body is a two-line stub, which any check on how little a body says reads as a page
    that failed to render, and escalates to a paid rung to re-fetch a `Location` header rung 1
    already has. The ladder follows the hop instead, re-validating it (`FetchLadder.fetch`).
    """
    if _redirect_target(response) is not None:
        return None
    if response.status in antibot.BLOCKED_STATUSES:
        return f"HTTP {response.status}"
    kind = disposition(response)
    if kind is Disposition.PDF:
        return "a PDF this process could not read, which only the hosted parser can OCR"
    if kind is not Disposition.READABLE:
        # Not a page, and nothing a higher rung can change. The caller reports `empty`.
        return None
    verdict = antibot.detect(status=response.status, headers=response.headers, html=response.body)
    if verdict.blocked:
        return f"{verdict.tier}: {verdict.detail}"
    return None


class FetchLadder:
    """§32.43's three rungs, tried in order, each on a defined signal.

    One instance per process, holding the throttle, the Firecrawl client and the browser
    client. It owns the escalation policy so that no rung decides whether another should
    run — a fetcher that escalated on its own behalf would make the ladder's ordering an
    emergent property of three modules rather than a stated one.
    """

    def __init__(
        self,
        *,
        policy: FetchPolicy,
        host_throttle: HostThrottle,
        firecrawl: FirecrawlClient,
        browser: BrowserFetcher,
        reader: MarkupReader,
        resolver: Resolver = system_resolver,
        pacer: ProviderPacer | None = None,
    ) -> None:
        self._policy = policy
        self._reader = reader
        """Where every page is judged (`_judge`): a child process, under a deadline."""
        self._throttle = host_throttle
        self._firecrawl = firecrawl
        self._browser = browser
        self._pacer = pacer
        """The vendor-ceiling gate rung 2 passes (`pacing.POLICIES["firecrawl"]`). Optional so the
        evaluation harnesses, which pace themselves, can build a ladder without a broker; the
        product's own construction (`knowledge/runtime.py`) always supplies it."""
        self._resolver = resolver
        self._impersonating = ImpersonatingFetcher(policy, resolver=resolver)

    async def fetch(self, url: str, *, meter: LadderMeter, background: bool = False) -> RawResponse:
        """Walk the ladder until a rung produces something worth extracting.

        `background` marks a fetch no student is waiting on (Deep Research's many batches), so
        that it can never spend the vendor token a turn needs (`pacing.ProviderPolicy`).

        Raises rather than returning a sentinel, because there is no useful "empty
        response": a caller either has bytes to put through the boundary or has a reason to
        record a capability state, and the exception type carries which reason. Whatever
        billed rungs the walk reached have been reported to `meter` by then, raised or not.
        """
        current = url
        for hop in range(self._policy.max_redirects + 1):
            decision = await self._throttle.acquire(current)
            if not decision.allowed:
                raise ThrottledError(decision.reason)
            pinned = await resolve_and_pin_async(current, resolver=self._resolver)

            response, skipped = await self._climb(pinned, meter, background=background)
            location = _redirect_target(response)
            if location is None:
                response = await self._read(response)
                return replace(response, unavailable=skipped) if skipped else response
            # A hop re-enters the loop from the top: the throttle is consulted again for the
            # new host and `resolve_and_pin` runs against it. That is the property a guard
            # applied once to the original URL does not have.
            current = _absolute(pinned, location)
            logger.debug(
                "Following redirect", extra={"fetch_hop": hop + 1, "fetch_rung": response.rung}
            )
        raise FetchError(f"{url} redirected more than {self._policy.max_redirects} times.")

    @property
    def scrape_bound(self) -> int:
        """The most credits one Firecrawl scrape can consume: the page, and one per PDF page
        up to the parser's cap (`FirecrawlClient.scrape`)."""
        return self._firecrawl.scrape_credit_bound

    @property
    def browser_bound(self) -> int:
        """The most minutes one hosted-browser session can be billed: its connection, its
        navigation and its read, each bounded by the rung timeout."""
        return billed_minutes(3 * self._policy.timeout_seconds)

    async def _climb(
        self, pinned: PinnedUrl, meter: LadderMeter, *, background: bool
    ) -> tuple[RawResponse, tuple[str, ...]]:
        """Rung 1, then rung 2, then rung 3, each on the signal beneath it — each billed
        rung approved by `meter` before it is reached and reported to it after.

        Returns the response and the rungs the walk **wanted and was refused** — configured,
        but declined by the billing meter or past Eulen's own vendor ceiling. A rung the
        deployment does not have at all is not listed: that is a permanent fact about the
        deployment, not a refusal. A caller that reads an unusable response needs the list to
        tell "the page has nothing" from "a rung that could have read it said no"
        (`RawResponse.unavailable`).

        A redirect returns immediately: the caller follows the hop and re-enters the ladder
        against the new URL, so the cheap rung gets first refusal on the destination too.
        Climbing on a redirect would pay a rendering rung to fetch a stub whose only content
        is a header rung 1 already read.
        """
        response = await self._rung_one(pinned)
        await self._observe(pinned, response)
        if _redirect_target(response) is not None:
            return response, ()
        response = await self._read_pdf(response)
        response, signal = await self._judge(response)
        if signal is None:
            return response, ()
        # A browser renders markup; it cannot parse a PDF, so a PDF that rung 2 does not
        # deliver stays rung 1's response, which the boundary reports as empty.
        is_pdf = disposition(response) is Disposition.PDF
        skipped: list[str] = []

        if not self._firecrawl.is_configured:
            pass  # a capability this deployment does not have is not a rung that was refused
        elif not await meter.approve(Vendor.FIRECRAWL, self.scrape_bound):
            skipped.append(Rung.FIRECRAWL.value)
        else:
            logger.info(
                "Escalating fetch to the hosted API",
                extra={"fetch_rung": Rung.FIRECRAWL.value, "fetch_signal": signal},
            )
            escalated, credits_used, refused = await self._rung_two(
                pinned, background=background, meter=meter
            )
            meter.record(Vendor.FIRECRAWL, credits_used)
            if refused:
                skipped.append(Rung.FIRECRAWL.value)
            if escalated is not None:
                await self._observe(pinned, escalated)
                escalated, signal = await self._judge(escalated)
                if signal is None:
                    return escalated, ()
                if response.parsed is None:
                    # An unusable escalation does not replace text already read locally: a
                    # partial document is worth more than a refusal.
                    response = escalated

        if is_pdf:
            return response, tuple(skipped)
        if not self._browser.is_configured:
            return response, tuple(skipped)
        if not await meter.approve(Vendor.HOSTED_BROWSER, self.browser_bound):
            skipped.append(Rung.BROWSER.value)
            return response, tuple(skipped)
        logger.info(
            "Escalating fetch to the hosted browser",
            extra={"fetch_rung": Rung.BROWSER.value, "fetch_signal": signal},
        )
        try:
            rendered, minutes = await self._browser.fetch(pinned)
        except Exception as error:
            # The last rung failing leaves the best response the ladder actually got,
            # which the boundary will judge on its merits. Returning nothing instead
            # would convert "the expensive rung was unavailable" into "the page had
            # nothing", which is the `error`-as-`empty` collapse §10.11 forbids. A
            # session that opened before it failed was billed, and is charged.
            logger.warning(
                "Hosted browser rung failed; keeping the best response so far",
                exc_info=error,
                extra={"fetch_rung": Rung.BROWSER.value},
            )
            if isinstance(error, BrowserSessionError):
                meter.record(Vendor.HOSTED_BROWSER, error.billed_minutes)
            else:
                # The hosted browser does not say whether a session that failed to open was
                # billed, so it is filed at the most one can be, flagged as an estimate (§32.110).
                meter.record(Vendor.HOSTED_BROWSER, self.browser_bound, estimated=True)
            return response, tuple(skipped)
        meter.record(Vendor.HOSTED_BROWSER, minutes)
        return rendered, ()

    async def _read(self, response: RawResponse) -> RawResponse:
        """A page, carrying what the pipeline made of it (`boundary.assess`), read in a child
        process under a deadline because it is CPU-bound and the page chose how much
        (`reader.MarkupReader`).

        Every page the ladder returns has been through here — whichever rung produced it, and
        whether or not a rung above was wanted — so the boundary never reads markup on the
        caller's loop. A response that is not a page (`404`, JSON, an image, a PDF already read),
        or that has been read, is returned as it is. A page held past the deadline, or one its
        reader died or failed on, is refused rather than read. Raises `ReaderUnavailableError`
        where no reader could be started: that is no fact about the page.
        """
        if (
            response.judgement is not None
            or response.parsed is not None
            or disposition(response) is not Disposition.READABLE
        ):
            return response
        try:
            judged = await self._reader.run(assess, response)
        except ReaderUnavailableError:
            raise
        except ReadRefusedError as refusal:
            logger.warning(
                "A fetched page was refused: it was not read within bounds",
                extra={"fetch_rung": response.rung, "fetch_refusal": refusal.reason},
            )
            judged = Judgement(refused=refusal.reason)
        except Exception:
            logger.warning(
                "A fetched page was refused: reading it failed",
                exc_info=True,
                extra={"fetch_rung": response.rung},
            )
            judged = Judgement(refused="its markup could not be read")
        return replace(response, judgement=judged)

    async def _read_pdf(self, response: RawResponse) -> RawResponse:
        """A PDF the cheap rung downloaded, read in a child process (`pdf.read_text_layer`,
        §32.82).

        The bytes are dropped from the response either way: they exist for this decision. A
        file that cannot be opened, has no text or was refused by its reader is left as the PDF
        it is, and the ladder climbs to the parser that can OCR it. Raises
        `ReaderUnavailableError` as `_read` does.
        """
        if not response.payload or disposition(response) is not Disposition.PDF:
            return response
        stripped = replace(response, payload=b"")
        try:
            layer = await self._reader.run(read_text_layer, response.payload)
        except ReaderUnavailableError:
            raise
        except Exception:
            logger.warning("A PDF could not be read locally", exc_info=True)
            return stripped
        if layer is None or not layer.text:
            logger.info("A PDF has no readable text layer", extra={"fetch_url": response.url})
            return stripped
        logger.info(
            "A PDF was read locally",
            extra={
                "fetch_url": response.url,
                "pdf_pages": layer.pages,
                "pdf_pages_examined": layer.examined,
                "pdf_pages_vouched": layer.vouched,
                "pdf_complete": layer.complete,
                "pdf_characters": len(layer.text),
            },
        )
        return replace(
            stripped,
            parsed=ParsedText(
                text=layer.text, title=layer.title, pages=layer.pages, complete=layer.complete
            ),
        )

    async def _judge(self, response: RawResponse) -> tuple[RawResponse, str | None]:
        """Whether to climb from this response, and why — and the response, now carrying
        what the pipeline made of it so that nobody pays for that twice.

        §32.43's three signals, the third read from the outcome. A text-layer PDF that read as
        language is accepted; one that mostly did not is a scan, and only the hosted parser
        can OCR a scan. For a page, the cheap signals come first (`needs_escalation`), and a
        page that passes them is *run through the pipeline*, in a child process under a deadline
        because it is CPU-bound and the page chose how much (`reader.MarkupReader`): if that
        produces no document — after the precision pass and the recall pass — it is
        either a shell whose article is in JavaScript or a page with nothing on it, and only a
        rendering rung can tell which. A response that is not a page at all (`404`, JSON, an
        image) is not judged: no rung makes it one.
        """
        if response.parsed is not None:
            if response.parsed.complete:
                return response, None
            return (
                response,
                "a PDF whose text layer is mostly missing; only the hosted parser can OCR it",
            )
        # In a thread: the block gate reads up to five megabytes of markup.
        signal = await asyncio.to_thread(needs_escalation, response)
        if signal is not None:
            return response, signal
        response = await self._read(response)
        judged = response.judgement
        if judged is None:
            return response, None
        if judged.blocked is not None:
            return response, f"{judged.blocked.tier}: {judged.blocked.detail}"
        if judged.refused is not None:
            # Not a signal: a rung that renders the page hands back more markup, not less, and a
            # page refused for its size would only be refused again at a vendor's price.
            return response, None
        if judged.document is None:
            return response, "the page yielded no document"
        return response, None

    async def _observe(self, pinned: PinnedUrl, response: RawResponse) -> None:
        """React to what one rung's response *says*, before deciding whether to climb.

        **Called after every rung rather than once at the end, and testing is what put it
        here.** Both of these were wrong when the checks lived above `_climb`:

        - A `401`, `402` or `407` reached `needs_escalation` first, which reads them as
          blocks and escalates — so Firecrawl and then the hosted browser were both called
          against a page behind a login before anything noticed the wall. §21.4 forbids
          bypassing an authentication or paywall boundary, and a ladder that climbs at a
          locked door is doing exactly that whether or not it gets in. It is terminal here.
        - A `429` from rung 1 was never honoured when rung 2 then succeeded: the successful
          response replaced it and the host's explicit "too many" was silently discarded.
          §21.4 treats `Retry-After` as an operational instruction, so it is obeyed where it
          is actually seen.
        """
        if response.status in (401, 402, 407):
            raise AuthenticationWallError(
                f"{pinned.url} is behind authentication or payment; not bypassed."
            )
        if response.status == 429:
            await self._throttle.penalise(pinned.url, retry_after=_header(response, "retry-after"))

    async def _rung_one(self, pinned: PinnedUrl) -> RawResponse:
        try:
            return await asyncio.wait_for(
                self._impersonating.fetch(pinned), timeout=self._policy.timeout_seconds
            )
        except Exception as error:
            # A transport failure at rung 1 is itself an escalation signal — that is what
            # the rung above is for — so it becomes a synthetic `503` rather than an
            # exception. `502` would be a lie about an upstream; `503` is what "this
            # transport could not get it" means.
            logger.info(
                "Cheap fetch rung failed; treating it as an escalation signal",
                extra={"fetch_rung": Rung.IMPERSONATE.value, "fetch_error": type(error).__name__},
            )
            return RawResponse(
                url=pinned.url,
                status=503,
                headers={},
                body="",
                rung=Rung.IMPERSONATE.value,
            )

    async def _rung_two(
        self, pinned: PinnedUrl, *, background: bool, meter: LadderMeter
    ) -> tuple[RawResponse | None, int, bool]:
        """Rung 2's response, or `None` where it produced no usable HTML — the credits
        Firecrawl billed for it either way, and whether Eulen's own ceiling refused the call.
        A failure Firecrawl reported returned no document, which Firecrawl does not bill. An
        attempt sent and never answered may still have been finished and billed, so each is
        recorded on `meter` at the scrape's bound as it happens, as Eulen's estimate, even if
        the scrape is then cancelled (§32.110).

        **Past Eulen's own Firecrawl ceiling the rung is skipped, not queued** (`pacing.py`'s
        `firecrawl` row: the Free plan's rate, its two concurrent browsers and its monthly
        credits). Skipped is `(None, 0)`, which is what a failed scrape already is, so the ladder
        climbs to the browser rung or settles for rung 1's response exactly as it would for a
        scrape that returned nothing. The scrape holds its worst case in credits before it runs
        and gives back what the response says it did not use, which is all of it for a failure
        Firecrawl reported; a scrape the client abandoned may still have been billed, and keeps
        its hold.
        """
        unconfirmed = 0

        def record_unconfirmed() -> None:
            nonlocal unconfirmed
            unconfirmed += 1
            meter.record(Vendor.FIRECRAWL, self.scrape_bound, estimated=True)

        bound = self.scrape_bound
        try:
            if self._pacer is None:
                response, credits_used = await self._scrape(pinned, record_unconfirmed)
                return response, credits_used, False
            async with self._pacer.reserve(
                FIRECRAWL,
                timeout_seconds=self._policy.timeout_seconds,
                background=background,
                credit_hold=bound,
            ) as decision:
                if not decision.allowed:
                    logger.info(
                        "The hosted scrape rung is at Eulen's own Firecrawl ceiling; skipped",
                        extra={
                            "fetch_rung": Rung.FIRECRAWL.value,
                            "provider_refusal": (
                                decision.refusal.value if decision.refusal is not None else ""
                            ),
                        },
                    )
                    return None, 0, True
                response, credits_used = await self._scrape(pinned, record_unconfirmed)
        except Exception as error:
            # Caught outside the gate, which cools the vendor down only for what passes it.
            logger.warning(
                "Hosted scrape rung failed",
                exc_info=error,
                extra={"fetch_rung": Rung.FIRECRAWL.value},
            )
            if self._pacer is None or not isinstance(error, ProviderError):
                return None, 0, False
            response, credits_used = None, 0
        if not unconfirmed:
            # An unanswered attempt may have spent the vendor's credits too, so its hold stays.
            await self._pacer.refund(FIRECRAWL, bound - credits_used)
        return response, credits_used, False

    async def _scrape(
        self, pinned: PinnedUrl, unconfirmed: Callable[[], None]
    ) -> tuple[RawResponse | None, int]:
        """One rung-2 scrape: its response, or `None` where there is no usable HTML, and the
        credits it billed. `unconfirmed` is told of each attempt that may have been billed
        without an answer. Raises where Firecrawl failed (`FirecrawlClient.scrape`)."""
        page = await self._firecrawl.scrape(pinned.url, track_changes=True, unconfirmed=unconfirmed)
        if page is None:
            return None, 0
        if not page.html:
            return None, page.credits
        if page.landed_url and not _is_admissible(page.landed_url):
            # The vendor followed a redirect to somewhere Eulen would not have fetched. It
            # was billed, and nothing it returned is used.
            logger.warning(
                "The hosted scrape landed on an address Eulen will not read; discarded",
                extra={"fetch_rung": Rung.FIRECRAWL.value, "fetch_url": pinned.url},
            )
            return None, page.credits
        return (
            RawResponse(
                url=page.url,
                status=page.status,
                headers={},
                body=page.html[: self._policy.max_bytes],
                rung=Rung.FIRECRAWL.value,
                change_status=page.change_status,
            ),
            page.credits,
        )


def _is_admissible(url: str) -> bool:
    try:
        admissible_url(url)
    except SSRFRejectedError:
        return False
    return True


def _header(response: RawResponse, name: str) -> str | None:
    for key, value in response.headers.items():
        if key.lower() == name:
            return value
    return None


def _redirect_target(response: RawResponse) -> str | None:
    """The `Location` of a redirect, or `None` for a response that is not one."""
    if response.status not in (301, 302, 303, 307, 308):
        return None
    location = _header(response, "location")
    return location.strip() if location else None


def _absolute(pinned: PinnedUrl, location: str) -> str:
    """A `Location` header resolved against the URL that produced it.

    Relative redirects are ordinary and permitted, and resolving them here rather than in
    the transport is what keeps every hop inside the guard.

    A `Location` that cannot be parsed even as a relative reference — a malformed
    bracketed host, `http://[]` — is a refusal in the guard's own type, raised here
    because this is where the parse happens. Returning it unresolved instead would send it
    through the throttle first, whose only answer for a URL it cannot parse is a throttle
    refusal: the wrong reason for a hostile hop, and the guard never gets to state the
    right one.
    """
    from urllib.parse import urljoin

    try:
        return urljoin(pinned.url, location)
    except ValueError as error:
        raise SSRFRejectedError(location[:80], "the URL is malformed") from error


__all__ = [
    "IMPERSONATION_PROFILE",
    "MAX_REDIRECTS",
    "TRANSFER_CEILING_HEADROOM",
    "AuthenticationWallError",
    "BrowserFetcher",
    "FetchError",
    "FetchLadder",
    "FetchPolicy",
    "ImpersonatingFetcher",
    "ReaderUnavailableError",
    "Rung",
    "ThrottledError",
    "needs_escalation",
]
