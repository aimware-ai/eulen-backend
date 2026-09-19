"""§25.3's monitored metrics: computed, alerted on, and honest about what they cannot say.

Two properties are asserted throughout and are the reason this module exists rather than a
dashboard:

1. **A metric that cannot be computed is `None`, never zero.** A window with no citations
   has no failure rate, and `0.0` would claim nothing failed — a statement about something
   that did not happen. §10.11's four-state honesty, applied to a measurement.
2. **A breach names the metric.** An alert that says only "something is wrong" is one
   somebody has to reproduce before they can act on it.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.metering import Action, CreditLedgerEntry, LedgerStatus, Pool
from eulen.accounts.models import User
from eulen.analytics import metrics
from eulen.chat.models import (
    Generation,
    GenerationStatus,
    Message,
    MessageCitation,
    MessageRole,
    Thread,
)
from eulen.knowledge.models import CorpusChunk, CorpusDocument, DocumentKind, RetrievalEvent


def now() -> datetime:
    """The instant a snapshot is taken at, computed per call.

    A minute into the future, and computed **when the test runs** rather than when the
    module is imported: `created_at` is a `server_default`, so the database stamps a row at
    real insert time — and a module-level constant would drift behind the rows during a
    long suite run and silently exclude them from the window.
    """
    return datetime.now(UTC) + timedelta(minutes=1)


W_AUX = Decimal("0.4")
"""A `w_aux` for the snapshot to be computed under. Any value serves: the divergence
tests state their estimates relative to it."""


async def account(session: AsyncSession) -> User:
    user = User(email="student@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(user)
    await session.flush()
    return user


def settled_row(
    user: User, action: Action, estimated: Decimal, settled: Decimal
) -> CreditLedgerEntry:
    """A ledger row settled an hour ago, inside the snapshot's window."""
    return CreditLedgerEntry(
        user_id=user.id,
        reservation_id=uuid.uuid4(),
        action=action,
        pool=Pool.GENERAL,
        status=LedgerStatus.SETTLED,
        estimated_credits=estimated,
        settled_credits=settled,
        from_overage=False,
        settled_at=datetime.now(UTC) - timedelta(hours=1),
    )


async def chunk(session: AsyncSession, *, language: str) -> CorpusChunk:
    """One real corpus chunk, so a citation has something to point at.

    Built rather than faked because `message_citations.chunk_id` is a foreign key: §10.12
    verifies a quote as a literal substring of its cited chunk, and a citation with no
    chunk behind it is precisely the state the schema forbids.
    """
    document = CorpusDocument(
        kind=DocumentKind.BOOK, title="Thermodynamics", language=language, born_digital=True
    )
    session.add(document)
    await session.flush()
    # `(document_id, page, bbox)` is mandatory together on a paginated chunk (§10.4,
    # §32.38) — a page without a rectangle cannot be highlighted, and the schema says so.
    row = CorpusChunk(
        document_id=document.id,
        text="Enthalpy is the sum of internal energy and pressure-volume work.",
        token_count=12,
        order_index=0,
        page=41,
        bbox={"x0": 72.0, "y0": 108.0, "x1": 523.0, "y1": 141.0},
    )
    session.add(row)
    await session.flush()
    return row


async def turn(session: AsyncSession, user: User, *, language: str | None = None) -> Generation:
    """One answered turn: a thread, an assistant message, and its generation."""
    thread = Thread(user_id=user.id, title="Course")
    session.add(thread)
    await session.flush()
    message = Message(
        thread_id=thread.id,
        role=MessageRole.ASSISTANT,
        content="Grounded answer",
        branch_root_id=uuid.uuid4(),
        sequence=1,
        detected_language=language,
    )
    session.add(message)
    await session.flush()
    generation = Generation(
        user_id=user.id,
        message_id=message.id,
        status=GenerationStatus.COMPLETE,
        purpose="chat",
        reasoning_effort="high",
    )
    session.add(generation)
    await session.flush()
    return generation


async def answered(
    session: AsyncSession, user: User, *, language: str, verified: list[bool]
) -> None:
    """One answered turn carrying `verified` citations in `language`."""
    generation = await turn(session, user, language=language)
    cited = await chunk(session, language=language)
    for index, outcome in enumerate(verified):
        session.add(
            MessageCitation(
                message_id=generation.message_id,
                chunk_id=cited.id,
                quote="a literal span",
                char_start=index,
                char_end=index + 14,
                verified=outcome,
            )
        )
    await session.flush()


# ------------------------------------------------------ nothing measured is not zero ---


async def test_a_window_with_nothing_in_it_reports_no_measurement(
    session: AsyncSession,
) -> None:
    """`None`, never `0.0`. Reporting zero would say "nothing failed"."""
    snapshot = await metrics.collect(session, None, now=now(), auxiliary=W_AUX)

    assert snapshot.citation_failures.value is None
    assert snapshot.settlement_divergence is None
    assert snapshot.cached_input_ratio.value is None
    assert snapshot.ocr_routing.value is None
    assert snapshot.mean_parse_confidence is None
    assert snapshot.breaches() == ()


async def test_a_rate_carries_its_denominator() -> None:
    """ "8% citation failures" over twelve citations is noise; over twelve thousand it is an
    incident. A threshold applied to the first would alert on nothing."""
    rate = metrics.Rate(numerator=1, denominator=20)

    assert rate.value == pytest.approx(0.05)
    assert rate.as_json()["denominator"] == 20


# --------------------------------------------------------- citation verification ---


async def test_the_citation_failure_rate_is_measured_and_split_by_language(
    session: AsyncSession,
) -> None:
    """§10.12's monitored metric, reported per language for §22.1's reason.

    An Arabic-side regression that the English numbers average away is exactly the failure
    the split exists to catch — here English is clean and Arabic is not, and the aggregate
    alone would show a rate under the ceiling.
    """
    user = await account(session)
    await answered(session, user, language="en", verified=[True] * 20)
    await answered(session, user, language="ar", verified=[False, False, True])

    snapshot = await metrics.collect(session, None, now=now(), auxiliary=W_AUX)

    assert snapshot.citation_failures.denominator == 23
    assert snapshot.citation_failures_by_language["en"].value == pytest.approx(0.0)
    assert snapshot.citation_failures_by_language["ar"].value == pytest.approx(2 / 3)
    # The aggregate is under the ceiling; the Arabic split is not, and the breach names it.
    assert snapshot.citation_failures.value == pytest.approx(2 / 23)
    assert any("[ar]" in breach for breach in snapshot.breaches())


# ---------------------------------------------------------- settlement divergence ---


async def test_the_divergence_is_absolute_so_opposite_errors_cannot_cancel(
    session: AsyncSession,
) -> None:
    """§18.6 absorbs an overrun and returns an underrun, so signed divergence would report
    a healthy zero for weights that are wrong in both directions."""
    user = await account(session)
    # A Low turn reserves its 1.0 weight plus `w_aux`; one settles a credit over the weight
    # and one a credit under it, so a signed mean would read a healthy zero.
    for settled in (Decimal("2.0"), Decimal("0.0")):
        session.add(settled_row(user, Action.LOW_REASONING_MESSAGE, Decimal(1) + W_AUX, settled))
    await session.flush()

    snapshot = await metrics.collect(session, None, now=now(), auxiliary=W_AUX)

    assert snapshot.settlements == 2
    assert snapshot.settlement_divergence == Decimal("1")
    assert any("estimated_vs_settled" in breach for breach in snapshot.breaches())


async def test_a_turn_is_compared_on_its_weight_not_its_auxiliary_allowance(
    session: AsyncSession,
) -> None:
    """What `w_aux` pays for mostly runs after the ledger row settles, so the row can never
    show it. A turn whose weight was exactly right must read as no divergence however large
    the allowance — or the alert fires on every turn and stops meaning anything. An action
    that is not a turn carries no allowance and is compared on its whole estimate."""
    user = await account(session)
    large = Decimal("5")
    session.add(
        settled_row(user, Action.MEDIUM_REASONING_MESSAGE, Decimal("2.5") + large, Decimal("2.5"))
    )
    session.add(settled_row(user, Action.ATTACHMENT_PROCESSING, Decimal("84.21"), Decimal("84.21")))
    await session.flush()

    snapshot = await metrics.collect(session, None, now=now(), auxiliary=large)

    assert snapshot.settlement_divergence == Decimal("0")
    assert not any("estimated_vs_settled" in breach for breach in snapshot.breaches())


# --------------------------------------------------------------- the cached ratio ---


async def test_the_cached_input_ratio_is_a_live_measurement(session: AsyncSession) -> None:
    """§33.1 item 4 settled the precondition: the route reports cached input separately, so
    this is a live metric rather than a constant zero."""
    user = await account(session)
    generation = await turn(session, user)
    generation.usage_input_tokens = 308
    generation.usage_cached_input_tokens = 1_024
    await session.flush()

    snapshot = await metrics.collect(session, None, now=now(), auxiliary=W_AUX)

    assert snapshot.cached_input_ratio.numerator == 1_024
    assert snapshot.cached_input_ratio.denominator == 1_332


# ------------------------------------------------------ the capability distribution ---


async def test_the_capability_state_distribution_includes_the_skipped_rungs(
    session: AsyncSession,
) -> None:
    """§10.1.1: a record of only the successful rungs reports a healthy hierarchy right up
    until nothing is left in it."""
    user = await account(session)
    generation = await turn(session, user)
    for state, source in (
        ("ok", "book_library"),
        ("not_checked", "web_search"),
        ("error", "academic"),
    ):
        session.add(
            RetrievalEvent(
                generation_id=generation.id,
                source=source,
                rung=1,
                state=state,
                result_count=0,
            )
        )
    await session.flush()

    snapshot = await metrics.collect(session, None, now=now(), auxiliary=W_AUX)

    assert snapshot.capability_states == {"ok": 1, "not_checked": 1, "error": 1}
    # A third of consultations erroring is well past the ceiling, and `error` is the state
    # §10.11 forbids ever being presented as `empty`.
    assert any("retrieval_error_state_share" in breach for breach in snapshot.breaches())


# ------------------------------------------------------------------- the alerting ---


def test_a_breach_is_logged_at_error_so_it_reaches_sentry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ "Alerting is the log level": Sentry's logging integration promotes an `error` record
    into an event, and there is deliberately no second alerting system."""
    snapshot = metrics.Snapshot(
        at=datetime.now(UTC),
        window_seconds=86_400,
        citation_failures=metrics.Rate(numerator=10, denominator=20),
        citation_failures_by_language={},
        settlement_divergence=None,
        settlements=0,
        cached_input_ratio=metrics.Rate(numerator=0, denominator=0),
        capability_states={},
        queue_waiting=0,
        queue_in_flight=0,
        ocr_routing=metrics.Rate(numerator=0, denominator=0),
        mean_parse_confidence=None,
    )

    with caplog.at_level(logging.INFO):
        breaches = metrics.report(snapshot)

    assert breaches
    assert [record.levelno for record in caplog.records] == [logging.ERROR]


def test_a_healthy_snapshot_is_logged_without_alerting(
    caplog: pytest.LogCaptureFixture,
) -> None:
    snapshot = metrics.Snapshot(
        at=datetime.now(UTC),
        window_seconds=86_400,
        citation_failures=metrics.Rate(numerator=0, denominator=100),
        citation_failures_by_language={},
        settlement_divergence=Decimal("0.01"),
        settlements=100,
        cached_input_ratio=metrics.Rate(numerator=50, denominator=100),
        capability_states={"ok": 100},
        queue_waiting=0,
        queue_in_flight=1,
        ocr_routing=metrics.Rate(numerator=1, denominator=10),
        mean_parse_confidence=0.94,
    )

    with caplog.at_level(logging.INFO):
        breaches = metrics.report(snapshot)

    assert breaches == ()
    assert [record.levelno for record in caplog.records] == [logging.INFO]


def test_the_snapshot_serialises_to_the_health_event_payload() -> None:
    """§23.2's `system.health_snapshot` carries exactly what §25.3 monitors.

    One measurement seen from inside and from outside — computing them separately would
    let Aimware's own alerting and Track A's reporting disagree about the same fifteen
    minutes.
    """
    snapshot = metrics.Snapshot(
        at=datetime.now(UTC),
        window_seconds=900,
        citation_failures=metrics.Rate(numerator=0, denominator=0),
        citation_failures_by_language={},
        settlement_divergence=Decimal("0.0123"),
        settlements=3,
        cached_input_ratio=metrics.Rate(numerator=0, denominator=0),
        capability_states={"ok": 2},
        queue_waiting=4,
        queue_in_flight=8,
        ocr_routing=metrics.Rate(numerator=0, denominator=0),
        mean_parse_confidence=None,
    )

    payload = snapshot.as_json()

    assert payload["queue_waiting"] == 4
    assert payload["queue_in_flight"] == 8
    # Decimal as a string, never a float — the same discipline §25.2's cost rows follow.
    assert payload["estimated_vs_settled_divergence"] == "0.0123"
    assert payload["citation_verification_failures"]["value"] is None
