"""Recurring monitoring's honest failure state (§14.3, §32.48).

A standing task like "watch this course page weekly" pins a specific region of a
specific page. If that page is restyled between runs, a naive check silently returns
empty and the task reports "nothing new" forever — exactly the failure §14.1's contract
forbids: *"the student always gets a real result or an honest 'nothing worth surfacing
yet'"*. A restyled course page is the normal case here, not an edge case.

**Two signals, in order:**

1. **Firecrawl `changeTracking`** (§10.10) — `new | same | changed | removed` per URL,
   structural rather than selector-based, so a restyle does not read as "unchanged".
2. **A local content fingerprint**, reusing `boundary.ExtractedDocument.content_hash`
   rather than inventing a second one — the same SHA-256 of extracted text §10.10 calls
   "the local confirmation of `changeTracking`". Comparing it against the value stored
   on the task row (`scheduled_tasks.monitoring_fingerprint`) is this backend's version
   of §14.3's "adaptive element relocation": if the page still extracts to *something*
   and that something differs from last time, the change is real content, not a
   selector that broke; if the page no longer extracts to anything usable at all, or
   Firecrawl itself reports the target `removed`, the task has lost its target and
   says so honestly rather than reporting silence.

**Scoped narrowly to monitoring, never wired into Deep Research** (§14.3) — Deep
Research has no pinned target for a relocation signal to be *about*.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from eulen.knowledge.external import boundary
from eulen.knowledge.external.firecrawl import FirecrawlClient


class CheckOutcome(StrEnum):
    """What one monitoring check found (§14.1, §14.3).

    Three states, not two — "nothing new" and "could not check" are different facts,
    and §14.3 forbids the first standing in for the second.
    """

    UNCHANGED = "unchanged"
    """Silence is the default (§14.1): the target was reached and reads the same."""

    CHANGED = "changed"
    """Something worth surfacing — the exception to silence."""

    TARGET_LOST = "target_lost"
    """The task cannot locate what it is watching (§14.3) — never reported as
    `unchanged`."""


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
    """Why the target was lost, for `TARGET_LOST` (§14.2's `task_runs.failure_reason`)."""

    credits: int = 0
    """The Firecrawl credits the check's scrape consumed — whatever it found — so the
    student's task is charged exactly that (§18.9). `0` where Firecrawl returned no document,
    which it does not bill."""


REMOVED_STATUS: str = "removed"
"""Firecrawl's own `changeTracking` verdict for a page it no longer finds (§10.10)."""

EXCERPT_CHARACTERS: int = 600


async def check(
    firecrawl: FirecrawlClient, url: str, *, known_fingerprint: str | None
) -> CheckResult:
    """One monitoring check against `url` (§14.3).

    `known_fingerprint` is the task's own stored value from its previous run, or
    `None` on a task's first check — where anything found is, by definition, new.
    """
    if not firecrawl.is_configured:
        return CheckResult(
            outcome=CheckOutcome.TARGET_LOST,
            failure_reason="No fetch capability is configured for this deployment.",
        )

    scraped = await firecrawl.scrape(url, track_changes=True)
    if scraped is None or not scraped.html:
        return CheckResult(
            outcome=CheckOutcome.TARGET_LOST,
            failure_reason="The page could not be fetched.",
            credits=0 if scraped is None else scraped.credits,
        )
    if scraped.change_status == REMOVED_STATUS:
        return CheckResult(
            outcome=CheckOutcome.TARGET_LOST,
            failure_reason="The watched page reports its content as removed.",
            credits=scraped.credits,
        )

    response = boundary.RawResponse(
        url=scraped.url,
        status=scraped.status,
        headers={},
        body=scraped.html,
        rung="firecrawl",
        change_status=scraped.change_status,
    )
    try:
        document = boundary.extract(response)
    except boundary.BlockedContentError:
        return CheckResult(
            outcome=CheckOutcome.TARGET_LOST,
            failure_reason="The page returned a block or challenge page rather than content.",
            credits=scraped.credits,
        )
    if document is None or not document.text.strip():
        return CheckResult(
            outcome=CheckOutcome.TARGET_LOST,
            failure_reason="The page no longer extracts to any readable content — it may "
            "have been restyled.",
            credits=scraped.credits,
        )

    fingerprint = document.content_hash
    if known_fingerprint is not None and fingerprint == known_fingerprint:
        return CheckResult(
            outcome=CheckOutcome.UNCHANGED, fingerprint=fingerprint, credits=scraped.credits
        )

    return CheckResult(
        outcome=CheckOutcome.CHANGED,
        fingerprint=fingerprint,
        excerpt=document.text[:EXCERPT_CHARACTERS],
        credits=scraped.credits,
    )


__all__ = ["CheckOutcome", "CheckResult", "check"]
