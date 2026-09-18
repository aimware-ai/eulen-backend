"""Rung 4: Firecrawl's passage-level paper index (§10.9, §33.1 item 6).

**Why it is rung 4 and not part of rung 3** is what most of these assert. §10.9 records three
caveats — roughly 90% biomedical and life-sciences coverage plus arXiv, **no Arabic coverage
at all**, and recall against Elicit not yet measured bilingually — so it is adopted as a
*supplement, not a replacement for Elicit* until §33.1 item 6's measurement is made.

The Arabic case is the one worth reading twice. A source with no Arabic corpus reports
`absent` rather than `empty`, because "the index was searched and had nothing" would be a
false description of a scope that does not exist — and telling a student their question has
no literature when the index simply does not cover their language is a false statement about
the literature (§10.11, §32.44).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from config import Environment, load_settings
from eulen.data.redis import RedisConnection
from eulen.knowledge.external.firecrawl import PaperPassage
from eulen.knowledge.external.language import LanguageVerifier
from eulen.knowledge.external.pacing import ProviderPacer
from eulen.knowledge.external.papers import MAX_PAPERS_READ, PaperPassageSource
from eulen.knowledge.models import CapabilityState
from eulen.knowledge.rerank import NoReranker
from eulen.knowledge.sources import SourceKind, SourceRequest

PASSAGE = (
    "Chloroplast thylakoid membranes convert absorbed light into a proton gradient that "
    "drives ATP synthesis, which the Calvin cycle then uses to fix carbon dioxide."
)


@dataclass
class StubFirecrawl:
    """A Firecrawl client scripted per method."""

    configured: bool = True
    papers: tuple[str, ...] = ()
    passages: dict[str, tuple[PaperPassage, ...]] = field(default_factory=dict)
    failures: set[str] = field(default_factory=set)
    read_calls: list[str] = field(default_factory=list)

    @property
    def is_configured(self) -> bool:
        return self.configured

    async def search_papers(self, query: str, *, limit: int) -> tuple[str, ...]:
        return self.papers

    async def read_paper(
        self, paper_id: str, question: str, *, limit: int
    ) -> tuple[PaperPassage, ...]:
        self.read_calls.append(paper_id)
        if paper_id in self.failures:
            raise RuntimeError(f"{paper_id} could not be read")
        return self.passages.get(paper_id, ())


def unpaced() -> ProviderPacer:
    """A gate that cannot refuse: an unconfigured Redis fails §32.73's gate open.

    Firecrawl is a real vendor with a real policy row, so nothing has to be declared here —
    only the broker is absent, which is the posture §21.4 already takes for an infrastructure
    control that cannot be consulted.
    """
    return ProviderPacer(
        RedisConnection(load_settings(Environment.TEST).model_copy(update={"redis_url": None}))
    )


def rung(firecrawl: StubFirecrawl, *, database: object = None) -> PaperPassageSource:
    return PaperPassageSource(
        firecrawl=firecrawl,  # type: ignore[arg-type]
        pacer=unpaced(),
        database=database,  # type: ignore[arg-type]
        reranker=NoReranker(),
        verifier=LanguageVerifier(arabic_ratio=0.25),
        english_configuration="english",
        arabic_configuration="arabic",
        relevance_floor=0.0,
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


def passage(paper_id: str, text: str = PASSAGE) -> PaperPassage:
    return PaperPassage(paper_id=paper_id, text=text, title="A paper", url="https://a.test/p")


# ---------------------------------------------------------------- availability ---


def test_the_rung_is_unavailable_without_a_firecrawl_key() -> None:
    """§32.44: the descent records `source_unavailable` and continues; nothing else in the
    system changes."""
    assert not rung(StubFirecrawl(configured=False)).available()
    assert rung(StubFirecrawl()).available()


def test_the_rung_sits_beneath_the_academic_stack() -> None:
    """§10.9 adopts it as a **supplement, not a replacement for Elicit**, so it is reached
    only when rung 3 did not satisfy the turn."""
    from eulen.knowledge.sources import default_rung

    assert default_rung(SourceKind.PAPER_PASSAGES) > default_rung(SourceKind.ACADEMIC)


# ------------------------------------------------------------ the Arabic exclusion ---


async def test_an_arabic_turn_reports_absent_rather_than_empty() -> None:
    """**§10.9: this index has no Arabic coverage.**

    `empty` would say the index was searched and had nothing, which is a false description of
    a scope that does not exist. §22.1 makes Arabic an equal language, so a source that cannot
    serve it must say *that* rather than implying the literature is thin.
    """
    firecrawl = StubFirecrawl(papers=("p1",), passages={"p1": (passage("p1"),)})

    outcome = await rung(firecrawl).search(request(language="ar"))

    assert outcome.state is CapabilityState.ABSENT
    assert outcome.passages == ()
    assert firecrawl.read_calls == []


async def test_an_arabic_regional_subtag_is_still_arabic() -> None:
    outcome = await rung(StubFirecrawl()).search(request(language="ar-JO"))

    assert outcome.state is CapabilityState.ABSENT


# ---------------------------------------------------------------------- results ---


async def test_no_papers_found_is_empty() -> None:
    outcome = await rung(StubFirecrawl(papers=())).search(request())

    assert outcome.state is CapabilityState.EMPTY


async def test_papers_found_but_no_passages_is_empty() -> None:
    """The index had the papers and none of them answered the question — a real `empty`."""
    outcome = await rung(StubFirecrawl(papers=("p1",), passages={})).search(request())

    assert outcome.state is CapabilityState.EMPTY


async def test_only_the_top_few_papers_are_read() -> None:
    """`read_paper` is a per-paper call, so this multiplies directly.

    Reading twenty candidates would spend twenty round trips inside one rung's share of the
    descent budget (§10.1.1) for passages the reranker is about to discard.
    """
    firecrawl = StubFirecrawl(papers=tuple(f"p{index}" for index in range(20)))

    await rung(firecrawl).search(request())

    assert len(firecrawl.read_calls) == MAX_PAPERS_READ


async def test_one_unreadable_paper_does_not_cost_the_rung() -> None:
    """§10.1.1's tolerance for a missing source, one level down."""
    firecrawl = StubFirecrawl(
        papers=("p1", "p2"), passages={"p2": (passage("p2"),)}, failures={"p1"}
    )

    outcome = await rung(firecrawl, database=None).search(request())

    # With no database the materialisation step fails and the rung reports `error` rather
    # than inventing passages — but both papers were attempted, which is the property here.
    assert set(firecrawl.read_calls) == {"p1", "p2"}
    assert outcome.state in (CapabilityState.ERROR, CapabilityState.OK)


async def test_a_failing_client_is_an_error_rather_than_an_empty() -> None:
    """§10.11: nothing was learned about whether the material exists."""

    @dataclass
    class Broken:
        is_configured: bool = True

        async def search_papers(self, query: str, *, limit: int) -> tuple[str, ...]:
            raise RuntimeError("firecrawl is down")

        async def read_paper(
            self, paper_id: str, question: str, *, limit: int
        ) -> tuple[PaperPassage, ...]:  # pragma: no cover - never reached
            return ()

    outcome = await rung(Broken()).search(request())  # type: ignore[arg-type]

    assert outcome.state is CapabilityState.ERROR


# ------------------------------------------------------------- database-backed ---


async def test_passages_become_citable_chunks(session: AsyncSession, database: object) -> None:
    """Every passage must be a real `corpus_chunks` row before it can be cited (§10.12)."""
    firecrawl = StubFirecrawl(papers=("p1",), passages={"p1": (passage("p1"),)})

    outcome = await rung(firecrawl, database=database).search(request())

    assert outcome.state is CapabilityState.OK
    assert outcome.passages
    assert all(p.disclosure == SourceKind.PAPER_PASSAGES.disclosure for p in outcome.passages)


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
        StubFirecrawl(papers=("p1",), passages={"p1": (passage("p1"),)}), database=database
    ).search(request())
    second = await rung(
        StubFirecrawl(papers=("p1",), passages={"p1": (passage("p1", other),)}), database=database
    ).search(request(query="how do C4 plants fix carbon under heat"))

    assert first.passages and second.passages
    assert {p.document_id for p in first.passages} != {p.document_id for p in second.passages}
