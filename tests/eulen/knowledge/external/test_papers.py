"""Rung 4: Firecrawl's research paper index (§10.9, §33.1 item 6).

**§33.1 item 6 measured the defect these tests are written against.** `read_paper` yields a
passage for roughly one paper in five; the original design kept only passages, so four
papers in five that `search_papers` had already found — abstract, identity and all — were
discarded, and the rung reported `empty` on turns where the index plainly had not been. The
tests below prove the fix: an abstract survives on its own, a passage is separate evidence
about the same paper rather than a replacement for its abstract, and neither Firecrawl's own
identity for a paper nor its retraction status depends on whether `read_paper` happened to
find something inside it.

**The Arabic case changed twice.** §10.9 records that this index has no Arabic coverage, and the
rung first stopped treating that as a reason to skip asking. C4 then stopped treating it as a
reason to return nothing: an English-native index is asked in the English representation of an
Arabic question, and what it returns is kept whatever its language, because English scholarship is
the ordinary evidence for an Arabic question and the answer, not the retrieval, is what is written
in the student's language.
"""

from __future__ import annotations

import asyncio
import itertools
import time
import uuid
from collections.abc import AsyncIterator, Iterable, Iterator, Sequence
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import asyncpg  # type: ignore[import-untyped]
import httpx2
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.ledger import ModelCall
from eulen.data.engine import QUEUED_SESSIONS, Database
from eulen.inference.client import CredentialReference
from eulen.knowledge import corpus
from eulen.knowledge.external import candidate_ranking, materialise
from eulen.knowledge.external.boundary import chunk_text
from eulen.knowledge.external.credibility import (
    CredibilitySignals,
    CredibilityStore,
    Linked,
    PapersMet,
)
from eulen.knowledge.external.firecrawl import (
    PaperMetadata,
    PaperPassage,
    PaperRead,
    PaperSearchHit,
)
from eulen.knowledge.external.language import LanguageResolution, LanguageResolver
from eulen.knowledge.external.materialise import ExternalCandidate, Standing, materialise_alone
from eulen.knowledge.external.models import SourceRecord, document_identity
from eulen.knowledge.external.pacing import POLICIES, PacingDecision, ProviderPolicy
from eulen.knowledge.external.papers import ABSTRACT_DISCLOSURE, MAX_PAPERS_READ, PaperPassageSource
from eulen.knowledge.external.preprints import is_preprint
from eulen.knowledge.models import CapabilityState, DocumentKind, NotCheckedReason
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import HostedReranker, NoReranker
from eulen.knowledge.sources import PREPRINT_NOTE, SourceKind, SourceRequest
from tests.conftest import LOCK_WAIT_TIMEOUT_SECONDS, until_waiting_on_a_lock
from tests.eulen.knowledge.external.conftest import (
    RecordingCredits,
    answers,
    silent_registrants,
    sweep,
    unpaced,
)
from tests.eulen.knowledge.external.test_credibility import NAMES, Case, as_report, as_row, drawn

ABSTRACT = (
    "Chloroplast thylakoid membranes convert absorbed light into a proton gradient that "
    "drives ATP synthesis, which the Calvin cycle then uses to fix carbon dioxide."
)
PASSAGE_TEXT = (
    "In this study, the thylakoid membrane's proton-motive force was measured directly "
    "under varying light intensities to quantify the ATP synthase flux rate."
)
ARABIC_ABSTRACT = (
    "تعمل أغشية الثايلاكويد في البلاستيدات الخضراء على تحويل الضوء الممتص إلى تدرج بروتوني "
    "يقود تخليق الأدينوسين ثلاثي الفوسفات الذي تستخدمه دورة كالفن بعد ذلك لتثبيت ثاني أكسيد "
    "الكربون."
)


@dataclass
class StubFirecrawl:
    """A Firecrawl client scripted per method."""

    configured: bool = True
    hits: tuple[PaperSearchHit, ...] = ()
    reads: dict[str, PaperRead] = field(default_factory=dict)
    failures: set[str] = field(default_factory=set)
    read_calls: list[str] = field(default_factory=list)
    search_calls: list[int] = field(default_factory=list)
    asked: list[str] = field(default_factory=list)
    search_fails: bool = False

    @property
    def is_configured(self) -> bool:
        return self.configured

    async def search_papers(self, query: str, *, limit: int) -> tuple[PaperSearchHit, ...]:
        self.search_calls.append(limit)
        self.asked.append(query)
        if self.search_fails:
            raise RuntimeError("firecrawl is down")
        return self.hits

    async def read_paper(self, paper_id: str, question: str, *, limit: int) -> PaperRead:
        self.read_calls.append(paper_id)
        if paper_id in self.failures:
            raise RuntimeError(f"{paper_id} could not be read")
        return self.reads.get(paper_id, PaperRead(paper=None, passages=()))


def rung(
    firecrawl: StubFirecrawl,
    *,
    database: object = None,
    candidate_limit: int = 20,
    ledger: RecordingCredits | None = None,
    pacer: object = None,
    rerank_ceiling: int = 0,
) -> PaperPassageSource:
    return PaperPassageSource(
        firecrawl=firecrawl,  # type: ignore[arg-type]
        pacer=pacer or unpaced(),  # type: ignore[arg-type]
        database=database,  # type: ignore[arg-type]
        metering=(ledger or RecordingCredits()).as_service(),
        reranker=NoReranker(),
        resolver=LanguageResolver(arabic_ratio=0.25),
        english_configuration="english",
        arabic_configuration="arabic",
        candidate_limit=candidate_limit,
        rerank_ceiling=rerank_ceiling,
    )


def request(**overrides: object) -> SourceRequest:
    fields: dict[str, object] = {
        "query": "how do thylakoid membranes drive ATP synthesis",
        "language": "en",
        "embedding": None,
        "wanted": 8,
        "deadline_seconds": 5.0,
        "user_id": uuid.uuid4(),
    }
    fields.update(overrides)
    return SourceRequest(**fields)  # type: ignore[arg-type]


def hit(
    paper_id: str,
    *,
    title: str = "A paper",
    abstract: str = ABSTRACT,
    doi: str = "",
    external_ids: dict[str, str] | None = None,
    score: float = 0.5,
) -> PaperSearchHit:
    return PaperSearchHit(
        paper_id=paper_id,
        title=title,
        abstract=abstract,
        doi=doi,
        external_ids=external_ids or {},
        score=score,
    )


def passage(paper_id: str, text: str = PASSAGE_TEXT) -> PaperPassage:
    return PaperPassage(paper_id=paper_id, text=text, title="A paper", url="https://a.test/p")


def read(
    *, paper: PaperMetadata | None = None, passages: tuple[PaperPassage, ...] = ()
) -> PaperRead:
    return PaperRead(paper=paper, passages=passages)


# ---------------------------------------------------------------- availability ---


def test_the_rung_is_unavailable_without_a_firecrawl_key() -> None:
    """§32.44: the descent records `source_unavailable` and continues; nothing else in the
    system changes."""
    assert not rung(StubFirecrawl(configured=False)).available()
    assert rung(StubFirecrawl()).available()


def test_the_rung_sits_beneath_the_academic_stack() -> None:
    """§10.9 adopts it as a **supplement**, so it is reached only when rung 3 did not
    satisfy the turn."""
    from eulen.knowledge.sources import default_rung

    assert default_rung(SourceKind.PAPER_PASSAGES) > default_rung(SourceKind.ACADEMIC)


# -------------------------------------------------------- bilingual behaviour ---


async def test_an_english_only_index_grounds_an_arabic_question_from_english_evidence(
    session: AsyncSession, database: object
) -> None:
    """**§10.9: this index has no Arabic coverage — and the student's language does not change
    what it can ground.**

    Before C4 an Arabic-declared candidate whose text was English failed a language check and the
    rung reported `empty`. English papers are the ordinary evidence for an Arabic question, so
    they ground the answer (which is then written in the student's language).
    """
    firecrawl = StubFirecrawl(hits=(hit("p1", abstract=ABSTRACT),))

    outcome = await rung(firecrawl, database=database).search(request(language="ar"))

    assert outcome.state is CapabilityState.OK
    assert any(ABSTRACT in p.text for p in outcome.passages)
    assert firecrawl.search_calls == [20]


async def test_an_english_native_index_is_asked_in_the_english_representation() -> None:
    """The question is Arabic; the index is asked the concept terms the router derived."""
    firecrawl = StubFirecrawl(hits=())

    await rung(firecrawl).search(
        request(
            language="ar",
            query="كيف تعمل أغشية الثايلاكويد",
            translated_terms=("thylakoid membrane", "ATP synthesis", "chloroplast"),
        )
    )

    assert firecrawl.asked == ["thylakoid membrane ATP synthesis chloroplast"]


async def test_a_question_with_no_english_representation_is_asked_as_written() -> None:
    firecrawl = StubFirecrawl(hits=())

    await rung(firecrawl).search(request(language="ar", query="كيف تعمل أغشية الثايلاكويد"))

    assert firecrawl.asked == ["كيف تعمل أغشية الثايلاكويد"]


async def test_an_english_question_is_asked_as_written_whatever_terms_came_with_it() -> None:
    firecrawl = StubFirecrawl(hits=())

    await rung(firecrawl).search(request(translated_terms=("thylakoid", "ATP")))

    assert firecrawl.asked == ["how do thylakoid membranes drive ATP synthesis"]


async def test_arabic_evidence_is_not_structurally_blocked(
    session: AsyncSession, database: object
) -> None:
    """The mechanism admits Arabic evidence when the text actually supports it — proving
    `empty` above is a fact about the corpus, not a rule hard-coded against the language."""
    firecrawl = StubFirecrawl(hits=(hit("p1", title="ورقة بحثية", abstract=ARABIC_ABSTRACT),))

    outcome = await rung(firecrawl, database=database).search(
        request(language="ar", query="كيف تعمل أغشية الثايلاكويد")
    )

    assert outcome.state is CapabilityState.OK
    assert any(ARABIC_ABSTRACT in p.text for p in outcome.passages)


# ---------------------------------------------------------------------- results ---


async def test_no_hits_is_empty() -> None:
    outcome = await rung(StubFirecrawl(hits=())).search(request())

    assert outcome.state is CapabilityState.EMPTY


@dataclass
class _AlwaysRefusesPacer:
    """A fake of §32.73's gate that refuses every reservation without touching Redis.

    Duck-typed against the one method `PaperPassageSource` calls — `reserve` — rather than
    a real `ProviderPacer`, because forcing a genuine refusal through the real gate needs an
    actual exhausted rate-limit state in Redis, which is a fact about the broker and not
    about this rung's response to being refused.
    """

    def reserve(self, vendor: str, **_: object) -> object:
        @asynccontextmanager
        async def _refused() -> AsyncIterator[PacingDecision]:
            yield PacingDecision(allowed=False)

        return _refused()


async def test_a_pacing_refusal_on_search_is_not_checked_rather_than_empty() -> None:
    """§32.73's gate refusing the initial call is "Eulen chose not to look", which is the
    same fact `AcademicSource` already reports as `not_checked`/`rate_limited` when its own
    fan-out is paced out entirely — not `empty`, which would claim the index had nothing."""
    firecrawl = StubFirecrawl(hits=(hit("p1"),))
    source = PaperPassageSource(
        firecrawl=firecrawl,  # type: ignore[arg-type]
        pacer=_AlwaysRefusesPacer(),  # type: ignore[arg-type]
        database=None,  # type: ignore[arg-type]
        metering=RecordingCredits().as_service(),
        reranker=NoReranker(),
        resolver=LanguageResolver(arabic_ratio=0.25),
        english_configuration="english",
        arabic_configuration="arabic",
        candidate_limit=20,
    )

    outcome = await source.search(request())

    assert outcome.state is CapabilityState.NOT_CHECKED
    assert outcome.not_checked_reason is NotCheckedReason.RATE_LIMITED
    assert firecrawl.search_calls == []


async def test_an_abstract_survives_with_no_passage_at_all(
    session: AsyncSession, database: object
) -> None:
    """**The defect §33.1 item 6 found, fixed.** `read_paper` yielding nothing for a paper
    `search_papers` already found with an abstract no longer costs the rung that evidence —
    it is `ok`, not `empty`."""
    firecrawl = StubFirecrawl(hits=(hit("p1", abstract=ABSTRACT),), reads={"p1": read(passages=())})

    outcome = await rung(firecrawl, database=database).search(request())

    assert outcome.state is CapabilityState.OK
    assert outcome.passages
    assert all(p.disclosure == ABSTRACT_DISCLOSURE for p in outcome.passages)


async def test_a_preprint_found_by_the_paper_index_is_an_abstract_that_says_it_is_a_preprint(
    session: AsyncSession, database: object
) -> None:
    """Both labels survive: that this is an abstract and not a body passage (§10.8), and that the
    paper is a preprint server's deposit and has not been peer reviewed (§22.4), which is as true
    of a passage from inside it."""
    firecrawl = StubFirecrawl(
        hits=(hit("p1", doi="10.48550/arxiv.2403.00001", abstract=ABSTRACT),),
        reads={"p1": read(passages=(passage("p1"),))},
    )

    outcome = await rung(firecrawl, database=database).search(request())

    assert {p.text: p.disclosure for p in outcome.passages} == {
        ABSTRACT: f"{ABSTRACT_DISCLOSURE} ({PREPRINT_NOTE})",
        PASSAGE_TEXT: f"{SourceKind.PAPER_PASSAGES.disclosure} ({PREPRINT_NOTE})",
    }


async def test_hits_with_nothing_quotable_and_no_passages_is_empty() -> None:
    """A hit with an empty abstract and no passage is genuinely nothing — the honest
    `empty`, not a fabricated `ok`."""
    firecrawl = StubFirecrawl(hits=(hit("p1", abstract=""),), reads={"p1": read()})

    outcome = await rung(firecrawl).search(request())

    assert outcome.state is CapabilityState.EMPTY


async def test_a_read_paper_abstract_backfills_an_empty_search_time_one(
    session: AsyncSession, database: object
) -> None:
    """`search_papers` gave nothing quotable for this hit; `read_paper`'s own copy of the
    paper's record did. The paper is real evidence either way."""
    firecrawl = StubFirecrawl(
        hits=(hit("p1", abstract=""),),
        reads={"p1": read(paper=PaperMetadata(title="Read title", abstract=ABSTRACT))},
    )

    outcome = await rung(firecrawl, database=database).search(request())

    assert outcome.state is CapabilityState.OK
    assert any(ABSTRACT in p.text for p in outcome.passages)


async def test_the_top_few_by_score_are_read_not_the_first_few(
    session: AsyncSession, database: object
) -> None:
    """`read_paper` is a per-paper call, so this multiplies directly — and Firecrawl's own
    relevance ranking, not response order, decides which hits are worth it."""
    hits = tuple(hit(f"p{i}", score=float(i)) for i in range(20))  # p19 scores highest
    firecrawl = StubFirecrawl(hits=hits)

    await rung(firecrawl, database=database).search(request())

    assert len(firecrawl.read_calls) == MAX_PAPERS_READ
    assert set(firecrawl.read_calls) == {"p19", "p18", "p17", "p16"}


async def test_candidate_limit_controls_how_wide_search_papers_is_asked() -> None:
    """No database needed: an empty `search_papers` result never reaches the ranking
    stage."""
    firecrawl = StubFirecrawl(hits=())

    await rung(firecrawl, candidate_limit=37).search(request())

    assert firecrawl.search_calls == [37]


async def test_one_unreadable_paper_still_contributes_its_abstract(
    session: AsyncSession, database: object
) -> None:
    """§10.1.1's tolerance for a missing source, one level down: a `read_paper` failure
    costs that paper's passage-level enrichment and nothing else."""
    firecrawl = StubFirecrawl(
        hits=(
            hit("p1", abstract=ABSTRACT, score=1.0),
            hit("p2", abstract="a second abstract", score=0.9),
        ),
        reads={"p2": read(passages=(passage("p2"),))},
        failures={"p1"},
    )

    outcome = await rung(firecrawl, database=database).search(request())

    assert set(firecrawl.read_calls) == {"p1", "p2"}
    assert outcome.state is CapabilityState.OK
    assert any(ABSTRACT in p.text for p in outcome.passages)
    assert any(PASSAGE_TEXT in p.text for p in outcome.passages)


async def test_a_failing_search_client_is_an_error_rather_than_an_empty() -> None:
    """§10.11: nothing was learned about whether the material exists."""
    outcome = await rung(StubFirecrawl(search_fails=True)).search(request())

    assert outcome.state is CapabilityState.ERROR


# ------------------------------------------------------------- database-backed ---


async def test_an_abstract_and_a_passage_are_separate_citable_units(
    session: AsyncSession, database: object
) -> None:
    """An abstract and a body excerpt are different evidence about the same paper, and
    §10.8's rule against implying full-text access that was not retrieved is what keeps
    them labelled differently rather than merged into one."""
    firecrawl = StubFirecrawl(
        hits=(hit("p1", abstract=ABSTRACT),), reads={"p1": read(passages=(passage("p1"),))}
    )

    outcome = await rung(firecrawl, database=database).search(request())

    assert outcome.state is CapabilityState.OK
    disclosures = {p.disclosure for p in outcome.passages}
    assert disclosures == {ABSTRACT_DISCLOSURE, SourceKind.PAPER_PASSAGES.disclosure}
    bodies = {p.text for p in outcome.passages}
    assert ABSTRACT in bodies
    assert PASSAGE_TEXT in bodies


async def test_passages_become_citable_chunks(session: AsyncSession, database: object) -> None:
    """Every passage must be a real `corpus_chunks` row before it can be cited (§10.12)."""
    firecrawl = StubFirecrawl(
        hits=(hit("p1", abstract=ABSTRACT),), reads={"p1": read(passages=(passage("p1"),))}
    )

    outcome = await rung(firecrawl, database=database).search(request())

    assert outcome.state is CapabilityState.OK
    assert outcome.passages
    assert all(
        p.disclosure in (ABSTRACT_DISCLOSURE, SourceKind.PAPER_PASSAGES.disclosure)
        for p in outcome.passages
    )


async def test_two_questions_about_one_paper_do_not_overwrite_each_other(
    session: AsyncSession, database: object
) -> None:
    """**Each passage is its own document, keyed on the paper *and* the passage text.**

    `read_paper` returns different passages from one paper for different questions. Keying on
    the paper alone would make the second question overwrite the first question's stored text
    — silently invalidating any citation already written against it, which is exactly the
    failure §10.12 exists to prevent.
    """
    other = "A different passage entirely, about carbon fixation rates in C4 plants under heat."

    first = await rung(
        StubFirecrawl(
            hits=(hit("p1", abstract=""),), reads={"p1": read(passages=(passage("p1"),))}
        ),
        database=database,
    ).search(request())
    second = await rung(
        StubFirecrawl(
            hits=(hit("p1", abstract=""),), reads={"p1": read(passages=(passage("p1", other),))}
        ),
        database=database,
    ).search(request(query="how do C4 plants fix carbon under heat"))

    assert first.passages and second.passages
    assert {p.document_id for p in first.passages} != {p.document_id for p in second.passages}


async def test_a_retracted_doi_found_by_firecrawl_cannot_ground_an_answer(
    session: AsyncSession, database: object
) -> None:
    """§32.40's exclusion is a property of the DOI, not of which vendor surfaced it. A
    paper Crossref's sweep has already marked retracted must not ground an answer whether
    OpenAlex found it, Firecrawl found it, or both did in the same turn.
    """
    retracted_doi = "10.1016/j.firecrawl-retracted.2019.01"
    await CredibilityStore().set_retracted(session, [retracted_doi], now=datetime.now(UTC))
    await session.commit()

    firecrawl = StubFirecrawl(hits=(hit("p1", abstract=ABSTRACT, doi=retracted_doi),))

    outcome = await rung(firecrawl, database=database).search(request())

    assert outcome.state is CapabilityState.EMPTY
    assert outcome.passages == ()


class _FlagStore(CredibilityStore):
    """The retraction flags of `source_records`, without the database."""

    def __init__(self, *flagged: str) -> None:
        self._flagged = flagged

    async def linked(self, session: AsyncSession, keys: Iterable[str]) -> Linked:
        found = []
        for key in set(keys) & set(self._flagged):
            scheme, _, value = key.partition(":")
            doi, ids = (value, {}) if scheme == "doi" else (None, {scheme: value})
            found.append(SourceRecord(id=uuid.uuid4(), doi=doi, external_ids=ids, retracted=True))
        return Linked(found)

    async def record(
        self, session: AsyncSession, reported: Sequence[CredibilitySignals], *, now: datetime
    ) -> None:
        pass


@pytest.fixture
def grounded(monkeypatch: pytest.MonkeyPatch) -> list[ExternalCandidate]:
    """The candidates that got as far as the corpus."""
    written: list[ExternalCandidate] = []

    async def record(_: object, paper: ExternalCandidate, **__: object) -> tuple[Passage, ...]:
        written.append(paper)
        return (
            Passage(
                chunk_id=uuid.uuid4(),
                document_id=document_identity(paper.canonical_id),
                document_title=paper.title,
                text=paper.text,
                disclosure="",
                score=paper.score,
            ),
        )

    async def nothing_stored(*_: object) -> dict[uuid.UUID, Standing]:
        return {}

    monkeypatch.setattr(materialise, "materialise_alone", record)
    monkeypatch.setattr(candidate_ranking, "standing_text", nothing_stored)
    monkeypatch.setattr(candidate_ranking, "learn_saved", AsyncMock())
    return written


class _Registrants:
    """A registrant lookup that takes a while and calls every DOI a preprint."""

    async def resolve(self, ids: Sequence[str], *, until: float | None = None) -> dict[str, bool]:
        await asyncio.sleep(0.1)
        return {identity: True for identity in ids if identity.startswith("doi:")}


async def test_a_registrant_that_answers_after_the_ranking_still_labels_the_papers(
    grounded: list[ExternalCandidate],
) -> None:
    """And what it says of a paper is said of a passage read from inside it too (§22.4)."""
    source = rung(
        StubFirecrawl(
            hits=(hit("p1", doi="10.5281/zenodo.1"),),
            reads={"p1": read(passages=(passage("p1"),))},
        ),
        database=SimpleNamespace(session=nullcontext),
    )
    source._store = _FlagStore()
    source._preprints = _Registrants()  # type: ignore[assignment]

    await source.search(request(deadline_seconds=2.0))

    assert {found.text: found.registrant_preprint for found in grounded} == {
        ABSTRACT: True,
        PASSAGE_TEXT: True,
    }


def test_a_paper_is_known_by_its_doi_where_a_record_holds_one() -> None:
    """Found by its PMID first, it is still one source, and still labelled as the preprint its DOI
    says it is (§22.4), and so is a passage read from inside it."""
    doi, by_pmid = "10.1101/2024.03.01.583001", CredibilitySignals(external_ids={"pmid": "31"})
    paper = ExternalCandidate(
        canonical_id="pmid:31",
        title="A paper",
        text=ABSTRACT,
        language="en",
        kind=DocumentKind.PAPER,
        signals=by_pmid,
    )
    named = replace(paper, canonical_id=f"doi:{doi}", signals=CredibilitySignals(doi=doi))
    inside = replace(paper, canonical_id="firecrawl:p1#1")
    row = SourceRecord(doi=doi)

    once = candidate_ranking._each_once(
        [paper, named, inside], {"pmid:31": row, f"doi:{doi}": row}, {}
    )

    assert [found.canonical_id for found in once] == [f"doi:{doi}", "firecrawl:p1#1"]
    assert all(is_preprint(found.work) for found in once)


def test_two_copies_of_a_paper_are_one_with_what_each_knows() -> None:
    """The copy found by its DOI is the one its registrant called a preprint (§22.4)."""
    doi = "10.5281/zenodo.1"
    first = ExternalCandidate(
        canonical_id="pmid:31",
        title="A paper",
        text=ABSTRACT,
        language="en",
        kind=DocumentKind.PAPER,
        signals=CredibilitySignals(external_ids={"pmid": "31"}),
        score=0.5,
    )
    second = replace(
        first,
        canonical_id=f"doi:{doi}",
        signals=CredibilitySignals(doi=doi),
        registrant_preprint=True,
        score=0.25,
    )
    row = SourceRecord(doi=doi)

    [once] = candidate_ranking._each_once([first, second], {"pmid:31": row, f"doi:{doi}": row}, {})

    assert once.registrant_preprint is True
    assert once.score == 0.5


def test_a_non_finite_score_counts_as_no_relevance() -> None:
    assert [candidate_ranking._relevance(score) for score in (0.4, -1.0, float("nan"))] == [
        0.4,
        0.0,
        0.0,
    ]


@pytest.mark.parametrize(
    ("external_ids", "flagged_as"),
    [
        ({"pmid": "31072562"}, "pmid:31072562"),
        ({"pmcid": "6511453"}, "pmcid:6511453"),
        ({"arxiv": "2105.05233"}, "doi:10.48550/arxiv.2105.05233"),
    ],
)
async def test_a_retracted_paper_the_index_names_without_a_doi_cannot_ground_an_answer(
    grounded: list[ExternalCandidate], external_ids: dict[str, str], flagged_as: str
) -> None:
    """A third of what the index returns carries no DOI (`eval/launch/exa_vs_firecrawl.json`),
    and the flag was filed by a provider that named the paper its own way."""
    source = rung(
        StubFirecrawl(
            hits=(hit("fc-77", title="Retracted", external_ids=external_ids), hit("fc-78"))
        ),
        database=SimpleNamespace(session=nullcontext),
    )
    source._store = _FlagStore(flagged_as)

    await source.search(request())

    assert [found.title for found in grounded] == ["A paper"]


async def test_a_flag_reported_in_this_turn_covers_the_papers_other_name(
    grounded: list[ExternalCandidate],
) -> None:
    """One provider reports the retraction, and another returns the paper without it."""

    def found(title: str, signals: CredibilitySignals) -> ExternalCandidate:
        return ExternalCandidate(
            canonical_id=signals.key or title,
            title=title,
            text=ABSTRACT,
            kind=DocumentKind.PAPER,
            language="en",
            signals=signals,
        )

    await candidate_ranking.rank(
        database=SimpleNamespace(session=nullcontext),  # type: ignore[arg-type]
        store=_FlagStore(),
        reranker=NoReranker(),
        resolver=LanguageResolver(arabic_ratio=0.25),
        candidates=[
            found("By its PMID", CredibilitySignals(external_ids={"pmid": "20137807"})),
            found("Another", CredibilitySignals(external_ids={"pmid": "31072562"})),
            found(
                "By its DOI",
                CredibilitySignals(
                    doi="10.1016/s0140-6736(97)11096-0",
                    external_ids={"pmid": "20137807"},
                    retracted=True,
                ),
            ),
        ],
        query="a question",
        wanted=8,
        met=PapersMet(),
        disclosure="",
        english_configuration="english",
        arabic_configuration="arabic",
    )

    assert [found.title for found in grounded] == ["Another"]


async def test_a_firecrawl_doi_is_written_to_source_records(
    session: AsyncSession, database: object
) -> None:
    """A DOI-identified paper Firecrawl surfaces joins the same `source_records` table
    every rung-3 provider writes to — the precondition for the retraction test above, and
    for a future turn's credibility adjustment to see it."""
    doi = "10.1016/j.firecrawl-fresh.2024.01"
    firecrawl = StubFirecrawl(hits=(hit("p1", abstract=ABSTRACT, doi=doi),))

    outcome = await rung(firecrawl, database=database).search(request())
    assert outcome.state is CapabilityState.OK

    stored = (
        await session.execute(select(SourceRecord).where(SourceRecord.doi == doi))
    ).scalar_one()
    assert stored.doi == doi


# ------------------------------------------------------------------------ edges ---


class _SlowFirecrawl(StubFirecrawl):
    async def search_papers(self, query: str, *, limit: int) -> tuple[PaperSearchHit, ...]:
        await asyncio.sleep(1.0)
        return self.hits


async def test_discovery_that_outlasts_the_rung_is_an_error_not_an_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """And a failure the gate counts, so an index that stopped answering is left alone."""
    pacer = unpaced()
    reported: list[str] = []

    async def report(policy: ProviderPolicy, outcome: str, **_: object) -> None:
        reported.append(outcome)

    monkeypatch.setattr(pacer, "_report", report)

    outcome = await rung(_SlowFirecrawl(hits=(hit("p1"),)), pacer=pacer).search(
        request(deadline_seconds=0.4)
    )

    assert outcome.state is CapabilityState.ERROR
    assert reported == ["failure"]


@pytest.fixture
def ranked(monkeypatch: pytest.MonkeyPatch) -> list[ExternalCandidate]:
    """The candidates the rung handed to ranking, which itself needs a database."""
    handed: list[ExternalCandidate] = []

    async def rank(*, candidates: Sequence[ExternalCandidate], **_: object) -> tuple[Passage, ...]:
        handed.extend(candidates)
        return ()

    monkeypatch.setattr(candidate_ranking, "rank", rank)
    return handed


async def test_a_read_that_never_answers_costs_only_its_own_passages(
    ranked: list[ExternalCandidate],
) -> None:
    class Stalling(StubFirecrawl):
        async def read_paper(self, paper_id: str, question: str, *, limit: int) -> PaperRead:
            if paper_id == "p1":
                await asyncio.Event().wait()
            return await super().read_paper(paper_id, question, limit=limit)

    firecrawl = Stalling(
        hits=(hit("p1", doi="10.1000/p1"), hit("p2", doi="10.1000/p2")),
        reads={"p2": read(passages=(passage("p2"),))},
    )

    await rung(firecrawl).search(request(deadline_seconds=0.4))

    assert [found.text for found in ranked] == [ABSTRACT, ABSTRACT, PASSAGE_TEXT]


async def test_every_paper_worth_reading_is_read_within_the_vendors_slots(
    ranked: list[ExternalCandidate],
) -> None:
    """The gate refuses a call past `max_in_flight`, and the rung's own reads are not to meet it."""

    class Slotted:
        in_flight = 0

        def policy(self, vendor: str) -> ProviderPolicy:
            return POLICIES[vendor]

        @asynccontextmanager
        async def reserve(self, vendor: str, **_: object) -> AsyncIterator[PacingDecision]:
            if self.in_flight == self.policy(vendor).max_in_flight:
                yield PacingDecision(allowed=False)
                return
            self.in_flight += 1
            try:
                yield PacingDecision(allowed=True)
            finally:
                self.in_flight -= 1

    class Yielding(StubFirecrawl):
        async def read_paper(self, paper_id: str, question: str, *, limit: int) -> PaperRead:
            await asyncio.sleep(0)
            return await super().read_paper(paper_id, question, limit=limit)

    firecrawl = Yielding(hits=tuple(hit(f"p{i}") for i in range(MAX_PAPERS_READ)))

    await rung(firecrawl, pacer=Slotted()).search(request())

    assert sorted(firecrawl.read_calls) == ["p0", "p1", "p2", "p3"]


def test_a_passage_keeps_its_identity_in_every_process() -> None:
    """It is what the passage is stored under, and what a citation already written points to."""
    found = rung(StubFirecrawl())._passage_candidate(
        passage("p1"), CredibilitySignals(), request(), score=0.5
    )

    assert found is not None
    assert found.canonical_id == "firecrawl:p1#96381630c88887cb"


async def test_ranking_that_outlasts_the_rung_is_an_error_not_an_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def slow_rank(**_: object) -> tuple[object, ...]:
        await asyncio.sleep(1.0)
        return ()

    monkeypatch.setattr(candidate_ranking, "rank", slow_rank)

    outcome = await rung(StubFirecrawl(hits=(hit("p1"),))).search(request(deadline_seconds=0.2))

    assert outcome.state is CapabilityState.ERROR


# ------------------------------------------- a ranking window most of which is gone ---


@dataclass
class _Reranker:
    """A rerank stage that notes what it was given, and prefers the last of it."""

    seen: list[tuple[Passage, ...]] = field(default_factory=list)
    deadlines: list[float | None] = field(default_factory=list)

    async def rerank(
        self,
        query: str,
        passages: Sequence[Passage],
        *,
        charge: object = None,
        deadline: float | None = None,
    ) -> tuple[Passage, ...]:
        self.seen.append(tuple(passages))
        self.deadlines.append(deadline)
        return tuple(reversed(passages))


def many(count: int) -> tuple[PaperSearchHit, ...]:
    return tuple(
        hit(f"p{i}", title=f"Paper {i}", doi=f"10.1000/many.{i}", score=1.0 - i / 100)
        for i in range(count)
    )


async def test_papers_are_returned_when_a_registrant_never_answers(
    session: AsyncSession, database: object
) -> None:
    """**The loss of 2026-12-30.** The label is optional (§22.4) and the papers are not."""
    source = rung(StubFirecrawl(hits=many(3)), database=database)
    source._preprints = silent_registrants()

    outcome = await source.search(request(deadline_seconds=2.0))

    assert outcome.state is CapabilityState.OK
    assert [p.document_title for p in outcome.passages] == ["Paper 0", "Paper 1", "Paper 2"]
    assert all(p.disclosure == ABSTRACT_DISCLOSURE for p in outcome.passages)


async def test_only_the_papers_an_answer_will_carry_are_written(
    session: AsyncSession, database: object, slow_writes: list[str]
) -> None:
    """Fifty found papers took longer to write than the rung had left, and every one was lost."""
    outcome = await rung(StubFirecrawl(hits=many(50)), database=database).search(
        request(deadline_seconds=3.0)
    )

    assert outcome.state is CapabilityState.OK
    assert [p.document_title for p in outcome.passages] == [f"Paper {i}" for i in range(8)]
    assert sorted(slow_writes) == [f"Paper {i}" for i in range(8)]


async def test_a_slow_rerank_keeps_the_order_the_papers_had_and_is_not_charged(
    session: AsyncSession, database: object, slow_writes: list[str]
) -> None:
    """The real stage against a route that never answers: it gives up in time for the write, and
    a call that brought back no receipt charges nobody."""

    async def never(_: httpx2.Request) -> httpx2.Response:
        await asyncio.Event().wait()
        return httpx2.Response(200)

    charged: list[ModelCall] = []

    async def record(call: ModelCall) -> None:
        charged.append(call)

    source = rung(StubFirecrawl(hits=many(50)), database=database)
    source._reranker = HostedReranker(
        base_url="https://gateway.test",
        model="a-reranker",
        credential=CredentialReference(entry_point="TEST", read=lambda: "key"),
        timeout_seconds=5.0,
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(never)),
        record=record,
    )

    outcome = await source.search(request(deadline_seconds=3.0))

    assert outcome.state is CapabilityState.OK
    assert [p.document_title for p in outcome.passages] == [f"Paper {i}" for i in range(8)]
    assert charged == []


async def test_the_reranker_is_given_the_best_of_the_papers_and_leaves_time_for_the_write(
    session: AsyncSession, database: object
) -> None:
    """§10.5: bounded by `retrieval_rerank_candidates`, whichever rung found them."""
    source = rung(StubFirecrawl(hits=many(12)), database=database, rerank_ceiling=10)
    reranker = _Reranker()
    source._reranker = reranker
    started = time.monotonic()

    outcome = await source.search(request(deadline_seconds=5.0, wanted=2))

    [shortlist] = reranker.seen
    assert [p.document_title for p in shortlist] == [f"Paper {i}" for i in range(10)]
    [deadline] = reranker.deadlines
    assert deadline is not None
    assert deadline <= started + 5.0 - candidate_ranking.WRITE_SECONDS + 0.1
    assert [p.document_title for p in outcome.passages] == ["Paper 9", "Paper 8"]


async def test_what_is_returned_is_what_is_stored(session: AsyncSession, database: object) -> None:
    """Ranked before it is written, a passage is still the stored chunk a citation points to
    (§10.12): every piece of a long paper, in the order the ranking gave them."""
    body = " ".join(f"Sentence {i} is about the thylakoid membrane." for i in range(90))
    source = rung(StubFirecrawl(hits=(hit("p1", doi="10.1000/long", abstract=body),)))
    source._database = database  # type: ignore[assignment]
    source._reranker = _Reranker()

    outcome = await source.search(request())

    stored = await corpus.chunk_texts(session, [p.chunk_id for p in outcome.passages])
    assert len(outcome.passages) > 1
    assert [stored[p.chunk_id][0] for p in outcome.passages] == [p.text for p in outcome.passages]
    assert [p.text for p in outcome.passages] == list(reversed(chunk_text(body)))


async def test_a_retracted_paper_is_kept_out_however_little_time_is_left(
    session: AsyncSession, database: object
) -> None:
    """§32.40 on the path that gives up the label and the rerank."""
    await CredibilityStore().set_retracted(session, ["10.1000/many.0"], now=datetime.now(UTC))
    await session.commit()
    source = rung(StubFirecrawl(hits=many(3)), database=database)
    source._preprints = silent_registrants()

    outcome = await source.search(request(deadline_seconds=1.5))

    assert outcome.state is CapabilityState.OK
    assert [p.document_title for p in outcome.passages] == ["Paper 1", "Paper 2"]


@pytest.mark.parametrize(("left", "asked_for"), [(0.4, None), (1.0, None), (1.5, 0.5), (6.0, 3.0)])
async def test_the_registrants_are_never_waited_for_in_the_last_second(
    grounded: list[ExternalCandidate], left: float, asked_for: float | None
) -> None:
    """A label waited for with half a second left lost the papers it was to describe."""
    limits: list[float | None] = []

    class Asked(_Registrants):
        async def resolve(
            self, ids: Sequence[str], *, until: float | None = None
        ) -> dict[str, bool]:
            limits.append(until)
            return {}

    signals = CredibilitySignals(doi="10.5281/zenodo.1")
    found = ExternalCandidate(
        canonical_id="doi:10.5281/zenodo.1",
        title="A paper",
        text=ABSTRACT,
        language="en",
        kind=DocumentKind.PAPER,
        signals=signals,
    )
    started = time.monotonic()
    deadline = started + left
    await candidate_ranking.rank(
        database=SimpleNamespace(session=nullcontext),  # type: ignore[arg-type]
        store=_FlagStore(),
        reranker=NoReranker(),
        resolver=LanguageResolver(arabic_ratio=0.25),
        candidates=[found],
        query="a question",
        wanted=8,
        met=PapersMet(),
        disclosure="",
        english_configuration="english",
        arabic_configuration="arabic",
        preprints=Asked(),  # type: ignore[arg-type]
        deadline=deadline,
    )

    assert len(grounded) == 1
    if asked_for is None:
        assert limits == []
    else:
        [limit] = limits
        assert limit is not None
        assert started + asked_for - 1e-6 <= limit
        assert limit <= deadline - candidate_ranking.LABELS_END_SECONDS


async def test_only_the_papers_that_will_be_written_have_their_language_resolved(
    grounded: list[ExternalCandidate], caplog: pytest.LogCaptureFixture
) -> None:
    """Reading eighty-two abstracts letter by letter held every other turn in the process, and only
    a paper that is written has any use for the label. The log counts those papers and no other."""
    read: list[str] = []

    class Reading(LanguageResolver):
        def resolve(
            self, declared: str, *, title: str = "", abstract: str = ""
        ) -> LanguageResolution:
            read.append(title)
            return super().resolve(declared, title=title, abstract=abstract)

    source = rung(StubFirecrawl(hits=many(50)), database=SimpleNamespace(session=nullcontext))
    source._store = _FlagStore("doi:10.1000/many.1")
    source._resolver = Reading(arabic_ratio=0.25)

    with caplog.at_level("INFO", logger="eulen.knowledge.external.candidate_ranking"):
        await source.search(request(language="ar", wanted=2))

    assert read == ["Paper 0", "Paper 2"]
    assert [(paper.title, paper.language) for paper in grounded] == [
        ("Paper 0", "en"),
        ("Paper 2", "en"),
    ]
    [logged] = [r.__dict__ for r in caplog.records if "resolved from their own" in r.getMessage()]
    assert (logged["papers"], logged["language_corrections"]) == (2, {"ar->en": 2})


@pytest.mark.parametrize(
    ("stuck", "state", "kept"),
    [
        ("Paper 2", CapabilityState.OK, ["Paper 0", "Paper 1"]),
        ("Paper 0", CapabilityState.ERROR, []),
    ],
)
async def test_the_papers_already_written_are_kept_when_the_time_runs_out(
    session: AsyncSession,
    database: object,
    monkeypatch: pytest.MonkeyPatch,
    stuck: str,
    state: CapabilityState,
    kept: list[str],
) -> None:
    """Every writer of the shared corpus waits for one lock, and one paper that never got it took
    the ones before it too. With none written the source failed, and was not empty (§10.11)."""

    async def blocked(
        database: Database, paper: ExternalCandidate, **options: object
    ) -> tuple[Passage, ...]:
        if paper.title == stuck:
            await asyncio.Event().wait()
        return await materialise_alone(database, paper, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(materialise, "materialise_alone", blocked)

    outcome = await rung(StubFirecrawl(hits=many(4)), database=database).search(
        request(deadline_seconds=2.0)
    )

    assert outcome.state is state
    assert [p.document_title for p in outcome.passages] == kept
    stored = await corpus.chunk_texts(session, [p.chunk_id for p in outcome.passages])
    assert len(stored) == len(kept)


async def test_a_paper_already_stored_does_not_wait_behind_one_that_is_not(
    session: AsyncSession, database: Database
) -> None:
    """A book's ingestion can hold the lock for minutes. A stored paper takes no lock, so it still
    grounds the answer, though a new one ranks above it."""
    new, stored = many(2)
    await rung(StubFirecrawl(hits=(stored,)), database=database).search(request())

    async with database.session() as ingestion:
        await corpus.lock_lexeme_statistics(ingestion)
        outcome = await rung(StubFirecrawl(hits=(new, stored)), database=database).search(
            request(deadline_seconds=2.0)
        )

    assert outcome.state is CapabilityState.OK
    assert [p.document_title for p in outcome.passages] == ["Paper 1"]


async def test_a_stored_paper_that_needs_a_write_waits_behind_one_that_needs_none(
    session: AsyncSession, database: Database
) -> None:
    """A stored paper found under another title is written, so it takes the lock too."""
    retitled, unchanged = many(2)
    await rung(StubFirecrawl(hits=(retitled, unchanged)), database=database).search(request())
    found = (replace(retitled, title="Another title"), unchanged)

    async with database.session() as ingestion:
        await corpus.lock_lexeme_statistics(ingestion)
        outcome = await rung(StubFirecrawl(hits=found), database=database).search(
            request(deadline_seconds=2.0)
        )

    assert outcome.state is CapabilityState.OK
    assert [p.document_title for p in outcome.passages] == ["Paper 1"]


async def test_a_paper_whose_write_fails_costs_only_itself(
    session: AsyncSession,
    database: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection lost on the third paper took the two that were already committed. With none
    kept the source failed, and is not called empty (§10.11)."""
    lost = {"Paper 2"}

    async def failing(
        database: Database, paper: ExternalCandidate, **options: object
    ) -> tuple[Passage, ...]:
        if paper.title in lost:
            raise ConnectionResetError("the connection was lost")
        return await materialise_alone(database, paper, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(materialise, "materialise_alone", failing)
    source = rung(StubFirecrawl(hits=many(4)), database=database)

    outcome = await source.search(request(deadline_seconds=30.0))

    assert outcome.state is CapabilityState.OK
    assert [p.document_title for p in outcome.passages] == ["Paper 0", "Paper 1", "Paper 3"]
    lost |= {"Paper 0", "Paper 1", "Paper 3"}
    with pytest.raises(ConnectionResetError):
        await source.search(request(deadline_seconds=30.0))


async def test_half_of_a_surrogate_pair_costs_no_paper(
    session: AsyncSession, database: object
) -> None:
    """A JSON body can decode to one, and it has no UTF-8 form. What is stored is without it
    (`data.engine.storable`), so what is ranked, hashed and cited is too."""
    broken = replace(many(1)[0], abstract=f"{ABSTRACT} \ud800", title="Paper \udfff0")
    await rung(StubFirecrawl(hits=many(1)), database=database).search(request())

    outcome = await rung(StubFirecrawl(hits=(broken, *many(3)[1:])), database=database).search(
        request(deadline_seconds=30.0)
    )

    assert outcome.state is CapabilityState.OK
    assert [(p.document_title, p.text) for p in outcome.passages] == [
        (f"Paper {i}", ABSTRACT) for i in range(3)
    ]


async def test_a_turn_cancelled_again_while_its_connection_closes_ends_there(
    database: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The time for the papers ends, and before the driver has given the connection up the rung's
    own does. The savepoint cannot be rolled back then, and that error took the cancellation's
    place: it was logged as one bad paper, and the turn went on."""
    closing, close = asyncio.Event(), asyncio.Event()

    async def slow(
        self: asyncpg.connection.Connection, waiter: asyncio.Future[None], *_: object
    ) -> None:
        closing.set()
        await close.wait()
        self.terminate()
        if not waiter.done():
            waiter.set_result(None)
        self._cancellations.discard(asyncio.current_task())

    monkeypatch.setattr(asyncpg.connection.Connection, "_cancel", slow)
    paper = found("Waiting", CredibilitySignals(doi="10.1/waiting"))

    async with database.session() as holder:
        await corpus.lock_lexeme_statistics(holder)
        with caplog.at_level("INFO"):
            turn = asyncio.create_task(ranking(database, CredibilityStore(), [paper]))
            await until_waiting_on_a_lock(database)
            turn.cancel()
            await closing.wait()
            await asyncio.sleep(0.05)
            turn.cancel()
            await asyncio.sleep(0)
            close.set()
            with pytest.raises(asyncio.CancelledError):
                await turn

    assert [r.getMessage() for r in caplog.records if r.name.startswith("eulen.knowledge")] == []


def found(title: str, signals: CredibilitySignals) -> ExternalCandidate:
    return ExternalCandidate(
        canonical_id=signals.key or title,
        title=title,
        text=ABSTRACT,
        kind=DocumentKind.PAPER,
        language="en",
        signals=signals,
    )


async def ranking(
    database: object,
    store: CredibilityStore,
    papers: Sequence[ExternalCandidate],
    *,
    deadline: float | None = None,
    met: PapersMet | None = None,
) -> tuple[Passage, ...]:
    return await candidate_ranking.rank(
        database=database,  # type: ignore[arg-type]
        store=store,
        reranker=NoReranker(),
        resolver=LanguageResolver(arabic_ratio=0.25),
        candidates=papers,
        query="a question",
        wanted=8,
        met=met or PapersMet(),
        disclosure="",
        english_configuration="english",
        arabic_configuration="arabic",
        deadline=deadline,
    )


async def test_a_flag_one_source_is_told_reaches_a_paper_another_already_gave(
    database: Database,
) -> None:
    """The sources are asked together (§32.161), so one can give a paper by its PMID before the
    other is told that its DOI is retracted. A stored record is all that links the two here."""
    store, met = CredibilityStore(), PapersMet()
    async with database.session() as setup:
        linking = CredibilitySignals(doi="10.1/x", external_ids={"pmid": "31"})
        await store.record(setup, [linking], now=datetime.now(UTC))
    named = CredibilitySignals(external_ids={"pmid": "31", "firecrawl": "9"})
    inside = replace(found("From inside it", named), canonical_id="firecrawl:9#part")
    sound = found("Sound", CredibilitySignals(doi="10.1/sound"))

    given = await ranking(database, store, [found("Abstract", named), inside, sound], met=met)
    assert len(given) == 3
    assert met.retracted() == set()

    flagged = found("Flagged", CredibilitySignals(doi="10.1/x", retracted=True))
    assert await ranking(database, store, [flagged], met=met) == ()

    assert [p.document_title for p in given if p.document_id not in met.retracted()] == ["Sound"]


async def test_a_name_one_source_could_not_follow_reaches_a_paper_another_already_gave(
    database: Database,
) -> None:
    """A row that was not read may hold a flag, so what is linked to the name is not used, whichever
    source met the name."""

    class Crowded(CredibilityStore):
        async def linked(self, session: AsyncSession, keys: Iterable[str]) -> Linked:
            return Linked(unread={"mag:0"})

    met = PapersMet()
    named = found("Named", CredibilitySignals(doi="10.1/x", external_ids={"pmid": "31"}))
    sound = found("Sound", CredibilitySignals(doi="10.1/sound"))
    given = await ranking(database, CredibilityStore(), [named, sound], met=met)
    assert len(given) == 2

    crowded = found("Crowded", CredibilitySignals(external_ids={"pmid": "31", "mag": "0"}))
    assert await ranking(database, Crowded(), [crowded], met=met) == ()

    assert [p.document_title for p in given if p.document_id not in met.retracted()] == ["Sound"]


async def test_a_flag_does_not_wait_behind_the_turns_papers(database: Database) -> None:
    """Other turns' new papers wait for the corpus's lock in every place `Database.queued` has. The
    flag needs none of what they wait for, and is stored while they do."""
    withdrawn = found("Withdrawn", CredibilitySignals(doi="10.1/withdrawn", retracted=True))
    async with database.session() as ingestion:
        await corpus.lock_lexeme_statistics(ingestion)
        waiting = [
            asyncio.create_task(
                ranking(database, CredibilityStore(), [found("New", CredibilitySignals(doi=doi))])
            )
            for doi in (f"10.1/new-{index}" for index in range(QUEUED_SESSIONS + 1))
        ]
        await until_waiting_on_a_lock(database, sessions=QUEUED_SESSIONS)
        async with asyncio.timeout(LOCK_WAIT_TIMEOUT_SECONDS):
            await ranking(database, CredibilityStore(), [withdrawn])
            await asyncio.gather(*candidate_ranking._cataloguing)
        async with database.session() as another_process:
            stored = await answers(another_process, ["doi:10.1/withdrawn"])
    await asyncio.gather(*waiting)

    assert stored["doi:10.1/withdrawn"].retracted


async def test_a_locked_catalogue_costs_no_paper_and_hides_no_flag(database: Database) -> None:
    """Another writer holds one of the works' records for longer than the rung has. The flag one
    provider reported still covers the paper's other name (§32.40), and is filed when it can be."""

    withdrawn = CredibilitySignals(
        doi="10.1/withdrawn", external_ids={"pmid": "31"}, retracted=True
    )
    store = CredibilityStore()
    async with database.session() as setup:
        await store.set_retracted(setup, ["10.1/known"], now=datetime.now(UTC))
        setup.add(SourceRecord(doi="10.1/held", external_ids={}, fetched_at=datetime.now(UTC)))
        setup.add(SourceRecord(doi="10.1/withdrawn", external_ids={}, fetched_at=datetime.now(UTC)))

    async with database.session() as other:
        await other.execute(
            select(SourceRecord)
            .where(SourceRecord.doi.in_(["10.1/held", "10.1/withdrawn"]))
            .with_for_update()
        )
        passages = await asyncio.wait_for(
            candidate_ranking.rank(
                database=database,
                store=store,
                reranker=NoReranker(),
                resolver=LanguageResolver(arabic_ratio=0.25),
                candidates=[
                    found("Held", CredibilitySignals(doi="10.1/held")),
                    found("Known to be retracted", CredibilitySignals(doi="10.1/known")),
                    found("By its PMID", CredibilitySignals(external_ids={"pmid": "31"})),
                    found("By its DOI", withdrawn),
                    found("Fresh", CredibilitySignals(doi="10.1/fresh")),
                ],
                query="a question",
                wanted=8,
                met=PapersMet(),
                disclosure="",
                english_configuration="english",
                arabic_configuration="arabic",
                deadline=time.monotonic() + 2.0,
            ),
            timeout=2.0,
        )
    assert [p.document_title for p in passages] == ["Held", "Fresh"]

    await asyncio.gather(*candidate_ranking._cataloguing)
    async with database.session() as after:
        flagged = (await answers(after, ["pmid:31"]))["pmid:31"]
    assert flagged.retracted and flagged.doi == "10.1/withdrawn"


async def test_a_flag_still_waiting_for_its_row_is_known_to_the_next_rung(
    database: Database,
) -> None:
    """The next rung found the paper by its other name while the flag waited behind another
    writer, and grounded the answer in it."""
    store = CredibilityStore()
    withdrawn = CredibilitySignals(external_ids={"pmid": "31"}, retracted=True)
    link = CredibilitySignals(doi="10.1/withdrawn", external_ids={"pmid": "31"})
    async with database.session() as setup:
        setup.add(SourceRecord(doi="10.1/withdrawn", external_ids={}, fetched_at=datetime.now(UTC)))

    async with database.session() as other:
        await other.execute(select(SourceRecord).with_for_update())
        first = await ranking(database, store, [found("Flagged", withdrawn), found("Named", link)])
        waiting = [*candidate_ranking._cataloguing]
        second = await ranking(
            database,
            store,
            [
                found("By its DOI", CredibilitySignals(doi="10.1/withdrawn")),
                found("Another", CredibilitySignals(doi="10.1/another")),
            ],
        )
    assert waiting
    assert first == ()
    assert [p.document_title for p in second] == ["Another"]

    await asyncio.gather(*candidate_ranking._cataloguing)
    assert not candidate_ranking._unfiled


class _Gated(CredibilityStore):
    """A store whose writes wait until they are let through, or fail."""

    def __init__(self, rows: Sequence[SourceRecord] | None = None) -> None:
        self.rows = rows
        self.open = asyncio.Event()
        self.failing = False

    async def linked(self, session: AsyncSession, keys: Iterable[str]) -> Linked:
        return await super().linked(session, keys) if self.rows is None else Linked(self.rows)

    async def record(self, *reported: Any, **options: Any) -> None:
        await self.open.wait()
        if self.failing:
            raise ConnectionResetError("the connection was lost")
        if self.rows is None:
            await super().record(*reported, **options)

    async def let_through(self, writes: set[asyncio.Task[None]]) -> None:
        self.open.set()
        await asyncio.gather(*writes)


@pytest.fixture
async def admitted(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[ExternalCandidate]]:
    """The candidates the exclusion let through. Nothing is ranked after it, and no turn waits for
    its catalogue."""
    through: list[ExternalCandidate] = []

    def seen(papers: Sequence[ExternalCandidate], *_: object) -> list[ExternalCandidate]:
        through.extend(papers)
        return []

    monkeypatch.setattr(candidate_ranking, "_each_once", seen)
    monkeypatch.setattr(candidate_ranking, "standing_text", AsyncMock(return_value={}))
    monkeypatch.setattr(candidate_ranking, "CATALOGUE_SECONDS", 30.0)
    yield through
    await given_up()


async def given_up() -> None:
    """End every write that is still held back."""
    writes = [*candidate_ranking._cataloguing]
    for write in writes:
        write.cancel()
    await asyncio.gather(*writes, return_exceptions=True)


async def turn(
    store: CredibilityStore, *reported: CredibilitySignals, database: object = None
) -> set[asyncio.Task[None]]:
    """One turn that meets these, and its catalogue's write."""
    before = set(candidate_ranking._cataloguing)
    papers = [found(str(place), signals) for place, signals in enumerate(reported)]
    offline = SimpleNamespace(session=nullcontext, queued_first=nullcontext)
    await ranking(database or offline, store, papers, deadline=time.monotonic())
    return candidate_ranking._cataloguing - before


FLAGGED = CredibilitySignals(doi="10.1/x", retracted=True)
COUNTED = CredibilitySignals(doi="10.1/x", citation_count=3)
PLAIN = CredibilitySignals(doi="10.1/x")


@pytest.mark.parametrize(
    "turns",
    [
        [(FLAGGED, COUNTED)],
        [(COUNTED, FLAGGED)],
        [(FLAGGED,), (COUNTED,)],
        [(FLAGGED,), (COUNTED,), (PLAIN, COUNTED)],
    ],
)
async def test_a_report_without_the_flag_does_not_take_a_waiting_flag_away(
    admitted: list[ExternalCandidate], turns: list[tuple[CredibilitySignals, ...]]
) -> None:
    """Two providers name one paper by its DOI, and one of them knows it is retracted. The other's
    report took the place of the flag, in either turn."""
    store = _Gated(rows=[])
    for reported in turns:
        await turn(store, *reported)

    await turn(store, PLAIN)

    assert admitted == []


async def test_a_write_that_finishes_leaves_what_another_turn_still_holds(
    admitted: list[ExternalCandidate],
) -> None:
    first, second = _Gated(rows=[]), _Gated(rows=[])
    writing = await turn(first, FLAGGED)
    waiting = await turn(
        second, COUNTED, CredibilitySignals(external_ids={"pmid": "9"}, retracted=True)
    )

    await first.let_through(writing)
    await turn(_Gated(rows=[]), CredibilitySignals(external_ids={"pmid": "9"}))
    assert admitted == []

    await second.let_through(waiting)
    assert not candidate_ranking._unfiled


async def test_a_flag_whose_write_failed_is_filed_by_the_next_turn_that_meets_the_paper(
    database: Database, admitted: list[ExternalCandidate]
) -> None:
    """That turn's own reports carry no flag, and it releases the name: the flag must be stored by
    then, and nothing is kept for good after it is."""
    failing, working = _Gated(), _Gated()
    failing.failing = True
    await failing.let_through(await turn(failing, FLAGGED, database=database))
    assert candidate_ranking._unfiled

    await working.let_through(await turn(working, COUNTED, database=database))

    assert not candidate_ranking._unfiled
    async with database.session() as session:
        record = (await answers(session, ["doi:10.1/x"]))["doi:10.1/x"]
    assert (record.retracted, record.citation_count) == (True, 3)
    assert admitted == []


async def test_a_flag_whose_write_failed_is_written_once_and_then_the_sweeps_to_clear(
    database: Database, admitted: list[ExternalCandidate]
) -> None:
    """Every later turn that met the paper by its DOI wrote the flag again, after the sweep had
    cleared it, because one of the names the flag was held under was never written."""
    failing, working = _Gated(), _Gated()
    working.open.set()
    failing.failing = True
    flagged = CredibilitySignals(doi="10.1/x", external_ids={"pmid": "9"}, retracted=True)
    await failing.let_through(await turn(failing, flagged, database=database))
    await working.let_through(await turn(working, COUNTED, database=database))
    async with database.session() as session:
        assert (await answers(session, ["pmid:9"]))["pmid:9"].retracted

    await sweep(database)
    for _ in range(2):
        await working.let_through(await turn(working, PLAIN, database=database))

    assert [paper.signals for paper in admitted] == [PLAIN, PLAIN]
    assert not candidate_ranking._unfiled


def refused(**said: Any) -> CredibilitySignals:
    """A flagged report that Postgres refuses, whatever is checked where reports are made."""
    signals = CredibilitySignals(doi="10.1/bad", retracted=True)
    for name, value in said.items():
        object.__setattr__(signals, name, value)
    return signals


@pytest.mark.parametrize(
    "bad",
    [
        refused(citation_count=3_000_000_000),
        refused(
            doi="10.1/" + "".join(str(uuid.uuid5(uuid.NAMESPACE_DNS, str(i))) for i in range(267))
        ),
    ],
    ids=["count", "doi"],
)
@pytest.mark.parametrize("together", [True, False])
async def test_a_report_the_database_refuses_keeps_no_other_flag_from_being_stored(
    database: Database, admitted: list[ExternalCandidate], together: bool, bad: CredibilitySignals
) -> None:
    """Every later write of a flag held it too, and failed with it."""
    store = _Gated()
    store.open.set()
    good = [CredibilitySignals(doi=f"10.1/{i}", retracted=True) for i in range(3)]
    turns = [[good[0], bad, good[1]]] if together else [[bad]]

    for reported in [*turns, [good[2]]]:
        await asyncio.gather(*await turn(store, *reported, database=database))

    names = [f"doi:10.1/{i}" for i in ((0, 1, 2) if together else (2,))]
    async with database.session() as session:
        found = await answers(session, names)
    assert [name for name in names if name in found and found[name].retracted] == names
    assert not candidate_ranking._unfiled


async def test_a_turns_own_flag_is_stored_though_the_held_ones_cannot_be(
    database: Database, admitted: list[ExternalCandidate]
) -> None:
    """The row of a held flag is locked by another writer for longer than a write may wait."""

    class OnlyOwn(CredibilityStore):
        async def record(self, *reported: Any, **options: Any) -> None:
            if any(each.doi == "10.1/x" for each in reported[1]):
                raise ConnectionResetError("the connection was lost")
            await super().record(*reported, **options)

    for signals in (FLAGGED, CredibilitySignals(doi="10.1/own", retracted=True)):
        await asyncio.gather(*await turn(OnlyOwn(), signals, database=database))

    async with database.session() as session:
        assert (await answers(session, ["doi:10.1/own"]))["doi:10.1/own"].retracted
    assert [each.doi for each in candidate_ranking._unfiled] == ["10.1/x"]


async def test_a_paper_without_a_flag_of_its_own_in_memory_is_let_go_first(
    admitted: list[ExternalCandidate], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its flag is stored already, and only a further name of it would be forgotten."""
    monkeypatch.setattr(candidate_ranking, "UNFILED_REPORTS", 2)
    store = _Gated(rows=[as_row((frozenset({"doi:10.1/stored"}), True))])
    for signals in (
        FLAGGED,
        CredibilitySignals(doi="10.1/y", retracted=True),
        CredibilitySignals(doi="10.1/stored", external_ids={"pmid": "9"}),
    ):
        await turn(store, signals)

    assert [each.doi for each in candidate_ranking._unfiled] == ["10.1/x", "10.1/y"]


async def test_a_turn_of_many_new_flags_pushes_out_whole_papers_and_no_more_than_it_must(
    admitted: list[ExternalCandidate], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The oldest paper goes with the report that names it only through another one, and that makes
    room for both of the new ones."""
    monkeypatch.setattr(candidate_ranking, "UNFILED_REPORTS", 4)
    store = _Gated(rows=[])
    await turn(
        store,
        CredibilitySignals(doi="10.1/a", external_ids={"pmid": "1"}, retracted=True),
        CredibilitySignals(doi="10.1/b", retracted=True),
        CredibilitySignals(external_ids={"pmid": "1", "mag": "5"}),
        CredibilitySignals(external_ids={"mag": "5", "openalex": "W5"}),
    )
    assert len(candidate_ranking._unfiled) == 4

    await turn(
        store,
        CredibilitySignals(doi="10.1/c", retracted=True),
        CredibilitySignals(doi="10.1/d", retracted=True),
    )

    assert [each.doi for each in candidate_ranking._unfiled] == ["10.1/b", "10.1/c", "10.1/d"]


async def test_the_identifiers_that_name_too_many_works_are_logged(
    admitted: list[ExternalCandidate], caplog: pytest.LogCaptureFixture
) -> None:
    class Crowded(_Gated):
        async def linked(self, session: AsyncSession, keys: Iterable[str]) -> Linked:
            return Linked(unread={"mag:0"})

    await turn(Crowded(rows=[]), CredibilitySignals(doi="10.1/a", external_ids={"mag": "0"}))

    logged = [r for r in caplog.records if "too many works" in r.message]
    assert [r.__dict__["identifiers"] for r in logged] == [["mag:0"]]
    assert admitted == []


async def test_a_write_releases_only_the_flags_it_stored(
    admitted: list[ExternalCandidate],
) -> None:
    """The first turn met the paper before anybody said it is retracted, and its write ends while
    the flag of the second still waits."""
    first, second = _Gated(rows=[]), _Gated(rows=[])
    writing = await turn(first, COUNTED)
    waiting = await turn(second, CredibilitySignals(doi="10.1/x", retracted=True))
    admitted.clear()

    await first.let_through(writing)
    await turn(_Gated(rows=[]), PLAIN)
    assert admitted == []

    await second.let_through(waiting)
    assert not candidate_ranking._unfiled


async def test_a_flag_is_released_when_a_wider_report_of_the_paper_is_written(
    admitted: list[ExternalCandidate],
) -> None:
    failing, working = _Gated(rows=[]), _Gated(rows=[])
    failing.failing = True
    await failing.let_through(await turn(failing, FLAGGED))

    wider = CredibilitySignals(doi="10.1/x", external_ids={"pmid": "9"})
    await working.let_through(await turn(working, wider))

    assert not candidate_ranking._unfiled


def excluded_names(case: Case) -> frozenset[str]:
    return frozenset(name for name in NAMES if case.excludes(name))


def two_turns(count: int) -> Iterator[tuple[Case, Case]]:
    """Two turns over the same rows, where a report of the second names a work the first excluded.
    The second is defined by the rows, what it is told itself, and every name the first one
    excluded, flagged by itself."""
    cases = drawn(20 * count)
    pairs = (
        (one, Case((*one.stored, *((frozenset({name}), True) for name in sorted(out))), told))
        for one, other in zip(cases[::2], cases[1::2], strict=True)
        if (out := excluded_names(one))
        and (told := other.reported)
        and any(names & out and not flag for names, flag in told)
    )
    chosen = [*itertools.islice(pairs, count)]
    assert len(chosen) == count
    yield from chosen


async def test_what_one_turn_excluded_the_next_does_too_while_nothing_is_written(
    admitted: list[ExternalCandidate],
) -> None:
    wrong: list[tuple[Any, ...]] = []
    for one, other in two_turns(1500):
        store = _Gated([as_row(claim) for claim in one.stored])
        let_in = []
        for case in (one, other):
            admitted.clear()
            await turn(store, *(as_report(claim) for claim in case.reported))
            let_in.append([int(paper.title) for paper in admitted])
        due = [
            [
                place
                for place, (names, _) in enumerate(case.reported)
                if not any(case.excludes(name) for name in names)
            ]
            for case in (one, other)
        ]
        if let_in != due:
            wrong.append((one, other, let_in, due))
        await given_up()
        candidate_ranking._unfiled.clear()

    assert not wrong, (len(wrong), wrong[0])


async def test_two_turns_writes_store_every_name_either_excluded_in_whichever_order(
    database: Database, admitted: list[ExternalCandidate]
) -> None:
    """And no more than the rows and both turns' reports give reason for. Where the first turn's
    write fails, the second's stores the flag of every work it met itself, and a name of the first
    that is not stored is still held. Each case has names of its own."""
    wrong: list[tuple[Any, ...]] = []
    for place, (one, other) in enumerate(two_turns(150)):
        suffix = f"-{place}"
        async with database.session() as session:
            session.add_all(as_row(claim, suffix) for claim in one.stored)
        turns = []
        for case in (one, other):
            store = _Gated()
            reported = [as_report(claim, suffix) for claim in case.reported]
            turns.append((store, await turn(store, *reported, database=database)))
        failed = turns[0][0].failing = place % 3 == 0
        for store, writes in turns if place % 2 else reversed(turns):
            await store.let_through(writes)
        async with database.session() as session:
            found_by = {
                name: (await answers(session, [name + suffix])).get(name + suffix) for name in NAMES
            }
        out = {name for name, record in found_by.items() if record and record.retracted}
        due = excluded_names(one) | excluded_names(other)
        held = {
            name.removesuffix(suffix) for each in candidate_ranking._unfiled for name in each.keys
        }
        if failed:
            first, second = (
                frozenset().union(*(names for names, _ in case.reported)) for case in (one, other)
            )
            if not excluded_names(one) & first <= out | held:
                wrong.append((one, other, out, held))
            due &= second
        elif held:
            wrong.append((one, other, held))
        most = excluded_names(Case(one.stored, (*one.reported, *other.reported)))
        if not due <= out <= most:
            wrong.append((one, other, out, due, most))
        candidate_ranking._unfiled.clear()

    assert not wrong, (len(wrong), wrong[0])


async def test_a_flag_met_by_a_turn_that_is_then_lost_is_still_known(
    grounded: list[ExternalCandidate], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rung's time can end while the stored texts are read, before any write has begun."""

    async def lost(*_: object) -> dict[uuid.UUID, Standing]:
        raise ConnectionResetError("the connection was lost")

    offline, store = SimpleNamespace(session=nullcontext, queued_first=nullcontext), _FlagStore()
    with monkeypatch.context() as during:
        during.setattr(candidate_ranking, "standing_text", lost)
        flagged = found("Flagged", CredibilitySignals(doi="10.1/a", retracted=True))
        with pytest.raises(ConnectionResetError):
            await ranking(offline, store, [flagged])

    papers = [found(name, CredibilitySignals(doi=f"10.1/{name}")) for name in ("a", "b")]
    await ranking(offline, store, papers)

    assert [paper.title for paper in grounded] == ["b"]


async def test_the_flags_kept_in_memory_are_bounded(
    grounded: list[ExternalCandidate], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database that takes no writes must not fill the process. One that could not be filed is
    still known here, and the oldest is let go first."""

    class Refusing(_FlagStore):
        async def record(self, *_: object, **__: object) -> None:
            raise ConnectionResetError("the connection was lost")

    monkeypatch.setattr(candidate_ranking, "UNFILED_REPORTS", 2)
    flagged = [
        found(f"Paper {i}", CredibilitySignals(doi=f"10.1/{i}", retracted=True)) for i in range(3)
    ]
    offline = SimpleNamespace(session=nullcontext, queued_first=nullcontext)

    await ranking(offline, Refusing(), flagged)
    # Neither a paper no flag covers nor a second report of a covered one takes a flag's place.
    for doi in ("10.1/other", "10.1/2"):
        await ranking(offline, Refusing(), [found(doi, CredibilitySignals(doi=doi))])
    grounded.clear()
    await ranking(
        offline, Refusing(), [found(f"{i}", CredibilitySignals(doi=f"10.1/{i}")) for i in range(3)]
    )

    assert [paper.title for paper in grounded] == ["0"]


async def test_a_flag_is_filed_under_the_doi_another_provider_reported(
    database: Database,
) -> None:
    """The one that knows of the retraction names the paper by its PMID alone. A later turn that
    finds it by its DOI alone must still be told (§32.40)."""
    reported = [
        CredibilitySignals(external_ids={"pmid": "31"}, retracted=True),
        CredibilitySignals(doi="10.1/other", external_ids={"pmid": "31"}),
    ]

    await candidate_ranking._catalogue(
        database, CredibilityStore(), reported, [], [], now=datetime.now(UTC)
    )

    async with database.session() as after:
        found = await answers(after, ["doi:10.1/other"])
    assert found["doi:10.1/other"].retracted


async def test_a_paper_that_keeps_its_stored_text_is_ranked_and_cited_by_it(
    session: AsyncSession, database: object
) -> None:
    """An index's shorter printing comes back after the fuller one was stored, and the fuller one
    stands. What is cited is the piece the reranker scored, not the one in the same place."""
    short = "Sentence 0 is about the thylakoid membrane."
    full = " ".join(f"Sentence {i} is about the thylakoid membrane." for i in range(90))
    for printing in (short, full):
        await rung(
            StubFirecrawl(hits=(hit("p1", doi="10.1000/twice", abstract=printing),)),
            database=database,
        ).search(request())
    source = rung(
        StubFirecrawl(hits=(hit("p1", doi="10.1000/twice", abstract=short),)), database=database
    )
    reranker = _Reranker()
    source._reranker = reranker

    outcome = await source.search(request(wanted=1))

    pieces = chunk_text(full)
    assert [p.text for p in reranker.seen[0]] == list(pieces)
    assert [p.text for p in outcome.passages] == [pieces[-1]]


def test_a_chunk_that_does_not_hold_the_ranked_text_is_not_cited_under_its_score() -> None:
    """Another turn may rewrite a paper between the ranking and the write. The next ranked piece
    that is stored takes the place, so an answer is not left short."""

    def passage(document: uuid.UUID, text: str, score: float = 0.0) -> Passage:
        return Passage(
            chunk_id=uuid.uuid4(),
            document_id=document,
            document_title="",
            text=text,
            disclosure="",
            score=score,
        )

    changed, kept = uuid.uuid4(), uuid.uuid4()
    ranked = [passage(changed, "old", 0.9), passage(kept, "one", 0.8), passage(kept, "two", 0.7)]
    written = [passage(changed, "new"), passage(kept, "one"), passage(kept, "two")]

    cited = candidate_ranking._cited(ranked, written, wanted=2)

    assert [(p.chunk_id, p.score) for p in cited] == [
        (written[1].chunk_id, 0.8),
        (written[2].chunk_id, 0.7),
    ]


class _SearchOnlyPacer:
    """Admits the rung's discovery call and refuses every paper read after it."""

    def __init__(self) -> None:
        self.reservations = 0

    def policy(self, vendor: str) -> ProviderPolicy:
        return POLICIES[vendor]

    def reserve(self, vendor: str, **_: object) -> object:
        self.reservations += 1
        allowed = self.reservations == 1

        @asynccontextmanager
        async def _decided() -> AsyncIterator[PacingDecision]:
            yield PacingDecision(allowed=allowed)

        return _decided()


async def test_a_refused_read_leaves_the_papers_abstract_standing(
    session: AsyncSession, database: object
) -> None:
    firecrawl = StubFirecrawl(
        hits=(hit("p1", doi="10.1000/p1"),), reads={"p1": read(passages=(passage("p1"),))}
    )
    source = PaperPassageSource(
        firecrawl=firecrawl,  # type: ignore[arg-type]
        pacer=_SearchOnlyPacer(),  # type: ignore[arg-type]
        database=database,  # type: ignore[arg-type]
        metering=RecordingCredits().as_service(),
        reranker=NoReranker(),
        resolver=LanguageResolver(arabic_ratio=0.25),
        english_configuration="english",
        arabic_configuration="arabic",
        candidate_limit=20,
    )

    outcome = await source.search(request())

    assert firecrawl.read_calls == []
    assert outcome.state is CapabilityState.OK
    assert all(PASSAGE_TEXT not in p.text for p in outcome.passages)


async def test_a_read_dates_a_paper_and_a_blank_passage_is_not_evidence(
    session: AsyncSession, database: object
) -> None:
    ledger = RecordingCredits(fails=True)
    firecrawl = StubFirecrawl(
        hits=(hit("p1", doi="10.1000/p1"),),
        reads={
            "p1": read(
                paper=PaperMetadata(title="A paper", abstract=ABSTRACT, year=2021),
                passages=(passage("p1", "   "), passage("p1")),
            )
        },
    )

    outcome = await rung(firecrawl, database=database, ledger=ledger).search(request())

    # A failed spend append never fails the turn (§32.44).
    assert outcome.state is CapabilityState.OK
    assert all(p.text.strip() for p in outcome.passages)


def test_a_paper_is_located_by_the_strongest_identifier_it_has() -> None:
    from eulen.knowledge.external.credibility import CredibilitySignals
    from eulen.knowledge.external.papers import _locator

    assert _locator(CredibilitySignals(external_ids={"pmid": "31"})).endswith("/31/")
    assert "pmc/articles/PMC9/" in _locator(CredibilitySignals(external_ids={"pmcid": "9"}))
    assert _locator(CredibilitySignals(external_ids={"arxiv": "2101.1"})).endswith("arxiv.2101.1")
    assert _locator(CredibilitySignals()) == ""


async def test_the_vendors_own_score_travels_with_its_candidates(database: object) -> None:
    """Firecrawl's ranking survives into the returned passages, and into the shared stage.

    `search_papers` has always returned a `score` and `read_paper` offers none for its passages,
    so the paper's own figure travels with them. Before this, both kinds of candidate were left
    at the `0.0` default and the rung's pre-rerank order was a chunk id — the absence of an
    order rather than a degraded one. It is one vendor's own number and is never combined with
    another source's (`fusion.py`), so carrying it cannot lift this rung's evidence above
    another source's for a reason unrelated to relevance.
    """
    firecrawl = StubFirecrawl(
        hits=(
            hit("p2", doi="10.1000/weak", score=0.12, abstract="A weaker match on the subject."),
            hit("p1", doi="10.1000/strong", score=0.87, abstract=ABSTRACT),
        ),
        reads={"p1": read(passages=(passage("p1"),))},
    )

    outcome = await rung(firecrawl, database=database).search(request())

    assert outcome.state is CapabilityState.OK
    assert [item.score for item in outcome.passages] == pytest.approx([0.87, 0.87, 0.12])
