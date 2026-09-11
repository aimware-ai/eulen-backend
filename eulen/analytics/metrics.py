"""§25.3's monitored metrics: the seven early signals, computed and alerted on.

**Each one is an early signal of a specific regression**, which is why they are seven
named measurements rather than a dashboard of everything:

| Metric | What it detects |
|---|---|
| Citation verification failure rate (§10.12) | Retrieval or prompt regression |
| Estimated-vs-settled divergence (§18.6) | Credit weights no longer describing reality |
| Cached-vs-uncached token ratio (§9.4) | A prefix-cache regression — a silent cost increase |
| Capability-state distribution (§10.11) | A silo, Elicit or search provider quietly failing |
| Queue depth by priority class (§20) | Capacity pressure, and Standard-class starvation |
| Ingestion routing rate (§10.3.3) | The ingestion cost model drifting |
| Per-language citation verification (§10.13) | An Arabic regression English numbers would hide |

**Two of the seven are reported differently from how §25.3 words them, and both
differences are honesty rather than convenience.**

*Ingestion routing precision and recall* (§10.3.3) require labelled ground truth — which
page genuinely needed OCR — and a production corpus has none. `quality.score_triage`
publishes the real ratio against a labelled set at ingestion-gate time; what is live here
is the **routing rate and the confidence distribution**, which is the signal that moves
when the cost model drifts. Reporting a "precision" computed without labels would be a
fabricated number in the one place §25.3 exists to prevent one.

*Per-language retrieval scores* (§10.13) are `recall@k` and `nDCG@k` against the gold set,
which only the Tier 1 harness can compute. The live per-language counterpart is the
citation-verification rate split by the turn's detected language — the same regression,
observed on real traffic rather than on the gold set, and reported per language for the
reason §22.1 requires it: an Arabic regression that English numbers average away is
exactly the failure the split exists to catch.

**Alerting is the log level.** A breached threshold is logged at `error`, which Sentry's
logging integration turns into an event; everything else is logged at `info` with the
full snapshot. There is no second alerting system, and adding one would be a third place
for "is this healthy" to be answered.

**A metric that cannot be computed is `None`, never zero.** A window with no citations has
no failure rate — reporting `0.0` would say "nothing failed", which is a claim about
something that did not happen. This is §10.11's four-state honesty applied to a
measurement.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import Float, case, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.metering import USER_TURN_ACTIONS, CreditLedgerEntry, LedgerStatus
from eulen.chat.models import Generation, GenerationStatus, Message, MessageCitation
from eulen.inference.admission import AdmissionController
from eulen.knowledge.models import CorpusDocument, RetrievalEvent

logger = logging.getLogger(__name__)

DEFAULT_WINDOW: Final = timedelta(hours=24)
"""How far back a snapshot looks.

A day: long enough that a low-traffic deployment produces a number at all, short enough
that a regression introduced this morning is visible this evening rather than diluted into
a week of healthy traffic.
"""

CITATION_FAILURE_CEILING: Final = 0.05
"""The citation-verification failure rate above which the snapshot alerts (§10.12, §25.3).

**Delegated engineering, stated once.** §10.12 makes the rate "a monitored metric" and
fixes no threshold. Five percent is chosen against what the mechanism already guarantees:
a violation strips the citation and regenerates once, and a second violation degrades to
an explicitly uncited answer — so a student is never shown a fabricated quote at any rate.
What the rate measures is how often the *first* generation got it wrong, and one turn in
twenty is where that stops looking like the ordinary cost of grounding and starts looking
like a prompt or retrieval regression.
"""

DIVERGENCE_CEILING: Final = Decimal("0.25")
"""Mean absolute estimated-vs-settled divergence, in credits, above which it alerts
(§18.6, §25.3).

A quarter of a credit on a unit defined as one Low-reasoning message — a quarter of the
smallest weight there is. It measures the *weights*: a user turn is compared without its
`w_aux`, because what that allowance pays for mostly runs after the ledger row settles
(see `_divergence`). A drifting `w_aux` is caught by `tools.ledger --report w-aux`
instead, against §33.1 item 2's calibration.
"""

ERROR_STATE_CEILING: Final = 0.10
"""Share of retrieval consultations in the `error` state above which it alerts (§10.11).

`error` is the state §10.11 forbids ever being presented as `empty`, so a rising share is
a source failing quietly — the specific thing the capability-state distribution is
monitored for.
"""


@dataclass(frozen=True, slots=True)
class Rate:
    """A ratio and the counts behind it.

    Both, always. A rate without its denominator is unreadable — "8% citation failures"
    over twelve citations is noise and over twelve thousand is an incident — and a
    threshold applied to the first would alert on nothing.
    """

    numerator: int
    denominator: int

    @property
    def value(self) -> float | None:
        """The ratio, or `None` where nothing was measured."""
        return None if self.denominator == 0 else self.numerator / self.denominator

    def as_json(self) -> dict[str, Any]:
        value = self.value
        return {
            "value": None if value is None else round(value, 4),
            "numerator": self.numerator,
            "denominator": self.denominator,
        }


@dataclass(frozen=True, slots=True)
class Snapshot:
    """§25.3's seven metrics at one instant."""

    at: datetime
    window_seconds: int
    citation_failures: Rate
    citation_failures_by_language: dict[str, Rate]
    settlement_divergence: Decimal | None
    settlements: int
    cached_input_ratio: Rate
    capability_states: dict[str, int]
    queue_waiting: int
    queue_in_flight: int
    ocr_routing: Rate
    mean_parse_confidence: float | None

    def breaches(self) -> tuple[str, ...]:
        """Which thresholds this snapshot crossed.

        A tuple rather than a boolean, so the alert names the metric. An alert that only
        says "something is wrong" is one somebody has to reproduce before they can act on
        it.
        """
        found: list[str] = []
        citation = self.citation_failures.value
        if citation is not None and citation > CITATION_FAILURE_CEILING:
            found.append(f"citation_verification_failure_rate {citation:.4f}")
        for language, rate in sorted(self.citation_failures_by_language.items()):
            value = rate.value
            if value is not None and value > CITATION_FAILURE_CEILING:
                found.append(f"citation_verification_failure_rate[{language}] {value:.4f}")
        if self.settlement_divergence is not None and self.settlement_divergence > (
            DIVERGENCE_CEILING
        ):
            found.append(f"estimated_vs_settled_divergence {self.settlement_divergence}")
        errors = self.capability_states.get("error", 0)
        total = sum(self.capability_states.values())
        if total and errors / total > ERROR_STATE_CEILING:
            found.append(f"retrieval_error_state_share {errors / total:.4f}")
        return tuple(found)

    def as_json(self) -> dict[str, Any]:
        """The snapshot as §23.2's `system.health_snapshot` data, and as a log payload."""
        return {
            "at": self.at.isoformat(),
            "window_seconds": self.window_seconds,
            "citation_verification_failures": self.citation_failures.as_json(),
            "citation_verification_failures_by_language": {
                language: rate.as_json()
                for language, rate in sorted(self.citation_failures_by_language.items())
            },
            "estimated_vs_settled_divergence": (
                None if self.settlement_divergence is None else str(self.settlement_divergence)
            ),
            "settlements": self.settlements,
            "cached_input_ratio": self.cached_input_ratio.as_json(),
            "retrieval_capability_states": dict(sorted(self.capability_states.items())),
            "queue_waiting": self.queue_waiting,
            "queue_in_flight": self.queue_in_flight,
            "ocr_routing": self.ocr_routing.as_json(),
            "mean_parse_confidence": (
                None if self.mean_parse_confidence is None else round(self.mean_parse_confidence, 4)
            ),
        }


async def collect(
    session: AsyncSession,
    admission: AdmissionController | None,
    *,
    now: datetime,
    auxiliary: Decimal,
    window: timedelta = DEFAULT_WINDOW,
) -> Snapshot:
    """Compute §25.3's metrics over the trailing window.

    `admission` is optional because the queue metrics live in Redis rather than in
    Postgres, and a caller with no Redis — a test, a migration-time check — should get the
    five it can compute rather than an exception. The two queue counts are zero in that
    case, which is honest: there is no queue to be deep.

    `auxiliary` is the configured `w_aux`, required rather than defaulted: a default of zero
    would silently restore the permanent false divergence `_divergence` exists to avoid.
    """
    since = now - window
    citations = await _citation_failures(session, since=since, until=now)
    return Snapshot(
        at=now,
        window_seconds=int(window.total_seconds()),
        citation_failures=citations[0],
        citation_failures_by_language=citations[1],
        settlement_divergence=await _divergence(
            session, since=since, until=now, auxiliary=auxiliary
        ),
        settlements=await _settlements(session, since=since, until=now),
        cached_input_ratio=await _cached_ratio(session, since=since, until=now),
        capability_states=await _capability_states(session, since=since, until=now),
        queue_waiting=0 if admission is None else await admission.waiting(),
        queue_in_flight=0 if admission is None else await admission.in_flight(),
        ocr_routing=await _ocr_routing(session, since=since, until=now),
        mean_parse_confidence=await _parse_confidence(session, since=since, until=now),
    )


async def _citation_failures(
    session: AsyncSession, *, since: datetime, until: datetime
) -> tuple[Rate, dict[str, Rate]]:
    """§10.12's failure rate, overall and per language (§22.1).

    `message_citations.verified` records the outcome of the literal-substring check, so a
    `false` row is a citation that did not survive verification — the exact quantity
    §10.12 says is monitored. The language comes from the message the citation hangs on,
    which is where §7.8 records the turn's detected language.
    """
    rows = await session.execute(
        select(
            Message.detected_language,
            func.count().label("total"),
            func.count(case((MessageCitation.verified.is_(False), 1))).label("failed"),
        )
        .join(Message, Message.id == MessageCitation.message_id)
        .where(MessageCitation.created_at >= since)
        .where(MessageCitation.created_at < until)
        .group_by(Message.detected_language)
    )
    per_language: dict[str, Rate] = {}
    total = 0
    failed = 0
    for language, count, failures in rows.all():
        total += int(count or 0)
        failed += int(failures or 0)
        if language:
            per_language[str(language)] = Rate(
                numerator=int(failures or 0), denominator=int(count or 0)
            )
    return Rate(numerator=failed, denominator=total), per_language


async def _divergence(
    session: AsyncSession, *, since: datetime, until: datetime, auxiliary: Decimal
) -> Decimal | None:
    """§18.6's estimated-vs-settled divergence, as a mean absolute credit difference.

    **Absolute rather than signed**, deliberately. §18.6 absorbs an overrun and returns an
    underrun, so signed divergence would let the two cancel and report a healthy zero for
    weights that are wrong in both directions on different actions — which is the specific
    way this metric could quietly stop working.

    **A user turn is compared on its weight, without `w_aux`.** The ledger row settles when
    the answer finishes, and most of what `w_aux` pays for — the memory judge, the title —
    runs after that and never reaches the row (founder, 2026-08-26). Comparing the whole
    reservation would report the post-turn share as a gap on every turn at any value of the
    coefficient. `w_aux` is measured where those calls are visible: §25.2's per-call stream,
    through `tools.ledger --report w-aux`.
    """
    weight = CreditLedgerEntry.estimated_credits - case(
        (CreditLedgerEntry.action.in_(sorted(USER_TURN_ACTIONS)), auxiliary),
        else_=Decimal(0),
    )
    mean = await session.scalar(
        select(func.avg(func.abs(CreditLedgerEntry.settled_credits - weight)))
        .where(CreditLedgerEntry.status == LedgerStatus.SETTLED)
        .where(CreditLedgerEntry.settled_at >= since)
        .where(CreditLedgerEntry.settled_at < until)
    )
    return None if mean is None else Decimal(str(mean))


async def _settlements(session: AsyncSession, *, since: datetime, until: datetime) -> int:
    """How many settlements the divergence above was measured over."""
    total = await session.scalar(
        select(func.count())
        .select_from(CreditLedgerEntry)
        .where(CreditLedgerEntry.status == LedgerStatus.SETTLED)
        .where(CreditLedgerEntry.settled_at >= since)
        .where(CreditLedgerEntry.settled_at < until)
    )
    return int(total or 0)


async def _cached_ratio(session: AsyncSession, *, since: datetime, until: datetime) -> Rate:
    """§9.4's cached-versus-uncached input ratio — a prefix-cache regression detector.

    §33.1 item 4 settled the precondition: the route reports cached input separately, in
    whole 1,024-token blocks, so this is a live measurement rather than a constant zero. A
    fall in the ratio is a silent cost increase — the same prompt, newly uncached — which
    is why §25.3 monitors it rather than the absolute token count.
    """
    row = await session.execute(
        select(
            func.coalesce(func.sum(Generation.usage_cached_input_tokens), 0),
            func.coalesce(func.sum(Generation.usage_input_tokens), 0),
        )
        .where(Generation.status == GenerationStatus.COMPLETE)
        .where(Generation.created_at >= since)
        .where(Generation.created_at < until)
    )
    cached, uncached = row.one()
    return Rate(numerator=int(cached or 0), denominator=int(cached or 0) + int(uncached or 0))


async def _capability_states(
    session: AsyncSession, *, since: datetime, until: datetime
) -> dict[str, int]:
    """§10.11's five states, counted (§25.3).

    The whole distribution, `not_checked` included. §10.1.1's own reasoning: a record of
    only the successful rungs reports a healthy hierarchy right up until nothing is left
    in it, and a distribution missing its skipped rungs would show a stable mix while the
    descent quietly stopped consulting anything.
    """
    rows = await session.execute(
        select(RetrievalEvent.state, func.count())
        .where(RetrievalEvent.created_at >= since)
        .where(RetrievalEvent.created_at < until)
        .group_by(RetrievalEvent.state)
    )
    return {str(getattr(state, "value", state)): int(count) for state, count in rows.all()}


async def _ocr_routing(session: AsyncSession, *, since: datetime, until: datetime) -> Rate:
    """The share of documents routed away from the born-digital path (§10.3.2, §25.3).

    Not precision or recall — see this module's docstring. This is the routing *rate*, and
    it is the live quantity that moves when the triage drifts: a corpus whose scanned
    share suddenly doubles is either a genuinely different intake or a triage that has
    started sending born-digital pages to OCR, and both are worth knowing before the bill
    arrives.
    """
    row = await session.execute(
        select(
            func.count(case((CorpusDocument.born_digital.is_(False), 1))),
            func.count(),
        )
        .where(CorpusDocument.created_at >= since)
        .where(CorpusDocument.created_at < until)
    )
    scanned, total = row.one()
    return Rate(numerator=int(scanned or 0), denominator=int(total or 0))


async def _parse_confidence(
    session: AsyncSession, *, since: datetime, until: datetime
) -> float | None:
    """Mean per-document extraction confidence (§10.3.3).

    The other half of the ingestion signal. Confidence falling while the routing rate holds
    is a parser regression rather than a triage one, and separating the two is what makes
    either actionable.
    """
    mean = await session.scalar(
        select(func.avg(cast(CorpusDocument.parse_confidence, Float)))
        .where(CorpusDocument.parse_confidence.is_not(None))
        .where(CorpusDocument.created_at >= since)
        .where(CorpusDocument.created_at < until)
    )
    return None if mean is None else float(mean)


def report(snapshot: Snapshot) -> tuple[str, ...]:
    """Log the snapshot, at `error` where a threshold was crossed. Returns the breaches.

    One function, so a metric cannot be computed and then quietly not looked at. §25.3
    says these are "monitored with alerts", and monitoring that nothing acts on is a
    number in a dashboard nobody opens.
    """
    breaches = snapshot.breaches()
    if breaches:
        logger.error(
            "Monitored metric threshold crossed",
            extra={"metric_breaches": list(breaches), "metrics": snapshot.as_json()},
        )
    else:
        logger.info("Metrics snapshot", extra={"metrics": snapshot.as_json()})
    return breaches


__all__ = [
    "CITATION_FAILURE_CEILING",
    "DEFAULT_WINDOW",
    "DIVERGENCE_CEILING",
    "ERROR_STATE_CEILING",
    "Rate",
    "Snapshot",
    "collect",
    "report",
]
