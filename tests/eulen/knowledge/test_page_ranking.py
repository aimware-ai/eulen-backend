"""§33.1 item 5's confirmed `visual+text` page-ranking pipeline, against real Postgres
(§10.3.1, §32.21, §29.3).

Mirrors `tests/eulen/knowledge/test_licence_gate.py`'s discipline: against the real query
rather than a double, because `ranking.page_eligible` takes no parameter that could turn
the gate off, and the only way to prove it applies is to run the query that would return
the row if it did not.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.knowledge import corpus, ranking
from eulen.knowledge.models import DocumentKind, PageEmbeddingRole
from eulen.knowledge.silos import GLOBAL_BOOST, UNIVERSITY_AND_MAJOR_BOOST, Silo

MODEL = "nvidia/llama-nemotron-embed-vl-1b-v2"
DIMENSIONS = 2048


def _unit_vector(axis: int) -> list[float]:
    """A deterministic, exactly-comparable embedding: 1.0 on one axis, 0.0 elsewhere.

    Real page vectors are dense and never this sparse, but cosine similarity between two
    of these is exact and independent of any model — `1.0` for the same axis, `0.0` for a
    different one — which is what makes the tests below assertions about the *pipeline*
    rather than about a particular embedding's numeric quirks.
    """
    vector = [0.0] * DIMENSIONS
    vector[axis] = 1.0
    return vector


async def _document(
    session: AsyncSession, *, cleared: bool = True, kind: DocumentKind = DocumentKind.BOOK
) -> uuid.UUID:
    document = await corpus.add_document(
        session,
        kind=kind,
        title="A textbook",
        language="en",
        licence_cleared_at=datetime.now(UTC) if cleared else None,
    )
    return document.id


async def _page(
    session: AsyncSession,
    document_id: uuid.UUID,
    *,
    page: int,
    axis: int,
    model: str = MODEL,
    role: PageEmbeddingRole = PageEmbeddingRole.VISUAL_TEXT,
) -> None:
    from eulen.knowledge.models import CorpusDocument

    document = await session.get(CorpusDocument, document_id)
    assert document is not None
    await corpus.add_page_embedding(
        session, document, page=page, model=model, role=role, embedding=_unit_vector(axis)
    )


async def _chunk(session: AsyncSession, document_id: uuid.UUID, *, page: int, text: str) -> None:
    from eulen.knowledge.models import CorpusDocument

    document = await session.get(CorpusDocument, document_id)
    assert document is not None
    await corpus.add_chunk(
        session,
        document,
        body=text,
        order_index=page,
        page=page,
        bbox={"top": 0.0, "left": 0.0, "width": 1.0, "height": 1.0},
        english_configuration="english",
        arabic_configuration="arabic",
    )


# ------------------------------------------------------------------ the licence gate ---


async def test_an_uncleared_documents_pages_can_never_be_returned(session: AsyncSession) -> None:
    """§4.3.2's sourcing principle, applied to the visual arm exactly as
    `test_licence_gate.py` proves it for the lexical arm."""
    cleared = await _document(session, cleared=True)
    uncleared = await _document(session, cleared=False)
    await _page(session, cleared, page=1, axis=0)
    await _page(session, uncleared, page=1, axis=0)

    candidates = await ranking.page_vector_arm(
        session,
        embedding=_unit_vector(0),
        model=MODEL,
        role=PageEmbeddingRole.VISUAL_TEXT,
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
        limit=50,
    )

    found = {candidate.document_id for candidate in candidates}
    assert cleared in found
    assert uncleared not in found


async def test_a_rung_only_sees_its_own_document_kinds(session: AsyncSession) -> None:
    """The book-library rung must never rank a student's own upload, exactly as
    `test_licence_gate.py` proves for the chunk arms."""
    upload = await _document(session, kind=DocumentKind.USER_UPLOAD)
    await _page(session, upload, page=1, axis=0)

    candidates = await ranking.page_vector_arm(
        session,
        embedding=_unit_vector(0),
        model=MODEL,
        role=PageEmbeddingRole.VISUAL_TEXT,
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
        limit=50,
    )

    assert upload not in {candidate.document_id for candidate in candidates}


# ---------------------------------------------------- model and role are part of the key ---


async def test_a_different_models_vectors_never_rank_against_this_one(
    session: AsyncSession,
) -> None:
    """Two vectors of the same dimension from two models are not interchangeable (§32.14's
    reasoning, applied to this table) — a re-embedding run must be able to write a new
    model's rows without them silently outranking or diluting the old model's results."""
    document = await _document(session)
    await _page(session, document, page=1, axis=0, model="some-other-visual-model")

    candidates = await ranking.page_vector_arm(
        session,
        embedding=_unit_vector(0),
        model=MODEL,
        role=PageEmbeddingRole.VISUAL_TEXT,
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
        limit=50,
    )

    assert candidates == []


# -------------------------------------------------------------------------- the silo boost ---


def test_the_boost_is_additive_on_page_scores_too() -> None:
    """`blend_pages` reuses `Silo.boost` unchanged — the same additive-not-multiplicative
    reasoning `test_ranking.py` proves for chunks applies identically here, because the
    boost is a cross-cutting production concern orthogonal to which signal ranks
    relevance."""
    university, major = uuid.uuid4(), uuid.uuid4()
    silo = Silo(university_id=university, major_id=major)
    global_page = ranking.PageCandidate(
        document_id=uuid.uuid4(),
        document_title="Global",
        page=1,
        university_id=None,
        major_id=None,
        similarity=0.5,
    )
    scoped_page = ranking.PageCandidate(
        document_id=uuid.uuid4(),
        document_title="Scoped",
        page=1,
        university_id=university,
        major_id=major,
        similarity=0.5,
    )

    scored = dict(ranking.blend_pages([global_page, scoped_page], silo=silo))

    assert scored[global_page] == pytest.approx(0.5 + GLOBAL_BOOST)
    assert scored[scoped_page] == pytest.approx(0.5 + UNIVERSITY_AND_MAJOR_BOOST)


# ------------------------------------------------------------------------------- the floor ---


async def test_the_floor_is_what_makes_empty_reachable_here_too(session: AsyncSession) -> None:
    """Without a floor, an ANN index answers every query with *something* — the same
    reasoning `rank`'s own floor exists for, applied to the standalone visual arm."""
    document = await _document(session)
    await _page(session, document, page=1, axis=1)  # orthogonal to the query below

    passages = await ranking.rank_pages(
        session,
        embedding=_unit_vector(0),
        model=MODEL,
        role=PageEmbeddingRole.VISUAL_TEXT,
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
        silo=Silo(),
        disclosure="course material",
        top_k=8,
        candidate_limit=50,
        floor=0.5,
    )

    assert passages == ()


# --------------------------------------------------------------- resolving to real chunks ---


async def test_a_ranked_page_resolves_to_its_own_chunks_in_reading_order(
    session: AsyncSession,
) -> None:
    """A page with several chunks contributes several consecutive passages, in the page's
    own `order_index` order — never re-sorted by score, since every chunk on one page
    shares that page's score by construction."""
    document = await _document(session)
    await _page(session, document, page=1, axis=0)
    await _chunk(session, document, page=1, text="First chunk on the page.")
    await _chunk(session, document, page=1, text="Second chunk on the page.")

    passages = await ranking.rank_pages(
        session,
        embedding=_unit_vector(0),
        model=MODEL,
        role=PageEmbeddingRole.VISUAL_TEXT,
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
        silo=Silo(),
        disclosure="course material",
        top_k=8,
        candidate_limit=50,
        floor=0.0,
    )

    assert [p.text for p in passages] == [
        "First chunk on the page.",
        "Second chunk on the page.",
    ]
    assert all(p.page == 1 for p in passages)
    assert all(p.disclosure == "course material" for p in passages)


async def test_the_best_matching_page_is_resolved_first(session: AsyncSession) -> None:
    """Pages in ranked-score order, then within each page its own reading order — the two
    orderings this pipeline promises, proven together."""
    document = await _document(session)
    await _page(session, document, page=1, axis=1)  # a worse match
    await _page(session, document, page=2, axis=0)  # the exact match
    await _chunk(session, document, page=1, text="Weaker page.")
    await _chunk(session, document, page=2, text="Exact match page.")

    passages = await ranking.rank_pages(
        session,
        embedding=_unit_vector(0),
        model=MODEL,
        role=PageEmbeddingRole.VISUAL_TEXT,
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
        silo=Silo(),
        disclosure="course material",
        top_k=8,
        candidate_limit=50,
        floor=0.0,
    )

    assert passages[0].text == "Exact match page."
    assert passages[0].page == 2


async def test_top_k_counts_passages_not_pages(session: AsyncSession) -> None:
    """A page contributing three short chunks is three passages toward the cut — the same
    unit `top_k` counts everywhere else in this pipeline."""
    document = await _document(session)
    await _page(session, document, page=1, axis=0)
    await _chunk(session, document, page=1, text="One.")
    await _chunk(session, document, page=1, text="Two.")
    await _chunk(session, document, page=1, text="Three.")

    passages = await ranking.rank_pages(
        session,
        embedding=_unit_vector(0),
        model=MODEL,
        role=PageEmbeddingRole.VISUAL_TEXT,
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
        silo=Silo(),
        disclosure="course material",
        top_k=2,
        candidate_limit=50,
        floor=0.0,
    )

    assert len(passages) == 2
    assert [p.text for p in passages] == ["One.", "Two."]
