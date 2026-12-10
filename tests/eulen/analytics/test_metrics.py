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

from eulen.accounts import ledger
from eulen.accounts.metering import Action, CreditLedgerEntry, LedgerStatus, Pool
from eulen.accounts.models import User
from eulen.accounts.pricing.units import CREDIT_USD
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


async def account(session: AsyncSession) -> User:
    user = User(email="student@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(user)
    await session.flush()
    return user


def settled_row(
    user: User,
    action: Action,
    held: Decimal,
    charged: Decimal,
    *,
    absorbed_usd: Decimal = Decimal(0),
    status: LedgerStatus = LedgerStatus.SETTLED,
) -> CreditLedgerEntry:
    """A ledger row closed an hour ago, inside the snapshot's window."""
    return CreditLedgerEntry(
        user_id=user.id,
        reservation_id=uuid.uuid4(),
        action=action,
        pool=Pool.GENERAL,
        status=status,
        credit_usd=CREDIT_USD,
        held_credits=held,
        charged_credits=charged,
        overrun_credits=max(Decimal(0), charged - held),
        real_cost_usd=charged * CREDIT_USD,
        absorbed_usd=absorbed_usd,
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
        bbox={"top": 0.05, "left": 0.1, "width": 0.6, "height": 0.015},
    )
    session.add(row)
    await session.flush()
    return row


async def turn(session: AsyncSession, user: User, *, language: str | None = None) -> Generation:
    """One answered turn: the question, the answer that hangs off it, and its generation.

    **The language travels on the question.** `turn.compose` writes `detected_language`
    on the user message (§7.8) and `turn._record_citations` hangs the citations on the
    assistant message that answers it. Seeding both on one message would encode the
    defect §10.13's split exists to catch: the join has to go through `parent_message_id`.
    """
    thread = Thread(user_id=user.id, title="Course")
    session.add(thread)
    await session.flush()
    question_id = uuid.uuid4()
    session.add(
        Message(
            id=question_id,
            thread_id=thread.id,
            role=MessageRole.USER,
            content="Why does enthalpy matter?",
            branch_root_id=question_id,
            sequence=0,
            detected_language=language,
        )
    )
    await session.flush()
    message = Message(
        thread_id=thread.id,
        role=MessageRole.ASSISTANT,
        content="Grounded answer",
        parent_message_id=question_id,
        branch_root_id=question_id,
        sequence=1,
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
    snapshot = await metrics.collect(session, None, now=now())

    assert snapshot.citation_failures.value is None
    assert snapshot.hold_overruns.value is None
    assert snapshot.absorbed_share is None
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

    snapshot = await metrics.collect(session, None, now=now())

    assert snapshot.citation_failures.denominator == 23
    assert snapshot.citation_failures_by_language["en"].value == pytest.approx(0.0)
    assert snapshot.citation_failures_by_language["ar"].value == pytest.approx(2 / 3)
    # The aggregate is under the ceiling; the Arabic split is not, and the breach names it.
    assert snapshot.citation_failures.value == pytest.approx(2 / 23)
    assert any("[ar]" in breach for breach in snapshot.breaches())


async def test_a_citation_with_no_question_behind_it_counts_overall_only(
    session: AsyncSession,
) -> None:
    """A reply delivered at the tip of a thread has no question to inherit a language from.

    It is still a citation that failed, so it belongs in §10.12's rate; filing it under
    some language would be a guess. The outer join is what lets both be true at once.
    """
    user = await account(session)
    await answered(session, user, language="en", verified=[True])
    orphan = await turn(session, user)
    cited = await chunk(session, language="en")
    session.add(
        MessageCitation(
            message_id=orphan.message_id,
            chunk_id=cited.id,
            quote="a literal span",
            char_start=0,
            char_end=14,
            verified=False,
        )
    )
    await session.flush()

    snapshot = await metrics.collect(session, None, now=now())

    assert (snapshot.citation_failures.numerator, snapshot.citation_failures.denominator) == (1, 2)
    assert set(snapshot.citation_failures_by_language) == {"en"}
    assert snapshot.citation_failures_by_language["en"].numerator == 0


# ------------------------------------------------------- holds and absorbed cost ---


async def test_the_overrun_rate_counts_actions_charged_beyond_their_hold(
    session: AsyncSession,
) -> None:
    """§18.5: holds are drawn so that no more than one action in twenty overruns, which is
    the design. Two in ten means the calibration no longer describes the traffic."""
    user = await account(session)
    for charged in (Decimal("2"), Decimal("5"), Decimal("2.5"), Decimal("1")):
        session.add(settled_row(user, Action.REASONING_MESSAGE, Decimal(3), charged))
    await session.flush()

    snapshot = await metrics.collect(session, None, now=now())

    assert snapshot.settlements == 4
    assert (snapshot.hold_overruns.numerator, snapshot.hold_overruns.denominator) == (1, 4)
    assert any("hold_overrun_rate" in breach for breach in snapshot.breaches())


async def test_post_turn_work_that_outgrows_the_retention_is_an_overrun(
    session: AsyncSession,
) -> None:
    """§18.6's overrun is charged after the turn has settled, so it must still be seen.

    The turn held 6 and was settled for 3 plus a retained 3 — exactly its hold, no overrun
    at settle, and `overrun_credits` frozen at zero. Its post-turn work then cost 4 against
    a retention of 3: `ledger.charge_retention` puts the whole 4 on `charged_credits` and
    debits the uncovered 1 from the source, and never touches `overrun_credits`. Comparing
    the charge against the hold is what notices the hold was 1 credit too tight; reading
    the stored column would say this action fit.
    """
    user = await account(session)
    entry = settled_row(user, Action.REASONING_MESSAGE, Decimal(6), Decimal(3))
    entry.retained_credits = Decimal(3)
    entry.retention_charged_credits = Decimal(0)
    session.add(entry)
    await session.flush()

    charge = await ledger.charge_retention(
        session, reservation_id=entry.reservation_id, amount=Decimal(4)
    )

    assert charge is not None
    assert charge.debited_credits == Decimal(1)
    snapshot = await metrics.collect(session, None, now=now())
    assert (snapshot.hold_overruns.numerator, snapshot.hold_overruns.denominator) == (1, 1)


async def test_the_absorbed_share_includes_what_released_actions_cost(
    session: AsyncSession,
) -> None:
    """§18.9: a released action's whole cost is Eulen's. Leaving released actions out would
    hide exactly the failures the share measures."""
    user = await account(session)
    session.add(settled_row(user, Action.REASONING_MESSAGE, Decimal(3), Decimal(2)))
    session.add(
        settled_row(
            user,
            Action.REASONING_MESSAGE,
            Decimal(3),
            Decimal(0),
            absorbed_usd=Decimal("0.0005"),
            status=LedgerStatus.RELEASED,
        )
    )
    await session.flush()

    snapshot = await metrics.collect(session, None, now=now())

    # $0.0005 absorbed of $0.0025 in total: a fifth, far past the two-percent ceiling.
    assert snapshot.absorbed_share == Decimal("0.2000")
    assert any("absorbed_cost_share" in breach for breach in snapshot.breaches())


# --------------------------------------------------------------- the cached ratio ---


async def test_the_cached_input_ratio_is_a_live_measurement(session: AsyncSession) -> None:
    """§33.1 item 4 settled the precondition: the route reports cached input separately, so
    this is a live metric rather than a constant zero."""
    user = await account(session)
    generation = await turn(session, user)
    generation.usage_input_tokens = 308
    generation.usage_cached_input_tokens = 1_024
    await session.flush()

    snapshot = await metrics.collect(session, None, now=now())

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

    snapshot = await metrics.collect(session, None, now=now())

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
        hold_overruns=metrics.Rate(numerator=0, denominator=0),
        absorbed_share=None,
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
        hold_overruns=metrics.Rate(numerator=4, denominator=100),
        absorbed_share=Decimal("0.0100"),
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


def test_the_snapshot_serialises_every_metric_into_its_log_payload() -> None:
    """The record `report` writes carries all seven of §25.3's metrics at once, so the line
    that alerts is the line that explains."""
    snapshot = metrics.Snapshot(
        at=datetime.now(UTC),
        window_seconds=900,
        citation_failures=metrics.Rate(numerator=0, denominator=0),
        citation_failures_by_language={},
        hold_overruns=metrics.Rate(numerator=1, denominator=3),
        absorbed_share=Decimal("0.0123"),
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
    assert payload["absorbed_cost_share"] == "0.0123"
    assert payload["hold_overrun_rate"]["denominator"] == 3
    assert payload["citation_verification_failures"]["value"] is None


# ------------------------------------------ §23.2's components, from the same thresholds ---


def snapshot_of(
    *,
    citations: metrics.Rate,
    by_language: dict[str, metrics.Rate] | None = None,
    overruns: metrics.Rate,
    absorbed: Decimal | None,
    states: dict[str, int],
) -> metrics.Snapshot:
    """A snapshot with the four thresholded signals set and the other three left empty."""
    return metrics.Snapshot(
        at=datetime.now(UTC),
        window_seconds=86_400,
        citation_failures=citations,
        citation_failures_by_language=by_language or {},
        hold_overruns=overruns,
        absorbed_share=absorbed,
        settlements=overruns.denominator,
        cached_input_ratio=metrics.Rate(numerator=0, denominator=0),
        capability_states=states,
        queue_waiting=0,
        queue_in_flight=0,
        ocr_routing=metrics.Rate(numerator=0, denominator=0),
        mean_parse_confidence=None,
    )


def test_each_thresholded_signal_is_degraded_exactly_where_it_alerts() -> None:
    """One measurement seen from inside and from outside: Track A is told `degraded` for the
    signals `breaches` alerts on and `ok` for the rest, so the two cannot disagree about the
    same fifteen minutes."""
    snapshot = snapshot_of(
        citations=metrics.Rate(numerator=10, denominator=20),
        overruns=metrics.Rate(numerator=4, denominator=100),
        absorbed=Decimal("0.0300"),
        states={"ok": 95, "error": 5},
    )

    components = snapshot.components()

    assert [(c.component, c.status) for c in components] == [
        (metrics.CITATION_COMPONENT, metrics.HealthStatus.DEGRADED),
        (metrics.OVERRUN_COMPONENT, metrics.HealthStatus.OK),
        (metrics.ABSORBED_COMPONENT, metrics.HealthStatus.DEGRADED),
        (metrics.RETRIEVAL_COMPONENT, metrics.HealthStatus.OK),
    ]
    alerted = {breach.split(" ")[0] for breach in snapshot.breaches()}
    assert alerted == {"citation_verification_failure_rate", "absorbed_cost_share"}


def test_one_language_over_its_ceiling_degrades_citation_verification() -> None:
    """§22.1's reason for the split: an Arabic regression the English numbers average away is
    still a regression, and it is reported as one."""
    snapshot = snapshot_of(
        citations=metrics.Rate(numerator=4, denominator=120),
        by_language={
            "ar": metrics.Rate(numerator=3, denominator=20),
            "en": metrics.Rate(numerator=1, denominator=100),
        },
        overruns=metrics.Rate(numerator=0, denominator=0),
        absorbed=None,
        states={},
    )

    [citation] = snapshot.components()

    assert citation.status is metrics.HealthStatus.DEGRADED
    assert citation.detail == (
        "0.0333 of 120 citations failed verification (ar 0.1500, en 0.0100); alerts above 0.05"
    )


def test_a_signal_measured_over_nothing_is_not_reported() -> None:
    """A window with nothing to measure has no rate, and `ok` would be a claim about traffic
    that never happened."""
    snapshot = snapshot_of(
        citations=metrics.Rate(numerator=0, denominator=0),
        overruns=metrics.Rate(numerator=0, denominator=0),
        absorbed=None,
        states={},
    )

    assert snapshot.components() == ()


def test_a_component_is_exactly_the_published_shape() -> None:
    """§23.2's `system.health_snapshot` data is `{component, status, detail}` and nothing else,
    with `status` one of the contract's three values."""
    snapshot = snapshot_of(
        citations=metrics.Rate(numerator=0, denominator=10),
        overruns=metrics.Rate(numerator=1, denominator=10),
        absorbed=Decimal("0.0100"),
        states={"ok": 10},
    )

    for component in snapshot.components():
        data = component.as_data()
        assert set(data) == {"component", "status", "detail"}
        assert data["status"] in {"ok", "degraded", "down"}
        assert isinstance(data["detail"], str)
