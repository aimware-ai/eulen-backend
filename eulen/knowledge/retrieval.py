"""The descent: one walk down §10.1.1's hierarchy, and everything it recorded (§10.1.1,
§10.11, §32.71).

**This is the module §10.1.1's three implementation requirements meet in.** The hierarchy
is read from the registry rather than written here; the descent is bounded by the rung
ceiling and the deadline; and every rung produces an outcome — asked or skipped — so the
record of what was consulted is complete rather than a record of what happened to succeed.

**The internal two are asked first, one after the other, and then every eligible outside
source at the same time** (§32.161). The internal two cost nothing, and what they hold decides
whether anything outside is asked: a turn they satisfy records the rest as `satisfied_higher`.
The outside sources used to be asked in turn under the one deadline, and on 13 of the 18
searched answers of 2026-12-28 to 30 the two paper sources used all of it, failed, and left the
web `budget_exhausted`. Asked together, each has the whole of the time that is left and none
can use up another's.

**No rung's failure is the turn's failure.** `absent`, `empty` and `error` are fallback
triggers rather than terminal conditions, and a rung that raises despite the protocol
saying it will not is caught and recorded as `error`. A descent that consulted five rungs
and got nothing from any of them returns an empty grounding, and §10.12's "when nothing
grounds an answer" clause is what the turn does with that — not an exception.

**Priority decides what is kept, and every outside source that found something keeps a place**
(`_chosen`). Passages are taken in the hierarchy's order, so an outside source fills what the
internal two left. A web page would then be cut whenever the paper sources found eight
passages, however weak, so each outside source keeps its best one, and two where there is room.
Each passage keeps its own source's disclosure, so an answer grounded half in course material
and half in a web page says so passage by passage (§22.4).

**A question that found next to nothing is asked once more, in other words** (`_reworded`),
from what the router already said and under a bound of its own (`SECOND_ATTEMPT_SECONDS`).

**No document is taken from two rungs.** Two rungs can genuinely surface the same paper in one
turn — rung 3's academic stack and rung 4's paper index both key a DOI-identified work under
`document_identity(f"doi:{doi}")` (§33.1 item 6). A passage whose `document_id` a
higher-priority rung already contributed is dropped, since priority order already decided which
of two sources' view of one paper the student sees. Without this, one paper could be cited
twice under two numbers in one answer. Asked together, the two may also store one paper under two
identities, each before it can see the other's record, so between those two one title is one
paper. **It says nothing about one rung's own passages**:
several passages of one textbook are several pieces of evidence, chosen by that rung's ranking,
and a turn scoped to a single upload has nowhere else to get them.

**A retracted paper is left out whichever source gave it** (§32.40, `_without_retracted`). Each
source excludes the papers it knows are retracted, but asked together one can answer before another
learns it, so what they learnt between them is applied again once they have all answered. Evidence
that is used again later is checked again then (`retraction.withdrawn`, §32.164).

**The router narrows which external rungs are eligible; it never reorders them, and it never
narrows away the internal two** (`sources.ALWAYS_CONSULTED`, founder decision 2026-10-21).
§10.1.1 fixes the order and §32.71 makes it configuration.

**A file the student named leaves only the internal two** (`Scope.names_files`, §10.6): the turn
answers from that file, so every outside rung is recorded `scope_excluded` and nothing found
elsewhere stands in for it.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.knowledge import corpus
from eulen.knowledge.external.credibility import PapersMet
from eulen.knowledge.external.language import ENGLISH_SUBTAG
from eulen.knowledge.models import CapabilityState, NotCheckedReason
from eulen.knowledge.passages import Passage
from eulen.knowledge.scope import Scope
from eulen.knowledge.sources import (
    ALWAYS_CONSULTED,
    Consultation,
    DescentBudget,
    Registration,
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

SECOND_ATTEMPT_SECONDS: Final = 5.0
"""How long the second attempt may take, and so the most it can add to a turn's wait: a descent
that found next to nothing ends within `retrieval_descent_timeout_seconds` plus this, 13 seconds
as shipped. Long enough for a web search (2 to 5 s measured, 2026-12-31) and short of a second
whole descent, since what the first one found is all there is to improve on."""

SHARE: Final = 4
"""A quarter of the answer, 2 passages of 8: what an outside source is given room for beneath
the others' best, what one the turn requires is sure of, and what a descent has to find to need
no second attempt."""

_PAPERS: Final = frozenset({SourceKind.ACADEMIC, SourceKind.PAPER_PASSAGES})
"""The two sources of papers, which may each have stored one paper (`_same_paper`)."""

_WORTH_ASKING: Final = frozenset(
    {
        NotCheckedReason.ROUTER_DID_NOT_SELECT,
        NotCheckedReason.BUDGET_EXHAUSTED,
        NotCheckedReason.NO_PROVIDER_SELECTED,
    }
)
"""Why a source was passed over the first time, where a second attempt may still ask it. Any other
reason — the student's own switch, a spent allowance, a vendor's limit — holds for the turn."""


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
    required: Collection[SourceKind] = (),
) -> Grounding:
    """Walk the hierarchy: the internal rungs, the outside ones together, and once more in other
    words where that found next to nothing (§10.1.1).

    `eligible` is §10.2's source selection — `None` where the classifier did not answer,
    which `sources.selected` reads as every registered source rather than as none. `required`
    names the outside sources to ask even where the internal ones already hold `top_k` passages:
    a question about current events is not answered by a course book.

    The second attempt also asks a source `eligible` left out, because by then the narrowing has
    cost the turn its answer. It needs a topic or English words (`_reworded`), which only a chat
    turn's request carries; a caller that must keep a source out leaves both off.
    """
    allowed = selected(eligible, registry.kinds())
    names_files = isinstance(request.scope, Scope) and request.scope.names_files
    descent = budget.start()
    outcomes: dict[SourceKind, SourceOutcome] = {}
    held = 0

    def passed_over(registration: Registration, *, satisfied: bool) -> NotCheckedReason | None:
        """Why this rung is not asked, or `None` where it is.

        The order of the checks is the order of the reasons: satisfaction first, because a turn
        that has what it needs should record the remaining rungs as satisfied rather than as
        unaffordable; then the budget, which is a fact about this turn; then the scope,
        eligibility and availability, which are facts about the source. A rung skipped for two
        reasons is recorded under the one that actually stopped it.
        """
        kind = registration.kind
        if satisfied:
            return NotCheckedReason.SATISFIED_HIGHER
        exhausted = descent.exhausted()
        if exhausted is not None:
            return exhausted
        if names_files and kind not in ALWAYS_CONSULTED:
            return NotCheckedReason.SCOPE_EXCLUDED
        if kind not in allowed and kind not in required:
            return NotCheckedReason.ROUTER_DID_NOT_SELECT
        if not registration.source.available():
            return NotCheckedReason.SOURCE_UNAVAILABLE
        if descent.remaining_seconds() < MINIMUM_RUNG_SECONDS:
            return NotCheckedReason.BUDGET_EXHAUSTED
        return None

    ordered = registry.ordered()

    def choose() -> tuple[Passage, ...]:
        return _chosen(
            _in_order(ordered, outcomes),
            top_k=top_k,
            required=required,
            named={*allowed, *required},
        )

    for registration in (each for each in ordered if each.kind in ALWAYS_CONSULTED):
        reason = passed_over(registration, satisfied=held >= top_k)
        if reason is not None:
            outcomes[registration.kind] = _skipped(registration, reason)
            continue
        outcome = await _consult(
            registration,
            replace(
                request,
                wanted=max(1, top_k - held),
                deadline_seconds=descent.remaining_seconds(),
            ),
        )
        # Only a rung that was asked counts towards the ceiling. One that steps aside from its
        # own `search` (a scope it holds nothing of, a shared thread) has cost nothing and found
        # nothing out, so the next one still gets its turn.
        if outcome.state is not CapabilityState.NOT_CHECKED:
            descent.record_consultation()
        outcomes[registration.kind] = outcome
        held = sum(len(passages) for _, passages in _distinct(outcomes.values()))

    outside: list[Registration] = []
    for registration in (each for each in ordered if each.kind not in ALWAYS_CONSULTED):
        satisfied = held >= top_k and registration.kind not in required
        reason = passed_over(registration, satisfied=satisfied)
        if reason is None:
            outside.append(registration)
            # Its place is taken before it answers, because the others are asked beside it.
            descent.record_consultation()
        else:
            outcomes[registration.kind] = _skipped(registration, reason)
    asked = replace(
        request,
        wanted=max(top_k // SHARE, top_k - held, 1),
        deadline_seconds=descent.remaining_seconds(),
    )
    outcomes |= await _together(outside, asked)
    outcomes = _without_retracted(outcomes, request.papers)

    passages = choose()
    reworded = _reworded(request)
    if len(passages) < top_k // SHARE and reworded is not None and not names_files:
        again = [
            registration
            for registration in ordered
            if registration.kind not in ALWAYS_CONSULTED
            and registration.source.available()
            and _worth_asking_again(outcomes[registration.kind], reworded, request)
        ]
        found = await _together(
            again,
            replace(
                reworded,
                wanted=top_k,
                deadline_seconds=min(SECOND_ATTEMPT_SECONDS, budget.seconds),
            ),
        )
        outcomes |= {kind: _both(outcomes[kind], outcome) for kind, outcome in found.items()}
        outcomes = _without_retracted(outcomes, request.papers)
        passages = choose()

    consultation = Consultation(outcomes=_in_order(ordered, outcomes))
    _log(consultation, passages)
    return Grounding(passages=passages, consultation=consultation, needed=True)


async def _together(
    registrations: Sequence[Registration], request: SourceRequest
) -> dict[SourceKind, SourceOutcome]:
    """These rungs, asked at the same time, each with all of `request`'s time.

    A task group rather than a gather, because a Stop has to leave nothing behind it: the group
    ends only once every rung has ended, so a web search that is cancelled has settled or
    released what it was admitted for before the turn goes on.
    """
    async with asyncio.TaskGroup() as group:
        tasks = {
            registration.kind: group.create_task(_consult(registration, request))
            for registration in registrations
        }
    return {kind: task.result() for kind, task in tasks.items()}


def _reworded(request: SourceRequest) -> SourceRequest | None:
    """The same question in other words, or `None` where the router gave none.

    The router's English words where it named any: a question in another language has then been
    asked in both, and one in English as its bare concepts. Otherwise the topic and the question
    change places, since the web and the paper indexes are each asked one of the two.
    """
    words = " ".join(dict.fromkeys(request.translated_terms))
    if words:
        return replace(
            request, query=words, hint=None, language=ENGLISH_SUBTAG, translated_terms=()
        )
    topic = (request.hint or "").strip()
    if not topic or topic == request.query.strip():
        return None
    return replace(request, query=topic, hint=request.query)


def _worth_asking_again(
    outcome: SourceOutcome, reworded: SourceRequest, request: SourceRequest
) -> bool:
    """Whether the second attempt could learn something from this source: it did not answer, or it
    would be asked something else.

    The paper sources are asked a question in another language in English the first time
    (`SourceRequest.in_english`), and the web is asked the topic, which can be the same words. A
    web search is charged each time.
    """
    if outcome.state is CapabilityState.NOT_CHECKED:
        return outcome.not_checked_reason in _WORTH_ASKING
    if outcome.source is SourceKind.WEB_SEARCH:
        before, again = request.for_the_web, reworded.for_the_web
    else:
        before, again = request.in_english, reworded.query
    return outcome.state is CapabilityState.ERROR or again.casefold() != before.casefold()


def _both(first: SourceOutcome, second: SourceOutcome) -> SourceOutcome:
    """Two attempts at one source, as the one record it has (§10.11).

    What was found stands. Where neither found anything and either failed, the source failed: it
    is not known to hold nothing on the question as it was asked.
    """
    if second.state is CapabilityState.NOT_CHECKED:
        return first
    states = (first.state, second.state)
    state = next(
        (each for each in (CapabilityState.OK, CapabilityState.ERROR) if each in states),
        second.state,
    )
    return replace(
        second,
        state=state,
        passages=tuple({p.chunk_id: p for p in (*first.passages, *second.passages)}.values()),
        latency_ms=first.latency_ms + second.latency_ms,
    )


def _without_retracted(
    outcomes: Mapping[SourceKind, SourceOutcome], papers: PapersMet
) -> dict[SourceKind, SourceOutcome]:
    """`outcomes` without the passages of papers this turn has learnt are retracted (§32.40).

    A source with nothing else is empty, as it is where it excludes the paper itself.

    **A paper the student saved is still used, and says that it was retracted** (§32.166), whatever
    source found it. The two internal rungs hold nothing else and say it themselves
    (`retraction.noted`); elsewhere it is one of `papers.saved`, and is said only where it is known.
    """
    retracted = papers.retracted() - papers.saved
    noted = papers.known_retracted() & papers.saved
    left = dict(outcomes)
    for kind, outcome in outcomes.items():
        if kind in ALWAYS_CONSULTED:
            continue
        kept = tuple(
            replace(p, retracted=True) if p.document_id in noted else p
            for p in outcome.passages
            if p.document_id not in retracted
        )
        if kept != outcome.passages:
            state = outcome.state if kept else CapabilityState.EMPTY
            left[kind] = replace(outcome, passages=kept, state=state)
    return left


def _in_order(
    ordered: Sequence[Registration], outcomes: Mapping[SourceKind, SourceOutcome]
) -> tuple[SourceOutcome, ...]:
    return tuple(outcomes[registration.kind] for registration in ordered)


def _distinct(outcomes: Iterable[SourceOutcome]) -> list[tuple[SourceKind, list[Passage]]]:
    """Each rung's passages, without those of a document, or a paper, a higher rung gave.

    A rung's own `SourceOutcome` keeps its full, honest result; this only decides what can reach
    the model.
    """
    seen: set[uuid.UUID] = set()
    papers: list[Passage] = []
    distinct: list[tuple[SourceKind, list[Passage]]] = []
    for outcome in outcomes:
        added = [p for p in outcome.passages if p.document_id not in seen]
        if outcome.source in _PAPERS:
            added = [p for p in added if not any(_same_paper(p, paper) for paper in papers)]
            papers += added
        distinct.append((outcome.source, added))
        seen.update(passage.document_id for passage in added)
    return distinct


def _same_paper(one: Passage, other: Passage) -> bool:
    """Whether two passages are one paper's, stored once under a DOI and once under a PMID.

    By title and words together. A title alone is not enough: two editorials, two chapters called
    "Introduction" and a paper and its correction each share one, and the second would be lost. The
    same words under the same title are the same evidence, whichever record holds them. One may
    hold the other, because an index can cut an abstract short.
    """
    if _letters(one.document_title) != _letters(other.document_title):
        return False
    words = sorted((_letters(one.text), _letters(other.text)), key=len)
    return words[0] in words[1]


def _letters(text: str) -> str:
    """`text` without its case, spacing and punctuation, in which two records of it differ."""
    return "".join(filter(str.isalnum, text.casefold()))


def _chosen(
    outcomes: Sequence[SourceOutcome],
    *,
    top_k: int,
    required: Collection[SourceKind],
    named: Collection[SourceKind],
) -> tuple[Passage, ...]:
    """The `top_k` passages the turn is answered from, in the hierarchy's order.

    Places are given out in four rounds: the best passage of each outside source (as many as its
    share for a required one), then everything the internal sources hold, then each outside
    source up to its share, then whatever is left, always by priority. With nothing internal and
    eight from each outside source that is 4, 2 and 2; with seven internal, 5, 1, 1 and 1.

    A source that only the second attempt asked, because `named` leaves it out, comes after all
    of them but for its best passage: the router judged that it does not hold this answer.
    """
    share = max(1, top_k // SHARE)
    placed: list[tuple[int, int, int, Passage]] = []
    for rung, (kind, passages) in enumerate(_distinct(outcomes)):
        sure = share if kind in required else 1
        for index, passage in enumerate(passages):
            if kind in ALWAYS_CONSULTED:
                turn = 1
            elif index < sure:
                turn = 0
            elif kind not in named:
                turn = 4
            else:
                turn = 2 if index < share else 3
            placed.append((turn, rung, index, passage))
    taken = sorted(placed, key=lambda each: each[:3])[:top_k]
    return tuple(each[3] for each in sorted(taken, key=lambda each: each[1:3]))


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


async def _consult(registration: Registration, request: SourceRequest) -> SourceOutcome:
    """One rung, with the protocol's promise not to raise backed by an actual guard.

    A rung is contracted to report `error` rather than raise (`sources.Source`), and this
    catches the case where one does anyway. It is not defensive padding: the sources are
    independently implemented, several are third-party clients, and one of them raising must
    cost the turn that rung rather than the answer.
    """
    try:
        outcome = await registration.source.search(request)
    except Exception:
        logger.warning(
            "Retrieval source raised; recorded as error and the descent continues",
            exc_info=True,
            extra={"retrieval_source": registration.kind.value},
        )
        outcome = SourceOutcome(source=registration.kind, rung=0, state=CapabilityState.ERROR)
    return replace(outcome, rung=registration.rung)


def _skipped(registration: Registration, reason: NotCheckedReason) -> SourceOutcome:
    return SourceOutcome(
        source=registration.kind,
        rung=registration.rung,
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


__all__ = ["MINIMUM_RUNG_SECONDS", "SECOND_ATTEMPT_SECONDS", "Grounding", "descend", "recover"]
