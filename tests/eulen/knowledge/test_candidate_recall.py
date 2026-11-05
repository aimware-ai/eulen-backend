"""The candidate count the two ANN arms promise, and the recall it buys (§10.5).

**The defect this pins.** `retrieval_candidate_limit` is 50 (`config/base.py`), and with an
approximate index a query that filters returns fewer rows than requested — the filter is
applied *after* the index scan, and `hnsw.ef_search` defaults to 40. Measured on the
repository's own two statements (`docs/evaluations/tessera/EVALUATION.md` E1–E3): 40 of 50 rows at
full clearance, 38.1 at half, recall@50 0.7195 against exact search.

**The fix, and what is asserted here.** `ranking._scan_until_the_limit` asks pgvector for
its per-transaction iterative scan before each arm's statement, so its limit is filled from
the *eligible* rows. For each arm the test asserts all three of:

1. the same statement **without** the setting is short — the defect, reproduced on this
   corpus rather than taken from the evaluation's tables (measured here: the page arm
   returns 30 of 50, the chunk arm 31);
2. the arm — which sets it — returns exactly `LIMIT` candidates (measured: 50, on every one
   of the ten queries, both arms);
3. the candidates are the ones exact search would have found, above a recall floor
   (measured: recall@50 1.0 on all ten queries here; the scale figures the fix is chosen
   for are the evaluation's 0.8871/0.8922 against 0.7195/0.7294 default).

**Why the plan is pinned (`enable_seqscan = off`, `enable_sort = off`).** At this corpus's
size the planner's cheapest correct plan is a sort, and a sort is *exact* — it would make
all three assertions true (or false) for reasons that have nothing to do with the filtered
index scan. Measured while building this test: with only `enable_seqscan = off`, the plan
was `Limit → Sort → … → Index Scan[pk_corpus_page_embeddings]` and the arm's statement
returned 50 exact rows with the setting off — a vacuous test. With `enable_sort = off` as
well, the plan is `Limit → Nested Loop → Index Scan[ix_…_embedding]` and the same statement
returns 30. The production corpus is large enough that the planner takes the index on its
own (E1/E3: at 1.0 and 0.5 cleared share); `_assert_the_index_serves_the_order` reads the
plan the database actually chose, so the pin is proved rather than assumed.

The corpus is deliberately modest — a few hundred vectors — so this runs in seconds
anywhere the suite runs. It is a *mechanism* test, not a reproduction of E1's scale; the
scale measurements are the evaluation's tables.
"""

from __future__ import annotations

import math
import random
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.knowledge import corpus, ranking
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusChunkEmbedding,
    CorpusPageEmbedding,
    DocumentKind,
    PageEmbeddingRole,
)

MODEL = "eulen/test-recall-embedder"
"""The chunk embedding model every seeded row is written under."""

PAGE_MODEL = "nvidia/llama-nemotron-embed-vl-1b-v2"
"""The configured visual embedder's model — the page table's own key."""

PAGE_INDEX = "ix_corpus_page_embeddings_embedding"
CHUNK_INDEX = "ix_corpus_chunk_embeddings_embedding"
"""The HNSW indexes the two arms exist to use (`models.py`, migrations 0006 and 0013)."""

LIMIT = 50
"""`retrieval_candidate_limit`'s shipped default, which is the number under test."""

DOCUMENTS = 20
PAGES_PER_DOCUMENT = 20
CHUNKS_PER_DOCUMENT = 12
TOPICS = 40
CLEARED_SHARE = 0.5
"""Half the documents are licence-cleared, so the predicates beside each `LIMIT` do what
they do in production — exclude rows the index scan has already visited. Ten of twenty
documents carry 200 eligible pages, and 120 eligible chunks, against a limit of 50."""

QUERIES = 10
SEED = 20261016

PAGE_DIMENSIONS = 2048
CHUNK_DIMENSIONS = 1024

PAGE_RECALL_FLOOR = 0.9
CHUNK_RECALL_FLOOR = 0.9
"""What recall@50 must reach against an exact search over the same eligible rows.

`relaxed_order`'s own measurements at scale are 0.8871 (60,000 pages) and 0.8922 (100,600
chunks) against 0.7195 default — at this corpus's size both arms measure higher, and the
floor sits under the measured values rather than at them, so a small change in HNSW
graph-building across pgvector releases moves the number without turning this into a coin
flip.
"""

PAGE_SHAPE = """
SELECT p.document_id, p.page
FROM corpus_page_embeddings p
JOIN corpus_documents d ON d.id = p.document_id
WHERE d.licence_cleared_at IS NOT NULL
  AND d.deleted_at IS NULL
  AND d.kind IN ('book')
  AND p.model = :model
  AND p.role = 'visual_text'
ORDER BY p.embedding <=> CAST(:vector AS halfvec)
LIMIT {limit}
"""
"""`ranking.page_vector_arm`'s statement, written out for the two probes that must observe
it directly: its plan, and its row count with the iterative scan switched off. The arm
itself cannot answer the second question — it sets the setting as its first statement."""

CHUNK_SHAPE = """
SELECT c.id
FROM corpus_chunks c
JOIN corpus_documents d ON d.id = c.document_id
JOIN corpus_chunk_embeddings e ON e.chunk_id = c.id AND e.model = :model
WHERE d.licence_cleared_at IS NOT NULL
  AND c.superseded_at IS NULL
  AND d.deleted_at IS NULL
  AND d.kind IN ('book')
ORDER BY e.embedding <=> CAST(:vector AS vector)
LIMIT {limit}
"""
"""`ranking.vector_arm`'s statement, written out for the same two probes."""


def _gaussian(rng: random.Random, dimensions: int) -> list[float]:
    return [rng.gauss(0.0, 1.0) for _ in range(dimensions)]


def _unit(values: list[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in values))
    return [value / norm for value in values]


def _clustered(rng: random.Random, topic: list[float], offset: list[float]) -> list[float]:
    """E1's own generator: a vector is its topic, its document's offset, and noise.

    Clustered rather than uniform, because uniform vectors at these widths are all nearly
    orthogonal and an approximate index has nothing to be approximate about.
    """
    noise = _unit(_gaussian(rng, len(topic)))
    return _unit([0.75 * topic[i] + 0.45 * offset[i] + 0.9 * noise[i] for i in range(len(topic))])


def _query(rng: random.Random, basis: list[float]) -> list[float]:
    """A query about `basis`: that vector, plus its own noise (E1's generator)."""
    noise = _unit(_gaussian(rng, len(basis)))
    return _unit([basis[i] + 0.9 * noise[i] for i in range(len(basis))])


def _literal(vector: Sequence[float]) -> str:
    return "[" + ",".join(repr(value) for value in vector) + "]"


async def _seed_pages(session: AsyncSession, rng: random.Random) -> list[list[float]]:
    """Documents, their `halfvec(2048)` pages, and one query per sampled eligible page."""
    centres = [_unit(_gaussian(rng, PAGE_DIMENSIONS)) for _ in range(TOPICS)]
    rows: list[CorpusPageEmbedding] = []
    eligible: list[list[float]] = []
    for index in range(DOCUMENTS):
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title=f"Book {index}",
            language="en",
            licence_cleared_at=datetime.now(UTC) if rng.random() < CLEARED_SHARE else None,
        )
        offset = _unit(_gaussian(rng, PAGE_DIMENSIONS))
        for page in range(1, PAGES_PER_DOCUMENT + 1):
            vector = _clustered(rng, centres[rng.randrange(TOPICS)], offset)
            rows.append(
                CorpusPageEmbedding(
                    document_id=document.id,
                    page=page,
                    model=PAGE_MODEL,
                    role=PageEmbeddingRole.VISUAL_TEXT,
                    embedding=vector,
                )
            )
            if document.licence_cleared_at is not None:
                eligible.append(vector)
    session.add_all(rows)
    await session.flush()
    return [_query(rng, rng.choice(eligible)) for _ in range(QUERIES)]


async def _seed_chunks(session: AsyncSession, rng: random.Random) -> list[list[float]]:
    """Documents, their `vector(1024)` chunks, and one query per sampled eligible chunk."""
    centres = [_unit(_gaussian(rng, CHUNK_DIMENSIONS)) for _ in range(TOPICS)]
    eligible: list[list[float]] = []
    for index in range(DOCUMENTS):
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title=f"Book {index}",
            language="en",
            licence_cleared_at=datetime.now(UTC) if rng.random() < CLEARED_SHARE else None,
        )
        offset = _unit(_gaussian(rng, CHUNK_DIMENSIONS))
        chunks = [
            CorpusChunk(
                document_id=document.id,
                text=f"Chunk {order} of book {index}.",
                token_count=8,
                order_index=order,
                page=None,
                bbox=None,
            )
            for order in range(CHUNKS_PER_DOCUMENT)
        ]
        vectors = [
            _clustered(rng, centres[rng.randrange(TOPICS)], offset)
            for _ in range(CHUNKS_PER_DOCUMENT)
        ]
        session.add_all(chunks)
        await session.flush()
        session.add_all(
            [
                CorpusChunkEmbedding(chunk_id=chunk.id, model=MODEL, embedding=vector)
                for chunk, vector in zip(chunks, vectors, strict=True)
            ]
        )
        await session.flush()
        if document.licence_cleared_at is not None:
            eligible.extend(vectors)
    return [_query(rng, rng.choice(eligible)) for _ in range(QUERIES)]


async def _pin_the_index_plan(session: AsyncSession) -> None:
    """Force the ordered index scan this module is about (see the module docstring)."""
    await session.execute(text("SELECT set_config('enable_seqscan', 'off', true)"))
    await session.execute(text("SELECT set_config('enable_sort', 'off', true)"))


async def _exact_plans(session: AsyncSession) -> None:
    """Hand the planner the only plan that computes the truth: a scan and a sort."""
    await session.execute(text("SELECT set_config('enable_seqscan', 'on', true)"))
    await session.execute(text("SELECT set_config('enable_indexscan', 'off', true)"))
    await session.execute(text("SELECT set_config('enable_bitmapscan', 'off', true)"))
    await session.execute(text("SELECT set_config('enable_sort', 'on', true)"))


async def _shape_serves_the_order(
    session: AsyncSession, *, sql: str, parameters: Mapping[str, Any], index: str
) -> tuple[str, int]:
    """The plan's node path, and what the statement returns as it stands.

    One function for both questions because they must be asked the same way: the plan proves
    `index` is what answers the `ORDER BY`, and the row count is what that same statement
    returns right now — the shortfall when the iterative scan is off.
    """
    plan = await session.scalar(
        text("EXPLAIN (FORMAT JSON) " + sql.format(limit=LIMIT)), dict(parameters)
    )
    nodes: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if node.get("Node Type"):
                label = str(node["Node Type"])
                if node.get("Index Name"):
                    label += f"[{node['Index Name']}]"
                nodes.append(label)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(plan)
    rows = await session.execute(text(sql.format(limit=LIMIT)), dict(parameters))
    return " -> ".join(nodes), len(rows.all())


def _recall(found: Collection[Any], truth: Collection[Any]) -> float:
    return len(set(found) & set(truth)) / LIMIT


async def _exact_pages(session: AsyncSession, query: list[float]) -> set[tuple[uuid.UUID, int]]:
    """Exact-nearest pages over the same eligible set, with every index off."""
    distance = CorpusPageEmbedding.embedding.cosine_distance(query)
    statement = ranking.page_eligible(
        select(CorpusPageEmbedding.document_id, CorpusPageEmbedding.page),
        role=PageEmbeddingRole.VISUAL_TEXT,
        model=PAGE_MODEL,
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
    )
    rows = await session.execute(statement.order_by(distance).limit(LIMIT))
    return {(row.document_id, row.page) for row in rows}


async def _exact_chunks(session: AsyncSession, query: list[float]) -> set[uuid.UUID]:
    """Exact-nearest chunks over the same eligible set, with every index off."""
    distance = CorpusChunkEmbedding.embedding.cosine_distance(query)
    statement = ranking.eligible(
        select(CorpusChunk.id),
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
    ).join(
        CorpusChunkEmbedding,
        and_(
            CorpusChunkEmbedding.chunk_id == CorpusChunk.id,
            CorpusChunkEmbedding.model == MODEL,
        ),
    )
    rows = await session.execute(statement.order_by(distance).limit(LIMIT))
    return {row.id for row in rows}


async def test_the_page_arm_returns_the_count_it_asked_for_and_finds_the_exact_pages(
    session: AsyncSession,
) -> None:
    """§33.1 item 5's arm, on the shape the evaluation measured: a filtered HNSW scan."""
    rng = random.Random(SEED)
    queries = await _seed_pages(session, rng)
    await _pin_the_index_plan(session)
    await session.execute(text("SELECT set_config('hnsw.iterative_scan', 'off', true)"))

    shape, short = await _shape_serves_the_order(
        session,
        sql=PAGE_SHAPE,
        parameters={"model": PAGE_MODEL, "vector": _literal(queries[0])},
        index=PAGE_INDEX,
    )
    assert PAGE_INDEX in shape, shape
    assert short < LIMIT, shape

    found: list[set[tuple[uuid.UUID, int]]] = []
    for query in queries:
        candidates = await ranking.page_vector_arm(
            session,
            embedding=query,
            model=PAGE_MODEL,
            role=PageEmbeddingRole.VISUAL_TEXT,
            kinds=(DocumentKind.BOOK,),
            user_id=None,
            document_ids=None,
            limit=LIMIT,
        )
        assert len(candidates) == LIMIT
        found.append({(candidate.document_id, candidate.page) for candidate in candidates})

    await _exact_plans(session)
    recalls = [
        _recall(candidates, await _exact_pages(session, query))
        for candidates, query in zip(found, queries, strict=True)
    ]
    assert sum(recalls) / len(recalls) >= PAGE_RECALL_FLOOR, recalls


async def test_the_chunk_arm_returns_the_count_it_asked_for_and_finds_the_exact_chunks(
    session: AsyncSession,
) -> None:
    """§10.5's vector arm over `corpus_chunk_embeddings`, same shape, same properties."""
    rng = random.Random(SEED)
    queries = await _seed_chunks(session, rng)
    await _pin_the_index_plan(session)
    await session.execute(text("SELECT set_config('hnsw.iterative_scan', 'off', true)"))

    shape, short = await _shape_serves_the_order(
        session,
        sql=CHUNK_SHAPE,
        parameters={"model": MODEL, "vector": _literal(queries[0])},
        index=CHUNK_INDEX,
    )
    assert CHUNK_INDEX in shape, shape
    assert short < LIMIT, shape

    found: list[set[uuid.UUID]] = []
    for query in queries:
        candidates = await ranking.vector_arm(
            session,
            embedding=query,
            model=MODEL,
            kinds=(DocumentKind.BOOK,),
            user_id=None,
            document_ids=None,
            limit=LIMIT,
        )
        assert len(candidates) == LIMIT
        found.append({candidate.chunk_id for candidate in candidates})

    await _exact_plans(session)
    recalls = [
        _recall(candidates, await _exact_chunks(session, query))
        for candidates, query in zip(found, queries, strict=True)
    ]
    assert sum(recalls) / len(recalls) >= CHUNK_RECALL_FLOOR, recalls
