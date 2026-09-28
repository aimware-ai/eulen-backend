"""An export's diagram render, held, charged exactly, and refused honestly (§16.4.1, §18.9).

The hosted browser bills per session minute with a one-minute minimum, so an export's
Mermaid diagrams render in one session, held at its bound before it opens and charged the
minutes it was billed. What is pinned: the charge follows the render; a render that produced
nothing is Eulen's; a window that cannot hold it — or an account over its daily ceiling —
leaves every diagram as its labelled source, and nothing is billed.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import cast

import pytest
from sqlalchemy import select

from eulen.accounts.credits import CreditService
from eulen.accounts.metering import Action, Attribution, CreditLedgerEntry, LedgerLine, LedgerStatus
from eulen.accounts.subscriptions import SubscriptionStatus, Tier, TransitionReason, transition
from eulen.analytics.vendors import Vendor
from eulen.data.engine import Database
from eulen.workspace import diagrams
from eulen.workspace import jobs as workspace_jobs
from tests.eulen.accounts.test_credits import metering, metering_settings, student
from tests.eulen.accounts.test_fuse_wiring import _close

__all__ = ["metering", "metering_settings", "student"]  # fixtures this module requests

pytestmark = pytest.mark.usefixtures("database", "redis")

SPEC = diagrams.validate_mermaid("flowchart TD\nA-->B", max_characters=1_000)


@dataclass
class StubRenderer:
    """A renderer that renders what it is told to, billing `minutes` for the session."""

    rendered: bool = True
    minutes: int = 1
    asked: list[Mapping[int, diagrams.MermaidSpec]] = field(default_factory=list)

    @property
    def is_configured(self) -> bool:
        return True

    def minutes_bound(self, count: int) -> int:
        return 1

    async def render_all(
        self, specs: Mapping[int, diagrams.MermaidSpec]
    ) -> diagrams.RenderedDiagrams:
        self.asked.append(specs)
        svgs = dict.fromkeys(specs, b"<svg/>") if self.rendered else {}
        return diagrams.RenderedDiagrams(svgs=svgs, minutes=self.minutes)


def _jobs(database: Database, metering: CreditService, renderer: StubRenderer) -> object:
    return workspace_jobs.WorkspaceJobs(
        database=database,
        storage=cast("object", None),  # type: ignore[arg-type]
        ingestor=cast("object", None),  # type: ignore[arg-type]
        http=cast("object", None),  # type: ignore[arg-type]
        english_configuration="english",
        arabic_configuration="arabic",
        reference_manager_import_max_entries=10,
        diagrams=cast("diagrams.MermaidRenderer", renderer),
        credits=metering,
    )


async def _subscribed(database: Database, student: uuid.UUID, tier: Tier) -> None:
    from datetime import UTC, datetime

    async with database.session() as session:
        await transition(
            session,
            student,
            tier=tier,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
        )


async def _entries(database: Database) -> list[CreditLedgerEntry]:
    async with database.session() as session:
        rows = list(
            (
                await session.execute(
                    select(CreditLedgerEntry).where(
                        CreditLedgerEntry.action == Action.DOCUMENT_EXPORT
                    )
                )
            ).scalars()
        )
        session.expunge_all()
        return rows


async def _lines(database: Database, reservation_id: uuid.UUID) -> list[LedgerLine]:
    async with database.session() as session:
        rows = list(
            (
                await session.execute(
                    select(LedgerLine).where(LedgerLine.reservation_id == reservation_id)
                )
            ).scalars()
        )
        session.expunge_all()
        return rows


async def test_a_render_is_charged_the_minutes_its_session_was_billed(
    database: Database, metering: CreditService, student: uuid.UUID
) -> None:
    await _subscribed(database, student, Tier.MACH)
    renderer = StubRenderer(minutes=2)

    svgs = await workspace_jobs._render_mermaid(
        _jobs(database, metering, renderer),  # type: ignore[arg-type]
        {0: SPEC, 3: SPEC},
        student,
    )

    assert set(svgs) == {0, 3}
    assert len(renderer.asked) == 1, "one session for every diagram of the export"
    [entry] = await _entries(database)
    assert entry.status is LedgerStatus.SETTLED
    [line] = await _lines(database, entry.reservation_id)
    assert (line.vendor, line.units, line.attribution) == (
        Vendor.HOSTED_BROWSER.value,
        2,
        Attribution.STUDENT,
    )
    assert line.credits == 4  # two minutes at $0.12 an hour


async def test_a_render_that_produced_nothing_is_eulens(
    database: Database, metering: CreditService, student: uuid.UUID
) -> None:
    """The browser billed the session, and the student got no diagram (§20.5)."""
    await _subscribed(database, student, Tier.MACH)

    svgs = await workspace_jobs._render_mermaid(
        _jobs(database, metering, StubRenderer(rendered=False)),  # type: ignore[arg-type]
        {0: SPEC},
        student,
    )

    assert svgs == {}
    [entry] = await _entries(database)
    assert entry.status is LedgerStatus.RELEASED
    [line] = await _lines(database, entry.reservation_id)
    assert line.attribution is Attribution.PLATFORM


async def test_an_account_over_its_ceiling_renders_nothing_and_holds_nothing(
    database: Database, metering: CreditService, student: uuid.UUID
) -> None:
    await _subscribed(database, student, Tier.MACH)
    _close(metering, Vendor.HOSTED_BROWSER.value)
    renderer = StubRenderer()

    svgs = await workspace_jobs._render_mermaid(
        _jobs(database, metering, renderer),  # type: ignore[arg-type]
        {0: SPEC},
        student,
    )

    assert svgs == {}
    assert renderer.asked == []
    assert await _entries(database) == []
