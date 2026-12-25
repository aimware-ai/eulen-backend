"""The descent: one walk down §10.1.1's hierarchy, and everything it recorded (§10.1.1,
§10.11, §32.71).

**This is the module §10.1.1's three implementation requirements meet in.** The hierarchy
is read from the registry rather than written here; the walk stops at the first rung that
satisfies the turn and is bounded by the rung ceiling and the deadline besides; and every
rung produces an outcome — walked or skipped — so the record of what was consulted is
complete rather than a record of what happened to succeed.

**No rung's failure is the turn's failure.** `absent`, `empty` and `error` are fallback
triggers rather than terminal conditions, and a rung that raises despite the protocol
saying it will not is caught and recorded as `error`. A descent that consulted five rungs
and got nothing from any of them returns an empty grounding, and §10.12's "when nothing
grounds an answer" clause is what the turn does with that — not an exception.

**Descent accumulates rather than replacing.** A thin rung is topped up by the next one,
and each passage keeps its own source's disclosure, so an answer grounded half in course
material and half in a web page says so passage by passage (§22.4). The turn is satisfied
when it has `top_k` passages; every rung beneath that is recorded `not_checked` with
`satisfied_higher`, which is §10.1.1's "descent stops at the first rung that satisfies the
turn" made auditable.

**No document is accumulated from two rungs.** Two rungs can genuinely surface the
same paper in one turn — rung 3's academic stack and rung 4's paper index both key a
DOI-identified work under `document_identity(f"doi:{doi}")` (§33.1 item 6), and rung 4 is
only ever consulted *because* rung 3 did not already fill `top_k`, which is exactly the
situation where its own candidate set was thin enough to plausibly have missed something
rung 4 also found. A passage whose `document_id` a higher-priority rung already contributed
is dropped rather than accumulated a second time — kept from whichever rung answered first,
since priority order already decided which of two sources' view of one paper the student
sees. Without this, one paper could be cited twice under two numbers in one answer, which is
precisely the duplicate-evidence failure §10.1.1's single hierarchy exists to prevent one
layer up; this is that same principle applied to what two rungs are allowed to accumulate
together, rather than to which rung is consulted at all. **It says nothing about one rung's own
passages**: several passages of one textbook are several pieces of evidence, chosen by that
rung's ranking, and a turn scoped to a single upload has nowhere else to get them.

**The router narrows which external rungs are eligible; it never reorders them, and it never
narrows away the internal two** (`sources.ALWAYS_CONSULTED`, founder decision 2026-10-21).
§10.1.1 fixes the order and §32.71 makes it configuration. A classification that named
`web_search` first does not promote it above the book library — it says the book library
alone may not be enough, which is what falling through already handles.

**A file the student named leaves only the internal two** (`Scope.names_files`, §10.6): the turn
answers from that file, so every outside rung is recorded `scope_excluded` and nothing found
elsewhere stands in for it.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.knowledge import corpus
from eulen.knowledge.models import CapabilityState, NotCheckedReason
from eulen.knowledge.passages import Passage
from eulen.knowledge.scope import Scope
from eulen.knowledge.sources import (
    ALWAYS_CONSULTED,
    Consultation,
    DescentBudget,
    Source,
    SourceKind,
    SourceOutcome,
    SourceRegistry,
    SourceRequest,
    disclosure_for,
    selected,
)

logger = logging.getLogger(__name__)

MINIMUM_RUNG_SECONDS: Final = 0.25
"""The least time a rung is given before it is skipped for budget.

A rung handed forty milliseconds cannot answer and will report `error` on a timeout that
says nothing about the source — so beneath this threshold the honest record is
`not_checked` for budget, which is what actually happened. Without it, a descent that ran
long would manufacture a run of spurious `error` rows and §25.3 would read a capacity
problem as a provider outage.
"""


@dataclass(frozen=True, slots=True)
class Grounding:
    """What one turn retrieved, and the complete record of how (§10.11).

    Carried on the prepared turn, so the passages that went into region B and the outcomes
    that go into `retrieval_events` are the same object — a turn cannot record having
    consulted something it did not ground on, or ground on something it did not record.
    """

    passages: tuple[Passage, ...] = ()
    consultation: Consultation = field(default_factory=Consultation)
    needed: bool = False
    """Whether §10.2's classification said this turn needed grounding at all, or it was given
    evidence an earlier answer cited (`chat.turn.TurnRunner.ground`).

    `False` is an ordinary conversational turn — a greeting, a follow-up, a request to
    rephrase — and it is why an ungrounded turn has no outcomes to record rather than five
    `not_checked` rows about a decision nothing acted on.
    """

    @property
    def is_grounded(self) -> bool:
        return bool(self.passages)

    def states(self) -> tuple[tuple[str, CapabilityState], ...]:
        """What to tell the model when nothing was found (§10.11, §32.44).

        Only the rungs that were actually consulted — a skipped rung has nothing to say
        about whether the material exists, and listing five of them would spend tokens
        describing Eulen's own plumbing to a model that must not mention it (§26.3).

        The description is the source's plain-language disclosure rather than its name, for
        the same reason the passages carry one: `book_library` is where Eulen keeps course
        material, and "course material" is what a student's coursework actually is.
        """
        return tuple(
            (outcome.source.disclosure, outcome.state)
            for outcome in self.consultation.outcomes
            if outcome.state is not CapabilityState.NOT_CHECKED
        )


async def descend(
    registry: SourceRegistry,
    *,
    request: SourceRequest,
    budget: DescentBudget,
    eligible: Sequence[SourceKind] | None,
    top_k: int,
) -> Grounding:
    """Walk the hierarchy until the turn is satisfied or the budget binds (§10.1.1).

    `eligible` is §10.2's source selection — `None` where the classifier did not answer,
    which `sources.selected` reads as every registered source rather than as none.

    The order of the checks inside the loop is the order of the reasons, and it is not
    arbitrary: satisfaction first, because a turn that has what it needs should record the
    remaining rungs as satisfied rather than as unaffordable; then the budget, which is a
    fact about this turn; then the scope, eligibility and availability, which are facts about
    the source. A rung skipped for two reasons is recorded under the one that actually stopped
    it.

    **Only a rung that was asked counts towards the ceiling.** One that steps aside from its own
    `search` (a scope it holds nothing of, a shared thread, no provider to ask) has cost nothing
    and found nothing out, so the next one still gets its turn.
    """
    ordered = registry.ordered()
    allowed = selected(eligible, registry.kinds())
    names_files = isinstance(request.scope, Scope) and request.scope.names_files
    descent = budget.start()
    outcomes: list[SourceOutcome] = []
    gathered: list[Passage] = []
    # Every document a higher-priority rung has already contributed this turn — checked as
    # each rung's passages are accumulated, never as they are recorded (see the module
    # docstring). A rung's own `SourceOutcome` keeps its full, honest result; this only
    # decides what additionally reaches the model.
    seen_documents: set[uuid.UUID] = set()

    for registration in ordered:
        kind = registration.kind
        if len(gathered) >= top_k:
            outcomes.append(_skipped(kind, registration.rung, NotCheckedReason.SATISFIED_HIGHER))
            continue
        exhausted = descent.exhausted()
        if exhausted is not None:
            outcomes.append(_skipped(kind, registration.rung, exhausted))
            continue
        if names_files and kind not in ALWAYS_CONSULTED:
            outcomes.append(_skipped(kind, registration.rung, NotCheckedReason.SCOPE_EXCLUDED))
            continue
        if kind not in allowed:
            outcomes.append(
                _skipped(kind, registration.rung, NotCheckedReason.ROUTER_DID_NOT_SELECT)
            )
            continue
        if not registration.source.available():
            outcomes.append(_skipped(kind, registration.rung, NotCheckedReason.SOURCE_UNAVAILABLE))
            continue

        remaining = descent.remaining_seconds()
        if remaining < MINIMUM_RUNG_SECONDS:
            outcomes.append(_skipped(kind, registration.rung, NotCheckedReason.BUDGET_EXHAUSTED))
            continue

        outcome = await _consult(
            registration.source,
            replace(
                request,
                wanted=max(1, top_k - len(gathered)),
                deadline_seconds=remaining,
            ),
        )
        if outcome.state is not CapabilityState.NOT_CHECKED:
            descent.record_consultation()
        outcome = replace(outcome, rung=registration.rung)
        outcomes.append(outcome)
        added = [p for p in outcome.passages if p.document_id not in seen_documents]
        gathered.extend(added)
        seen_documents.update(passage.document_id for passage in added)

    consultation = Consultation(outcomes=tuple(outcomes))
    _log(consultation, gathered)
    return Grounding(passages=tuple(gathered[:top_k]), consultation=consultation, needed=True)


async def recover(
    session: AsyncSession, *, user_id: uuid.UUID | None, chunk_ids: Sequence[uuid.UUID]
) -> tuple[Passage, ...]:
    """The passages with these ids that `user_id` may still cite, in the order asked for.

    For evidence an earlier answer rested on and a later turn needs again (`chat.recall`): read
    back by id rather than searched for, so it is the same passage, under the same description of
    what it is (§22.4). `corpus.chunk_texts_readable` decides who may read it, as for any new
    citation, and a passage it withholds is simply absent. `None` reads only what belongs to no
    one student.
    """
    found = await corpus.chunk_texts_readable(session, user_id=user_id, chunk_ids=chunk_ids)
    return tuple(
        Passage(
            chunk_id=chunk_id,
            document_id=chunk.document_id,
            document_title=chunk.document_title,
            text=chunk.text,
            disclosure=disclosure_for(
                chunk.document_kind,
                default=SourceKind.BOOK_LIBRARY.disclosure,
                preprint=chunk.preprint,
            ),
            score=0.0,
            page=chunk.page,
            bbox=chunk.bbox,
            token_count=chunk.token_count,
        )
        for chunk_id in dict.fromkeys(chunk_ids)
        if (chunk := found.get(chunk_id)) is not None
    )


async def _consult(source: Source, request: SourceRequest) -> SourceOutcome:
    """One rung, with the protocol's promise not to raise backed by an actual guard.

    A rung is contracted to report `error` rather than raise (`sources.Source`), and this
    catches the case where one does anyway. It is not defensive padding: a descent is a
    loop over independently-implemented sources, several of which will be third-party
    clients in Phase 8, and one of them raising must cost the turn that rung rather than
    the answer.
    """
    try:
        return await source.search(request)
    except Exception:
        logger.warning(
            "Retrieval source raised; recorded as error and the descent continues",
            exc_info=True,
            extra={"retrieval_source": source.kind.value},
        )
        return SourceOutcome(source=source.kind, rung=0, state=CapabilityState.ERROR)


def _skipped(kind: SourceKind, rung: int, reason: NotCheckedReason) -> SourceOutcome:
    return SourceOutcome(
        source=kind,
        rung=rung,
        state=CapabilityState.NOT_CHECKED,
        not_checked_reason=reason,
    )


def _log(consultation: Consultation, gathered: Sequence[Passage]) -> None:
    """One line per turn describing the whole descent.

    Structured rather than prose, because §25.3 monitors the capability-state distribution
    and a log line nobody can group by is a metric nobody has. It carries no passage text
    and no query: §25.1 redacts at the logging boundary, and a retrieval log that quoted a
    student's coursework would be the one place their material left the database.
    """
    errored = consultation.errored()
    logger.info(
        "Retrieval descent complete",
        extra={
            "retrieval_states": {
                outcome.source.value: outcome.state.value for outcome in consultation.outcomes
            },
            "retrieval_passage_count": len(gathered),
            "retrieval_errored_sources": [kind.value for kind in errored],
        },
    )


__all__ = ["MINIMUM_RUNG_SECONDS", "Grounding", "descend", "recover"]
