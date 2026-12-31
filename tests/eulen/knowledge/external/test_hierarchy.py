"""Phase 8's two end-to-end verification items, against real Postgres (§29.3).

- *"Retraction exclusion: a retracted DOI cannot ground an answer."*
- *"**Provider-unavailable test**: with any one academic provider forced unavailable,
  retrieval completes normally down the hierarchy and the response does not misrepresent
  what answered."* (Written against Elicit originally; Elicit is removed, the test is not
  — §10.1.1's guarantee is about *any* source, and the Elicit removal is the first real
  exercise of it. `EULEN_BACKEND_IMPLEMENTATION_PLAN.md`'s Phase 8 acceptance criteria.)

Both are asserted against the **real rung** rather than a double, for the reason
`test_licence_gate.py` gives about `ranking.eligible`: `AcademicSource` consults `excluded`
before ranking and takes no parameter that could turn it off, so the only way to prove the
exclusion applies is to run the code that would return the row if it did not.

The second item's second clause is the one that is easy to satisfy vacuously. "Retrieval
completes normally" is cheap; **"the response does not misrepresent what answered"** is the
claim with teeth, so it is asserted three ways: the unavailable rung is *recorded* rather
than silently absent, the passages that did answer carry their own rung's disclosure, and the
model-visible block says which sources were consulted.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import Environment, load_settings
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.knowledge import passages as passage_rendering
from eulen.knowledge import retrieval
from eulen.knowledge.external import plans
from eulen.knowledge.external.academic import AcademicSource
from eulen.knowledge.external.credibility import CredibilitySignals, CredibilityStore
from eulen.knowledge.external.language import LanguageResolver
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.models import document_identity
from eulen.knowledge.external.pacing import (
    POLICIES,
    PacingDecision,
    PacingRefusal,
    ProviderPacer,
    ProviderPolicy,
)
from eulen.knowledge.external.papers import PaperPassageSource
from eulen.knowledge.external.plans import ProviderPlan
from eulen.knowledge.external.query import QueryPlan
from eulen.knowledge.models import (
    CapabilityState,
    CorpusDocument,
    DocumentKind,
    NotCheckedReason,
)
from eulen.knowledge.rerank import NoReranker
from eulen.knowledge.sources import (
    PREPRINT_NOTE,
    DescentBudget,
    SourceKind,
    SourceRegistry,
    SourceRequest,
    UnavailableSource,
)
from tests.conftest import until_waiting_on_a_lock
from tests.eulen.knowledge.external.conftest import RecordingCredits, answers, silent_registrants
from tests.eulen.knowledge.external.test_papers import StubFirecrawl, hit

RETRACTED_DOI = "10.1016/j.retracted.2019.01"
SOUND_DOI = "10.1016/j.sound.2024.07"

RETRACTED_TEXT = (
    "This study reported a striking association between the intervention and recovery "
    "rates across a cohort of 480 participants in three hospitals."
)
SOUND_TEXT = (
    "This replication found no association between the intervention and recovery rates "
    "across a pre-registered cohort of 1,200 participants."
)


@dataclass
class StubProvider:
    """One academic provider, scripted."""

    provider_name: str
    candidates: tuple[ExternalCandidate | CredibilitySignals, ...] = ()
    is_available: bool = True
    fails: bool = False
    calls: list[QueryPlan] = field(default_factory=list)
    by_language: dict[str, tuple[ExternalCandidate | CredibilitySignals, ...]] = field(
        default_factory=dict
    )
    """What the provider returns when asked in a given language, overriding `candidates`."""
    asked_in: list[str] = field(default_factory=list)
    """The language each call was planned in, in call order."""

    @property
    def name(self) -> str:
        return self.provider_name

    def available(self) -> bool:
        return self.is_available

    async def search(
        self,
        plan: QueryPlan,
        *,
        policy: ProviderPlan,
        language: str,
        limit: int,
        timeout: float,
    ) -> tuple[ExternalCandidate | CredibilitySignals, ...]:
        self.calls.append(plan)
        self.asked_in.append(policy.language)
        if self.fails:
            raise RuntimeError(f"{self.provider_name} is down")
        return self.by_language.get(policy.language, self.candidates)


REAL_PRIMARY = plans.PRIMARY
"""The shipping plan, captured before any test widens it."""

pytestmark = pytest.mark.usefixtures("every_provider_planned")


def candidate(doi: str, title: str, text: str, *, language: str = "en") -> ExternalCandidate:
    return ExternalCandidate(
        canonical_id=f"doi:{doi}",
        title=title,
        text=text,
        language=language,
        kind=DocumentKind.PAPER,
        url=f"https://doi.org/{doi}",
        signals=CredibilitySignals(doi=doi, year=2024),
    )


def stub_pacer(*providers: StubProvider) -> ProviderPacer:
    """A gate that fails open, with a row for every fake vendor this module declares.

    §32.73's gate refuses an unknown vendor on purpose — a provider added without a policy
    would silently be unpaced, which is the defect the table exists to close — so a fake
    provider has to be declared rather than assumed by name. An unconfigured `RedisConnection`
    then fails the gate open, which is what keeps these tests about the hierarchy.
    """
    policies = {
        **POLICIES,
        **{
            provider.name: ProviderPolicy(vendor=provider.name, rate_per_second=1.0, burst=8)
            for provider in providers
        },
    }
    return ProviderPacer(
        RedisConnection(load_settings(Environment.TEST).model_copy(update={"redis_url": None})),
        policies=policies,
    )


def academic(
    *providers: StubProvider,
    database: object,
    pacer: ProviderPacer | None = None,
) -> AcademicSource:
    return AcademicSource(
        providers=list(providers),
        pacer=pacer if pacer is not None else stub_pacer(*providers),
        database=database,  # type: ignore[arg-type]
        metering=RecordingCredits().as_service(),
        reranker=NoReranker(),
        resolver=LanguageResolver(arabic_ratio=0.25),
        english_configuration="english",
        arabic_configuration="arabic",
        candidate_limit=20,
    )


class RefusingPacer:
    """§32.73's gate, refusing the vendors handed to it without touching Redis.

    Duck-typed against the one method the rung calls — `reserve` — rather than a real
    `ProviderPacer`, because forcing a genuine refusal needs an exhausted rate-limit state in
    the broker, which is a fact about Redis rather than about this rung's response to being
    refused. The same double rung 4's pacing test uses (`test_papers`).
    """

    def __init__(self, *refused: str) -> None:
        self._refused = frozenset(refused)

    def reserve(self, vendor: str, **_kwargs: object) -> object:
        allowed = vendor not in self._refused

        @asynccontextmanager
        async def _gate() -> AsyncIterator[PacingDecision]:
            yield PacingDecision(
                allowed=allowed,
                refusal=None if allowed else PacingRefusal.RATE,
            )

        return _gate()


def request(**overrides: object) -> SourceRequest:
    fields: dict[str, object] = {
        "query": "does the intervention improve recovery rates",
        "language": "en",
        "embedding": None,
        "wanted": 8,
        "deadline_seconds": 5.0,
        "user_id": uuid.uuid4(),
    }
    fields.update(overrides)
    return SourceRequest(**fields)  # type: ignore[arg-type]


# ------------------------------------------- a retracted DOI cannot ground an answer ---


async def test_a_retracted_doi_cannot_ground_an_answer(
    session: AsyncSession, database: object
) -> None:
    """**Phase 8's fourth verification item, against the real rung.**

    §32.40 excludes retracted sources from grounding **entirely, not down-ranking them** —
    because down-ranking still permits a retracted paper to ground a claim, which is precisely
    the failure the signal exists to prevent.

    The sound paper is present in the same result set, so this is not passing because the rung
    returned nothing: it returned exactly the one candidate that is not withdrawn.
    """
    await CredibilityStore().set_retracted(session, [RETRACTED_DOI], now=datetime.now(UTC))
    await session.commit()

    provider = StubProvider(
        "arxiv",
        candidates=(
            candidate(RETRACTED_DOI, "The original finding", RETRACTED_TEXT),
            candidate(SOUND_DOI, "A replication", SOUND_TEXT),
        ),
    )

    outcome = await academic(provider, database=database).search(request())

    assert outcome.state is CapabilityState.OK
    quoted = " ".join(passage.text for passage in outcome.passages)
    assert "480 participants" not in quoted
    assert "1,200 participants" in quoted


async def test_a_result_set_of_only_retracted_papers_is_empty_rather_than_ok(
    session: AsyncSession, database: object
) -> None:
    """Exclusion happens before ranking, so a set that is entirely withdrawn produces no
    passages at all — not a low-ranked one."""
    await CredibilityStore().set_retracted(session, [RETRACTED_DOI], now=datetime.now(UTC))
    await session.commit()

    provider = StubProvider(
        "arxiv", candidates=(candidate(RETRACTED_DOI, "The original finding", RETRACTED_TEXT),)
    )

    outcome = await academic(provider, database=database).search(request())

    assert outcome.state is CapabilityState.EMPTY
    assert outcome.passages == ()


async def test_a_paper_a_provider_reports_retracted_cannot_ground_the_turn_that_found_it(
    session: AsyncSession, database: object
) -> None:
    """The first encounter is the one that has to hold.

    The store knows nothing of a paper it has never met, so a check against the store alone
    passed it — and the upsert that catalogued its retraction ran after that check. The turn
    that found a withdrawn paper cited it, and every later turn refused it. The provider's own
    report has to count on the turn it is made, and it is recorded either way.
    """
    reported = ExternalCandidate(
        canonical_id=f"doi:{RETRACTED_DOI}",
        title="The original finding",
        text=RETRACTED_TEXT,
        language="en",
        kind=DocumentKind.PAPER,
        url=f"https://doi.org/{RETRACTED_DOI}",
        signals=CredibilitySignals(doi=RETRACTED_DOI, retracted=True, year=2019),
    )
    provider = StubProvider(
        "arxiv", candidates=(reported, candidate(SOUND_DOI, "A replication", SOUND_TEXT))
    )

    outcome = await academic(provider, database=database).search(request())

    assert outcome.state is CapabilityState.OK
    quoted = " ".join(passage.text for passage in outcome.passages)
    assert "480 participants" not in quoted
    assert "1,200 participants" in quoted
    # Excluded from this turn's ranking and catalogued all the same, so a later turn that meets
    # the paper through a provider that does not report the flag still refuses it.
    recorded = await answers(session, [f"doi:{RETRACTED_DOI}"])
    assert recorded[f"doi:{RETRACTED_DOI}"].retracted is True
    later = await academic(
        StubProvider(
            "crossref",
            candidates=(candidate(RETRACTED_DOI, "The original finding", RETRACTED_TEXT),),
        ),
        database=database,
    ).search(request())
    assert later.state is CapabilityState.EMPTY


async def test_a_paper_retracted_after_it_was_first_seen_stops_grounding(
    session: AsyncSession, database: object
) -> None:
    """**The reason §32.40 puts the refresh on a schedule.**

    A source can become retracted *after* Eulen first cited it. A status read once at first
    encounter would keep citing a withdrawn paper indefinitely — so the rung reads the row,
    and the row is what the sweep updates.
    """
    source = academic(
        StubProvider("arxiv", candidates=(candidate(RETRACTED_DOI, "A finding", RETRACTED_TEXT),)),
        database=database,
    )

    before = await source.search(request())
    assert before.state is CapabilityState.OK

    await CredibilityStore().set_retracted(session, [RETRACTED_DOI], now=datetime.now(UTC))
    await session.commit()

    after = await source.search(request())

    assert after.state is CapabilityState.EMPTY


# ------------------------------------------------ the provider-unavailable test ---


async def test_retrieval_completes_with_a_provider_unavailable(
    session: AsyncSession, database: object
) -> None:
    """**Phase 8's sixth verification item, first clause.**

    §10.1.1's guarantee is about *any* source: an unavailable provider is a skipped rung,
    not a degraded process. The other providers answer, and the rung returns normally.
    """
    unavailable = StubProvider("springer", is_available=False)
    working = StubProvider("arxiv", candidates=(candidate(SOUND_DOI, "A replication", SOUND_TEXT),))

    outcome = await academic(unavailable, working, database=database).search(request())

    assert outcome.state is CapabilityState.OK
    assert outcome.passages
    assert unavailable.calls == []
    assert working.calls


async def test_the_rung_survives_every_keyed_provider_being_unavailable(
    session: AsyncSession, database: object
) -> None:
    """§10.7's stack is deliberately several sources so no one of them is load-bearing.

    An unset Springer key and an unprovisioned OpenAlex key must
    not take the rung down when arXiv, DOAJ, Crossref and PubMed need no key at all.
    """
    keyed = [
        StubProvider("springer", is_available=False),
        StubProvider("openalex", is_available=False),
    ]
    free = StubProvider("doaj", candidates=(candidate(SOUND_DOI, "A replication", SOUND_TEXT),))

    source = academic(*keyed, free, database=database)

    assert source.available()
    assert (await source.search(request())).state is CapabilityState.OK


async def test_a_rung_with_nothing_available_is_unavailable_rather_than_broken(
    database: object,
) -> None:
    """§32.44: the rung is unavailable only when nothing in it is, which is a configuration
    state rather than a failure."""
    source = academic(StubProvider("springer", is_available=False), database=database)

    assert not source.available()


async def test_a_rung_whose_providers_are_all_unplanned_asked_nobody(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider that is available but named by no plan is never asked.

    `plans.select` narrows the usable set to the plan, so a rung whose only usable provider is
    parked reaches `_harvest`'s empty-plan return: `pubmed` is built in every deployment
    (`eulen/knowledge/runtime.py`) and named by no plan (`plans.PARKED`). **Nothing was asked of
    anybody, so the rung is `not_checked`/`no_provider_selected`, never `empty`** — claiming the
    literature had nothing would be a false statement about the student's coursework (§10.11). No
    database is needed: the plan is empty before any provider, passage or row is reached.
    """
    monkeypatch.setattr(plans, "PRIMARY", REAL_PRIMARY)
    source = academic(StubProvider("pubmed"), database=object())

    outcome = await source.search(request())

    assert outcome.state is CapabilityState.NOT_CHECKED
    assert outcome.not_checked_reason is NotCheckedReason.NO_PROVIDER_SELECTED
    assert outcome.passages == ()


async def test_a_rung_with_no_usable_provider_asked_nobody() -> None:
    """The same truth one line earlier: no provider is enabled at all.

    The descent skips an unavailable rung before calling it (`available()` is `False`), so
    this is reached by a direct caller — the evaluation harness, a fixture. The honest
    state is the same one: nobody was asked, so `not_checked`, not `empty`.
    """
    source = academic(database=object())

    outcome = await source.search(request())

    assert outcome.state is CapabilityState.NOT_CHECKED
    assert outcome.not_checked_reason is NotCheckedReason.NO_PROVIDER_SELECTED


async def test_a_message_with_nothing_to_look_for_asks_nobody() -> None:
    openalex = StubProvider("openalex")

    outcome = await academic(openalex, database=object()).search(request(query="Can you help me?"))

    assert openalex.calls == []
    assert outcome.not_checked_reason is NotCheckedReason.NO_PROVIDER_SELECTED


async def test_an_index_is_not_asked_in_a_language_the_message_has_no_words_in() -> None:
    openalex = StubProvider("openalex")
    asked = request(query="شو يعني؟", language="ar", translated_terms=("osmosis",))

    outcome = await academic(openalex, database=object()).search(asked)

    assert openalex.asked_in == ["en"]
    assert outcome.state is CapabilityState.EMPTY


async def test_an_entirely_paced_out_fan_out_is_rate_limited() -> None:
    """§32.73's gate refusing every planned provider is "Eulen chose not to look".

    That is `not_checked`/`rate_limited` — not `empty`, which would claim the literature had
    nothing, and not `error`, which would blame a vendor nobody asked.
    """
    source = academic(
        StubProvider("arxiv"),
        database=object(),
        pacer=RefusingPacer("arxiv"),  # type: ignore[arg-type]
    )

    outcome = await source.search(request())

    assert outcome.state is CapabilityState.NOT_CHECKED
    assert outcome.not_checked_reason is NotCheckedReason.RATE_LIMITED


async def test_a_paced_out_provider_costs_only_its_own_results(database: object) -> None:
    """One refused provider among several is a skipped source, not the rung's failure.

    The provider that was paced out contributes nothing and is recorded as its own
    `paced_out` outcome; the provider beside it still answers and still grounds the turn
    (§10.1.1's tolerance for a missing source, one level below the hierarchy).
    """
    refused = StubProvider("arxiv")
    source = academic(
        refused,
        StubProvider("doaj", candidates=(candidate(SOUND_DOI, "A replication", SOUND_TEXT),)),
        database=database,
        pacer=RefusingPacer("arxiv"),  # type: ignore[arg-type]
    )

    outcome = await source.search(request())

    assert outcome.state is CapabilityState.OK
    assert outcome.passages
    assert refused.calls == []


async def test_the_unavailable_rung_is_recorded_rather_than_silently_absent() -> None:
    """**The verification item's second clause: the response must not misrepresent what
    answered.**

    §10.1.1's requirement 3 exists precisely so a quality regression from a quietly missing
    source is distinguishable from a model regression. A rung absent from the registry
    produces no `retrieval_events` row, so nothing records that Eulen has no academic stack —
    which is why the unavailable case is a *registration* rather than an omission.
    """
    registry = SourceRegistry()
    registry.register(UnavailableSource(kind=SourceKind.ACADEMIC))

    grounding = await retrieval.descend(
        registry,
        request=request(),
        budget=DescentBudget(rung_ceiling=5, seconds=5.0),
        eligible=None,
        top_k=8,
    )

    recorded = {outcome.source: outcome for outcome in grounding.consultation.outcomes}
    assert recorded[SourceKind.ACADEMIC].state is CapabilityState.NOT_CHECKED
    assert recorded[SourceKind.ACADEMIC].not_checked_reason is NotCheckedReason.SOURCE_UNAVAILABLE


async def test_the_answer_says_which_source_it_came_from(
    session: AsyncSession, database: object
) -> None:
    """§22.4's hard rule: a non-academic source is never presented as an academic one — and
    the converse, that what *did* answer is labelled.

    §10.1.1 is explicit that the hierarchy's tolerance for a missing source must never become
    tolerance for misrepresenting which one answered. The label is the mechanism: the model
    reads what each passage actually is directly above the passage itself.
    """
    working = StubProvider("arxiv", candidates=(candidate(SOUND_DOI, "A replication", SOUND_TEXT),))

    outcome = await academic(
        StubProvider("springer", is_available=False), working, database=database
    ).search(request())

    block = passage_rendering.block(outcome.passages)

    assert block is not None
    assert SourceKind.ACADEMIC.disclosure in block
    assert all(passage.disclosure == SourceKind.ACADEMIC.disclosure for passage in outcome.passages)


async def test_a_preprint_says_so_beside_a_journal_article_in_the_same_answer(
    session: AsyncSession, database: object
) -> None:
    """**The label says what each passage is, not what the set is.** Both passages come from
    the one rung, which describes its result as peer-reviewed or preprint literature; only one
    of them is a preprint, and the model reads which, directly above the text it may quote."""
    preprint = ExternalCandidate(
        canonical_id="doi:10.48550/arxiv.2403.00001",
        title="A preprint",
        text=RETRACTED_TEXT,
        language="en",
        kind=DocumentKind.PAPER,
        url="https://arxiv.org/abs/2403.00001",
        signals=CredibilitySignals(external_ids={"arxiv": "2403.00001"}, year=2024),
    )
    provider = StubProvider(
        "arxiv",
        candidates=(preprint, candidate(SOUND_DOI, "A replication", SOUND_TEXT)),
    )

    outcome = await academic(provider, database=database).search(request())

    disclosures = {passage.text: passage.disclosure for passage in outcome.passages}
    assert disclosures[RETRACTED_TEXT] == PREPRINT_NOTE
    assert disclosures[SOUND_TEXT] == SourceKind.ACADEMIC.disclosure
    block = passage_rendering.block(outcome.passages)
    assert block is not None
    assert PREPRINT_NOTE in block


async def test_a_web_result_is_never_labelled_as_academic() -> None:
    """The rule §22.4 exists for, as the strings the model actually reads."""
    assert SourceKind.WEB_SEARCH.disclosure == "a general web page, not an academic source"
    assert "academic" not in SourceKind.BOOK_LIBRARY.disclosure


# ------------------------------------------------------------- error is never empty ---


async def test_every_provider_failing_is_an_error_not_an_empty(
    session: AsyncSession, database: object
) -> None:
    """§10.11's rule, at the provider level.

    Nothing was learned about whether the material exists, so reporting `empty` would be a
    false statement about the literature rather than a vague one.
    """
    outcome = await academic(
        StubProvider("arxiv", fails=True), StubProvider("crossref", fails=True), database=database
    ).search(request())

    assert outcome.state is CapabilityState.ERROR


async def test_some_providers_failing_is_still_empty_when_the_rest_had_nothing(
    session: AsyncSession, database: object
) -> None:
    """The stack was reached and had nothing, which is a different fact from not reaching
    it."""
    outcome = await academic(
        StubProvider("arxiv", fails=True),
        StubProvider("crossref", candidates=()),
        database=database,
    ).search(request())

    assert outcome.state is CapabilityState.EMPTY


async def test_one_provider_failing_does_not_cost_the_others(
    session: AsyncSession, database: object
) -> None:
    """§10.1.1's tolerance for a missing source, one level below the hierarchy."""
    outcome = await academic(
        StubProvider("arxiv", fails=True),
        StubProvider("crossref", candidates=(candidate(SOUND_DOI, "A replication", SOUND_TEXT),)),
        database=database,
    ).search(request())

    assert outcome.state is CapabilityState.OK
    assert outcome.passages


# ------------------------------------------------------ the rung's own time budget ---


@dataclass
class SlowProvider(StubProvider):
    """A provider that answers, eventually — later than any turn can wait."""

    delay: float = 30.0

    async def search(
        self,
        plan: QueryPlan,
        *,
        policy: ProviderPlan,
        language: str,
        limit: int,
        timeout: float,
    ) -> tuple[ExternalCandidate | CredibilitySignals, ...]:
        self.calls.append(plan)
        await asyncio.sleep(self.delay)
        return self.candidates


async def test_a_provider_that_outlasts_its_share_is_timed_out_not_waited_for(
    session: AsyncSession, database: object
) -> None:
    """Each provider gets a share of the rung's deadline, so one slow vendor costs its own
    answer and never the turn — and a stack where every provider timed out learned nothing,
    which is an error rather than an empty literature (§10.11)."""
    started = asyncio.get_running_loop().time()

    outcome = await academic(SlowProvider("arxiv"), database=database).search(
        request(deadline_seconds=0.5)
    )

    assert outcome.state is CapabilityState.ERROR
    assert asyncio.get_running_loop().time() - started < 5.0


async def test_ranking_that_outlasts_the_rung_is_an_error_rather_than_an_empty(
    session: AsyncSession, database: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Candidates were found and never ranked: saying there was nothing would be a false
    statement about the literature."""
    source = academic(
        StubProvider("crossref", candidates=(candidate(SOUND_DOI, "A replication", SOUND_TEXT),)),
        database=database,
    )

    async def slow_rank(*_args: object, **_kwargs: object) -> tuple[object, ...]:
        await asyncio.sleep(30.0)
        return ()

    monkeypatch.setattr(source, "_rank", slow_rank)

    outcome = await source.search(request(deadline_seconds=0.5))

    assert outcome.state is CapabilityState.ERROR


async def test_papers_are_returned_when_the_registrants_and_the_corpus_are_slow(
    session: AsyncSession, database: object, slow_writes: list[str]
) -> None:
    """**The loss of 2026-12-30**, in this rung: fifty found papers, a registrant that never
    answers, and a corpus that takes 50 ms a paper. The label and the forty-two papers the
    answer would not carry are what is given up. A machine too busy to write all eight in the time
    keeps the best of them, so how many there are is not asserted."""
    found = tuple(candidate(f"10.1000/slow.{i:02}", f"Paper {i:02}", SOUND_TEXT) for i in range(50))
    source = academic(StubProvider("crossref", candidates=found), database=database)
    source._preprints = silent_registrants()

    outcome = await source.search(request(deadline_seconds=4.0))

    assert outcome.state is CapabilityState.OK
    kept = [p.document_title for p in outcome.passages]
    assert kept
    assert kept == [f"Paper {i:02}" for i in range(8)][: len(kept)]
    assert len(slow_writes) <= 8


async def test_an_answer_carries_as_many_papers_as_it_was_asked_for(
    session: AsyncSession, database: object, slow_writes: list[str]
) -> None:
    """All eight, where there is time for them, and none of the other forty-two is written."""
    found = tuple(candidate(f"10.1000/full.{i:02}", f"Paper {i:02}", SOUND_TEXT) for i in range(50))

    outcome = await academic(StubProvider("crossref", candidates=found), database=database).search(
        request(deadline_seconds=60.0)
    )

    assert outcome.state is CapabilityState.OK
    assert [p.document_title for p in outcome.passages] == [f"Paper {i:02}" for i in range(8)]
    assert len(slow_writes) == 8


@pytest.mark.parametrize("failure", ["hangs", "raises"])
async def test_a_rung_whose_own_code_fails_is_an_error_and_the_descent_continues(
    session: AsyncSession, database: object, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """The backstop deadline and the catch-all: both stages are bounded inside the rung's
    budget, so reaching either means Eulen's code failed rather than a vendor — reported as
    an error, never raised into the turn."""
    source = academic(StubProvider("crossref"), database=database)

    async def broken(_request: object) -> object:
        if failure == "hangs":
            await asyncio.sleep(30.0)
        raise RuntimeError("the harvest broke")

    monkeypatch.setattr(source, "_harvest", broken)

    outcome = await source.search(request(deadline_seconds=0.5))

    assert outcome.state is CapabilityState.ERROR


async def test_a_billed_call_whose_spend_cannot_be_recorded_still_grounds(
    session: AsyncSession, database: object
) -> None:
    """§32.44: measuring what a vendor charged never gates the answer it gave."""
    source = AcademicSource(
        providers=[
            StubProvider(
                "openalex", candidates=(candidate(SOUND_DOI, "A replication", SOUND_TEXT),)
            )
        ],
        pacer=stub_pacer(StubProvider("openalex")),
        database=database,  # type: ignore[arg-type]
        metering=RecordingCredits(fails=True).as_service(),
        reranker=NoReranker(),
        resolver=LanguageResolver(arabic_ratio=0.25),
        english_configuration="english",
        arabic_configuration="arabic",
        candidate_limit=20,
    )

    outcome = await source.search(request())

    assert outcome.state is CapabilityState.OK
    assert outcome.passages


# ------------------------------------------------------ the language-resolution path ---


ARABIC_TEXT = (
    "هدفت هذه الدراسة إلى قياس أثر التعليم الإلكتروني على التحصيل الدراسي لدى طلبة "
    "الجامعات الأردنية خلال العام الدراسي الماضي."
)
ENGLISH_ABSTRACT = (
    "We measure the effect of electronic learning on the academic achievement of university "
    "students across two consecutive academic years."
)


async def stored_language(database: Database, title: str) -> str | None:
    async with database.session() as session:
        found = await session.execute(
            select(CorpusDocument.language).where(CorpusDocument.title == title)
        )
        return found.scalar_one_or_none()


async def test_an_english_record_labelled_arabic_is_kept_and_stored_as_english(
    session: AsyncSession, database: Database
) -> None:
    """§10.7.1's label is resolved from the text, and nothing is dropped for the language it is
    in (C4). The two records sampled from OpenAlex's `filter=language:ar` were English works with
    a wrong label; an English work is ordinary evidence for an Arabic question, and what the
    wrong label would have cost is the text-search configuration it is chunked under."""
    mislabelled = candidate(
        "10.1/ggplot",
        "ggplot2",
        "Elegant graphics for data analysis using the grammar of graphics in R.",
        language="ar",
    )
    genuine = candidate("10.1/arabic", "أثر التعليم الإلكتروني", ARABIC_TEXT, language="ar")

    outcome = await academic(
        StubProvider("openalex", candidates=(mislabelled, genuine)), database=database
    ).search(request(language="ar"))

    assert outcome.state is CapabilityState.OK
    quoted = " ".join(passage.text for passage in outcome.passages)
    assert "Elegant graphics" in quoted
    assert "التعليم الإلكتروني" in quoted
    assert await stored_language(database, "ggplot2") == "en"
    assert await stored_language(database, "أثر التعليم الإلكتروني") == "ar"


async def test_an_english_abstract_from_a_provider_with_no_language_grounds_an_arabic_turn(
    session: AsyncSession, database: Database
) -> None:
    """**The defect the held-out evaluation exposed.** PubMed and arXiv publish no language, so
    their candidates carried the turn's — `ar` — and every English abstract failed a check it
    could not pass: an Arabic turn structurally could not be grounded by them. Here the only
    provider asked returns exactly that, and the turn is grounded."""
    english = candidate("10.1/elearning", "Electronic learning", ENGLISH_ABSTRACT, language="ar")

    outcome = await academic(
        StubProvider("openalex", candidates=(english,)), database=database
    ).search(request(language="ar"))

    assert outcome.state is CapabilityState.OK
    assert [passage.document_title for passage in outcome.passages] == ["Electronic learning"]
    assert await stored_language(database, "Electronic learning") == "en"


async def test_the_corrections_the_language_step_made_are_logged_per_turn(
    session: AsyncSession, database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """A defect that removed every English abstract from every Arabic turn went unseen because the
    step that did it dropped candidates without saying how many. It now says how many it relabelled,
    and from what to what, once per turn, among the papers the turn's answer carries: a provider
    that starts mislabelling is visible there."""
    english = candidate("10.1/elearning", "Electronic learning", ENGLISH_ABSTRACT, language="ar")
    arabic = candidate("10.1/arabic", "أثر التعليم الإلكتروني", ARABIC_TEXT, language="ar")

    with caplog.at_level("INFO", logger="eulen.knowledge.external.candidate_ranking"):
        await academic(
            StubProvider("openalex", candidates=(english, arabic)), database=database
        ).search(request(language="ar"))

    (record,) = [
        r
        for r in caplog.records
        if r.getMessage() == "Candidate languages resolved from their own text"
    ]
    assert record.__dict__["language_corrections"] == {"ar->en": 1}
    assert record.__dict__["papers"] == 2


async def test_a_turn_whose_labels_were_all_right_logs_no_correction(
    session: AsyncSession, database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    arabic = candidate("10.1/arabic", "أثر التعليم الإلكتروني", ARABIC_TEXT, language="ar")

    with caplog.at_level("INFO", logger="eulen.knowledge.external.candidate_ranking"):
        await academic(StubProvider("openalex", candidates=(arabic,)), database=database).search(
            request(language="ar")
        )

    assert not [r for r in caplog.records if "resolved" in r.getMessage()]


async def test_an_arabic_question_asks_openalex_in_english_and_in_arabic_and_fuses_both(
    session: AsyncSession,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The same provider is asked twice and both answers reach the page: its key in the fusion, the
    outcomes and the log is the provider **and the language**, because keyed by provider alone the
    second answer would have overwritten the first."""
    monkeypatch.setattr(plans, "PRIMARY", REAL_PRIMARY)
    english = candidate("10.1/en", "Thylakoid membranes", SOUND_TEXT)
    arabic = candidate("10.1/ar", "أغشية الثايلاكويد", ARABIC_TEXT, language="ar")
    openalex = StubProvider("openalex", by_language={"en": (english,), "ar": (arabic,)})

    with caplog.at_level("INFO", logger="eulen.knowledge.external.academic"):
        outcome = await academic(openalex, database=database).search(
            request(
                language="ar",
                query="كيف تعمل أغشية الثايلاكويد",
                translated_terms=("thylakoid membrane", "photosynthesis"),
            )
        )

    assert outcome.state is CapabilityState.OK
    assert sorted(openalex.asked_in) == ["ar", "en"]
    assert {p.document_title for p in outcome.passages} == {
        "Thylakoid membranes",
        "أغشية الثايلاكويد",
    }
    (record,) = [r for r in caplog.records if r.getMessage() == "Academic fan-out complete"]
    assert set(record.__dict__["academic_dispositions"]) == {"openalex-en", "openalex-ar"}


async def test_an_arabic_question_with_no_english_terms_is_asked_only_the_native_source(
    session: AsyncSession, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(plans, "PRIMARY", REAL_PRIMARY)
    openalex = StubProvider("openalex", candidates=(candidate("10.1/ar", "عنوان", ARABIC_TEXT),))
    crossref = StubProvider("crossref", candidates=(candidate("10.1/cr", "A title", SOUND_TEXT),))

    outcome = await academic(openalex, crossref, database=database).search(
        request(language="ar", query="كيف تعمل أغشية الثايلاكويد")
    )

    assert outcome.state is CapabilityState.OK
    assert openalex.asked_in == ["ar"]
    assert crossref.asked_in == []  # an English index is not asked a question it cannot read


async def test_the_papers_are_asked_the_topic_then_the_question_and_not_the_course() -> None:
    openalex = StubProvider("openalex")

    await academic(openalex, database=object())._harvest(
        request(query="osmosis in roots", hint="water flow", about="Cell Biology 0304231")
    )

    [asked] = openalex.calls
    assert asked.phrases == ("water flow",)
    assert asked.terms == ("water", "flow", "osmosis", "roots")


async def test_an_english_question_is_not_asked_the_arabic_native_source(
    session: AsyncSession, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(plans, "PRIMARY", REAL_PRIMARY)
    openalex = StubProvider(
        "openalex", candidates=(candidate(SOUND_DOI, "A replication", SOUND_TEXT),)
    )

    await academic(openalex, database=database).search(request())

    assert openalex.asked_in == ["en"]


# ---------------------------------------------------------------- deduplication ---


async def test_one_paper_found_by_three_providers_is_one_paper(
    session: AsyncSession, database: object
) -> None:
    """A DOI found by Crossref, OpenAlex and Springer is one work.

    Returning it three times would give one paper three citable passages and let a single
    source fill a whole turn's `top_k`.
    """
    same = [
        StubProvider(name, candidates=(candidate(SOUND_DOI, "A replication", SOUND_TEXT),))
        for name in ("crossref", "openalex", "springer")
    ]

    outcome = await academic(*same, database=database).search(request())

    assert outcome.state is CapabilityState.OK
    assert len({passage.document_id for passage in outcome.passages}) == 1


async def test_the_fuller_abstract_wins_a_deduplication(
    session: AsyncSession, database: object
) -> None:
    """§10.12 verifies a quotation against the stored span, so the fuller text is the one more
    true quotations can be proved against."""
    short = candidate(SOUND_DOI, "A replication", SOUND_TEXT[:80])
    full = candidate(SOUND_DOI, "A replication", SOUND_TEXT)

    outcome = await academic(
        StubProvider("arxiv", candidates=(short,)),
        StubProvider("crossref", candidates=(full,)),
        database=database,
    ).search(request())

    stored = " ".join(passage.text for passage in outcome.passages)
    assert "pre-registered cohort" in stored


# ------------------------------------------------------------- concurrent turns ---


async def test_a_paper_another_turn_is_cataloguing_still_grounds(database: Database) -> None:
    """**The failure §33.1 item 2's measurement hit, reproduced through the real rung.**

    Two students' turns met one new paper at once. The second's credibility write lost the
    race on `uq_source_records_doi`, the error escaped `_rank`, and the whole academic rung
    was recorded as failed — for a paper that was sitting in the database. Here the first
    turn holds its write open until the second is provably blocked behind it.
    """
    source = academic(
        StubProvider("arxiv", candidates=(candidate(SOUND_DOI, "A replication", SOUND_TEXT),)),
        database=database,
    )

    async with database.session() as first:
        await CredibilityStore().record(
            first, [CredibilitySignals(doi=SOUND_DOI, citation_count=40)], now=datetime.now(UTC)
        )
        racing = asyncio.create_task(source.search(request()))
        await until_waiting_on_a_lock(database)
    outcome = await racing

    assert outcome.state is CapabilityState.OK
    assert "1,200 participants" in " ".join(passage.text for passage in outcome.passages)


async def test_two_turns_naming_shared_papers_differently_take_turns(database: Database) -> None:
    """One turn has two papers by their DOIs and the other by their PMIDs, which sort the other
    way. Each held the row the other wanted next, and Postgres ended one of them."""
    store, now = CredibilityStore(), datetime.now(UTC)
    first_doi, last_doi = "10.1/alpha.2024", "10.9/zeta.2024"
    async with database.session() as setup:
        for doi, pmid in ((first_doi, "2"), (last_doi, "1")):
            signals = CredibilitySignals(doi=doi, external_ids={"pmid": pmid})
            await store.record(setup, [signals], now=now)
    named_by_pmid = StubProvider(
        "pubmed",
        candidates=tuple(
            replace(
                candidate(doi, title, SOUND_TEXT),
                canonical_id=f"pmid:{pmid}",
                signals=CredibilitySignals(external_ids={"pmid": pmid}),
            )
            for doi, title, pmid in ((last_doi, "One", "1"), (first_doi, "Another", "2"))
        ),
    )

    async with database.session() as first:
        await store.record(first, [CredibilitySignals(doi=first_doi, citation_count=1)], now=now)
        racing = asyncio.create_task(academic(named_by_pmid, database=database).search(request()))
        await until_waiting_on_a_lock(database)
        await store.record(first, [CredibilitySignals(doi=last_doi, citation_count=1)], now=now)
    outcome = await racing

    assert outcome.state is CapabilityState.OK
    assert {passage.document_id for passage in outcome.passages} == {
        document_identity(f"doi:{first_doi}"),
        document_identity(f"doi:{last_doi}"),
    }


# --------------------------------------------- §33.1 item 6: a second candidate-based rung ---


def paper_rung(firecrawl: StubFirecrawl, *, database: object) -> PaperPassageSource:
    """Rung 4, real — not a `Stub` — so this section proves what the pure `Stub`-based
    cross-rung dedup test in `tests/eulen/knowledge/test_hierarchy.py` has to assume:
    that `AcademicSource` and `PaperPassageSource` actually derive the *same*
    `document_identity` for the same DOI, through their real materialisation paths, not
    merely that the descent would deduplicate them correctly if they did.
    """
    return PaperPassageSource(
        firecrawl=firecrawl,  # type: ignore[arg-type]
        pacer=stub_pacer(),
        database=database,  # type: ignore[arg-type]
        metering=RecordingCredits().as_service(),
        reranker=NoReranker(),
        resolver=LanguageResolver(arabic_ratio=0.25),
        english_configuration="english",
        arabic_configuration="arabic",
        candidate_limit=20,
    )


@pytest.mark.parametrize("by_doi", [True, False])
async def test_one_paper_found_by_both_real_rungs_is_cited_once(
    session: AsyncSession, database: object, by_doi: bool
) -> None:
    """**§33.1 item 6.** Firecrawl's paper index and the academic stack are independent
    sources that can each discover the same published paper in one turn. Rung 4 is only
    ever consulted because rung 3 did not already fill `top_k` — exactly the situation
    where rung 3's own result was thin enough to plausibly have missed what rung 4 also
    found — so this is not a contrived overlap, and the descent must not show a student one
    paper under two citation numbers. The index knows some papers by their PMID alone.
    """
    shared_doi, pmid = "10.1016/j.shared-finding.2024.03", {"pmid": "38000001"}
    registry = SourceRegistry()
    registry.register(
        academic(
            StubProvider(
                "arxiv",
                candidates=(
                    replace(
                        candidate(shared_doi, "A shared finding", SOUND_TEXT),
                        signals=CredibilitySignals(doi=shared_doi, external_ids=pmid, year=2024),
                    ),
                ),
            ),
            database=database,
        )
    )
    registry.register(
        paper_rung(
            StubFirecrawl(
                hits=(
                    hit(
                        "p1",
                        title="A shared finding",
                        abstract=SOUND_TEXT,
                        doi=shared_doi if by_doi else "",
                        external_ids=pmid,
                    ),
                )
            ),
            database=database,
        )
    )

    grounding = await retrieval.descend(
        registry,
        request=request(),
        budget=DescentBudget(rung_ceiling=5, seconds=5.0),
        eligible=None,
        # A high top_k, so rung 3's single passage does not satisfy the turn and rung 4 is
        # actually walked — the situation this test exists to cover.
        top_k=8,
    )

    academic_outcome = next(
        o for o in grounding.consultation.outcomes if o.source is SourceKind.ACADEMIC
    )
    paper_outcome = next(
        o for o in grounding.consultation.outcomes if o.source is SourceKind.PAPER_PASSAGES
    )
    assert academic_outcome.state is CapabilityState.OK
    assert paper_outcome.state is CapabilityState.OK  # rung 4 really was asked and answered

    document_ids = {passage.document_id for passage in grounding.passages}
    assert len(document_ids) == 1
    assert len(grounding.passages) == 1


def test_phase_eight_changed_the_reasons_and_not_the_states() -> None:
    """§10.11's five states are exactly as Phase 7 left them.

    Phase 8 added one *reason* — `quota_exhausted`, because §18.2's separate pool made a fifth
    truth reachable — and no state. That asymmetry is the point: a rung Eulen could not afford
    is still a rung it did not check, so the descent, the telemetry and the honesty copy are
    unchanged, which is what `UnavailableSource` was standing in for.
    """
    assert {state.value for state in CapabilityState} == {
        "ok",
        "empty",
        "absent",
        "error",
        "not_checked",
    }
    assert "quota_exhausted" in {reason.value for reason in NotCheckedReason}


def _work(doi: str, title: str, *, citation_count: int | None = None) -> ExternalCandidate:
    """One academic candidate with a known credibility record."""
    return ExternalCandidate(
        canonical_id=f"doi:{doi}",
        title=title,
        text=SOUND_TEXT,
        language="en",
        kind=DocumentKind.PAPER,
        url=f"https://doi.org/{doi}",
        signals=CredibilitySignals(doi=doi, year=2024, citation_count=citation_count),
    )


async def test_credibility_orders_what_relevance_ties(database: Database) -> None:
    """§10.7's composition: the signals decide a tie the relevance spine cannot separate.

    `openalex` and `crossref` each return one work at their rank 1, so the fused scores are
    identical and only the refinement can choose between them. The identifiers are ordered so
    that the spine's own tie-break would choose the *other* way: what decides is the citations.
    """
    ordinary = _work("10.1000/aaa-ordinary", "An ordinary recent paper")
    cited = _work("10.1000/zzz-cited", "A heavily cited paper", citation_count=5_000)

    outcome = await academic(
        StubProvider("openalex", (ordinary,)),
        StubProvider("crossref", (cited,)),
        database=database,
    ).search(request())

    assert outcome.state is CapabilityState.OK
    assert [passage.document_title for passage in outcome.passages][:2] == [
        "A heavily cited paper",
        "An ordinary recent paper",
    ]


async def test_two_works_of_one_title_keep_their_own_credibility(database: Database) -> None:
    """A passage is its work's by identity. A title is shared by works, and a stored paper may
    keep another than the one its provider spells today."""
    ordinary = _work("10.1000/aaa-same", "One title")
    cited = _work("10.1000/zzz-same", "One title", citation_count=5_000)

    outcome = await academic(
        StubProvider("openalex", (ordinary,)),
        StubProvider("crossref", (cited,)),
        database=database,
    ).search(request())

    assert [passage.document_id for passage in outcome.passages][:2] == [
        document_identity(work.canonical_id) for work in (cited, ordinary)
    ]


async def test_credibility_cannot_reorder_what_relevance_separates(database: Database) -> None:
    """The other half, and the defect the old additive form had.

    One provider returns two works, so the spine holds its second strictly below its first —
    `1/61` against `1/60`, a separation of 0.00027 — and the other provider returns nothing.
    The lower work carries the whole credibility budget and more; none of it may cross the
    separation, because there is no scale on which `1/60` and a `[0, 1]` figure can be added.
    """
    leading = _work("10.1000/leading", "The paper the spine ranks first")
    trailing = _work("10.1000/trailing", "The paper the spine ranks second", citation_count=500_000)

    outcome = await academic(
        StubProvider("openalex", (leading, trailing)),
        database=database,
    ).search(request())

    titles = [passage.document_title for passage in outcome.passages]
    assert outcome.state is CapabilityState.OK
    assert titles.index("The paper the spine ranks first") < titles.index(
        "The paper the spine ranks second"
    )


async def test_a_tie_on_both_keeps_the_fused_order(database: Database) -> None:
    """Equal relevance and equal credibility leave the spine's own order standing.

    The sort is stable, and the order entering it is the fused order — so the last refinement
    is the fused identifier tie-break, not chance.
    """
    first = _work("10.1000/aaa-first", "The identifier that sorts first")
    second = _work("10.1000/bbb-second", "The identifier that sorts second")

    outcome = await academic(
        StubProvider("openalex", (second,)),
        StubProvider("crossref", (first,)),
        database=database,
    ).search(request())

    assert [passage.document_title for passage in outcome.passages][:2] == [
        "The identifier that sorts first",
        "The identifier that sorts second",
    ]


@pytest.mark.parametrize("alone", [True, False])
async def test_a_retraction_reported_without_a_text_is_learnt_and_catalogued(
    database: Database, alone: bool
) -> None:
    """Crossref knows the paper is retracted and has no abstract of it; another provider gives the
    abstract and says nothing of the retraction. And where no provider gives any, another source of
    the turn still can."""
    withdrawn = candidate(RETRACTED_DOI, "Withdrawn", RETRACTED_TEXT)
    source = academic(
        StubProvider("crossref", (CredibilitySignals(doi=RETRACTED_DOI, retracted=True),)),
        StubProvider("openalex", () if alone else (withdrawn,)),
        database=database,
    )
    asked = request()
    given_elsewhere = uuid.uuid4()
    asked.papers.give(given_elsewhere, CredibilitySignals(doi=RETRACTED_DOI))

    outcome = await source.search(asked)

    assert (outcome.state, outcome.passages) == (CapabilityState.EMPTY, ())
    assert asked.papers.retracted() == {given_elsewhere}
    async with database.session() as session:
        filed = await answers(session, [f"doi:{RETRACTED_DOI}"])
    assert filed[f"doi:{RETRACTED_DOI}"].retracted
