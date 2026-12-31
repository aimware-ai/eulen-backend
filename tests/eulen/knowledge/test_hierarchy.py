"""§10.1.1's descent, and §10.11's capability states (§32.44, §32.71).

Phase 7's verification items, in order:

- *Hierarchy descent: a forced `absent` on the top rung falls through and records why.*
- *A forced `error` is not reported as `empty`.*

Everything else here guards the same property from a different side: **no rung's failure is
the turn's failure**, and every rung — walked or skipped — leaves a record saying what
happened to it.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any

import pytest

from config import Environment, load_settings
from eulen.knowledge import retrieval
from eulen.knowledge.external.credibility import CredibilitySignals, Linked
from eulen.knowledge.models import CapabilityState, NotCheckedReason
from eulen.knowledge.passages import Passage
from eulen.knowledge.scope import Scope, ScopeKind
from eulen.knowledge.sources import (
    ALWAYS_CONSULTED,
    DEFAULT_HIERARCHY,
    DescentBudget,
    DuplicateSourceError,
    SourceKind,
    SourceOutcome,
    SourceRegistry,
    SourceRequest,
    UnavailableSource,
    UnknownSourceError,
    default_rung,
    selected,
)


def passage(label: str, kind: SourceKind, *, document_id: uuid.UUID | None = None) -> Passage:
    return Passage(
        chunk_id=uuid.uuid4(),
        document_id=document_id if document_id is not None else uuid.uuid4(),
        document_title=label,
        text=f"{label} body",
        disclosure=kind.disclosure,
        score=1.0,
    )


@dataclass
class Stub:
    """A rung that answers however a test needs it to."""

    kind: SourceKind
    state: CapabilityState = CapabilityState.OK
    count: int = 1
    raises: bool = False
    document_ids: tuple[uuid.UUID, ...] = ()
    """Pins specific `document_id`s onto the produced passages, one per index up to
    `count`; a passage beyond the given ids falls back to a fresh random one. Exists only
    for the cross-rung deduplication tests, which need two different `Stub`s to agree on
    what "the same document" means — every other test is indifferent to the actual value
    and leaves this empty."""
    stepped_aside: NotCheckedReason | None = None
    """Why the rung declined from inside its own `search`; `state` is then `NOT_CHECKED`."""
    uses_all_its_time: bool = False
    """Whether it ends in `error` only once the time it was given has run out, as a rung whose
    vendor does not answer does."""
    meets: asyncio.Barrier | None = None
    """Answers only once every rung that shares it has been asked."""
    then: Stub | None = None
    """What answers from the second time this rung is asked."""
    consulted: list[SourceRequest] = field(default_factory=list)
    let_go: bool = False
    """Whether a cancelled search was let finish what it does last."""

    def available(self) -> bool:
        return True

    async def search(self, request: SourceRequest) -> SourceOutcome:
        self.consulted.append(request)
        if self.then is not None and len(self.consulted) > 1:
            return await self.then.search(request)
        if self.meets is not None:
            await self.meets.wait()
        if self.uses_all_its_time:
            try:
                await asyncio.sleep(request.deadline_seconds)
            finally:
                await asyncio.sleep(0)
                self.let_go = True
            return SourceOutcome(source=self.kind, rung=0, state=CapabilityState.ERROR)
        if self.raises:
            raise RuntimeError("this rung is broken")
        passages = (
            tuple(
                passage(
                    f"{self.kind.value}-{index}",
                    self.kind,
                    document_id=(
                        self.document_ids[index] if index < len(self.document_ids) else None
                    ),
                )
                for index in range(self.count)
            )
            if self.state is CapabilityState.OK
            else ()
        )
        return SourceOutcome(
            source=self.kind,
            rung=0,
            state=self.state,
            passages=passages,
            not_checked_reason=self.stepped_aside,
        )


@dataclass
class Titled(Stub):
    """A rung that found one passage, of a document with this title."""

    title: str = ""
    text: str = ""

    async def search(self, request: SourceRequest) -> SourceOutcome:
        found = (replace(passage(self.title, self.kind), text=self.text),)
        return SourceOutcome(source=self.kind, rung=0, state=CapabilityState.OK, passages=found)


def request(**overrides: Any) -> SourceRequest:
    base: dict[str, Any] = {
        "query": "how does mitosis work",
        "language": "en",
        "embedding": None,
        "wanted": 8,
        "deadline_seconds": 5.0,
    }
    base.update(overrides)
    return SourceRequest(**base)


def budget(rungs: int = 5, seconds: float = 5.0) -> DescentBudget:
    return DescentBudget(rung_ceiling=rungs, seconds=seconds)


async def walk(registry: SourceRegistry, **kwargs: Any) -> retrieval.Grounding:
    """One descent. Whatever the descent itself does not take is a field of the request."""
    bounds = kwargs.pop("budget", budget())
    eligible = kwargs.pop("eligible", None)
    top_k = kwargs.pop("top_k", 8)
    named = {key: kwargs.pop(key) for key in ("required",) if key in kwargs}
    return await retrieval.descend(
        registry, request=request(**kwargs), budget=bounds, eligible=eligible, top_k=top_k, **named
    )


def registry_of(*sources: Any) -> SourceRegistry:
    registry = SourceRegistry()
    for source in sources:
        registry.register(source)
    return registry


def counted(grounding: retrieval.Grounding) -> dict[str, int]:
    """How many passages each kind of source has in the answer."""
    return {
        kind.value: held
        for kind in SourceKind
        if (held := sum(p.disclosure == kind.disclosure for p in grounding.passages))
    }


def outcome_of(grounding: retrieval.Grounding, kind: SourceKind) -> SourceOutcome:
    [found] = [each for each in grounding.consultation.outcomes if each.source is kind]
    return found


# ------------------------------------------------------------ the ordering itself ---


def test_the_default_ordering_puts_the_book_library_first() -> None:
    """The one rung §10.1.1 fixes by founder decision (2026-08-21); the rest is §32.71's
    and is tunable against §10.13's harness."""
    assert DEFAULT_HIERARCHY[0] == (SourceKind.BOOK_LIBRARY, 1)
    assert default_rung(SourceKind.WEB_SEARCH) == 5


def test_registration_order_does_not_decide_the_walk() -> None:
    """§10.1.1 requirement 1: the hierarchy is configuration, not control flow — so a
    registry filled backwards walks forwards."""
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.WEB_SEARCH))
    registry.register(Stub(SourceKind.BOOK_LIBRARY))

    assert [entry.kind for entry in registry.ordered()] == [
        SourceKind.BOOK_LIBRARY,
        SourceKind.WEB_SEARCH,
    ]


def test_registering_one_kind_twice_is_a_programming_error() -> None:
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.ACADEMIC))

    with pytest.raises(DuplicateSourceError):
        registry.register(Stub(SourceKind.ACADEMIC))


def test_every_source_kind_has_a_decided_priority() -> None:
    """The table and the enum are the same five, and adding a member without a rung is
    what `UnknownSourceError` refuses — appending an unknown source to the bottom would be
    the registry deciding a question §32.71 reserves for the hierarchy table."""
    assert {kind for kind, _ in DEFAULT_HIERARCHY} == set(SourceKind)
    assert sorted(rung for _, rung in DEFAULT_HIERARCHY) == [1, 2, 3, 4, 5]
    assert UnknownSourceError(SourceKind.WEB_SEARCH).kind is SourceKind.WEB_SEARCH


# --------------------------------------------------------------------- the descent ---


async def test_an_absent_top_rung_falls_through_and_records_why() -> None:
    """Phase 7's verification item. `absent` is a fallback trigger, not a terminal
    condition (§10.1.1)."""
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.BOOK_LIBRARY, state=CapabilityState.ABSENT))
    registry.register(Stub(SourceKind.PERSONAL_MATERIAL, count=2))

    grounding = await walk(registry)

    assert [(outcome.source, outcome.state) for outcome in grounding.consultation.outcomes] == [
        (SourceKind.BOOK_LIBRARY, CapabilityState.ABSENT),
        (SourceKind.PERSONAL_MATERIAL, CapabilityState.OK),
    ]
    assert len(grounding.passages) == 2


async def test_a_forced_error_is_never_reported_as_empty() -> None:
    """Phase 7's second verification item, and §32.44's whole reason for existing:
    telling a student their coursework lacks something when a source timed out is a false
    statement about their coursework."""
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.BOOK_LIBRARY, raises=True))
    registry.register(Stub(SourceKind.PERSONAL_MATERIAL, state=CapabilityState.EMPTY))

    grounding = await walk(registry)

    assert grounding.consultation.errored() == (SourceKind.BOOK_LIBRARY,)
    assert [(outcome.source, outcome.state) for outcome in grounding.consultation.outcomes] == [
        (SourceKind.BOOK_LIBRARY, CapabilityState.ERROR),
        (SourceKind.PERSONAL_MATERIAL, CapabilityState.EMPTY),
    ]


async def test_a_rung_that_raises_does_not_fail_the_turn() -> None:
    """Several rungs will be third-party clients in Phase 8, and one of them raising must
    cost the turn that rung rather than the answer."""
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.BOOK_LIBRARY, raises=True))
    registry.register(Stub(SourceKind.PERSONAL_MATERIAL, count=3))

    grounding = await walk(registry)

    assert len(grounding.passages) == 3


async def test_descent_stops_at_the_first_rung_that_satisfies_the_turn() -> None:
    """§10.1.1: "descent stops at the first rung that satisfies the turn" — and the rungs
    beneath it are recorded as satisfied rather than as unaffordable."""
    below = Stub(SourceKind.PERSONAL_MATERIAL)
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.BOOK_LIBRARY, count=8))
    registry.register(below)

    grounding = await walk(registry, top_k=8)

    assert below.consulted == []
    outcome = next(
        entry
        for entry in grounding.consultation.outcomes
        if entry.source is SourceKind.PERSONAL_MATERIAL
    )
    assert outcome.not_checked_reason is NotCheckedReason.SATISFIED_HIGHER


async def test_a_thin_rung_is_topped_up_by_the_next_one() -> None:
    """Accumulation rather than replacement: an answer grounded half in course material and
    half in a paper is an answer that says so passage by passage (§22.4)."""
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.BOOK_LIBRARY, count=2))
    registry.register(Stub(SourceKind.PERSONAL_MATERIAL, count=6))

    grounding = await walk(registry, top_k=8)

    assert len(grounding.passages) == 8
    assert {passage.disclosure for passage in grounding.passages} == {
        SourceKind.BOOK_LIBRARY.disclosure,
        SourceKind.PERSONAL_MATERIAL.disclosure,
    }


async def test_accumulation_does_not_duplicate_one_document_across_two_rungs() -> None:
    """**§33.1 item 6.** Rung 3 and rung 4 can both surface the same DOI-identified paper
    in one turn — rung 4 is only ever consulted because rung 3 did not already fill
    `top_k`, which is precisely the situation where rung 3's own candidate set was thin
    enough to plausibly have missed something rung 4 also found. Without cross-rung
    deduplication, one paper could be cited twice under two numbers in a single answer.
    """
    shared = uuid.uuid4()
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.ACADEMIC, count=1, document_ids=(shared,)))
    registry.register(Stub(SourceKind.PAPER_PASSAGES, count=2, document_ids=(shared, uuid.uuid4())))

    grounding = await walk(registry, top_k=8)

    # Three passages were offered across the two rungs; only two distinct documents.
    assert len(grounding.passages) == 2
    assert len({passage.document_id for passage in grounding.passages}) == 2
    # The higher-priority rung's copy of the shared document is the one kept.
    kept = next(p for p in grounding.passages if p.document_id == shared)
    assert kept.disclosure == SourceKind.ACADEMIC.disclosure


async def test_a_paper_the_two_paper_sources_stored_apart_is_cited_once() -> None:
    """Asked together (§32.161), each may store one paper before it can see that the other has,
    under a DOI and under a PMID: two documents, one title and the same words, which one index may
    print differently or cut short. A page of that name is no paper."""
    registry = SourceRegistry()
    for kind, title, words in (
        (SourceKind.ACADEMIC, "Sleep and Memory: a Review", "Sleep helps memory. It is long."),
        (SourceKind.PAPER_PASSAGES, "Sleep and memory - a review.", "Sleep  helps memory."),
        (SourceKind.WEB_SEARCH, "Sleep and Memory: a Review", "Sleep helps memory."),
    ):
        registry.register(Titled(kind, title=title, text=words))

    grounding = await walk(registry)

    assert [p.disclosure for p in grounding.passages] == [
        SourceKind.ACADEMIC.disclosure,
        SourceKind.WEB_SEARCH.disclosure,
    ]


@pytest.mark.parametrize("title", ["Introduction", "Editorial", "Sleep and Memory: a Review"])
async def test_two_papers_that_only_share_a_title_are_both_cited(title: str) -> None:
    """Two editorials, two chapters called "Introduction", or a paper and its correction."""
    registry = SourceRegistry()
    registry.register(Titled(SourceKind.ACADEMIC, title=title, text="Sleep helps memory."))
    registry.register(
        Titled(SourceKind.PAPER_PASSAGES, title=title, text="We correct the dose given in Table 2.")
    )

    grounding = await walk(registry)

    assert len(grounding.passages) == 2


async def test_a_rung_fully_absorbed_by_deduplication_does_not_satisfy_the_turn() -> None:
    """If every passage a rung offered turned out to be a document a higher rung already
    contributed, that rung added nothing new — the descent must keep looking rather than
    believe `top_k` was reached by passages that were never actually added."""
    shared = tuple(uuid.uuid4() for _ in range(3))
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.BOOK_LIBRARY, count=3, document_ids=shared))
    registry.register(Stub(SourceKind.ACADEMIC, count=3, document_ids=shared))
    registry.register(Stub(SourceKind.PAPER_PASSAGES, count=2))

    grounding = await walk(registry, top_k=5)

    assert len(grounding.passages) == 5
    consulted = {outcome.source for outcome in grounding.consultation.outcomes}
    assert SourceKind.PAPER_PASSAGES in consulted


async def test_the_rung_ceiling_bounds_the_descent(caplog: pytest.LogCaptureFixture) -> None:
    """§10.1.1 requirement 2: a deployment can stop the walk sooner than the turn would."""
    registry = SourceRegistry()
    for kind, _ in DEFAULT_HIERARCHY:
        registry.register(Stub(kind, state=CapabilityState.EMPTY))

    grounding = await walk(registry, budget=budget(rungs=2))

    reasons = [outcome.not_checked_reason for outcome in grounding.consultation.outcomes]
    assert reasons.count(NotCheckedReason.RUNG_CEILING_REACHED) == 3


async def test_a_question_that_needs_papers_still_reaches_the_web_when_it_is_short() -> None:
    """The course books and the student's own files are asked on every turn. With the shipped
    ceiling they no longer use up the places of the sources the router chose."""
    web = Stub(SourceKind.WEB_SEARCH)
    registry = SourceRegistry()
    for kind, _ in DEFAULT_HIERARCHY[:-1]:
        registry.register(Stub(kind, state=CapabilityState.EMPTY))
    registry.register(web)

    grounding = await walk(
        registry,
        budget=budget(rungs=load_settings(Environment.TEST).retrieval_rung_ceiling),
        eligible=(SourceKind.ACADEMIC, SourceKind.PAPER_PASSAGES, SourceKind.WEB_SEARCH),
    )

    assert len(web.consulted) == 1
    assert grounding.is_grounded


async def test_a_rung_that_steps_aside_does_not_use_up_the_ceiling() -> None:
    """In a shared thread the student's own rung is not read. It was not asked, so the rung
    beneath it still gets its turn."""
    academic = Stub(SourceKind.ACADEMIC)
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.BOOK_LIBRARY, state=CapabilityState.EMPTY))
    registry.register(
        Stub(
            SourceKind.PERSONAL_MATERIAL,
            state=CapabilityState.NOT_CHECKED,
            stepped_aside=NotCheckedReason.SHARED_THREAD,
        )
    )
    registry.register(academic)

    await walk(registry, budget=budget(rungs=2))

    assert len(academic.consulted) == 1


async def test_an_exhausted_deadline_skips_the_remaining_rungs_for_budget() -> None:
    """The other bound. A rung skipped for time is recorded as such rather than as an
    `error`, so §25.3 reads a capacity problem as a capacity problem."""
    registry = SourceRegistry()
    for kind, _ in DEFAULT_HIERARCHY[:3]:
        registry.register(Stub(kind, state=CapabilityState.EMPTY))

    grounding = await retrieval.descend(
        registry,
        request=request(),
        budget=DescentBudget(rung_ceiling=5, seconds=0.0),
        eligible=None,
        top_k=8,
    )

    assert {outcome.not_checked_reason for outcome in grounding.consultation.outcomes} == {
        NotCheckedReason.BUDGET_EXHAUSTED
    }


# ---------------------------------------------------------------- what was skipped ---


async def test_an_unavailable_rung_is_recorded_rather_than_omitted() -> None:
    """An absent registration produces no row, so nothing records that
    Eulen has no academic source stack — which is the regression §10.1.1 requirement 3
    exists to keep distinguishable from a model regression."""
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.BOOK_LIBRARY, state=CapabilityState.EMPTY))
    registry.register(UnavailableSource(kind=SourceKind.ACADEMIC))

    grounding = await walk(registry)

    outcome = next(
        entry for entry in grounding.consultation.outcomes if entry.source is SourceKind.ACADEMIC
    )
    assert outcome.state is CapabilityState.NOT_CHECKED
    assert outcome.not_checked_reason is NotCheckedReason.SOURCE_UNAVAILABLE


async def test_an_unavailable_rung_is_never_searched() -> None:
    """`UnavailableSource.search` raises rather than returning nothing, because a rung that
    answered "nothing found" when it was never asked is `not_checked` reported as `empty`
    one layer down."""
    with pytest.raises(RuntimeError):
        await UnavailableSource(kind=SourceKind.WEB_SEARCH).search(request())


async def test_a_source_the_router_did_not_select_is_recorded_as_such() -> None:
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.BOOK_LIBRARY, state=CapabilityState.EMPTY))
    registry.register(Stub(SourceKind.WEB_SEARCH))

    grounding = await walk(registry, eligible=[SourceKind.BOOK_LIBRARY])

    outcome = next(
        entry for entry in grounding.consultation.outcomes if entry.source is SourceKind.WEB_SEARCH
    )
    assert outcome.not_checked_reason is NotCheckedReason.ROUTER_DID_NOT_SELECT


async def test_the_router_cannot_narrow_away_the_internal_rungs() -> None:
    """[DECIDED — founder, 2026-10-21] A classification that named only the academic stack
    still reads the book library and the student's own material first: §10.1.1 falls back
    when the material is not found, and an unread rung has found nothing out. On the
    2026-10-20 gold generation the router left the book library unread on 179 of 211 turns."""
    library = Stub(SourceKind.BOOK_LIBRARY, state=CapabilityState.EMPTY)
    own = Stub(SourceKind.PERSONAL_MATERIAL, state=CapabilityState.ABSENT)
    academic = Stub(SourceKind.ACADEMIC)
    web = Stub(SourceKind.WEB_SEARCH)
    registry = SourceRegistry()
    for source in (library, own, academic, web):
        registry.register(source)

    grounding = await walk(registry, eligible=[SourceKind.ACADEMIC])

    states = {outcome.source: outcome for outcome in grounding.consultation.outcomes}
    assert len(library.consulted) == len(own.consulted) == len(academic.consulted) == 1
    assert states[SourceKind.BOOK_LIBRARY].state is CapabilityState.EMPTY
    assert states[SourceKind.PERSONAL_MATERIAL].state is CapabilityState.ABSENT
    assert states[SourceKind.WEB_SEARCH].not_checked_reason is (
        NotCheckedReason.ROUTER_DID_NOT_SELECT
    )
    assert web.consulted == []


@pytest.mark.parametrize("kind", [ScopeKind.LIBRARY_ITEM, ScopeKind.ATTACHMENT])
async def test_a_file_the_student_named_is_the_only_thing_searched(kind: ScopeKind) -> None:
    """§10.6: the turn answers from that file. One that has little on the question is not topped
    up from papers and the web, whatever the classification named."""
    registry = SourceRegistry()
    for each, _ in DEFAULT_HIERARCHY:
        registry.register(Stub(each, state=CapabilityState.EMPTY))

    grounding = await walk(
        registry,
        eligible=[SourceKind.ACADEMIC, SourceKind.WEB_SEARCH],
        scope=Scope(kind=kind, ids=(uuid.uuid4(),)),
    )

    reasons = {
        outcome.source: outcome.not_checked_reason for outcome in grounding.consultation.outcomes
    }
    assert reasons == {
        SourceKind.BOOK_LIBRARY: None,
        SourceKind.PERSONAL_MATERIAL: None,
        SourceKind.ACADEMIC: NotCheckedReason.SCOPE_EXCLUDED,
        SourceKind.PAPER_PASSAGES: NotCheckedReason.SCOPE_EXCLUDED,
        SourceKind.WEB_SEARCH: NotCheckedReason.SCOPE_EXCLUDED,
    }


@pytest.mark.parametrize(
    "scope",
    [
        Scope(kind=ScopeKind.COURSE, ids=(uuid.uuid4(),)),
        Scope(kind=ScopeKind.COURSE_CONTEXT),
        Scope(kind=ScopeKind.DOCUMENT, ids=(uuid.uuid4(),)),
    ],
    ids=["course", "course_context", "document"],
)
async def test_what_a_conversation_is_about_leaves_every_source_in_reach(scope: Scope) -> None:
    """A course, or what the student studies, says which material is preferred, and a Writer
    document is the student's own writing. None names a file to answer from, so papers and the
    web still answer what the material does not."""
    academic = Stub(SourceKind.ACADEMIC)
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.BOOK_LIBRARY, state=CapabilityState.EMPTY))
    registry.register(academic)

    await walk(registry, scope=scope)

    assert len(academic.consulted) == 1


def test_the_internal_rungs_are_exactly_the_two_with_no_vendor_behind_them() -> None:
    """The router still narrows every rung that spends a vendor's quota or money."""
    assert {SourceKind.BOOK_LIBRARY, SourceKind.PERSONAL_MATERIAL} == ALWAYS_CONSULTED


def test_a_classification_that_did_not_answer_means_every_source() -> None:
    """§10.2's classifier decides whether a turn needs grounding at all; once it has said
    yes and failed to narrow, narrowing to nothing would convert a lost optimisation into a
    lost answer."""
    registered = frozenset({SourceKind.BOOK_LIBRARY, SourceKind.ACADEMIC})

    assert selected(None, registered) == registered
    assert selected([], registered) == {SourceKind.BOOK_LIBRARY}
    assert selected([SourceKind.ACADEMIC], registered) == registered


def test_an_outcome_that_was_not_checked_must_say_why() -> None:
    """A skipped rung with no reason is a rung whose absence nobody can explain."""
    with pytest.raises(ValueError):
        SourceOutcome(source=SourceKind.ACADEMIC, rung=3, state=CapabilityState.NOT_CHECKED)


def test_a_consulted_outcome_may_not_carry_a_skip_reason() -> None:
    """The mirror image, and the same defect: a row that looks informative and is not."""
    with pytest.raises(ValueError):
        SourceOutcome(
            source=SourceKind.ACADEMIC,
            rung=3,
            state=CapabilityState.EMPTY,
            not_checked_reason=NotCheckedReason.BUDGET_EXHAUSTED,
        )


# --------------------------------------------------------------- what the model sees ---


async def test_only_consulted_rungs_are_described_to_the_model() -> None:
    """A skipped rung has nothing to say about whether the material exists, and listing
    five of them would spend tokens describing Eulen's own plumbing (§26.3)."""
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.BOOK_LIBRARY, state=CapabilityState.EMPTY))
    registry.register(UnavailableSource(kind=SourceKind.ACADEMIC))

    grounding = await walk(registry)

    assert grounding.states() == ((SourceKind.BOOK_LIBRARY.disclosure, CapabilityState.EMPTY),)


async def test_an_ungrounded_turn_records_nothing() -> None:
    """§10.2 said no retrieval was needed, so there are no rungs to report on — and five
    `not_checked` rows about a decision nobody acted on would make §25.3's distribution
    mostly noise about greetings."""
    grounding = retrieval.Grounding(needed=False)

    assert grounding.consultation.outcomes == ()
    assert grounding.states() == ()


async def test_one_rung_may_ground_a_turn_on_several_passages_of_one_document() -> None:
    """A question about one textbook is answered from that textbook's passages, plural.

    The deduplication above is between rungs. Applied inside a rung it kept one passage per
    document, so a turn scoped to a single upload was grounded on one passage however many
    the ranking had chosen, and the descent then walked on to fill the gap from elsewhere.
    """
    book = uuid.uuid4()
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.BOOK_LIBRARY, count=8, document_ids=(book,) * 8))
    lower = Stub(SourceKind.ACADEMIC)
    registry.register(lower)

    grounding = await walk(registry)

    assert len(grounding.passages) == 8
    assert {passage.document_id for passage in grounding.passages} == {book}
    assert lower.consulted == []


async def test_a_lower_rung_adds_nothing_from_a_document_a_higher_one_gave() -> None:
    """The cross-rung half still holds where the lower rung brings several passages of it."""
    shared = uuid.uuid4()
    registry = SourceRegistry()
    registry.register(Stub(SourceKind.ACADEMIC, count=2, document_ids=(shared, shared)))
    registry.register(Stub(SourceKind.PAPER_PASSAGES, count=3, document_ids=(shared, shared)))

    grounding = await walk(registry)

    assert [p.document_title for p in grounding.passages] == [
        "academic-0",
        "academic-1",
        "paper_passages-2",
    ]


# --------------------------------------------------- the outside sources, together ---


async def test_two_outside_sources_that_never_answer_leave_the_web_its_time() -> None:
    """**The defect: one deadline, spent in turn.** On 13 of the 18 searched answers of
    2026-12-28 to 30 the two paper sources used all eight seconds and the web was never asked."""
    web = Stub(SourceKind.WEB_SEARCH, count=3)
    started = time.monotonic()

    grounding = await walk(
        registry_of(
            Stub(SourceKind.BOOK_LIBRARY, state=CapabilityState.ABSENT),
            Stub(SourceKind.ACADEMIC, uses_all_its_time=True),
            Stub(SourceKind.PAPER_PASSAGES, uses_all_its_time=True),
            web,
        ),
        budget=budget(seconds=0.6),
    )

    assert counted(grounding) == {"web_search": 3}
    assert [each.deadline_seconds for each in web.consulted] == [pytest.approx(0.6, abs=0.2)]
    assert outcome_of(grounding, SourceKind.ACADEMIC).state is CapabilityState.ERROR
    assert outcome_of(grounding, SourceKind.PAPER_PASSAGES).state is CapabilityState.ERROR
    assert time.monotonic() - started < 1.1


async def test_the_outside_sources_are_asked_at_the_same_time() -> None:
    """Each waits for the other two, so asked in turn the first would never answer."""
    together = asyncio.Barrier(3)
    kinds = (SourceKind.ACADEMIC, SourceKind.PAPER_PASSAGES, SourceKind.WEB_SEARCH)

    grounding = await asyncio.wait_for(
        walk(registry_of(*(Stub(kind, meets=together) for kind in kinds))), timeout=5
    )

    assert counted(grounding) == {kind.value: 1 for kind in kinds}


async def test_a_required_source_is_asked_though_the_material_already_fills_the_answer() -> None:
    """A question about current events is not answered by eight passages of a course book."""
    academic, web = Stub(SourceKind.ACADEMIC), Stub(SourceKind.WEB_SEARCH, count=8)

    grounding = await walk(
        registry_of(Stub(SourceKind.BOOK_LIBRARY, count=8), academic, web),
        required=frozenset({SourceKind.WEB_SEARCH}),
    )

    assert academic.consulted == []
    assert counted(grounding) == {"book_library": 6, "web_search": 2}


async def test_a_named_file_shuts_out_a_required_source_and_the_second_attempt() -> None:
    web = Stub(SourceKind.WEB_SEARCH)

    grounding = await walk(
        registry_of(Stub(SourceKind.PERSONAL_MATERIAL, state=CapabilityState.EMPTY), web),
        required=frozenset({SourceKind.WEB_SEARCH}),
        scope=Scope(kind=ScopeKind.LIBRARY_ITEM, ids=(uuid.uuid4(),)),
        hint="mitosis",
    )

    assert web.consulted == []
    assert outcome_of(grounding, SourceKind.WEB_SEARCH).not_checked_reason is (
        NotCheckedReason.SCOPE_EXCLUDED
    )


@pytest.mark.parametrize(
    ("internal", "expected"),
    [
        (0, {"academic": 4, "paper_passages": 2, "web_search": 2}),
        (7, {"book_library": 5, "academic": 1, "paper_passages": 1, "web_search": 1}),
    ],
)
async def test_every_source_that_found_something_keeps_a_place(
    internal: int, expected: dict[str, int]
) -> None:
    """Priority fills the answer, and what the web found is not cut because papers were found."""
    grounding = await walk(
        registry_of(
            Stub(SourceKind.BOOK_LIBRARY, count=internal),
            Stub(SourceKind.ACADEMIC, count=8),
            Stub(SourceKind.PAPER_PASSAGES, count=8),
            Stub(SourceKind.WEB_SEARCH, count=8),
        )
    )

    assert counted(grounding) == expected
    # In the hierarchy's order, each source's own best first.
    assert [p.document_title for p in grounding.passages] == [
        f"{kind}-{index}" for kind, held in expected.items() for index in range(held)
    ]


async def test_a_stop_lets_every_outside_source_finish_what_it_does_last() -> None:
    """A web search settles or releases what it was admitted for as it is cancelled."""
    asked = [
        Stub(kind, uses_all_its_time=True)
        for kind in (SourceKind.ACADEMIC, SourceKind.PAPER_PASSAGES, SourceKind.WEB_SEARCH)
    ]
    walking = asyncio.create_task(walk(registry_of(*asked), budget=budget(seconds=30)))
    await asyncio.sleep(0.05)

    walking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await walking

    assert [each.let_go for each in asked] == [True, True, True]


# ----------------------------------------------------------------- the second attempt ---


async def test_a_question_nothing_answered_is_asked_once_more_in_other_words() -> None:
    academic = Stub(SourceKind.ACADEMIC, state=CapabilityState.EMPTY)
    web = Stub(
        SourceKind.WEB_SEARCH,
        state=CapabilityState.EMPTY,
        then=Stub(SourceKind.WEB_SEARCH, count=2),
    )

    grounding = await walk(
        registry_of(Stub(SourceKind.BOOK_LIBRARY, state=CapabilityState.EMPTY), academic, web),
        translated_terms=("mitosis", "cell division"),
        hint="how mitosis works",
    )

    assert [(each.query, each.hint) for each in web.consulted] == [
        ("how does mitosis work", "how mitosis works"),
        ("mitosis cell division", None),
    ]
    # Both know which vendors have failed the turn, so that one is not counted against twice.
    assert web.consulted[0].unanswered is web.consulted[1].unanswered
    assert len(academic.consulted) == 2
    assert counted(grounding) == {"web_search": 2}
    # One record for each source, whichever attempt answered.
    assert [(each.source, each.state) for each in grounding.consultation.outcomes] == [
        (SourceKind.BOOK_LIBRARY, CapabilityState.EMPTY),
        (SourceKind.ACADEMIC, CapabilityState.EMPTY),
        (SourceKind.WEB_SEARCH, CapabilityState.OK),
    ]


async def test_without_english_words_the_topic_and_the_question_change_places() -> None:
    web = Stub(SourceKind.WEB_SEARCH, state=CapabilityState.EMPTY)

    await walk(registry_of(web), hint="mitosis")

    assert [(each.query, each.hint) for each in web.consulted] == [
        ("how does mitosis work", "mitosis"),
        ("mitosis", "how does mitosis work"),
    ]


async def test_a_question_in_arabic_is_asked_of_the_web_again_in_english() -> None:
    """The first attempt asked the web in the student's own words and the paper sources in the
    English ones, so asking a paper source that answered again would be the same question."""
    academic = Stub(SourceKind.ACADEMIC, state=CapabilityState.EMPTY)
    papers = Stub(SourceKind.PAPER_PASSAGES, raises=True)
    web = Stub(SourceKind.WEB_SEARCH, state=CapabilityState.EMPTY)

    await walk(
        registry_of(academic, papers, web),
        query="كيف يحدث الانقسام المتساوي؟",
        language="ar",
        hint="الانقسام المتساوي",
        translated_terms=("mitosis",),
    )

    assert len(academic.consulted) == 1
    assert len(papers.consulted) == 2  # it failed, so what it holds is not known
    assert [(each.query, each.language) for each in web.consulted] == [
        ("كيف يحدث الانقسام المتساوي؟", "ar"),
        ("mitosis", "en"),
    ]


async def test_a_source_the_router_left_out_takes_only_what_the_others_leave() -> None:
    """Measured 2026-12-31: a question about a university's admission average, for the web, was
    given six passages of papers and two of the web's nine."""
    web = Stub(
        SourceKind.WEB_SEARCH,
        state=CapabilityState.EMPTY,
        then=Stub(SourceKind.WEB_SEARCH, count=5),
    )

    grounding = await walk(
        registry_of(Stub(SourceKind.ACADEMIC, count=8), web),
        eligible=[SourceKind.WEB_SEARCH],
        hint="mitosis",
    )

    assert counted(grounding) == {"academic": 3, "web_search": 5}


async def test_the_second_attempt_reaches_a_source_the_router_left_out() -> None:
    academic = Stub(SourceKind.ACADEMIC, count=3)
    web = Stub(SourceKind.WEB_SEARCH, state=CapabilityState.EMPTY)

    grounding = await walk(
        registry_of(academic, web), eligible=[SourceKind.WEB_SEARCH], hint="mitosis"
    )

    assert counted(grounding) == {"academic": 3}
    assert outcome_of(grounding, SourceKind.ACADEMIC).state is CapabilityState.OK


@pytest.mark.parametrize(
    "reason",
    [
        NotCheckedReason.NOT_ENTITLED,
        NotCheckedReason.QUOTA_EXHAUSTED,
        NotCheckedReason.RATE_LIMITED,
    ],
)
async def test_a_source_that_may_not_be_asked_is_not_asked_a_second_time(
    reason: NotCheckedReason,
) -> None:
    web = Stub(SourceKind.WEB_SEARCH, state=CapabilityState.NOT_CHECKED, stepped_aside=reason)

    grounding = await walk(
        registry_of(Stub(SourceKind.ACADEMIC, state=CapabilityState.EMPTY), web), hint="mitosis"
    )

    assert len(web.consulted) == 1
    assert outcome_of(grounding, SourceKind.WEB_SEARCH).not_checked_reason is reason


@pytest.mark.parametrize(("found", "hint"), [(2, "mitosis"), (0, None), (0, "  ")])
async def test_there_is_no_second_attempt_with_enough_or_with_no_other_words(
    found: int, hint: str | None
) -> None:
    web = Stub(
        SourceKind.WEB_SEARCH,
        state=CapabilityState.OK if found else CapabilityState.EMPTY,
        count=found,
    )

    await walk(registry_of(web), hint=hint)

    assert len(web.consulted) == 1


async def test_a_source_that_failed_and_then_found_nothing_is_recorded_as_failed() -> None:
    """The first question was never answered, so `empty` would claim more than was learned."""
    web = Stub(
        SourceKind.WEB_SEARCH,
        state=CapabilityState.ERROR,
        then=Stub(SourceKind.WEB_SEARCH, state=CapabilityState.EMPTY),
    )

    grounding = await walk(registry_of(web), hint="mitosis")

    assert len(web.consulted) == 2
    assert outcome_of(grounding, SourceKind.WEB_SEARCH).state is CapabilityState.ERROR


@pytest.mark.parametrize(
    ("state", "asked"),
    [(CapabilityState.EMPTY, 1), (CapabilityState.OK, 1), (CapabilityState.ERROR, 2)],
)
async def test_the_web_is_not_charged_twice_for_the_same_search(
    state: CapabilityState, asked: int
) -> None:
    """The web is asked the topic, which can be the router's English words already. After an error
    nothing is known of the answer, so the same search is right."""
    web = Stub(SourceKind.WEB_SEARCH, state=state)
    academic = Stub(SourceKind.ACADEMIC, state=CapabilityState.EMPTY)

    await walk(
        registry_of(academic, web),
        query="What is osmosis?",
        hint="osmosis",
        translated_terms=("Osmosis",),
        about="Biology 101",
    )

    assert len(web.consulted) == asked
    assert len(academic.consulted) == 2  # it was asked the question, and not the topic alone


async def test_what_the_first_attempt_found_is_kept_beside_what_the_second_did() -> None:
    web = Stub(SourceKind.WEB_SEARCH, count=1, then=Stub(SourceKind.WEB_SEARCH, count=2))

    grounding = await walk(registry_of(web), hint="mitosis")

    assert len(web.consulted) == 2
    assert counted(grounding) == {"web_search": 3}


async def test_a_named_file_that_took_all_the_time_is_not_followed_by_a_search_outside() -> None:
    """The web is then recorded as out of time, which a second attempt would take as a reason to
    ask it."""
    web = Stub(SourceKind.WEB_SEARCH)

    grounding = await walk(
        registry_of(Stub(SourceKind.PERSONAL_MATERIAL, uses_all_its_time=True), web),
        budget=budget(seconds=0.3),
        scope=Scope(kind=ScopeKind.LIBRARY_ITEM, ids=(uuid.uuid4(),)),
        hint="mitosis",
    )

    assert outcome_of(grounding, SourceKind.WEB_SEARCH).not_checked_reason is (
        NotCheckedReason.BUDGET_EXHAUSTED
    )
    assert web.consulted == []


async def test_the_second_attempt_has_a_bound_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retrieval, "SECOND_ATTEMPT_SECONDS", 0.3)
    web = Stub(SourceKind.WEB_SEARCH, uses_all_its_time=True)
    started = time.monotonic()

    await walk(registry_of(web), hint="mitosis", budget=budget(seconds=0.6))

    assert [each.deadline_seconds for each in web.consulted] == [
        pytest.approx(0.6, abs=0.1),
        pytest.approx(0.3, abs=0.1),
    ]
    assert time.monotonic() - started < 1.5


@dataclass
class Papers(Stub):
    """A rung that gives one paper by its PMID, or only learns that the paper is retracted."""

    learns: bool = False
    given: uuid.UUID = field(default_factory=uuid.uuid4)
    after: asyncio.Event = field(default_factory=asyncio.Event)
    """What a rung that learns waits for, set once the paper has been given."""

    async def search(self, request: SourceRequest) -> SourceOutcome:
        paper = CredibilitySignals(doi="10.1/x", external_ids={"pmid": "31"})
        if self.learns:
            await self.after.wait()
            request.papers.learn(Linked(), [replace(paper, retracted=True)])
            return SourceOutcome(source=self.kind, rung=0, state=CapabilityState.EMPTY)
        request.papers.give(self.given, CredibilitySignals(external_ids={"pmid": "31"}))
        self.after.set()
        return SourceOutcome(
            source=self.kind,
            rung=0,
            state=CapabilityState.OK,
            passages=(passage("Withdrawn", self.kind, document_id=self.given),),
        )


@pytest.mark.parametrize("kind", [SourceKind.PAPER_PASSAGES, SourceKind.WEB_SEARCH])
async def test_a_paper_another_source_learns_is_retracted_reaches_no_answer(
    kind: SourceKind,
) -> None:
    """§32.40. Asked one after another, the second source read what the first had been told. Asked
    together, it can have answered already."""
    gives = Papers(kind)
    learns = Papers(SourceKind.ACADEMIC, learns=True, after=gives.after)

    grounding = await walk(registry_of(learns, gives))

    assert grounding.passages == ()
    assert outcome_of(grounding, kind).state is CapabilityState.EMPTY
    assert outcome_of(grounding, kind).passages == ()


async def test_a_retraction_the_second_attempt_learns_reaches_what_the_first_one_found() -> None:
    gives = Papers(SourceKind.PAPER_PASSAGES)
    learns = Stub(
        SourceKind.WEB_SEARCH,
        state=CapabilityState.EMPTY,
        then=Papers(SourceKind.WEB_SEARCH, learns=True, after=gives.after),
    )

    grounding = await walk(registry_of(gives, learns), hint="another way to say it")

    assert len(learns.consulted) == 2
    assert grounding.passages == ()
