"""§14.3's honest failure state: "a monitoring task whose target vanishes reports a
degraded state, never 'nothing new'" (§29.2's non-optional verification)."""

from __future__ import annotations

from eulen.agent import monitoring
from eulen.knowledge.external.firecrawl import FirecrawlClient, ScrapedPage


class _FakeFirecrawl:
    """A `FirecrawlClient` double: same two members `monitoring.check` calls, no
    network. Kept narrow deliberately — this is not a general Firecrawl stub, it is
    exactly the surface this one module reads."""

    def __init__(self, page: ScrapedPage | None) -> None:
        self._page = page

    @property
    def is_configured(self) -> bool:
        return True

    async def scrape(self, url: str, *, track_changes: bool = False) -> ScrapedPage | None:
        return self._page


async def test_an_unconfigured_deployment_reports_target_lost_not_unchanged() -> None:
    client = FirecrawlClient(None, timeout_seconds=5.0, pdf_max_pages=4)
    result = await monitoring.check(client, "https://example.edu/syllabus", known_fingerprint=None)
    assert result.outcome is monitoring.CheckOutcome.TARGET_LOST
    assert result.failure_reason is not None


async def test_a_page_that_no_longer_fetches_is_target_lost() -> None:
    fake = _FakeFirecrawl(None)
    result = await monitoring.check(
        fake,  # type: ignore[arg-type]
        "https://example.edu/syllabus",
        known_fingerprint=None,
    )
    assert result.outcome is monitoring.CheckOutcome.TARGET_LOST
    assert result.failure_reason is not None


async def test_firecrawls_own_removed_verdict_is_target_lost_not_unchanged() -> None:
    """The exact failure §32.48 names: a restyled or removed page must never read as
    'searched, and it genuinely had nothing on this' — that would be `UNCHANGED`, the
    wrong answer for a task that has actually lost its target."""
    fake = _FakeFirecrawl(
        ScrapedPage(
            url="https://example.edu/syllabus",
            html="<html></html>",
            change_status="removed",
        )
    )
    result = await monitoring.check(
        fake,  # type: ignore[arg-type]
        "https://example.edu/syllabus",
        known_fingerprint="anything",
    )
    assert result.outcome is monitoring.CheckOutcome.TARGET_LOST


async def test_a_page_yielding_no_extractable_text_is_target_lost() -> None:
    """A page that fetches fine but no longer extracts to anything readable — the
    'restyled beyond recognition' case §14.3 names explicitly — must not silently
    become `UNCHANGED` either."""
    fake = _FakeFirecrawl(
        ScrapedPage(url="https://example.edu/syllabus", html="<html><body></body></html>")
    )
    result = await monitoring.check(
        fake,  # type: ignore[arg-type]
        "https://example.edu/syllabus",
        known_fingerprint=None,
    )
    assert result.outcome is monitoring.CheckOutcome.TARGET_LOST


def test_a_check_is_complete_exactly_when_it_could_state_its_targets_condition() -> None:
    """§18.9, §32.78: the whole of the billing rule. "Nothing new" is an answer — the page
    was read and reads the same — so it is a completed check and is charged; a target that
    could not be read is no answer, so it is not."""
    outcomes = {outcome: outcome.completed for outcome in monitoring.CheckOutcome}

    assert outcomes == {
        monitoring.CheckOutcome.UNCHANGED: True,
        monitoring.CheckOutcome.CHANGED: True,
        monitoring.CheckOutcome.TARGET_LOST: False,
    }


async def test_identical_content_is_unchanged_and_a_new_fingerprint_is_changed() -> None:
    html = "<html><body><p>" + ("Course policy text. " * 20) + "</p></body></html>"
    fake = _FakeFirecrawl(ScrapedPage(url="https://example.edu/syllabus", html=html))

    first = await monitoring.check(
        fake,  # type: ignore[arg-type]
        "https://example.edu/syllabus",
        known_fingerprint=None,
    )
    assert first.outcome is monitoring.CheckOutcome.CHANGED
    assert first.fingerprint is not None

    second = await monitoring.check(
        fake,  # type: ignore[arg-type]
        "https://example.edu/syllabus",
        known_fingerprint=first.fingerprint,
    )
    assert second.outcome is monitoring.CheckOutcome.UNCHANGED
