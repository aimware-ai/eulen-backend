"""The source-priority hierarchy, as configuration rather than control flow (§10.1.1,
§32.71).

**The single most consequential structural principle in §10, and the reason it is a
registry rather than a sequence of `if` statements:** no source's absence, incompleteness
or unavailability is a failure, a blocker, or a degradation of the process. An incomplete
book library, an unset provider key, a silo that errors — each means
that source is unavailable and retrieval proceeds down the hierarchy.

§10.1.1 states three implementation requirements and none of them is optional. Each is
answered by something in this module:

1. **The hierarchy is configuration, not control flow.** `DEFAULT_HIERARCHY` below is a
   table of `(kind, priority)`; `SourceRegistry` holds whichever of them a deployment has
   an implementation and a health state for. *Nothing about a vendor's contractual status is
   reachable from a code path that would need editing to survive it* — an unavailable
   source is a registration whose `available()` answers `False`, and the descent skips it
   with a recorded reason.
2. **Descent is bounded by budget, not just by exhaustion.** `DescentBudget` carries the
   per-turn rung ceiling and the shared deadline, and it is passed to every rung so a
   Phase 8 source that spends real money can consult the same object rather than inventing
   its own bound.
3. **What was actually consulted is recorded per turn.** `SourceOutcome` carries a
   §10.11 capability state on *every* rung, walked or skipped, which is what
   `retrieval_events` is written from.

**Only "book library highest" is founder-decided.** The ordering beneath it is set here
and is tunable against §10.13's harness rather than fixed by fiat — which is why the
priorities are integers in a table a reader can edit and re-measure, not the order of
statements in a function.

**The honesty constraint travels with the hierarchy, unchanged.** Falling back is not the
same as pretending. `SourceKind.disclosure` below is the plain-language description each
rung's passages are labelled with in front of the model, so a general web result cannot
be presented as peer-reviewed literature (§22.4) — §10.1.1's tolerance for a missing
source is never tolerance for misrepresenting which one answered.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from eulen.knowledge.external.credibility import PapersMet
from eulen.knowledge.external.language import ENGLISH_SUBTAG, primary
from eulen.knowledge.models import CapabilityState, DocumentKind, NotCheckedReason
from eulen.knowledge.passages import Passage

if TYPE_CHECKING:
    from eulen.knowledge.names import Names


class SourceKind(StrEnum):
    """The five rungs of §10.1.1's default ordering.

    A closed enum in the application and **text in the database** (`retrieval_events.source`)
    — deliberately, and the asymmetry is requirement 1 above: registering a source when a
    contract lands must be a configuration change, and a native Postgres enum would make
    it an `ALTER TYPE` on the path of one.
    """

    BOOK_LIBRARY = "book_library"
    """§10.5's university+major → major → global silos. Highest by founder decision."""

    PERSONAL_MATERIAL = "personal_material"
    """The student's own Library items and attachments (§16.1), scoped to them."""

    ACADEMIC = "academic"
    """OpenAlex, DOAJ, PubMed/PMC, arXiv, Springer (§10.7, §10.8). Phase 8."""

    PAPER_PASSAGES = "paper_passages"
    """Firecrawl's research index (§10.9). Phase 8; redesigned §33.1 item 6.

    Abstract-level evidence from `search_papers` for every paper it finds, enriched with
    passage-level excerpts from `read_paper` for the few it also reads — not passage-level
    only, which is what this rung was before §33.1 item 6 found that `read_paper` yields a
    passage for roughly one paper in five and the rung was discarding the other four.
    """

    WEB_SEARCH = "web_search"
    """Only if the student has enabled it (§4.10.1, §10.9). Phase 8."""

    @property
    def disclosure(self) -> str:
        """How this rung's passages are described in front of the model (§22.4).

        **A non-academic source is never presented as an academic one, in either
        language** — the hard rule §22.4 states and §10.1.1 refuses to let the hierarchy
        erode. The label is the mechanism: the model is told what each passage actually is
        before it writes a sentence about it, so misrepresentation would require
        contradicting the text in front of it rather than merely failing to know.

        Plain description rather than the rung's name, because §26.3 forbids disclosing a
        retrieval tier and "rung 3" is exactly that. "Course material" is what the thing
        *is*; `book_library` is where Eulen keeps it.
        """
        return _DISCLOSURE[self]


_DISCLOSURE: Final[dict[SourceKind, str]] = {
    SourceKind.BOOK_LIBRARY: "course material",
    SourceKind.PERSONAL_MATERIAL: "the person's own material",
    SourceKind.ACADEMIC: "peer-reviewed or preprint literature",
    SourceKind.PAPER_PASSAGES: "a passage from an academic paper",
    SourceKind.WEB_SEARCH: "a general web page, not an academic source",
}
"""§22.4's rule, as the five strings the model actually reads.

The last entry is the one the rule exists for, and it says what it says on purpose: a web
result labelled neutrally would let a model reach for it as evidence in a sentence that
implies peer review.
"""

_KIND_DISCLOSURE: Final[dict[DocumentKind, str]] = {
    DocumentKind.BOOK: SourceKind.BOOK_LIBRARY.disclosure,
    DocumentKind.USER_UPLOAD: SourceKind.PERSONAL_MATERIAL.disclosure,
    DocumentKind.PAPER: SourceKind.ACADEMIC.disclosure,
    DocumentKind.WEB: SourceKind.WEB_SEARCH.disclosure,
}
"""What each kind of *document* is, in the same §22.4 words.

**Disclosure follows the document, not the rung that found it.** The two internal rungs
return documents by kind, so for a long time a rung's own disclosure was always the true
one. §10.6's explicit scope ends that: a turn scoped to a bookmarked source is answered by
whichever rung holds it, and a web page a student saved and scoped to is still a web page.
Deriving the label from the kind is what keeps a retrieved passage's description a fact
about the passage rather than about the plumbing that surfaced it.

Every entry reuses the rung string it replaced, so nothing already shipped is described
differently by this.
"""


PREPRINT_NOTE: Final = "a preprint, not peer reviewed"
"""What a preprint server's deposit is, in the words the model reads (§22.4).

The academic rung's own string says a passage is peer-reviewed *or* a preprint, which is true of
a result set and of no particular passage in it. A preprint is the one kind of academic passage
whose difference changes a sentence: it has not been through the review that "according to a
study" implies."""


def preprint_disclosure(held: str) -> str:
    """`held`, the description a preprint would otherwise be given, said as the preprint it is.

    The academic rung's generic string is settled outright by a known preprint, so it is
    replaced. Any other string is already specific — "the abstract of an academic paper" is
    the form that says an abstract is not a body passage (§10.8) — and keeps what it says, with
    the note added.
    """
    if held == _DISCLOSURE[SourceKind.ACADEMIC]:
        return PREPRINT_NOTE
    return f"{held} ({PREPRINT_NOTE})"


def disclosure_for(kind: DocumentKind, *, default: str, preprint: bool = False) -> str:
    """The §22.4 description for a document of `kind`, or `default` where the kind has none.

    `default` is the rung's own disclosure, so a kind this table does not name is described
    exactly as it was before the table existed. `preprint` is the document's own fact
    (`corpus_documents.preprint`) and applies to a paper only: it is what makes a preprint
    described as one whichever rung finds it, including the personal-material rung serving a
    paper the student saved.
    """
    described = _KIND_DISCLOSURE.get(kind, default)
    if preprint and kind is DocumentKind.PAPER:
        return preprint_disclosure(described)
    return described


DEFAULT_HIERARCHY: Final[tuple[tuple[SourceKind, int], ...]] = (
    (SourceKind.BOOK_LIBRARY, 1),
    (SourceKind.PERSONAL_MATERIAL, 2),
    (SourceKind.ACADEMIC, 3),
    (SourceKind.PAPER_PASSAGES, 4),
    (SourceKind.WEB_SEARCH, 5),
)
"""§10.1.1's default ordering, verbatim.

**Only rung 1 is founder-decided** (2026-08-21). Rungs 2 through 5 are set by §32.71 and
are explicitly tunable against §10.13's harness — so this is a table that gets re-measured
rather than a decision that gets re-argued.
"""

ALWAYS_CONSULTED: Final[frozenset[SourceKind]] = frozenset(
    {SourceKind.BOOK_LIBRARY, SourceKind.PERSONAL_MATERIAL}
)
"""The internal rungs: consulted on every turn that needs retrieval, whatever §10.2 named.

**[DECIDED — founder, 2026-10-21]** §10.2's classification narrows only the external rungs —
the academic stack, the paper index and the web, each of which spends a vendor's quota or
money. It used to narrow these two as well, and on the 2026-10-20 gold generation it left
the book library unread on 179 of 211 turns (`router_did_not_select`): §10.1.1's highest
rung skipped before it was searched, which is not the "fall back when the material is not
found" the founder decided. Both are Postgres reads with no vendor behind them, the cheapest
rungs there are, and whether either holds anything is what consulting it finds out — an
empty one costs a query and reports `absent` or `empty`, and the descent walks on.
"""


@dataclass(frozen=True, slots=True)
class DescentBudget:
    """What bounds one turn's walk down the hierarchy (§10.1.1 requirement 2).

    Two bounds rather than one, because they fail differently. The **rung ceiling** is how
    many sources a turn may consult, all five by default (§32.148); the **deadline** stops a
    slow rung from doubling a turn's latency. The outside rungs are asked together, so each has
    all of the time that is left and none waits behind another (§32.161). A rung
    skipped for either reason is recorded with which (§10.11), so "we stopped early" and "we
    ran out of time" stay distinguishable in the one place §25.3 looks.

    `monotonic` is injected so the deadline is testable without sleeping. It defaults to
    the clock that cannot go backwards, which is the only correct one for a deadline: a
    wall clock stepped by NTP mid-turn would either abandon a descent that had time left
    or let one run past its bound.
    """

    rung_ceiling: int
    seconds: float
    monotonic: Callable[[], float] = time.monotonic

    def start(self) -> _Descent:
        """Open a descent against this budget."""
        return _Descent(budget=self, started_at=self.monotonic())


@dataclass(slots=True)
class _Descent:
    """One walk's mutable state. Not part of the module's surface."""

    budget: DescentBudget
    started_at: float
    consulted: int = 0

    def remaining_seconds(self) -> float:
        """How long a rung about to be consulted may take."""
        spent = self.budget.monotonic() - self.started_at
        return max(0.0, self.budget.seconds - spent)

    def exhausted(self) -> NotCheckedReason | None:
        """Why no further rung may be consulted, or `None` while the budget holds."""
        if self.consulted >= self.budget.rung_ceiling:
            return NotCheckedReason.RUNG_CEILING_REACHED
        if self.remaining_seconds() <= 0.0:
            return NotCheckedReason.BUDGET_EXHAUSTED
        return None

    def record_consultation(self) -> None:
        self.consulted += 1


@dataclass(frozen=True, slots=True)
class SourceOutcome:
    """What one rung said, and how long it took (§10.11).

    Every rung produces one of these, **including the ones that were never asked** — a
    skipped rung with no row is a rung whose absence nobody can notice, which is the
    failure §10.1.1 requirement 3 names.
    """

    source: SourceKind
    rung: int
    state: CapabilityState
    passages: tuple[Passage, ...] = ()
    latency_ms: int = 0
    not_checked_reason: NotCheckedReason | None = None

    def __post_init__(self) -> None:
        """The one invariant worth enforcing at construction (§32.44).

        A `not_checked` outcome without a reason is a skipped rung nobody can explain, and
        a reason on any other state would read as an explanation for a consultation that
        actually happened. Both are the same defect — a row that looks informative and is
        not — so both are refused where they are built rather than found later in a query.
        """
        expects_reason = self.state is CapabilityState.NOT_CHECKED
        if expects_reason and self.not_checked_reason is None:
            raise ValueError(
                f"Source {self.source.value!r} was not checked and gave no reason. §10.1.1 "
                "records skipped rungs with why they were skipped."
            )
        if not expects_reason and self.not_checked_reason is not None:
            raise ValueError(
                f"Source {self.source.value!r} reported {self.state.value!r} and a "
                "not-checked reason. Only a skipped rung carries one."
            )

    @property
    def result_count(self) -> int:
        return len(self.passages)


def elapsed_ms(started: float, now: float) -> int:
    """Whole milliseconds from `started` to `now`, two `time.monotonic()` readings — a rung's
    `latency_ms`.

    `now` is the caller's reading rather than this module's, so a module whose clock a test
    drives (`test_academic_latency`) keeps measuring with that clock.
    """
    return max(0, int((now - started) * 1000))


@runtime_checkable
class Source(Protocol):
    """One rung of the hierarchy, as the descent sees it.

    Deliberately narrow. A rung answers one question — *what have you got for this
    request, within this budget* — and everything else about it (which API it calls, what
    it costs, whether it is free this month) is its own concern. That is what lets
    Phase 8's external rungs register beside Phase 7's internal ones without the descent
    learning anything new.

    **A rung never raises to report unavailability.** It returns a `SourceOutcome` whose
    state says what happened, because §10.11's states are fallback triggers rather than
    terminal conditions and an exception is a terminal condition by construction. The
    descent still catches exceptions — a rung with a bug must not fail a turn — and
    records them as `error`.
    """

    @property
    def kind(self) -> SourceKind: ...

    def available(self) -> bool:
        """Whether this deployment can consult this source at all.

        **This is where an unset provider key lives**, and why it is a method on a
        registration rather than a branch in the descent: a source that becomes available
        when a key is set is a configuration change, and one that lapses is the same
        change backwards.
        """
        ...

    async def search(self, request: SourceRequest) -> SourceOutcome: ...


@dataclass(slots=True)
class Withheld:
    """The names one walk's outside sources are not told, for them to read once between them.

    A request copied for another person or thread needs a new one: `replace` carries this one over,
    with the names of the people it was made for."""

    names: Names | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(frozen=True, slots=True)
class SourceRequest:
    """What a rung is asked for.

    Carries the *turn's* facts rather than a query string alone, because §10.5's silo
    boost, §10.6's explicit scope and §10.2's classification all shape what a rung should
    look for — and a rung handed only a string would have to guess at all three.
    """

    query: str
    """The student's turn, as written. Not normalised: the lexical arm's own text-search
    configuration does the normalising, and a query pre-stemmed by Eulen would be stemmed
    twice."""

    language: str
    """The language to rank in, as a BCP-47 primary subtag — §10.2's detection where it
    answered, the account's own preference where it did not (§7.8, §10.5)."""

    embedding: tuple[float, ...] | None
    """The query's vector, or `None` where none could be produced.

    Absent drops the vector arm and keeps the lexical one, which is §11.6's degradation
    posture applied one layer out: less precise ranking, never absent ranking.
    """

    wanted: int
    """How many passages this rung should return at most — what is still missing from the
    turn's `top_k`, so a rung reached after a thin one above it fills the gap rather than
    re-filling the whole selection."""

    deadline_seconds: float
    """How long this rung may take before the descent's shared budget binds."""

    university_id: object | None = None
    major_id: object | None = None
    """§10.5's silo scope, from the student's own onboarding — as far as they filled it
    in. Sparser onboarding is a wider silo, never a refusal (§4.4.4)."""

    user_id: object | None = None
    """Whose material the personal rung may read (§32.21). Never a hint: the rung filters
    on it, and a rung that ignored it would return another student's uploads."""

    reservation_id: uuid.UUID | None = None
    """The student action this consultation's costs are charged to (§18.6, §18.9).

    A rung that bills — an OpenAlex search, a web search, a book-library page query —
    reports what it spent against this id (`CreditService.record_use`), so the turn or
    Deep Research run that caused it is charged for it exactly. `None` exactly when there is
    no student action — the evaluation harness, a fixture, a background sweep — and then
    what a rung spends is recorded as Eulen's."""

    shared: bool = False
    """Whether the answer this consultation grounds is read by a whole study group (§16.5).

    A turn in a shared thread, or a Deep Research run reporting into one. The personal
    rung then reads the student's own material **only where an explicit scope names it**
    (§10.6) — a student who scopes a turn to their own Library item has chosen to bring it
    to the group, while automatic retrieval choosing it for them would publish a private
    upload's passages and title to everyone in the thread. Recorded as
    `NotCheckedReason.SHARED_THREAD`, never as `empty`."""

    thread_id: uuid.UUID | None = None
    typed: str | None = None
    """The conversation this is asked in, and what the person asking wrote in the message being
    answered. A source outside Eulen is not told whom a conversation is with, unless they wrote
    it there themselves (`names.NamesWithheld`)."""

    @property
    def library_of(self) -> object | None:
        """Whose saved papers this answer may still use once they are retracted (§32.166). Nobody's
        where a group reads it."""
        return None if self.shared else self.user_id

    withheld: Withheld = field(default_factory=Withheld, compare=False, repr=False)
    """Carried over by `replace`, so every source of a walk holds the same one."""

    hint: str | None = None
    """§10.2's `scope_hint` — the topic worth searching for, in the student's own words.

    A turn that is mostly preamble matches badly on its full text, and the hint is what a
    classifier already produced for exactly that case. It is searched for beside the question in
    the library's lexical arm and in the paper indexes asked in the question's language, and in
    place of it on the web and in a paper being read. The vector arm is unaffected because its
    embedding was taken of the turn, and the reranker is unaffected because what it scores
    relevance *against* is the question the student actually asked.
    """

    about: str | None = None
    """The course a turn is about, by every name it has: added to what the library, the web and a
    paper being read are asked, never asked alone, and left out of what a match is weighed by
    (`library._question`). A bare course name in place of the question finds pages about the
    course's title. The paper indexes are not given it (§10.7.3)."""

    place: str | None = None
    """The university a message asks about, by name (`inference.campus`), for the web rung alone:
    its own pages are on the web, and in no book or paper."""

    unanswered: set[str] = field(default_factory=set, compare=False)
    """The vendors that have failed this turn, which `ProviderPacer.reserve` adds to and reads. The
    second attempt's request is made from the first's, so it carries the same set."""

    papers: PapersMet = field(default_factory=PapersMet, compare=False)
    """What this turn's sources have learnt of the papers they met. Every attempt's request is made
    from the first's, so all of them carry this one."""

    translated_terms: tuple[str, ...] = ()
    """§10.2's retrieval terms: the English representation of the question.

    What an English-native index is asked when the question is in another language, and what
    English books and files are searched by beside it (`in_english`). The measured
    alternative to asking it these terms is not a worse answer: arXiv answered an Arabic query with
    `406`, Springer's open-access API with `404`, and PMC with an arbitrary slice of its entire
    2.4-million-record subset, because it discards non-Latin terms and answers the rest of the
    query. `plans.select` plans a non-English question on these terms and falls back to the
    Arabic-native surface only when this is empty.

    **Empty is the normal case**, and it is not an error. Most turns are not translated, either
    because the question is already in the provider's language or because the router was
    unavailable; `query.build` runs the same term analysis over anything supplied here, so a
    model that answered with a sentence contributes its concepts rather than the sentence.
    """

    background: bool = False
    """Whether this consultation is work no student is waiting on (§32.73).

    §32.73's pacing gate lets a background caller spend every token *except* the reserve that
    keeps a turn its own, because the two kinds of work have different deadlines: a turn has
    eight seconds and somebody watching, while Deep Research's batches (§12.1), §14.3's
    recurring monitoring and the retraction sweep all have their own schedule and can take
    what is left. The default is `False` — interactive — so a new caller is protected by
    omission rather than exposed by it.
    """

    scope: object | None = None
    """§10.6's explicit per-turn narrowing, or `None` for automatic.

    Typed as `object` here and as `Scope` where it is used, because §1's dependency
    direction is what keeps this protocol readable by every rung including the ones that
    do not implement scoping.
    """

    @property
    def in_english(self) -> str:
        """The question in the router's English words: empty for one asked in English, whose own
        words are the better ones, and for one the router put into none."""
        if primary(self.language) == ENGLISH_SUBTAG:
            return ""
        return " ".join(dict.fromkeys(self.translated_terms))

    @property
    def for_the_web(self) -> str:
        """What the web is asked: the topic, or else the question. The names lead, because a
        provider's bound cuts a long question at its end."""
        asked = (self.hint or "").strip() or self.query
        return " ".join(part for part in (self.place, self.about, asked) if part)


@dataclass(frozen=True, slots=True)
class Registration:
    """One source, its priority, and its health (§10.1.1)."""

    source: Source
    rung: int

    @property
    def kind(self) -> SourceKind:
        return self.source.kind


class SourceRegistry:
    """Every rung this deployment knows about, ordered by priority.

    **Registration is the configuration change §10.1.1 requires.** Adding a source when a
    contract lands is one `register` call in `eulen/knowledge/runtime.py`; removing one
    when it lapses is deleting that call. The descent below reads whatever is here, so
    neither edit reaches a code path that decides anything.

    A registry with no sources at all is a valid state, not an error: it produces a turn
    that retrieved nothing and says so honestly, which is exactly what §10.1.1 makes
    non-failing.
    """

    def __init__(self, *, outside: Callable[[Source], Source] = lambda source: source) -> None:
        """`outside` is what every source beyond Eulen's own library and the student's files is put
        behind (`names.NamesWithheld`), here so that none can be registered without it."""
        self._outside = outside
        self._registrations: dict[SourceKind, Registration] = {}

    def register(self, source: Source, *, rung: int | None = None) -> None:
        """Add a source at `rung`, or at its position in `DEFAULT_HIERARCHY`.

        Registering the same kind twice is a programming error rather than a replacement:
        the descent addresses a rung by kind, and two registrations sharing one would make
        "which source answered" depend on registration order.
        """
        if source.kind in self._registrations:
            raise DuplicateSourceError(source.kind)
        self._registrations[source.kind] = Registration(
            source=source if source.kind in ALWAYS_CONSULTED else self._outside(source),
            rung=rung if rung is not None else default_rung(source.kind),
        )

    def ordered(self) -> tuple[Registration, ...]:
        """Every registration, highest priority first.

        Ties break on the kind's own value so the ordering is total: two sources sharing a
        rung is a configuration mistake, and a descent whose order depended on dictionary
        insertion would make it an intermittent one.
        """
        return tuple(
            sorted(self._registrations.values(), key=lambda entry: (entry.rung, entry.kind.value))
        )

    def kinds(self) -> frozenset[SourceKind]:
        """Which sources are registered at all."""
        return frozenset(self._registrations)


class DuplicateSourceError(ValueError):
    """Two implementations were registered for one rung."""

    def __init__(self, kind: SourceKind) -> None:
        self.kind = kind
        super().__init__(f"A source of kind {kind.value!r} is already registered.")


class UnknownSourceError(ValueError):
    """A source kind outside `DEFAULT_HIERARCHY` was registered without a rung.

    A source Eulen has not decided a priority for cannot be placed by guessing: §10.1.1's
    ordering is what the whole descent means, and appending an unknown source to the
    bottom would be this module deciding a question §32.71 reserves for the hierarchy
    table.
    """

    def __init__(self, kind: SourceKind) -> None:
        self.kind = kind
        super().__init__(
            f"Source {kind.value!r} has no default rung. Give `register` an explicit one, "
            "or add it to DEFAULT_HIERARCHY."
        )


def default_rung(kind: SourceKind) -> int:
    """This source's priority in §10.1.1's default ordering."""
    for candidate, rung in DEFAULT_HIERARCHY:
        if candidate is kind:
            return rung
    raise UnknownSourceError(kind)


@dataclass(frozen=True, slots=True)
class UnavailableSource:
    """A rung that is registered and cannot be consulted (§10.1.1, §0.5).

    **This is what an unset provider key, an unset Firecrawl key and a Phase 8 rung
    that does not exist yet all look like from the descent's side**, and that they look
    identical is the point: §10.1.1's three confirmed cases resolve as "the rung is
    skipped and retrieval continues", not as three exceptions.

    Registering one rather than leaving the rung out is the honest choice. An absent
    registration produces no `retrieval_events` row, so nothing records that the rung was
    unavailable — and §10.1.1 requires skipped rungs recorded precisely so a quality
    regression from a quietly missing source is distinguishable from a model regression.
    """

    kind: SourceKind
    reason: NotCheckedReason = NotCheckedReason.SOURCE_UNAVAILABLE

    def available(self) -> bool:
        return False

    async def search(self, request: SourceRequest) -> SourceOutcome:  # pragma: no cover
        """Never called: the descent checks `available()` first.

        Present because the protocol has it, and it refuses rather than returning an empty
        result — a rung that answered "nothing found" when it was never asked would be the
        `not_checked`-reported-as-`empty` failure §32.44 exists to prevent, one layer down
        from where §10.11 states it.
        """
        raise RuntimeError(
            f"Source {self.kind.value!r} is unavailable and must not be searched. "
            "The descent checks availability before consulting a rung."
        )


@dataclass(frozen=True, slots=True)
class Consultation:
    """The descent's full record of one turn (§10.1.1 requirement 3, §10.11)."""

    outcomes: tuple[SourceOutcome, ...] = field(default_factory=tuple)

    @property
    def passages(self) -> tuple[Passage, ...]:
        """Everything the walk gathered, in the order the rungs contributed it."""
        gathered: list[Passage] = []
        for outcome in self.outcomes:
            gathered.extend(outcome.passages)
        return tuple(gathered)

    def errored(self) -> tuple[SourceKind, ...]:
        """The rungs that failed, kept separable from the ones that found nothing.

        §10.11's rule that **`error` is never presented as `empty`** needs a caller able
        to tell them apart, and this is what that caller reads.
        """
        return tuple(
            outcome.source for outcome in self.outcomes if outcome.state is CapabilityState.ERROR
        )


def selected(
    kinds: Sequence[SourceKind] | None, registered: frozenset[SourceKind]
) -> frozenset[SourceKind]:
    """Which registered sources §10.2's classification named for this turn.

    `None` means the classification did not answer — a router failure, or a cached miss on
    a degraded path — and the honest reading is **every registered source**, not none.
    §10.2's classifier decides whether a turn needs grounding at all; once it has said yes
    and then failed to narrow, narrowing to nothing would convert a lost optimisation into
    a lost answer.

    **The internal rungs are never narrowed away** (`ALWAYS_CONSULTED`): whatever the
    classification named, the book library and the student's own material are eligible.
    """
    if kinds is None:
        return registered
    return (frozenset(kinds) | ALWAYS_CONSULTED) & registered


def principal(request: SourceRequest) -> uuid.UUID | None:
    """The student this turn belongs to, as the identifier it actually is.

    `SourceRequest` types its scope identifiers as `object` so the protocol stays readable
    by rungs that do not scope (§10.1.1); this is where the descent's own value comes back
    to the type it was. `None` for anything that is not a student's turn — the evaluation
    harness, a fixture, a background job — and the safe reading of a missing principal is
    that nobody consented to reaching an outside provider on their behalf.

    **Here rather than in one rung, because three of them now need it.** The web-search rung
    has always read the principal to decide entitlement and to reserve; the academic and
    paper rungs need the same value to attribute what their vendors billed (§18.9). Three
    private copies of one narrowing is three chances for one of them to accept a `str` and
    attribute a turn to a user that does not exist.
    """
    return request.user_id if isinstance(request.user_id, uuid.UUID) else None


__all__ = [
    "ALWAYS_CONSULTED",
    "DEFAULT_HIERARCHY",
    "PREPRINT_NOTE",
    "Consultation",
    "DescentBudget",
    "DuplicateSourceError",
    "Registration",
    "Source",
    "SourceKind",
    "SourceOutcome",
    "SourceRegistry",
    "SourceRequest",
    "UnavailableSource",
    "UnknownSourceError",
    "default_rung",
    "disclosure_for",
    "elapsed_ms",
    "preprint_disclosure",
    "principal",
    "selected",
]
