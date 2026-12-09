"""Recurring monitoring's honest failure state (§14.3, §32.48).

A standing task like "watch this course page weekly" pins a specific region of a
specific page. If that page is restyled between runs, a naive check silently returns
empty and the task reports "nothing new" forever — exactly the failure §14.1's contract
forbids: *"the student always gets a real result or an honest 'nothing worth surfacing
yet'"*. A restyled course page is the normal case here, not an edge case.

**A check is a fetch down the same ladder as everything else Eulen reads** (rewritten
2026-10-10). The first version called the hosted scraper directly, with the student's URL as
given: no SSRF guard, no per-host throttle, no cheap rung, no content-type or status handling —
the one place a URL a student typed reached the network without passing the boundary the rest
of retrieval is built around. It also paid a hosted credit for every check, on every page,
including the great majority a plain request reads for nothing. `check` now takes a
`FetchLadder` and a meter and does what `WebSearchSource` does for a discovered URL:
`resolve_and_pin` on every hop, the host throttle, rung 1 first and the hosted rung only on a
defined failure signal, then `boundary.extract`. What it deliberately does *not* do is read the
shared page cache: a monitoring check exists to find out what the page says *now*, and a
cached copy is by construction not that.

**Two signals, in order:**

1. **The origin's own answer.** A `404` or `410` is the page saying it is gone
   (`boundary.disposition`), and Firecrawl's `changeTracking` verdict `removed`, where the
   hosted rung supplied one, says the same. Either is a lost target, never "nothing new".
2. **A local content fingerprint**, reusing `boundary.ExtractedDocument.content_hash`
   rather than inventing a second one — the same SHA-256 of extracted text §10.10 calls
   "the local confirmation of `changeTracking`". Comparing it against the value stored
   on the task row (`scheduled_tasks.monitoring_fingerprint`) is this backend's version
   of §14.3's "adaptive element relocation": if the page still extracts to *something*
   and that something differs from last time, the change is real content, not a
   selector that broke; if the page no longer extracts to anything usable at all, the
   task has lost its target and says so honestly rather than reporting silence.

**Scoped narrowly to monitoring, never wired into Deep Research** (§14.3) — Deep
Research has no pinned target for a relocation signal to be *about*.

**What a check costs the student is decided by its outcome, here and nowhere else** (§18.9,
§32.78). A check that *completed* — it read the page and could say what state it was in, which
is `UNCHANGED` or `CHANGED` — is the service the student set up, so it is charged exactly what
its hosted reads cost, silence included: verified silence is the product, and a check that
costs nothing when nothing changed would be free polling at the five-minute floor. Since the
ladder reads a page for nothing whenever a plain request can, that is usually *nothing* — the
quoted figure is the ceiling for a page that needs the hosted rung. A check that could not read
its target (`TARGET_LOST`) delivered nothing, so it is never charged; whatever the vendor
billed for the attempt is Eulen's (§18.9 Group B).

**"We did not look" is not "the page is gone"** (`NOT_ATTEMPTED`, §14.3). A page the cheap rung
could not read, where the rung that could was refused — past Eulen's own vendor ceiling, or
not configured — is a check that did not happen. Reporting it as a lost target would tell a
student their page had vanished because Eulen was at a limit.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from eulen.accounts.fuse import SpendFuse
from eulen.accounts.pricing.vendors import Vendor
from eulen.agent.models import TaskRunFailure
from eulen.knowledge.external import boundary
from eulen.knowledge.external.fetch import (
    AuthenticationWallError,
    FetchError,
    FetchLadder,
    ReaderUnavailableError,
    ThrottledError,
)
from eulen.knowledge.external.guard import SSRFRejectedError


class CheckOutcome(StrEnum):
    """What one monitoring check found (§14.1, §14.3).

    Four states, not two — "nothing new", "could not read it" and "did not look" are
    different facts, and §14.3 forbids any of them standing in for another.
    """

    UNCHANGED = "unchanged"
    """Silence is the default (§14.1): the target was reached and reads the same."""

    CHANGED = "changed"
    """Something worth surfacing — the exception to silence."""

    BASELINE = "baseline"
    """The task's **first** successful check, which establishes what it is watching rather
    than reporting it as changed (founder, 2026-10-13).

    Nothing can have changed on a check that never ran before, so reading the first check as
    `CHANGED` was a false alert by construction — and it charged the student a digest for a
    page they had only just started watching. The first check records the page's fingerprint
    and nothing else: the next one has something to compare against. A page that cannot be
    read on the first check is still `TARGET_LOST` or `NOT_ATTEMPTED`; only a check that
    genuinely read its target establishes a baseline."""

    TARGET_LOST = "target_lost"
    """The task cannot locate what it is watching (§14.3) — never reported as
    `unchanged`."""

    NOT_ATTEMPTED = "not_attempted"
    """The check did not happen: the host asked to be left alone, or the one rung that could
    read this page was not available to it. A fact about Eulen, not about the page."""

    @property
    def completed(self) -> bool:
        """Whether the check read the target and could state its condition (§18.9).

        The whole of the billing rule: a completed check is charged, whatever it found; one
        that could not read its target, or never ran, is not. Reaching a page that reads the
        same is a completed check — "nothing new" is an answer — while a blocked, removed,
        restyled or unreachable page is no answer at all, and charging for it would charge
        for something the student never received.

        **A baseline is not a completed check** (founder, 2026-10-13). It is setup, not the
        service the student set up: there was no change to surface and no comparison to make,
        so nothing was delivered and nothing is charged. The check that completes is the one
        after it, which has a fingerprint to compare against.
        """
        return self in (CheckOutcome.UNCHANGED, CheckOutcome.CHANGED)


@dataclass(frozen=True, slots=True)
class CheckResult:
    outcome: CheckOutcome
    fingerprint: str | None = None
    """The extracted content's hash, to store as this task's new
    `monitoring_fingerprint` — present whenever the page still extracted to something,
    even when that something is unchanged."""

    excerpt: str | None = None
    """A short excerpt of what changed, for the digest a `CHANGED` outcome surfaces."""

    failure_reason: str | None = None
    """Why the target was lost or the check did not run, for §14.2's
    `task_runs.failure_reason`."""

    failure_code: TaskRunFailure | None = None
    """`failure_reason` as the stable code a client words (`task_runs.failure_code`): a page the
    site says is gone is `target_removed`, any other unreadable page `target_lost`, and a check
    that did not happen `not_attempted`."""

    credits: int = 0
    """The Firecrawl credits the check's hosted reads consumed, whatever they found — the
    vendor bills a returned document even when it held a block page or nothing readable. Who
    bears them is `outcome.completed`'s to say: the student for a completed check, Eulen
    otherwise (§18.9). `0` for a check the cheap rung read, which is most of them."""


class MonitoringMeter:
    """The `LadderMeter` of one check: it may spend hosted credits up to what the student's
    hold already covers, and never opens a browser.

    The hold (`tasks._run_monitoring`) is taken before the fetch at one hosted read's worst
    case, so approving a read is a question of whether the check has *used* its hold, not of
    asking the student's window again. A check that follows a redirect to a second page that
    also needs the hosted rung finds the hold spent and the rung refused — which the ladder
    reports as an unavailable rung, and `check` as a check that did not happen, rather than
    spending Eulen's money unbounded on a chain of redirects.

    The account fuse is consulted as it is everywhere a billed rung is reached: a vendor whose
    daily ceiling has closed is not called, whoever's check it is.
    """

    def __init__(self, fuse: SpendFuse, *, ceiling: int) -> None:
        self._fuse = fuse
        self._ceiling = ceiling
        self.credits = 0
        """What the hosted rung has billed this check so far, in the vendor's own unit."""
        self.unconfirmed = 0
        """What scrape attempts that were never answered may have billed, at each one's bound
        (§32.110): Eulen's to bear, never the check's."""

    async def approve(self, vendor: Vendor, bound: int) -> bool:
        if vendor is not Vendor.FIRECRAWL:
            return False
        if self.credits + bound > self._ceiling:
            return False
        return not await self._fuse.closed(vendor.value, datetime.now(UTC))

    def record(self, vendor: Vendor, units: int, *, estimated: bool = False) -> None:
        # A check never opens a browser, so only the hosted scrape files anything here.
        if vendor is not Vendor.FIRECRAWL:
            return
        if estimated:
            self.unconfirmed += units
        else:
            self.credits += units


REMOVED_STATUS: str = "removed"
"""Firecrawl's own `changeTracking` verdict for a page it no longer finds (§10.10)."""

EXCERPT_CHARACTERS: int = 600


async def check(
    ladder: FetchLadder, url: str, *, known_fingerprint: str | None, meter: MonitoringMeter
) -> CheckResult:
    """One monitoring check against `url` (§14.3).

    `known_fingerprint` is the task's own stored value from its previous run, or `None` on
    a task's first check — where the page's current content is recorded as the **baseline**
    (`CheckOutcome.BASELINE`). A first reading is not a change: with nothing to compare
    against, calling it one invents an update and charges a digest for it.
    """
    try:
        response = await ladder.fetch(url, meter=meter, background=True)
    except ThrottledError:
        return CheckResult(
            outcome=CheckOutcome.NOT_ATTEMPTED,
            failure_code=TaskRunFailure.NOT_ATTEMPTED,
            failure_reason="This page's site asked Eulen to slow down, so this check was "
            "skipped rather than run.",
            credits=meter.credits,
        )
    except ReaderUnavailableError:
        # No fact about the page: this process could not start a reader (it is shutting down,
        # or a reader did not start in time), so the check did not look.
        return CheckResult(
            outcome=CheckOutcome.NOT_ATTEMPTED,
            failure_code=TaskRunFailure.NOT_ATTEMPTED,
            failure_reason="Eulen could not read pages at the time of this check, so it was "
            "skipped rather than run.",
            credits=meter.credits,
        )
    except AuthenticationWallError:
        return CheckResult(
            outcome=CheckOutcome.TARGET_LOST,
            failure_code=TaskRunFailure.TARGET_LOST,
            failure_reason="The page is now behind a login or a payment, which Eulen does not "
            "go past.",
            credits=meter.credits,
        )
    except SSRFRejectedError:
        return CheckResult(
            outcome=CheckOutcome.TARGET_LOST,
            failure_code=TaskRunFailure.TARGET_LOST,
            failure_reason="This address is not a public web page that Eulen can read.",
            credits=meter.credits,
        )
    except FetchError:
        return CheckResult(
            outcome=CheckOutcome.TARGET_LOST,
            failure_code=TaskRunFailure.TARGET_LOST,
            failure_reason="The page could not be fetched.",
            credits=meter.credits,
        )

    lost = _lost(response, meter)
    if lost is not None:
        return lost

    try:
        document = await asyncio.to_thread(boundary.extract, response)
    except boundary.BlockedContentError:
        return _unreadable(
            response,
            meter,
            "The page returned a block or challenge page rather than content.",
        )
    except boundary.UnreadablePageError:
        return _unreadable(
            response,
            meter,
            "The page is too large or too complex to read.",
        )
    if document is None or not document.text.strip():
        return _unreadable(
            response,
            meter,
            "The page no longer extracts to any readable content — it may have been restyled.",
        )
    if document.change_status == REMOVED_STATUS:
        return CheckResult(
            outcome=CheckOutcome.TARGET_LOST,
            failure_code=TaskRunFailure.TARGET_REMOVED,
            failure_reason="The watched page reports its content as removed.",
            credits=meter.credits,
        )

    fingerprint = document.content_hash
    if known_fingerprint is None:
        # The first successful check establishes the baseline rather than reporting a
        # change: nothing can have changed since a check that never ran. The fingerprint is
        # stored so the next check has something to compare against, and no digest follows —
        # there is no change to phrase and nothing to charge (§14.1, §14.3). What a hosted
        # read billed is still reported, so Eulen records what the baseline cost it (§18.9).
        return CheckResult(
            outcome=CheckOutcome.BASELINE, fingerprint=fingerprint, credits=meter.credits
        )
    if fingerprint == known_fingerprint:
        return CheckResult(
            outcome=CheckOutcome.UNCHANGED, fingerprint=fingerprint, credits=meter.credits
        )

    return CheckResult(
        outcome=CheckOutcome.CHANGED,
        fingerprint=fingerprint,
        excerpt=document.text[:EXCERPT_CHARACTERS],
        credits=meter.credits,
    )


def _lost(response: boundary.RawResponse, meter: MonitoringMeter) -> CheckResult | None:
    """The origin saying, in its own status, that the page is not there."""
    if boundary.disposition(response) is boundary.Disposition.GONE:
        return CheckResult(
            outcome=CheckOutcome.TARGET_LOST,
            failure_code=TaskRunFailure.TARGET_REMOVED,
            failure_reason="The watched page no longer exists: the site reports it as gone.",
            credits=meter.credits,
        )
    return None


def _unreadable(response: boundary.RawResponse, meter: MonitoringMeter, reason: str) -> CheckResult:
    """A response nothing could be read from: a lost target, unless a rung that might have
    read it was not available — in which case the check did not happen."""
    if response.unavailable:
        return CheckResult(
            outcome=CheckOutcome.NOT_ATTEMPTED,
            failure_code=TaskRunFailure.NOT_ATTEMPTED,
            failure_reason="This page needed a fetch that was not available to this check, so "
            "it was skipped rather than run.",
            credits=meter.credits,
        )
    return CheckResult(
        outcome=CheckOutcome.TARGET_LOST,
        failure_reason=reason,
        failure_code=TaskRunFailure.TARGET_LOST,
        credits=meter.credits,
    )


__all__ = ["CheckOutcome", "CheckResult", "MonitoringMeter", "check"]
