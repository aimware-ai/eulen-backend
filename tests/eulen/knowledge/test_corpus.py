"""The corpus write path and the two candidate arms, against real Postgres (§10.4, §10.5,
§29.3).

**Both arms are exercised against the real indexes**, because both are SQL rather than
Python and neither can be checked anywhere else. The lexical arm's `tsvector` is computed
by Postgres under a per-language configuration; the vector arm is a pgvector cosine search
against an HNSW index built for that operator. A test that stubbed either would prove that
the stub works.

The vector arm's vectors here are written directly rather than produced by an embedding
model. That is deliberate and it is not a stub: what this file checks is the *query* —
that cosine ordering is what comes back, that a model name partitions the rows, and that a
chunk with no vector is simply absent from the arm — and none of those depend on where the
numbers came from. Whether the embeddings are any *good* is §10.13's question, and it is
asked with a real model on Tier 2's schedule.
"""

from __future__ import annotations

import asyncio
import json
import math
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.events import streams
from eulen.accounts.models import Major
from eulen.data.engine import Database
from eulen.knowledge import corpus, events, ranking
from eulen.knowledge.models import (
    EMBEDDING_DIMENSIONS,
    VISUAL_EMBEDDING_DIMENSIONS,
    CapabilityState,
    CorpusChunk,
    CorpusDocument,
    CorpusLexemeFrequency,
    CorpusLexemeTotal,
    DocumentKind,
    NotCheckedReason,
    PageEmbeddingRole,
    RetrievalEvent,
)
from eulen.knowledge.silos import Silo
from eulen.knowledge.sources import Consultation, SourceKind, SourceOutcome
from tests.conftest import until_waiting_on_a_lock

ENGLISH = "Mitosis separates the chromosomes into two identical sets."
ARABIC = "الانقسام المتساوي يفصل الكروموسومات إلى مجموعتين متطابقتين داخل النواة."


def unit_vector(*, angle: float) -> list[float]:
    """A 1024-dimension vector on the unit circle of its first two axes.

    Two axes rather than random noise, so "closer" is arithmetic a reader can check: a
    query at angle zero is nearest the chunk at angle zero and furthest from the one at a
    right angle to it, and the assertion below says exactly that rather than trusting a
    seed.
    """
    vector = [0.0] * EMBEDDING_DIMENSIONS
    vector[0] = math.cos(angle)
    vector[1] = math.sin(angle)
    return vector


async def _document(
    session: AsyncSession, *, language: str = "en", **kwargs: Any
) -> CorpusDocument:
    return await corpus.add_document(
        session,
        kind=DocumentKind.BOOK,
        title="A textbook",
        language=language,
        licence_cleared_at=datetime.now(UTC),
        **kwargs,
    )


async def _chunk(
    session: AsyncSession, document: CorpusDocument, body: str, **kwargs: Any
) -> CorpusChunk:
    return await corpus.add_chunk(
        session,
        document,
        body=body,
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
        **kwargs,
    )


# ------------------------------------------------------------------ the write path ---


async def test_a_chunk_is_lexed_on_the_way_in(session: AsyncSession) -> None:
    """A null `search_vector` matches nothing rather than raising, so a chunk inserted
    around `add_chunk` would be invisible to the lexical arm and silently so."""
    document = await _document(session)
    chunk = await _chunk(session, document, ENGLISH)

    stored = await session.scalar(
        select(CorpusChunk.search_vector).where(CorpusChunk.id == chunk.id)
    )

    assert stored
    assert "mitosi" in str(stored)


async def test_chunks_written_together_are_the_ones_add_chunk_would_write(
    session: AsyncSession,
) -> None:
    """The same vectors, configurations and measures, and the same shared counts."""

    async def counted() -> dict[tuple[str, str], int]:
        rows = await session.execute(
            select(
                CorpusLexemeFrequency.config_name,
                CorpusLexemeFrequency.lexeme,
                CorpusLexemeFrequency.chunk_count,
            )
        )
        totals = await session.execute(
            select(CorpusLexemeTotal.config_name, CorpusLexemeTotal.chunk_count)
        )
        return {(a, b): n for a, b, n in rows} | {(a, "*"): n for a, n in totals}

    async def stored(document: CorpusDocument) -> list[tuple[Any, ...]]:
        rows = await session.execute(
            select(
                CorpusChunk.order_index,
                CorpusChunk.text,
                CorpusChunk.token_count,
                CorpusChunk.search_config,
                CorpusChunk.search_vector,
            )
            .where(CorpusChunk.document_id == document.id)
            .order_by(CorpusChunk.order_index)
        )
        return [tuple(row) for row in rows]

    bodies = [ENGLISH, ARABIC, ENGLISH]
    one_by_one, together = await _document(session), await _document(session)

    start = await counted()
    for index, body in enumerate(bodies):
        await corpus.add_chunk(
            session,
            one_by_one,
            body=body,
            order_index=index,
            english_configuration="english",
            arabic_configuration="arabic",
        )
    middle = await counted()
    chunks = await corpus.add_chunks(
        session,
        together,
        bodies,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    end = await counted()

    assert await stored(together) == await stored(one_by_one)
    assert [chunk.text for chunk in chunks] == bodies
    first = {key: middle[key] - start.get(key, 0) for key in middle}
    assert {key: end[key] - middle[key] for key in end} == first
    assert any(first.values())


async def test_no_chunks_is_nothing_to_write(session: AsyncSession) -> None:
    document = await _document(session)

    assert (
        await corpus.add_chunks(
            session, document, [], english_configuration="english", arabic_configuration="arabic"
        )
        == []
    )


async def test_an_arabic_document_is_lexed_with_the_arabic_configuration(
    session: AsyncSession,
) -> None:
    """§10.5: lexical scoring behaves differently under Arabic morphology, so the BM25 arm
    uses an Arabic-aware configuration — which is the difference between an arm that ranks
    and an arm that does not (§22.1)."""
    document = await _document(session, language="ar")
    chunk = await _chunk(session, document, ARABIC)

    stored = await session.scalar(
        select(CorpusChunk.search_vector).where(CorpusChunk.id == chunk.id)
    )
    found = await ranking.lexical_arm(
        session,
        query="الكروموسومات",
        configuration="arabic",
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
        limit=10,
    )

    assert stored
    assert [candidate.chunk_id for candidate in found] == [chunk.id]


async def test_a_chunks_lexemes_are_counted_in_on_the_way_in(session: AsyncSession) -> None:
    """The corpus statistics `match_strength` weighs against (the trailhead evaluation's
    F1). Two chunks sharing a word and each carrying another: the shared word is counted
    once per chunk carrying it, and the totals count chunks rather than words."""
    document = await _document(session)
    await _chunk(session, document, "quantum entanglement")
    await _chunk(session, document, "quantum mechanics")

    counts = sorted(
        (
            await session.execute(
                select(CorpusLexemeFrequency.chunk_count).where(
                    CorpusLexemeFrequency.config_name == "english"
                )
            )
        ).scalars()
    )
    total = await session.scalar(
        select(CorpusLexemeTotal.chunk_count).where(CorpusLexemeTotal.config_name == "english")
    )

    assert counts == [1, 1, 2], "the shared word counts for both chunks, the singles for one"
    assert total == 2


async def test_two_writers_counting_one_word_take_turns_rather_than_deadlocking(
    database: Database,
) -> None:
    """**The deadlock hold-calibration run 41648773612 met (2026-11-03).** A chunk's words are
    one upsert and the total another, and a writer holds every row it counted until it commits.
    Here the first writer has counted a chunk and holds the total. The second counts a word and
    then waits for that total, and the first then counts the second's word. Each waits for the
    other, so Postgres aborts one, and the turn it belonged to lost an external result. Both
    must complete, and the statistics must count all three chunks exactly once."""
    async with database.session() as setup:
        first_id = (await _document(setup)).id
        second_id = (await _document(setup)).id

    async def second_writer() -> None:
        async with database.session() as session:
            document = await session.get(CorpusDocument, second_id)
            assert document is not None
            await _chunk(session, document, "zymurgy")

    async with database.session() as first:
        document = await first.get(CorpusDocument, first_id)
        assert document is not None
        await _chunk(first, document, "quantum")
        racing = asyncio.create_task(second_writer())
        await until_waiting_on_a_lock(database)
        await corpus.add_chunk(
            first,
            document,
            body="zymurgy",
            order_index=1,
            english_configuration="english",
            arabic_configuration="arabic",
        )
    await racing

    async with database.session() as session:
        counts = sorted(
            (
                await session.execute(
                    select(CorpusLexemeFrequency.chunk_count).where(
                        CorpusLexemeFrequency.config_name == "english"
                    )
                )
            ).scalars()
        )
        total = await session.scalar(
            select(CorpusLexemeTotal.chunk_count).where(CorpusLexemeTotal.config_name == "english")
        )

    assert counts == [1, 2], "the shared word counted once per chunk, the other word once"
    assert total == 3


async def test_a_students_own_document_never_moves_the_shared_statistics(
    session: AsyncSession,
) -> None:
    """§32.97: only a document that belongs to no one is counted. A student's upload feeds
    nothing every other query reads — so nobody can probe it through the weights, or lower a
    word's weight for everyone by uploading it — and is still ranked against the shared
    weights: its rare word scores as the shared corpus has never seen it."""
    from eulen.accounts.models import User

    user = User(email=f"uploader-{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    book = await _document(session)
    await _chunk(session, book, "quantum mechanics")
    before = (
        sorted(
            (
                await session.execute(
                    select(CorpusLexemeFrequency.lexeme, CorpusLexemeFrequency.chunk_count)
                )
            ).tuples()
        ),
        await session.scalar(
            select(CorpusLexemeTotal.chunk_count).where(CorpusLexemeTotal.config_name == "english")
        ),
    )

    upload = await corpus.add_document(
        session,
        kind=DocumentKind.USER_UPLOAD,
        title="My notes",
        language="en",
        licence_cleared_at=datetime.now(UTC),
        owner_user_id=user.id,
    )
    private = await _chunk(session, upload, "quantum zanzibar")
    after = (
        sorted(
            (
                await session.execute(
                    select(CorpusLexemeFrequency.lexeme, CorpusLexemeFrequency.chunk_count)
                )
            ).tuples()
        ),
        await session.scalar(
            select(CorpusLexemeTotal.chunk_count).where(CorpusLexemeTotal.config_name == "english")
        ),
    )
    found = await ranking.lexical_arm(
        session,
        query="quantum zanzibar",
        configuration="english",
        kinds=(DocumentKind.USER_UPLOAD,),
        user_id=user.id,
        document_ids=None,
        limit=10,
    )
    [strength] = await ranking.with_match_strengths(
        session,
        [candidate for candidate in found if candidate.chunk_id == private.id],
        query="quantum zanzibar",
        configuration="english",
    )

    assert before == after, "the upload's words reached the shared statistics"
    assert private.search_config == "english", "it is still lexed and labelled"
    # N = 1 shared chunk; "quantum" is in it, "zanzibar" is in no counted chunk.
    assert strength.match_strength == pytest.approx(1.0)


async def test_with_no_shared_corpus_every_query_term_weighs_the_same(
    session: AsyncSession,
) -> None:
    """A language with no book, page or paper yet has `N = 0`, where every idf would be
    `ln(1) = 0` and a student's own upload would score nothing. The weights take their limit
    instead — equal shares — so the upload is scored by how many of the query's terms it
    carries."""
    from eulen.accounts.models import User

    user = User(email=f"first-{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    upload = await corpus.add_document(
        session,
        kind=DocumentKind.USER_UPLOAD,
        title="My notes",
        language="en",
        licence_cleared_at=datetime.now(UTC),
        owner_user_id=user.id,
    )
    both = await _chunk(session, upload, "quantum entanglement")
    half = await _chunk(session, upload, "quantum mechanics")
    found = await ranking.lexical_arm(
        session,
        query="quantum entanglement",
        configuration="english",
        kinds=(DocumentKind.USER_UPLOAD,),
        user_id=user.id,
        document_ids=None,
        limit=10,
    )
    strengths = {
        candidate.chunk_id: candidate.match_strength
        for candidate in await ranking.with_match_strengths(
            session, found, query="quantum entanglement", configuration="english"
        )
    }

    assert await session.scalar(select(CorpusLexemeTotal.chunk_count)) is None, "N is 0"
    assert strengths[both.id] == pytest.approx(1.0)
    assert strengths[half.id] == pytest.approx(0.5)


async def test_match_strength_is_the_idf_weighted_share_of_the_querys_terms(
    session: AsyncSession,
) -> None:
    """The definition, executed: `idf(l) = ln(1 + N / (1 + df(l)))` over the current chunks
    of the lexing configuration, summed over the query's terms a chunk carries and divided
    by the sum over all of them. Rare terms are the discriminating ones, so the chunk
    carrying the rare term carries the whole share where it carries both."""
    document = await _document(session)
    both = await _chunk(session, document, "quantum entanglement")
    partial = await _chunk(session, document, "quantum mechanics")
    neither = await _chunk(session, document, "thermodynamics")
    found = await ranking.lexical_arm(
        session,
        query="quantum entanglement",
        configuration="english",
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
        limit=10,
    )
    by_chunk = {candidate.chunk_id: candidate for candidate in found}
    # `with_match_strengths` reads a candidate's `chunk_id` and nothing else — the third
    # carries the unmatched chunk's id so the strength of a chunk no arm surfaced (the
    # paraphrase case) is measurable here too.
    candidates = [
        by_chunk[both.id],
        by_chunk[partial.id],
        replace(by_chunk[both.id], chunk_id=neither.id, lexical_score=0.0),
    ]
    strengths = await ranking.with_match_strengths(
        session, candidates, query="quantum entanglement", configuration="english"
    )

    # N = 3 current chunks; the shared term appears in 2 of them and the rare one in 1.
    shared = math.log(1 + 3 / 3)
    rare = math.log(1 + 3 / 2)
    assert strengths[0].match_strength == pytest.approx(1.0)
    assert strengths[1].match_strength == pytest.approx(shared / (shared + rare))
    assert strengths[2].match_strength == 0.0


async def test_a_token_count_is_measured_once_at_write_time(session: AsyncSession) -> None:
    """§8.4's truncation reads it on every grounded turn, and counting a corpus's tokens
    per turn would be paying the ingestion cost again on the request path."""
    document = await _document(session)
    chunk = await _chunk(session, document, ENGLISH)

    assert chunk.token_count > 0


async def test_a_page_without_a_rectangle_is_refused_by_the_schema(
    session: AsyncSession,
) -> None:
    """§10.4's check constraint: a bbox without a page addresses nothing, and a page whose
    rectangle was lost cannot satisfy §10.12's page-span check."""
    from sqlalchemy.exc import IntegrityError

    document = await _document(session)

    # In a savepoint, so the deliberately-failing statement does not leave the enclosing
    # transaction aborted for the fixture's own commit — the same mechanism
    # `events.record_safely` uses, and for the same reason.
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await _chunk(session, document, ENGLISH, page=3)


async def test_a_chunk_records_the_overlap_it_repeats(session: AsyncSession) -> None:
    """What the chunker carried forward is stored beside the text, and a chunk written whole
    repeats nothing."""
    document = await _document(session)
    carried = await _chunk(session, document, ENGLISH, carried=7)
    whole = await _chunk(session, document, ARABIC)

    stored = dict(
        (
            await session.execute(
                select(CorpusChunk.id, CorpusChunk.carried_characters).where(
                    CorpusChunk.id.in_((carried.id, whole.id))
                )
            )
        )
        # Materialised first: a `Result` has `keys()`, so `dict` would read it as a mapping.
        .tuples()
        .all()
    )

    assert stored == {carried.id: 7, whole.id: 0}


@pytest.mark.parametrize("carried", [-1, len(ENGLISH) + 1])
async def test_an_overlap_that_is_not_a_prefix_of_the_text_is_refused_by_the_schema(
    session: AsyncSession, carried: int
) -> None:
    """A reader removes `carried_characters` from the front of the text, so a value outside
    the text would remove nothing it should or more than the chunk holds."""
    from sqlalchemy.exc import IntegrityError

    document = await _document(session)

    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await _chunk(session, document, ENGLISH, carried=carried)


async def test_an_unpaginated_chunk_stores_sql_null_rather_than_json_null(
    session: AsyncSession,
) -> None:
    """The failure this guards is silent in Python and visible only in Postgres: a JSON
    `null` is not SQL `NULL`, so the check constraint would reject every web page and
    `bbox IS NULL` would be false for every row that has no rectangle."""
    document = await _document(session)
    chunk = await _chunk(session, document, ENGLISH)

    stored = await session.scalar(
        select(CorpusChunk.id).where(CorpusChunk.id == chunk.id, CorpusChunk.bbox.is_(None))
    )

    assert stored == chunk.id


# -------------------------------------------------------------------- the vector arm ---


async def test_the_vector_arm_ranks_by_cosine_distance(session: AsyncSession) -> None:
    """The pgvector half of §10.5's hybrid, against the operator its index was built for —
    a query using a different distance falls back to a sequential scan while looking like
    it is using the index."""
    document = await _document(session)
    near = await _chunk(session, document, "near")
    far = await _chunk(session, document, "far")
    await corpus.add_embedding(session, near, model="test-embed", embedding=unit_vector(angle=0.0))
    await corpus.add_embedding(
        session, far, model="test-embed", embedding=unit_vector(angle=math.pi / 2)
    )

    found = await ranking.vector_arm(
        session,
        embedding=unit_vector(angle=0.05),
        model="test-embed",
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
        limit=10,
    )

    assert [candidate.chunk_id for candidate in found] == [near.id, far.id]
    assert found[0].vector_score > found[1].vector_score


async def test_a_second_models_vectors_do_not_answer_the_first_models_query(
    session: AsyncSession,
) -> None:
    """§32.14: two vectors of the same dimension from two models are not interchangeable,
    so a re-embedding run writes the new model's rows *alongside* the old ones and the
    model is part of the predicate rather than an assumption."""
    document = await _document(session)
    chunk = await _chunk(session, document, "only under the other model")
    await corpus.add_embedding(session, chunk, model="other", embedding=unit_vector(angle=0.0))

    found = await ranking.vector_arm(
        session,
        embedding=unit_vector(angle=0.0),
        model="test-embed",
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
        limit=10,
    )

    assert found == []


async def test_a_chunk_with_no_vector_is_simply_absent_from_the_arm(
    session: AsyncSession,
) -> None:
    """A chunk not yet embedded has no row here, which the vector arm reads as "not
    rankable yet" without a null to interpret — and the lexical arm still ranks it."""
    document = await _document(session)
    unembedded = await _chunk(session, document, ENGLISH)

    vector = await ranking.vector_arm(
        session,
        embedding=unit_vector(angle=0.0),
        model="test-embed",
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
        limit=10,
    )
    lexical = await ranking.lexical_arm(
        session,
        query="mitosis chromosomes",
        configuration="english",
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
        limit=10,
    )

    assert vector == []
    assert [candidate.chunk_id for candidate in lexical] == [unembedded.id]


async def test_every_candidate_carries_its_real_cosine_or_none(session: AsyncSession) -> None:
    """`with_similarities` is the vector arm's claim about every merged candidate, not only
    the ones it listed: the number it reported for a chunk it found, the chunk's own cosine
    for one only the lexical arm found, and `None` — never zero — for a chunk with no vector
    under the model, including one embedded only under another."""
    document = await _document(session)
    listed = await _chunk(session, document, "listed by the vector arm")
    unlisted = await _chunk(session, document, ENGLISH)
    unembedded = await _chunk(session, document, "no vector yet")
    other_model = await _chunk(session, document, "another model's vector")
    await corpus.add_embedding(
        session, listed, model="test-embed", embedding=unit_vector(angle=0.0)
    )
    await corpus.add_embedding(
        session, unlisted, model="test-embed", embedding=unit_vector(angle=math.pi / 3)
    )
    await corpus.add_embedding(
        session, other_model, model="other", embedding=unit_vector(angle=0.0)
    )
    query = unit_vector(angle=0.0)
    [found] = await ranking.vector_arm(
        session,
        embedding=query,
        model="test-embed",
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
        limit=1,
    )
    lexical_only = [
        ranking.Candidate(
            chunk_id=chunk.id,
            document_id=document.id,
            document_title=document.title,
            text=chunk.text,
            page=None,
            bbox=None,
            token_count=chunk.token_count,
            quality_flags=(),
            university_id=None,
            major_id=None,
            parse_confidence=None,
            document_kind=DocumentKind.BOOK,
            preprint=False,
        )
        for chunk in (unlisted, unembedded, other_model)
    ]

    filled = await ranking.with_similarities(
        session, [found, *lexical_only], embedding=query, model="test-embed"
    )
    scored = {candidate.chunk_id: candidate.similarity for candidate in filled}

    assert scored[listed.id] == pytest.approx(found.vector_score)
    assert scored[unlisted.id] == pytest.approx(math.cos(math.pi / 3))
    assert scored[unembedded.id] is None
    assert scored[other_model.id] is None
    # The arm's ordering opinion is untouched: what it did not list stays unlisted.
    assert [candidate.vector_score for candidate in filled] == [found.vector_score, 0.0, 0.0, 0.0]


async def test_re_embedding_a_chunk_under_one_model_replaces_its_vector(
    session: AsyncSession,
) -> None:
    """`(chunk_id, model)` is the key, so a second write under the same model is an update
    rather than a duplicate row the arm would return twice."""
    from eulen.knowledge.models import CorpusChunkEmbedding

    document = await _document(session)
    chunk = await _chunk(session, document, ENGLISH)
    await corpus.add_embedding(session, chunk, model="m", embedding=unit_vector(angle=0.0))
    await corpus.add_embedding(session, chunk, model="m", embedding=unit_vector(angle=1.0))

    rows = await session.execute(
        select(CorpusChunkEmbedding).where(CorpusChunkEmbedding.chunk_id == chunk.id)
    )

    assert len(list(rows.scalars().all())) == 1


# ------------------------------------------------------------------ scope narrowing ---


async def test_an_explicit_document_scope_narrows_the_arms(session: AsyncSession) -> None:
    """§10.6's scope, once resolved to the documents it names."""
    wanted = await _document(session)
    other = await _document(session)
    inside = await _chunk(session, wanted, ENGLISH)
    await _chunk(session, other, ENGLISH)

    found = await ranking.lexical_arm(
        session,
        query="mitosis chromosomes",
        configuration="english",
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=[wanted.id],
        limit=10,
    )

    assert [candidate.chunk_id for candidate in found] == [inside.id]


# ---------------------------------------------------------------- coverage, honestly ---


async def test_an_empty_corpus_reports_no_coverage(session: AsyncSession) -> None:
    found = await corpus.coverage(
        session, kinds=(DocumentKind.BOOK,), silo=Silo(), owner_user_id=None
    )

    assert not found.any_document


async def test_coverage_distinguishes_the_scope_from_the_corpus(
    session: AsyncSession,
) -> None:
    """The query that makes `absent` distinguishable from `empty`: documents exist, and
    none is scoped where this student is looking."""
    university = uuid.uuid4()
    await _document(session)

    found = await corpus.coverage(
        session,
        kinds=(DocumentKind.BOOK,),
        silo=Silo(university_id=university),
        owner_user_id=None,
    )

    assert found.any_document
    assert not found.scoped_document


async def test_a_book_of_the_students_major_is_in_their_scope_whoever_teaches_it(
    session: AsyncSession,
) -> None:
    """The university and the major are two layers and either is this student's (§10.5): a
    university with no books of its own does not make the ones on their subject `absent`."""
    major = Major(match_key="biology", canonical_name_en="Biology")
    session.add(major)
    await session.flush()
    await _document(session, major_id=major.id)
    silo = Silo(university_id=uuid.uuid4(), major_id=major.id)

    found = await corpus.coverage(
        session, kinds=(DocumentKind.BOOK,), silo=silo, owner_user_id=None
    )

    assert not found.state_for_no_results(silo)


# ------------------------------------------------------------------- the telemetry ---


async def test_every_outcome_becomes_a_row(session: AsyncSession) -> None:
    """One row per rung, walked or skipped (§10.1.1 requirement 3)."""
    from eulen.accounts.models import User
    from eulen.chat.models import Generation, GenerationStatus, Message, MessageRole, Thread

    user = User(email="telemetry@example.edu.jo")
    session.add(user)
    await session.flush()
    thread = Thread(user_id=user.id)
    session.add(thread)
    await session.flush()
    message = Message(
        thread_id=thread.id,
        role=MessageRole.ASSISTANT,
        content="",
        branch_root_id=uuid.uuid4(),
        sequence=0,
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

    written = await events.record(
        session,
        generation.id,
        Consultation(
            outcomes=(
                SourceOutcome(source=SourceKind.BOOK_LIBRARY, rung=1, state=CapabilityState.EMPTY),
                SourceOutcome(
                    source=SourceKind.ACADEMIC,
                    rung=3,
                    state=CapabilityState.NOT_CHECKED,
                    not_checked_reason=NotCheckedReason.SOURCE_UNAVAILABLE,
                ),
            )
        ),
    )
    rows = await session.execute(select(RetrievalEvent))
    stored = list(rows.scalars().all())

    assert written == 2
    assert {row.source for row in stored} == {"book_library", "academic"}
    assert {row.rung for row in stored} == {1, 3}


async def test_the_no_provider_selected_reason_is_storable(session: AsyncSession) -> None:
    """`no_provider_selected` is a member of the Postgres enum, not only of the Python one.

    The value is added by migration 0019, and a write the database's type rejected would
    surface only in production unless something round-trips it here (§10.11, §32.44).
    """
    from eulen.accounts.models import User
    from eulen.chat.models import Generation, GenerationStatus, Message, MessageRole, Thread

    user = User(email=f"no-provider-{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    thread = Thread(user_id=user.id)
    session.add(thread)
    await session.flush()
    message = Message(
        thread_id=thread.id,
        role=MessageRole.ASSISTANT,
        content="",
        branch_root_id=uuid.uuid4(),
        sequence=0,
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

    await events.record(
        session,
        generation.id,
        Consultation(
            outcomes=(
                SourceOutcome(
                    source=SourceKind.ACADEMIC,
                    rung=3,
                    state=CapabilityState.NOT_CHECKED,
                    not_checked_reason=NotCheckedReason.NO_PROVIDER_SELECTED,
                ),
            )
        ),
    )

    stored = (await session.execute(select(RetrievalEvent))).scalars().one()
    assert stored.state is CapabilityState.NOT_CHECKED
    assert stored.not_checked_reason is NotCheckedReason.NO_PROVIDER_SELECTED


async def _a_committed_generation(database: Database) -> uuid.UUID:
    """A generation row, which `retrieval_events` has a foreign key to.

    Committed rather than pending, so the tests below can open their own transaction over
    it and still reach the after-commit seam — the `session` fixture's transaction is open
    for the whole test, and an append registered inside it would be sent at teardown,
    after every assertion had run.
    """
    from eulen.accounts.models import User
    from eulen.chat.models import Generation, GenerationStatus, Message, MessageRole, Thread

    async with database.session() as session:
        user = User(email=f"streamed-{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        thread = Thread(user_id=user.id)
        session.add(thread)
        await session.flush()
        message = Message(
            thread_id=thread.id,
            role=MessageRole.ASSISTANT,
            content="",
            branch_root_id=uuid.uuid4(),
            sequence=0,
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
        return generation.id


def _consulted() -> Consultation:
    return Consultation(
        outcomes=(
            SourceOutcome(source=SourceKind.BOOK_LIBRARY, rung=1, state=CapabilityState.OK),
            SourceOutcome(source=SourceKind.ACADEMIC, rung=3, state=CapabilityState.EMPTY),
        )
    )


async def test_the_stream_append_waits_for_the_transaction_to_commit(
    database: Database,
) -> None:
    """§25.2's posture on §10.11's write path: measuring must not hold or fail the turn.

    `record` runs before a grounded turn's first token. Awaiting the append there held the
    caller's transaction — its connection and every row it had written — open across a
    third party's latency for up to `INGEST_TIMEOUT`, and made the sink able to abort a
    turn, which §25.2 says it can never do. Registered on the after-commit seam, nothing
    leaves the process while the transaction is open, and the append travels with the
    commit that justified it.
    """
    from tests.eulen.analytics.test_streams import built, capturing

    generation_id = await _a_committed_generation(database)
    transport, seen = capturing()
    streams.register_streams(built(transport))
    try:
        async with database.session() as session:
            assert await events.record(session, generation_id, _consulted()) == 2
            assert seen == [], "registered, not sent, while the transaction is still open"

        assert [datasource for datasource, _ in seen] == ["eulen_retrieval_events"]
        streamed = [json.loads(line) for line in seen[0][1].splitlines()]
        assert [row["source"] for row in streamed] == ["book_library", "academic"]
        assert {row["generation_id"] for row in streamed} == {str(generation_id)}
    finally:
        streams.register_streams(None)


async def test_a_rolled_back_transaction_appends_nothing(database: Database) -> None:
    """The other half of after-commit: the append is registered, not sent, so it leaves
    with the rows that justified it rather than describing a turn that never happened."""
    from tests.eulen.analytics.test_streams import built, capturing

    generation_id = await _a_committed_generation(database)
    transport, seen = capturing()
    streams.register_streams(built(transport))
    try:
        with pytest.raises(RuntimeError):
            async with database.session() as session:
                await events.record(session, generation_id, _consulted())
                raise RuntimeError("the turn failed after its telemetry was written")

        assert seen == []
    finally:
        streams.register_streams(None)


async def test_an_ungrounded_turn_writes_nothing(session: AsyncSession) -> None:
    assert await events.record(session, uuid.uuid4(), Consultation()) == 0


async def test_telemetry_that_cannot_be_written_never_fails_the_turn(
    session: AsyncSession,
) -> None:
    """The answer has already streamed by the time this runs; a `retrieval_events` insert
    that raised would turn a measurement into an outage."""
    written = await events.record_safely(
        session,
        uuid.uuid4(),  # no such generation — the foreign key refuses it
        Consultation(
            outcomes=(
                SourceOutcome(source=SourceKind.BOOK_LIBRARY, rung=1, state=CapabilityState.OK),
            )
        ),
    )

    assert written == 0


# ----------------------------------------- what a vector column can actually hold ---


def test_storable_embedding_states_each_columns_own_bound() -> None:
    """Problem 4's three shapes, in the one predicate every writer refuses on.

    A width the column was not declared with, a value that is not finite, and a magnitude past
    the type's largest finite value. The two ceilings differ by column — `halfvec` holds
    65,504, `vector` far more — so a page vector can be unstorable where a chunk vector is
    fine, and the predicate takes the column's type rather than assuming one.
    """
    page = [0.0] * VISUAL_EMBEDDING_DIMENSIONS
    half = [corpus.HALF_PRECISION_MAXIMUM, *page[1:]]
    float4 = [corpus.FLOAT4_MAXIMUM, *page[1:]]

    assert corpus.storable_embedding(unit_vector(angle=0.0), dimensions=EMBEDDING_DIMENSIONS)
    assert corpus.storable_embedding(
        half, dimensions=VISUAL_EMBEDDING_DIMENSIONS, half_precision=True
    )
    assert corpus.storable_embedding(float4, dimensions=VISUAL_EMBEDDING_DIMENSIONS)

    assert not corpus.storable_embedding([0.1] * 3, dimensions=EMBEDDING_DIMENSIONS)
    assert not corpus.storable_embedding(
        [float("nan"), *page[1:]], dimensions=VISUAL_EMBEDDING_DIMENSIONS, half_precision=True
    )
    assert not corpus.storable_embedding(
        [float("inf"), *page[1:]], dimensions=VISUAL_EMBEDDING_DIMENSIONS, half_precision=True
    )
    # The half-precision ceiling is *the column's*, not the vector's: the same element is
    # refused by a page column and accepted by a chunk-width one.
    assert not corpus.storable_embedding(
        [corpus.HALF_PRECISION_MAXIMUM + 1.0, *page[1:]],
        dimensions=VISUAL_EMBEDDING_DIMENSIONS,
        half_precision=True,
    )
    assert corpus.storable_embedding(
        [corpus.HALF_PRECISION_MAXIMUM + 1.0, *page[1:]], dimensions=VISUAL_EMBEDDING_DIMENSIONS
    )
    assert not corpus.storable_embedding(
        [corpus.FLOAT4_MAXIMUM * 2.0, *[0.0] * (EMBEDDING_DIMENSIONS - 1)],
        dimensions=EMBEDDING_DIMENSIONS,
    )


async def test_the_ceilings_are_the_databases_own(session: AsyncSession) -> None:
    """The constants are pinned to pgvector's behaviour, not to what the format claims.

    At the representable maximum the database stores the value; a magnitude it cannot represent
    (70000), a `NaN` and a `halfvec` column asked for the wrong width are each refused by the
    database *and* by the predicate — which is the whole point of checking before the statement,
    because the database's refusal arrives inside the transaction that also holds a document's
    chunks (`docs/evaluations/tessera/EVALUATION.md` problem 4).
    """
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    document = await _document(session)
    at_the_edge = [corpus.HALF_PRECISION_MAXIMUM, *[0.0] * (VISUAL_EMBEDDING_DIMENSIONS - 1)]
    past_the_edge = [70000.0, *[0.0] * (VISUAL_EMBEDDING_DIMENSIONS - 1)]

    assert corpus.storable_embedding(
        at_the_edge, dimensions=VISUAL_EMBEDDING_DIMENSIONS, half_precision=True
    )
    stored = await corpus.add_page_embedding(
        session,
        document,
        page=1,
        model="m",
        role=PageEmbeddingRole.VISUAL_TEXT,
        embedding=at_the_edge,
    )
    assert stored.embedding == at_the_edge

    assert not corpus.storable_embedding(
        past_the_edge, dimensions=VISUAL_EMBEDDING_DIMENSIONS, half_precision=True
    )
    with pytest.raises(corpus.UnstorableEmbeddingError):
        await corpus.add_page_embedding(
            session,
            document,
            page=2,
            model="m",
            role=PageEmbeddingRole.VISUAL_TEXT,
            embedding=past_the_edge,
        )

    # And the database refuses it too — asked through a savepoint, so the failed statement
    # does not take the test's own transaction with it.
    with pytest.raises(DBAPIError):
        async with session.begin_nested():
            await session.execute(
                text(
                    "INSERT INTO corpus_page_embeddings "
                    "(document_id, page, model, role, embedding) "
                    "VALUES (:document_id, 3, 'm', 'visual_text', CAST(:vector AS halfvec))"
                ),
                {
                    "document_id": document.id,
                    "vector": "[" + ",".join(repr(v) for v in past_the_edge) + "]",
                },
            )


async def test_a_writer_refuses_what_the_column_cannot_hold(session: AsyncSession) -> None:
    """The last line of defence, in the writers every caller shares.

    `corpus.add_embedding` and `corpus.add_page_embedding` are what a tool or a harness
    reaches for, and a vector from either is refused with a *named* cause here rather than as
    a pgvector error inside a transaction that then rolls back — the same failure, said out
    loud (`docs/evaluations/tessera/EVALUATION.md` problem 4).
    """
    document = await _document(session)
    chunk = await _chunk(session, document, ENGLISH)

    with pytest.raises(corpus.UnstorableEmbeddingError):
        await corpus.add_embedding(
            session, chunk, model="m", embedding=[0.1] * (EMBEDDING_DIMENSIONS - 1)
        )
    with pytest.raises(corpus.UnstorableEmbeddingError):
        await corpus.add_embedding(
            session,
            chunk,
            model="m",
            embedding=[float("nan"), *[0.0] * (EMBEDDING_DIMENSIONS - 1)],
        )
    with pytest.raises(corpus.UnstorableEmbeddingError):
        await corpus.add_page_embedding(
            session,
            document,
            page=1,
            model="m",
            role=PageEmbeddingRole.VISUAL_TEXT,
            embedding=[0.5] * (VISUAL_EMBEDDING_DIMENSIONS - 1),
        )

    # The refusals happened before anything was written, so the transaction is still usable.
    assert (
        await session.scalar(select(CorpusChunk.id).where(CorpusChunk.id == chunk.id))
    ) == chunk.id
