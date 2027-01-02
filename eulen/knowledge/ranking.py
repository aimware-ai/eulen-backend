"""§10.5's ranking pipeline, in the order §10.5 fixes it (§10.3.1, §10.3.3, §10.5,
§32.39).

```
hybrid candidate generation  (pgvector ANN + Postgres full-text/BM25)
        ↓
silo boost                   (university+major > major > global)
        ↓
credibility adjustment       (§10.7 — academic sources only)
        ↓
cross-encoder rerank         (hosted GPU route, top ~40 → top k)
        ↓
capability state recorded    (§10.11)
```

Every stage is here except the last, which belongs to the descent that consults this one.

**The licence gate is unconditional and is the first predicate in both arms** (§10.3.1,
§29.2). `licence_cleared_at IS NOT NULL` is not a filter a caller can pass — there is no
parameter for it and no code path around it — because §4.3.2's sourcing principle is
enforced in the schema and the query rather than by process discipline. An uncleared
document may be ingested and indexed for internal evaluation and can never be returned to
a student.

**The tenant filter is the second, and it is in application code by decision** (§32.21).
A `user_upload` document belongs to exactly one student; a query that omitted the owner
predicate would return one student's uploads to another, and RLS is explicitly not the
enforcement boundary here.

**Two arms, two statements, and deliberately not one.** A shared CTE would be materialised
by Postgres — it is referenced twice — which turns each arm's indexed lookup into a scan of
the whole corpus. Repeating the predicates in each arm is more text and lets the GIN index
serve the lexical arm and the HNSW index serve the vector arm, which is the only shape
that stays fast as the book library grows.

**Two numbers, two jobs, and the floor must read the right one.** `blend`'s score is
set-normalised and exists to *order* candidates; `relevance` is absolute — the same two
arms in the same weights on absolute scales, the lexical one a corpus-rarity-weighted
coverage of the query's own terms (`match_strength`) — and exists to *admit* them.
`retrieval_relevance_floor` governs the second: a threshold under a set-normalised number
is a threshold the set's own best hit always clears, which made `empty` unreachable and
stopped the descent from ever falling through to the rungs beneath the corpus. The
trailhead evaluation's F1, adopted 2026-10-18, is the absolute signal and the corpus
statistics behind it.

**The vector arm degrades rather than gating** (§11.6's posture, one layer out). No query
embedding, or no embeddings written for this corpus yet, drops the arm and keeps the
lexical one: less precise ranking, never absent ranking. The reverse also holds — a chunk
whose `search_vector` was never written still ranks on the vector arm.

**§10.3.3's quality flags are resolved here, which is what "at the retrieval boundary"
means.** Ingestion's standing discipline is *flag rather than delete*: a page that failed
its repetition check or its script check is marked and kept, because the context needed to
decide what to do with it exists at retrieval and not at parse time. A flagged chunk is
down-weighted rather than hidden — it is still the only passage in the corpus that covers
some topics, and the alternative to a suspect passage is frequently no passage at all.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any, Final

from sqlalchemy import ColumnElement, Select, and_, bindparam, false, func, literal, or_, select
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.knowledge import text as text_tools
from eulen.knowledge.corpus import not_from_kit
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusChunkEmbedding,
    CorpusDocument,
    CorpusPageEmbedding,
    DocumentKind,
    PageEmbeddingRole,
)
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import Charge, Reranker
from eulen.knowledge.silos import Silo
from eulen.knowledge.sources import disclosure_for

logger = logging.getLogger(__name__)

LEXICAL_WEIGHT: Final = 0.45
VECTOR_WEIGHT: Final = 0.55
"""How the two arms combine, as weights summing to one (§10.5).

Vector leads, and by a small margin. The corpus is prose from textbooks and papers, where
the question a student asks and the sentence that answers it rarely share vocabulary — the
paraphrase case the vector arm exists for. Lexical is close behind rather than a tiebreaker
because it is the arm that finds a named theorem, a drug name or a citation key exactly,
and those are the queries where being approximately right is being wrong.

Delegated engineering, tuned against §10.13's harness, and **scored separately per
language** (§10.5, §22.1): Arabic morphology changes what the lexical arm can do, so a
single pair of weights validated only in English would be a pair of weights validated for
half the product.
"""

QUALITY_FLAG_PENALTY: Final = 0.08
"""What each of §10.3.3's flags costs a chunk's score.

Per flag rather than per flagged chunk, so a page that failed its extraction-confidence
check *and* its repetition check ranks below one that failed only the first — which is the
information the flags carry and a boolean would discard.

Small on purpose. The flags mark *suspect* content, not wrong content, and §10.3.3's whole
discipline is that suspicion is resolved where context exists rather than by deletion at
parse time. A penalty large enough to hide a flagged chunk would be a deletion with extra
steps, and the passage it hid is often the only one in the corpus on its topic.
"""

LOW_CONFIDENCE_PARSE: Final = 0.5
LOW_CONFIDENCE_PENALTY: Final = 0.05
"""§10.3.3's per-page extraction confidence, applied at the retrieval boundary.

A document the parser was not confident about is a document whose chunks may not say what
they appear to say — which matters more here than anywhere else, because §10.12 verifies a
quotation against exactly these bytes. A chunk from a badly-extracted page can still be
quoted correctly; it is simply less likely to be worth quoting.
"""

ITERATIVE_SCAN_MODE: Final = "relaxed_order"
"""How the two ANN arms keep the candidate count they ask for when a predicate filters rows.

**`hnsw.ef_search` defaults to 40, and both arms ask for `retrieval_candidate_limit` = 50**
(`config/base.py`). With an approximate index, a query that filters returns fewer rows than
requested, because the filter is applied *after* the index scan: measured, the page arm
returned 40 of 50 rows at full clearance and 38.1 at half, with recall@50 0.7195 against
exact search (`docs/evaluations/tessera/EVALUATION.md` E1–E3, the repository's own two
statements). pgvector's own remedy is the per-transaction iterative scan, which keeps scanning
until the requested number of *eligible* rows exists (0.8.0+; the deployment, the CI image and
the README's development instance all carry 0.8.1 or later — `0013_visual_page_embeddings.py`
records the deployed version).

**`relaxed_order` rather than `strict_order`**, both of which fill the limit: relaxed measured
higher recall@50 in every corpus it was measured on — 0.8871 against 0.8772 at 60,000 pages,
0.9815 against 0.9773 at 12,000, 0.8922 against 0.8832 at 100,600 chunks — at the same
latency. What this setting makes approximate is the *order*, not the membership: both arms'
orders are re-derived downstream (`blend`, `blend_pages`), and the count is what the arm
promises §10.5's pipeline.

**The one bound left at its default is `hnsw.max_scan_tuples`** — 20,000, pgvector's own
(founder's decision, 2026-10-18). E1–E3 vary `hnsw.ef_search` and the two iterative modes;
they never sweep this bound, so nothing in them prices raising it. E14 measures it instead
(`docs/evaluations/tessera/EVALUATION.md` §3.4): the real `vector_arm` over 100,400 chunks in 103
documents, eight filter shapes down to one 50-chunk eligible document, PostgreSQL 18.4 with pgvector
0.8.1. **The bound does not bind.** Every query filled 50 of 50 at every density; EXPLAIN
ANALYZE shows the index scan delivering 52–278 rows to fill `LIMIT` 50; and per-query recall
is identical at 20,000, 200,000 and 1,000,000 — a 50× larger budget moves not one query. The
student-material shapes never reach the index: owned and document-scoped statements take an
exact plan (`Gather Merge`, or `Seq Scan → Hash Join → Sort top-N`) with recall 1.0, the
non-HNSW plan E2 already recorded, and the memory stop (`hnsw.scan_mem_multiplier` ×
`work_mem`, 4 MB here) leaves fill and latency flat across multipliers 1, 4 and 16. **The
bound is silent**: a scan that exhausts it returns fewer rows than the statement asked for and
cannot tell that from an eligible set holding fewer, so a shortfall arrives at `merge` as
ordinary candidates rather than as a signal. Left as measured rather than raised: a short
result is not evidence of exhaustion — a student's own material is often smaller than the
limit, and there is nothing to fill — and at these densities nothing comes close.
"""


@dataclass(frozen=True, slots=True)
class Candidate:
    """One chunk as the hybrid arms produced it, before any adjustment.

    Carries the document metadata the later stages need — the two silo columns, the
    quality flags, the parse confidence — so the pipeline runs entirely in memory after
    the two queries rather than reaching back to the database once per stage.
    """

    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    text: str
    page: int | None
    bbox: dict[str, Any] | None
    token_count: int
    quality_flags: tuple[str, ...]
    university_id: uuid.UUID | None
    major_id: uuid.UUID | None
    parse_confidence: float | None
    document_kind: DocumentKind
    """What the document is, so its §22.4 disclosure follows the document rather than the
    rung that happened to find it. A bookmarked web page served by the personal-material
    rung must still be described as a web page."""
    preprint: bool
    """Whether the document is a preprint server's deposit (`CorpusDocument.preprint`), for the
    same reason: a saved preprint served back by the personal-material rung is still a
    preprint."""
    lexical_score: float = 0.0
    vector_score: float = 0.0
    """The similarity the vector arm *listed* this chunk with, and `0.0` for a chunk it did not
    list — the arm's ranked opinion, which is what `blend` fuses to order candidates. Not a
    claim about relevance: a chunk outside the arm's nearest `retrieval_candidate_limit` is
    unlisted, not dissimilar (`similarity` is that claim)."""
    similarity: float | None = None
    """This chunk's cosine similarity to the turn's query vector, or `None` where it has none —
    what `relevance` weighs, so what the floor admits on.

    Filled for every merged candidate (`with_similarities`), not only those the vector arm
    listed: a chunk the lexical arm found below the arm's cut is as similar as it is, and a
    zero there would be where the nearest-neighbour list was cut — a cut that falls closer
    to the query as the corpus grows, away from the corpus the floor was calibrated on.
    `None` is a fact, not a zero: the chunk has no vector under the consulted model — not
    embedded yet, or the turn carried no query vector — so `relevance` judges it on the
    lexical arm alone (§11.6)."""
    match_strength: float = 0.0
    """This candidate's **absolute** match strength: the idf-weighted share of the query's
    discriminating terms the chunk carries (the trailhead evaluation's F1, adopted
    2026-10-18), in `[0, 1]`.

    Absolute in the sense that fixes the relevance floor: computed from corpus statistics
    (`corpus_lexeme_frequencies`) rather than from the other candidates in this set, so it
    answers "how well does this passage match this query" instead of "how much better than
    the set's own best hit", which every max-normalised score answers at exactly `1.0`
    whatever the match. `idf(l) = ln(1 + N / (1 + df(l)))` over the current chunks of the
    lexing configuration, summed over the query lexemes the chunk carries and divided by
    the sum over all of them — a share, so the query's own rarity weighting is what
    decides which of its terms count as discriminating.

    **Attached once, per candidate, after `merge`** (`with_match_strengths`): it is a
    property of the chunk against the query, not of the arm that surfaced it, so a chunk
    the vector arm found on a paraphrase carries the same value the lexical arm would
    have given it — zero, where the chunk shares no lexeme with the query, which is
    exactly why `relevance` never gates on this alone.
    """


def _columns() -> tuple[Any, ...]:
    """The chunk-and-document payload both arms select.

    One tuple rather than two lists, because the two arms differ only in how they *find*
    rows and must not differ in what they return — a column present in one arm and absent
    from the other would make a passage's page depend on which arm surfaced it.
    """
    return (
        CorpusChunk.id,
        CorpusChunk.document_id,
        CorpusChunk.text,
        CorpusChunk.page,
        CorpusChunk.bbox,
        CorpusChunk.token_count,
        CorpusChunk.quality_flags,
        CorpusDocument.title,
        CorpusDocument.university_id,
        CorpusDocument.major_id,
        CorpusDocument.parse_confidence,
        CorpusDocument.kind,
        CorpusDocument.preprint,
    )


def eligible(
    statement: Select[Any],
    *,
    kinds: Sequence[DocumentKind],
    user_id: uuid.UUID | None,
    document_ids: Sequence[uuid.UUID] | None,
    owned_only: bool = False,
) -> Select[Any]:
    """Every predicate that decides whether a chunk may be returned at all.

    **`licence_cleared_at IS NOT NULL` first, unconditionally** (§10.3.1). It takes no
    parameter and has no override: `tests/eulen/knowledge/test_licence_gate.py` is §29.2's
    non-optional test and it asserts against this function, because a gate a caller can
    pass an argument to is a gate a caller can pass the wrong argument to.

    **Then `superseded_at IS NULL`, on the same terms** (`knowledge/lifecycle.py`). A
    superseded chunk is text the document used to contain, kept only so that a citation a
    released answer already carries still resolves — grounding a *new* answer on it would
    quote the source as saying something it no longer says. It is a parameterless gate for
    the licence gate's reason: there is no caller for whom retired text is the right answer,
    so there is nothing for an argument to select.

    It sits here rather than in each arm because this is the function whose name promises
    it: the vector arm is already closed by construction — `supersede` deletes the chunk's
    embeddings, so an inner join to `corpus_chunk_embeddings` cannot reach one — and
    stating the predicate once, where both arms pass, is what stops that remaining true only
    for as long as nobody changes how embeddings are retired.

    **Then the tenant filter** (§32.21). A document with an owner is readable only by that
    owner; a document with none belongs to the corpus and is readable by everyone. Passing
    `user_id=None` therefore restricts to ownerless documents rather than widening to all
    of them — the safe direction, and the one a missing principal should produce.

    **`owned_only` is the student's-own-material rung's tenant filter** (§32.21): it admits a
    document only if its owner is `user_id`, with no ownerless fallback. The corpus's own
    documents — a cached paper, a book — are ownerless, and a rung that serves *someone's own
    material* must never serve those as if they were, whichever kinds it is asked for.

    `document_ids` is §10.6's explicit scope, already resolved from visible identifiers to
    the documents they name.
    """
    owned: ColumnElement[bool] = false() if owned_only else CorpusDocument.owner_user_id.is_(None)
    if user_id is not None:
        owned = or_(owned, CorpusDocument.owner_user_id == user_id)

    narrowed = statement.join(CorpusDocument, CorpusDocument.id == CorpusChunk.document_id).where(
        CorpusDocument.licence_cleared_at.is_not(None),
        CorpusChunk.superseded_at.is_(None),
        # **Then `deleted_at IS NULL`, on the same terms** (§16.1). A document the student
        # removed from their Library is text the corpus still holds and retrieval must never
        # return — the same parameterless gate as the two above, and for the same reason: there
        # is no caller for whom a source its owner has put away is the right answer. Soft
        # deletion keeps the rows so the citation pointing at them survives and an identical
        # re-upload can restore them; this one predicate is what makes "kept" mean "not used".
        CorpusDocument.deleted_at.is_(None),
        CorpusDocument.kind.in_(tuple(kinds)),
        owned,
    )
    if document_ids is not None:
        return narrowed.where(CorpusDocument.id.in_(tuple(document_ids)))
    return narrowed if user_id is None else narrowed.where(not_from_kit(user_id))


async def lexical_arm(
    session: AsyncSession,
    *,
    query: str,
    configuration: str,
    kinds: Sequence[DocumentKind],
    user_id: uuid.UUID | None,
    document_ids: Sequence[uuid.UUID] | None,
    limit: int,
    owned_only: bool = False,
) -> list[Candidate]:
    """Postgres full-text ranking over `corpus_chunks.search_vector` (§10.5).

    `ts_rank_cd` rather than `ts_rank` because cover density accounts for how close the
    matched lexemes are to each other, which is what distinguishes a passage *about* a topic
    from one that mentions its words in three unrelated paragraphs. The query itself is
    built by `text.to_tsquery`, which owns the configuration cast both arms depend on.

    The configuration is chosen by the *query's* language (§10.5, `text.configuration`) and
    the chunks were lexed by their *document's*. Matching them is what makes the arm work
    per language, and what makes an Arabic query miss every English chunk: the caller asks for
    those a second time, in English (`library.CorpusSource`).
    """
    tsquery = text_tools.to_tsquery(configuration, literal(query))
    score = func.ts_rank_cd(CorpusChunk.search_vector, tsquery)
    statement = eligible(
        select(*_columns(), score.label("score")),
        kinds=kinds,
        user_id=user_id,
        document_ids=document_ids,
        owned_only=owned_only,
    ).where(CorpusChunk.search_vector.op("@@")(tsquery))
    rows = await session.execute(statement.order_by(score.desc()).limit(limit))
    return [_candidate(row, lexical=float(row.score)) for row in rows]


async def _scan_until_the_limit(session: AsyncSession) -> None:
    """Ask pgvector's index scan to keep going until the statement's own `LIMIT` is filled.

    `set_config(..., true)` is `SET LOCAL`, and that scope is the point: it lives exactly as
    long as the transaction `Database.session()` opened around this arm's statement
    (`eulen/data/engine.py` commits one transaction per block), so it cannot reach the next
    query that borrows the pooled connection. Both arms' callers run their statement inside
    such a block — `CorpusSource._consult` and `VisualPageSource._search_visual`.

    Called by the two ANN arms and nothing else: the lexical arm scans no index that filters,
    and `eulen/memory/service.py` does not order by distance at all.
    """
    await session.execute(
        sql_text("SELECT set_config('hnsw.iterative_scan', :mode, true)"),
        {"mode": ITERATIVE_SCAN_MODE},
    )


async def vector_arm(
    session: AsyncSession,
    *,
    embedding: Sequence[float],
    model: str,
    kinds: Sequence[DocumentKind],
    user_id: uuid.UUID | None,
    document_ids: Sequence[uuid.UUID] | None,
    limit: int,
    owned_only: bool = False,
) -> list[Candidate]:
    """pgvector approximate nearest neighbours over `corpus_chunk_embeddings` (§10.5).

    Cosine distance, matching the HNSW index's `vector_cosine_ops`: an index built for one
    operator does not serve another, and a query that used a different distance would fall
    back to a sequential scan while looking like it was using the index.

    `model` is part of the predicate rather than an assumption. Two vectors of the same
    dimension from two models are not interchangeable (§32.14), so a re-embedding run that
    writes a new model's rows alongside the old ones must not have both answer one query.

    **The predicates beside the `LIMIT` are why `_scan_until_the_limit` is here**
    (`ITERATIVE_SCAN_MODE`): with the default `hnsw.ef_search` of 40, this statement returned
    at most 40 of the 50 candidates it was asked for — the count the caller's pipeline is
    built on.
    """
    distance = CorpusChunkEmbedding.embedding.cosine_distance(list(embedding))
    similarity = (literal(1.0) - distance).label("score")
    statement = eligible(
        select(*_columns(), similarity),
        kinds=kinds,
        user_id=user_id,
        document_ids=document_ids,
        owned_only=owned_only,
    ).join(
        CorpusChunkEmbedding,
        and_(
            CorpusChunkEmbedding.chunk_id == CorpusChunk.id,
            CorpusChunkEmbedding.model == model,
        ),
    )
    await _scan_until_the_limit(session)
    rows = await session.execute(statement.order_by(distance).limit(limit))
    return [_candidate(row, vector=float(row.score)) for row in rows]


def _candidate(row: Any, *, lexical: float = 0.0, vector: float | None = None) -> Candidate:
    return Candidate(
        chunk_id=row.id,
        document_id=row.document_id,
        document_title=row.title,
        text=row.text,
        page=row.page,
        bbox=row.bbox,
        token_count=row.token_count,
        quality_flags=tuple(row.quality_flags or ()),
        university_id=row.university_id,
        major_id=row.major_id,
        parse_confidence=row.parse_confidence,
        document_kind=DocumentKind(row.kind),
        preprint=bool(row.preprint),
        lexical_score=lexical,
        vector_score=vector if vector is not None else 0.0,
        similarity=vector,
    )


def merge(lexical: Sequence[Candidate], vector: Sequence[Candidate]) -> list[Candidate]:
    """The two arms' candidates, as one set carrying both scores.

    A chunk found by both arms keeps both numbers rather than the better one, which is the
    whole point of a hybrid: agreement between an exact-match signal and a semantic one is
    itself evidence, and taking a maximum would discard it.
    """
    by_chunk: dict[uuid.UUID, Candidate] = {}
    for candidate in (*lexical, *vector):
        held = by_chunk.get(candidate.chunk_id)
        if held is None:
            by_chunk[candidate.chunk_id] = candidate
            continue
        measured = [value for value in (held.similarity, candidate.similarity) if value is not None]
        by_chunk[candidate.chunk_id] = replace(
            held,
            lexical_score=max(held.lexical_score, candidate.lexical_score),
            vector_score=max(held.vector_score, candidate.vector_score),
            similarity=max(measured) if measured else None,
        )
    return list(by_chunk.values())


async def with_match_strengths(
    session: AsyncSession,
    candidates: Sequence[Candidate],
    *,
    query: str,
    configuration: str,
) -> list[Candidate]:
    """Each candidate with its `match_strength` filled, whatever arm surfaced it. Asked again in
    another language's words, a candidate keeps the better of the two.

    One statement for the whole set, run after `merge`, because the strength is a
    property of (chunk, query) and not of an arm: computing it inside the lexical arm
    would leave every vector-only candidate at zero by construction, and computing it
    twice would be two chances for the two arms to disagree about one number.

    The statement is `match_strength`'s definition executed rather than described: the
    query's lexemes, from the `to_tsvector` lexing `to_tsquery` matches with, weighed by `idf`
    from `corpus_lexeme_frequencies` and `corpus_lexeme_totals`, summed over the lexemes the
    chunk's own `search_vector` carries, and divided by the sum over the query's. Both
    divisions are `float8` on purpose: the counts are integers, and Postgres integer
    division would truncate `ln(1 + N / (1 + df))` to `ln(1 + floor(N / (1 + df)))` —
    measured: every idf collapsed onto `ln(2)` and the weights stopped being weights. A
    candidate whose chunk carries none of the query's lexemes comes back absent from the
    result and is filled at `0.0` — the honest value for a pure paraphrase match, which
    `relevance` then reads alongside the vector arm rather than instead of it.

    A query that lexes to nothing (every term a stop word) has no discriminating terms to
    share; the denominator is guarded and every strength is `0.0`, which leaves a candidate's
    similarity as the only thing the floor weighs (`relevance`).

    **A configuration whose shared corpus is empty weighs every query term equally.** The
    statistics count only documents that belong to no one (§32.97), so `N` is `0` wherever no
    book, cached page or fetched paper exists yet in a language — and there `ln(1 + N / (1 +
    df))` is `0` for every term, which would score a student's own upload `0.0` and let it fall
    under the floor however well it matched. Every `df` is at most `N`, so at `N = 0` all of them
    are `0`, and the normalised weights tend to equal shares as `N` falls to it; a weight of `1`
    per term is that limit, and it changes nothing wherever a shared corpus exists.
    """
    if not candidates:
        return []
    rows = await session.execute(
        sql_text(
            """
            WITH q AS (
                SELECT t.word AS lexeme
                FROM unnest(to_tsvector(CAST(:cfg AS regconfig), :query))
                    AS t(word, positions, weights)
            ),
            total AS (
                SELECT COALESCE(
                    (SELECT n.chunk_count FROM corpus_lexeme_totals AS n
                     WHERE n.config_name = :name),
                    0
                )::float8 AS n
            ),
            weights AS (
                SELECT q.lexeme AS lexeme,
                       CASE WHEN total.n = 0 THEN 1.0::float8
                            ELSE ln(1 + total.n / (1 + COALESCE(f.chunk_count, 0))::float8)
                       END AS idf
                FROM q
                CROSS JOIN total
                LEFT JOIN corpus_lexeme_frequencies AS f
                  ON f.config_name = :name AND f.lexeme = q.lexeme
            ),
            carried AS (
                SELECT c.id AS chunk_id, SUM(w.idf) AS carried_idf
                FROM (SELECT id, search_vector FROM corpus_chunks WHERE id IN :ids) AS c
                JOIN unnest(c.search_vector) AS t(word, positions, weights) ON TRUE
                JOIN weights AS w ON w.lexeme = t.word
                GROUP BY c.id
            )
            SELECT carried.chunk_id,
                   carried.carried_idf / NULLIF((SELECT SUM(idf) FROM weights), 0) AS strength
            FROM carried
            """
        ).bindparams(bindparam("ids", expanding=True)),
        {
            "cfg": configuration,
            "name": configuration,
            "query": query,
            "ids": [c.chunk_id for c in candidates],
        },
    )
    strengths = {row.chunk_id: float(row.strength or 0.0) for row in rows}
    return [
        replace(
            candidate,
            match_strength=max(candidate.match_strength, strengths.get(candidate.chunk_id, 0.0)),
        )
        for candidate in candidates
    ]


async def with_similarities(
    session: AsyncSession,
    candidates: Sequence[Candidate],
    *,
    embedding: Sequence[float],
    model: str,
) -> list[Candidate]:
    """Each candidate with its `similarity` filled, or `None` where its chunk has no vector.

    `with_match_strengths`' reasoning, applied to the other arm. The vector arm lists its
    nearest `retrieval_candidate_limit` chunks, so a chunk only the lexical arm found had no
    similarity at all, and the floor weighed it as a zero — not its similarity but where the
    nearest-neighbour list was cut. Scored here instead, one statement for the whole set, by
    the expression the vector arm itself ranks with, so a chunk both arms found keeps the
    number the arm reported.

    **The order is not changed by this.** `vector_score`, the arm's listed opinion, is what
    `blend` orders by, and it stays as listed: measured on the gold set, ordering by every
    candidate's similarity moved Arabic nDCG@8 from 0.888 to 0.877 and admitted nothing more
    at the shipped floor (`eval/launch/relevance_floor.json`). This is the floor's input.

    **A chunk with no vector under `model` comes back `None`**, never zero: it has not been
    embedded — mid-ingestion, or before `knowledge.reembed` has run after a model change —
    and `relevance` judges it on the evidence that exists, the lexical arm, instead of capping
    it at `LEXICAL_WEIGHT` beneath a floor derived for two arms (§11.6).
    """
    if not candidates:
        return []
    distance = CorpusChunkEmbedding.embedding.cosine_distance(list(embedding))
    rows = await session.execute(
        select(CorpusChunkEmbedding.chunk_id, (literal(1.0) - distance).label("score")).where(
            CorpusChunkEmbedding.model == model,
            CorpusChunkEmbedding.chunk_id.in_([candidate.chunk_id for candidate in candidates]),
        )
    )
    similarities = {row.chunk_id: float(row.score) for row in rows}
    return [
        replace(candidate, similarity=similarities.get(candidate.chunk_id))
        for candidate in candidates
    ]


def relevance(candidate: Candidate) -> float:
    """One candidate's **absolute** relevance, in `[0, 1]`: what
    `retrieval_relevance_floor` governs.

    `LEXICAL_WEIGHT * match_strength + VECTOR_WEIGHT * similarity` — the same two arms
    the ordering blends, in the same weights, on absolute scales instead of set-normalised
    ones. The floor governs this and not `blend`'s score, which is the whole fix the
    relevance floor needed: `blend`'s arms are normalised within the candidate set, so its
    best hit was `0.45 + 0.55` for every query that matched anything and a floor beneath
    that was a floor nothing could fall under — measured on the gold set, the old basis
    rejected 0 of 211 unanswerable pairs at `0.05`, so `empty` was unreachable and the
    descent never fell through to the academic and web rungs. An absolute number is what
    makes "consulted, and genuinely nothing matched" reachable again
    (`config/base.py`'s `retrieval_relevance_floor`, `ranking.rank`).

    **The weighted sum, and not the maximum of the two arms — measured, not assumed.**
    The maximum ("does any arm claim this passage") was the first design, and the gold-set
    replay (`eval/launch/relevance_floor.json`, `tools/relevance_floor_eval.py`) rejects
    it: the vector arm alone hands an incidental match a cosine in the same band as a real
    one, so `max` admits nearly every unanswerable pair (fallback 0.024 at floor 0.36)
    where the weighted sum demands aggregate evidence (0.630 at the same floor, at 0.991
    grounding). Agreement between the arms is evidence in *both* directions — it orders
    here and it admits here — and one strong arm still gets its weighted say.

    The vector term is the candidate's `similarity` — its real cosine, whether or not the arm
    listed it (`with_similarities`) — and never `vector_score`, which is the arm's ordering.

    **A candidate with no similarity is judged on the lexical arm alone** (§11.6's
    degradation: no embedding model, no query vector, or no vector written for this chunk
    yet). The weights are shares of *present* evidence, so such a candidate is judged on
    that arm's own absolute scale — `match_strength` alone — instead of being capped at
    `LEXICAL_WEIGHT` and failing a floor derived for two arms. A corpus rung degraded to its
    lexical arm is "less precise ranking, never absent ranking", and the floor must not make
    it absent. The decision is the candidate's rather than the rung's: one book embedded and
    another still waiting are judged each on what exists for it.

    Clamped at zero: a cosine similarity can be negative, and a passage no arm claims is
    not a result — never a negative-scored one.
    """
    if candidate.similarity is None:
        return max(0.0, candidate.match_strength)
    return max(
        0.0,
        LEXICAL_WEIGHT * candidate.match_strength + VECTOR_WEIGHT * candidate.similarity,
    )


def _normalised(values: Sequence[float]) -> float:
    """The divisor that puts an arm's scores on `[0, 1]` within this candidate set.

    Within the set rather than against an absolute scale, because `ts_rank_cd` has no
    upper bound and its magnitude depends on document length and query length — so the
    only meaningful statement it supports is "this passage matched better than that one".
    Cosine similarity is already bounded and normalising it against its own maximum is
    harmless: the ordering is unchanged and the two arms end up comparable, which is what
    the weighted sum requires.

    **This normalisation serves the ordering, and only the ordering.** A set-normalised
    number cannot say anything about whether a match is good — the set's own best hit is
    `1.0` whatever it matched — so it must never decide admission: `relevance` and the
    floor beneath `rank` read absolute numbers (`match_strength`, `similarity`) for exactly
    this reason.
    """
    largest = max(values, default=0.0)
    return largest if largest > 0.0 else 1.0


def blend(candidates: Sequence[Candidate], *, silo: Silo) -> list[tuple[Candidate, float]]:
    """Stages 2 and 3: the weighted arms, the silo boost, and the quality adjustment.

    Additive throughout, on one `[0, 1]` scale. See `silos.py` for why the boost is
    additive rather than multiplicative — the same reasoning governs the penalties, which
    subtract a fixed amount of relevance rather than scaling a good match more than a bad
    one.

    **This score orders candidates and never admits them.** Its arms are normalised within
    the set (`_normalised`), so the number is a *ranking* — "better than that one" — and
    not a relevance a threshold could sit under. Admission is `relevance`'s absolute
    number, applied in `rank`; keeping the two apart is what makes both honest.

    **Stage 3 is §10.5's credibility adjustment, and in this phase its content is §10.3.3's
    quality signals.** The credibility signals proper — DOAJ membership, retraction status,
    citation count and recency (§10.7, §32.40) — describe *academic sources*, which arrive
    with the source stack in Phase 8 and join this stage there. What exists now is the
    corpus's own quality record, which is real, is populated by ingestion, and is exactly
    the "resolved at the retrieval boundary" §10.3.3 asks for.
    """
    lexical_divisor = _normalised([candidate.lexical_score for candidate in candidates])
    vector_divisor = _normalised([candidate.vector_score for candidate in candidates])

    scored: list[tuple[Candidate, float]] = []
    for candidate in candidates:
        score = LEXICAL_WEIGHT * (candidate.lexical_score / lexical_divisor)
        score += VECTOR_WEIGHT * (candidate.vector_score / vector_divisor)
        score += silo.boost(university_id=candidate.university_id, major_id=candidate.major_id)
        score -= QUALITY_FLAG_PENALTY * len(candidate.quality_flags)
        if (
            candidate.parse_confidence is not None
            and candidate.parse_confidence < LOW_CONFIDENCE_PARSE
        ):
            score -= LOW_CONFIDENCE_PENALTY
        scored.append((candidate, max(0.0, score)))
    scored.sort(key=lambda entry: (-entry[1], str(entry[0].chunk_id)))
    return scored


def as_passage(candidate: Candidate, score: float, *, disclosure: str) -> Passage:
    """One ranked candidate, as everything downstream of ranking sees it.

    `disclosure` is the rung's own, and is overridden by the document's kind (and, for a paper,
    by whether it is a preprint) where §22.4 has words for it (`sources.disclosure_for`). The
    override is what keeps §10.6's explicit scope honest: a bookmarked web page answered by the
    personal-material rung is described as a web page, never as the student's own material.
    """
    return Passage(
        chunk_id=candidate.chunk_id,
        document_id=candidate.document_id,
        document_title=candidate.document_title,
        text=candidate.text,
        disclosure=disclosure_for(
            candidate.document_kind, default=disclosure, preprint=candidate.preprint
        ),
        score=score,
        page=candidate.page,
        bbox=dict(candidate.bbox) if candidate.bbox is not None else None,
        token_count=candidate.token_count,
    )


async def rank(
    candidates: Sequence[Candidate],
    *,
    query: str,
    silo: Silo,
    reranker: Reranker,
    disclosure: str,
    top_k: int,
    floor: float,
    rerank_ceiling: int = 0,
    charge: Charge | None = None,
    deadline: float | None = None,
) -> tuple[Passage, ...]:
    """Stages 2 through 4, and the relevance floor beneath them (§10.5, §10.11).

    **The floor is applied before the rerank, not after**, and the ordering is deliberate.
    The floor exists so that `empty` is reachable at all — a vector index answers every
    query with *something*, and a rung that always returned its worst matches would satisfy
    §10.1.1's descent at the first rung and never fall through. Applying it first also keeps
    the cross-encoder's input to material that is plausibly relevant, which is where its
    compute is worth spending. A caller with nowhere to fall through to passes zero, which
    admits every candidate (`library.CorpusSource._consult`).

    **The floor reads `relevance` — the absolute number — and never the blended score.**
    The blend is normalised within the candidate set, so its top hit always scored as if it
    were a perfect match and a floor beneath that admitted everything; the floor governs
    the weighted arms' absolute claim (`relevance`), which is what lets a query the corpus
    only incidentally matches fall through to the rungs beneath. A candidate with no
    similarity is judged on its lexical arm's own scale (`relevance`'s renormalisation). The silo
    boost
    and the §10.3.3 penalties stay out of the comparison as well, and for two reasons that
    are one: a boost is a preference between matches, not evidence of a match, and a
    flagged chunk is *down-weighted rather than hidden* (§10.3.3) — a penalty inside the
    gate would be hiding with extra steps.

    **`rerank_ceiling` bounds what the reranker is asked to score, before the model sees it**
    (§10.5). Two arms at `retrieval_candidate_limit` each is up to a hundred merged
    candidates, and the stage that costs the most per candidate must not be the one given the
    least bounded input. The cut is taken from the *blended* order, so what is discarded is
    what the ranking already put lowest; zero means unbounded, which is the right default for
    a caller whose candidate set is small by construction. The external rungs carry the same
    bound through `candidate_ranking.rank`.

    The reranker sees at most the shortlist and returns it reordered; `top_k` then cuts. That
    is §10.5's "top ~50 → top k", with the candidate limit set by the caller's query and the
    cut set here.
    """
    scored = [entry for entry in blend(candidates, silo=silo) if relevance(entry[0]) >= floor]
    if not scored:
        return ()
    passages = [as_passage(candidate, score, disclosure=disclosure) for candidate, score in scored]
    shortlist = passages[: max(1, rerank_ceiling)] if rerank_ceiling else passages
    # `deadline` is the rung's own, so the rerank is bounded by what the rung has left
    # (`rerank.bounded`) rather than by a ceiling that cut the ordinary case short.
    reordered = await reranker.rerank(query, shortlist, charge=charge, deadline=deadline)
    return tuple(reordered[:top_k])


# --------------------------------------------------- page ranking (§33.1 item 5) ---
#
# The confirmed `visual+text` formulation ranks *pages*, not chunks, in a completely
# separate embedding space (`corpus_page_embeddings`, 2048-d, vs. this module's 1024-d
# chunk vectors) — `eval/pixel/confirmatory-v1/PREREGISTRATION.md` §10 found it
# significantly ahead of the shipped text pipeline in both languages, "ranking pages
# directly (not fused with the text arm)". This is therefore a second, independent
# pipeline rather than a third arm blended into `blend()` above: no lexical fallback, no
# quality-flag or parse-confidence penalty (both are chunk-OCR-confidence signals; a page
# embedding ranks the pixels themselves, which those flags do not describe), and no
# rerank stage (neither experimental run measured one on top of this arm — see
# `eulen/knowledge/library.py`'s `VisualPageSource` for why that is a deliberate
# faithfulness choice, not an oversight). What *is* reused: the same licence gate, the
# same tenant filter, and the same additive silo boost every other corpus-backed rung
# applies, because those are cross-cutting production concerns orthogonal to which signal
# ranks relevance, not part of what the confirmatory run measured or did not measure.


@dataclass(frozen=True, slots=True)
class PageCandidate:
    """One page as the visual arm's ANN query produced it, before the silo boost."""

    document_id: uuid.UUID
    document_title: str
    page: int
    university_id: uuid.UUID | None
    major_id: uuid.UUID | None
    similarity: float


def page_eligible(
    statement: Select[Any],
    *,
    role: PageEmbeddingRole,
    model: str,
    kinds: Sequence[DocumentKind],
    user_id: uuid.UUID | None,
    document_ids: Sequence[uuid.UUID] | None,
) -> Select[Any]:
    """Every predicate that decides whether a page vector may be ranked at all.

    Mirrors `eligible()` exactly — the licence gate first and unconditionally, then the
    tenant filter — over `corpus_page_embeddings` joined to `corpus_documents` instead of
    `corpus_chunks`. Two predicates this table needs that a chunk query does not: `model`
    (two vectors of the same dimension from two models are not interchangeable, §32.14's
    reasoning applied to this table) and `role` (§33.1 item 5's formulation — today always
    `visual_text`, but a row from a future formulation must not silently rank alongside
    this one).
    """
    owned: ColumnElement[bool] = CorpusDocument.owner_user_id.is_(None)
    if user_id is not None:
        owned = or_(owned, CorpusDocument.owner_user_id == user_id)

    narrowed = statement.join(
        CorpusDocument, CorpusDocument.id == CorpusPageEmbedding.document_id
    ).where(
        CorpusDocument.licence_cleared_at.is_not(None),
        CorpusDocument.deleted_at.is_(None),
        CorpusDocument.kind.in_(tuple(kinds)),
        owned,
        CorpusPageEmbedding.model == model,
        CorpusPageEmbedding.role == role,
    )
    if document_ids is not None:
        return narrowed.where(CorpusDocument.id.in_(tuple(document_ids)))
    return narrowed if user_id is None else narrowed.where(not_from_kit(user_id))


async def page_vector_arm(
    session: AsyncSession,
    *,
    embedding: Sequence[float],
    model: str,
    role: PageEmbeddingRole,
    kinds: Sequence[DocumentKind],
    user_id: uuid.UUID | None,
    document_ids: Sequence[uuid.UUID] | None,
    limit: int,
) -> list[PageCandidate]:
    """pgvector approximate nearest neighbours over `corpus_page_embeddings` — the visual
    arm's whole candidate generation, with no lexical counterpart (§33.1 item 5).

    Cosine distance against the `halfvec_cosine_ops` HNSW index, mirroring `vector_arm`'s
    own reasoning: an index built for one operator does not serve another.

    **The count this arm asks for is the count it returns**, wherever that many eligible
    pages exist (`_scan_until_the_limit`, `ITERATIVE_SCAN_MODE`): the predicates beside the
    `LIMIT` — licence, tenant, kind, model, role — are exactly the ones that used to shrink
    the result below `retrieval_candidate_limit` after the index scan had ended.
    """
    distance = CorpusPageEmbedding.embedding.cosine_distance(list(embedding))
    similarity = (literal(1.0) - distance).label("score")
    statement = page_eligible(
        select(
            CorpusPageEmbedding.document_id,
            CorpusPageEmbedding.page,
            CorpusDocument.title,
            CorpusDocument.university_id,
            CorpusDocument.major_id,
            similarity,
        ),
        role=role,
        model=model,
        kinds=kinds,
        user_id=user_id,
        document_ids=document_ids,
    )
    await _scan_until_the_limit(session)
    rows = await session.execute(statement.order_by(distance).limit(limit))
    return [
        PageCandidate(
            document_id=row.document_id,
            document_title=row.title,
            page=row.page,
            university_id=row.university_id,
            major_id=row.major_id,
            similarity=float(row.score),
        )
        for row in rows
    ]


def blend_pages(
    candidates: Sequence[PageCandidate], *, silo: Silo
) -> list[tuple[PageCandidate, float]]:
    """The visual arm's own stage 2: the additive silo boost, on the same `[0, 1]`-ish
    cosine scale the existing floor setting already governs.

    No stage 3 (no chunk-level quality signal exists at page granularity) and no
    normalisation-by-maximum (`_normalised`, above) — there is exactly one arm here, so
    nothing needs putting on a comparable scale with anything else. Cosine similarity is
    already bounded in `[-1, 1]` and a real match sits well inside `[0, 1]`, which is what
    lets `retrieval_relevance_floor` govern this arm too rather than needing a second,
    unmeasured floor invented for it.

    **The boost orders; it never admits.** `rank_pages` gates on the page's own
    similarity, not on this score — the same split `rank` applies to chunks, for the same
    reason: a boost is a preference between matches, and folding it into the gated number
    is how a scoped student's irrelevant page (or chunk) rides its silo boost past a floor
    it does not clear on relevance.
    """
    scored = [
        (
            candidate,
            candidate.similarity
            + silo.boost(university_id=candidate.university_id, major_id=candidate.major_id),
        )
        for candidate in candidates
    ]
    scored.sort(key=lambda entry: (-entry[1], str(entry[0].document_id), entry[0].page))
    return scored


async def resolve_page_passages(
    session: AsyncSession, ranked: Sequence[tuple[PageCandidate, float]], *, disclosure: str
) -> list[Passage]:
    """Ranked pages, resolved down to the real, citation-ready chunks that live on them.

    **In ranked-page order, then in each page's own reading order** — never re-sorted by
    score afterwards, because every chunk on one page shares that page's score by
    construction and a stable sort keeping insertion order is what makes "the page's own
    words, in the order they appear" survive the resolution. A page with several short
    chunks contributes several consecutive passages rather than one page vector's score
    being split arbitrarily among them.

    Reuses `corpus_chunks` and `as_passage` unchanged: this is what lets §10.12's
    citation contract, `message_citations` and the region-B renderer stay exactly as they
    are for a passage the visual arm chose, exactly as they are for one the hybrid arm
    chose — the two arms differ in *how a page is chosen*, never in what downstream does
    with the chunk that resulted.
    """
    if not ranked:
        return []
    keys = [(candidate.document_id, candidate.page) for candidate, _ in ranked]
    statement = (
        select(*_columns())
        .join(CorpusDocument, CorpusDocument.id == CorpusChunk.document_id)
        .where(
            # `superseded_at IS NULL` here as well as in `eligible()`, and it is not
            # redundant: this path resolves already-ranked *pages* into chunks, so it never
            # passes through `eligible()`, and supersession is a fact about a chunk rather
            # than about its document — a re-ingested document holds retired and current
            # chunks at once, and both answer to the same `(document_id, page)`.
            CorpusChunk.superseded_at.is_(None),
            # `deleted_at IS NULL` for the same reason, and here it *is* a document fact: a
            # page ranked a moment ago can have been removed since, and resolving it would
            # hand the turn text the student has just put away.
            CorpusDocument.deleted_at.is_(None),
            or_(
                *(
                    and_(CorpusChunk.document_id == document_id, CorpusChunk.page == page)
                    for document_id, page in keys
                )
            ),
        )
    )
    rows = await session.execute(
        statement.order_by(CorpusChunk.document_id, CorpusChunk.order_index)
    )
    by_page: dict[tuple[uuid.UUID, int], list[Any]] = {}
    for row in rows:
        by_page.setdefault((row.document_id, row.page), []).append(row)

    passages: list[Passage] = []
    for candidate, score in ranked:
        for row in by_page.get((candidate.document_id, candidate.page), ()):
            passages.append(as_passage(_candidate(row), score, disclosure=disclosure))
    return passages


async def rank_pages(
    session: AsyncSession,
    *,
    embedding: Sequence[float],
    model: str,
    role: PageEmbeddingRole,
    kinds: Sequence[DocumentKind],
    user_id: uuid.UUID | None,
    document_ids: Sequence[uuid.UUID] | None,
    silo: Silo,
    disclosure: str,
    top_k: int,
    candidate_limit: int,
    floor: float,
) -> tuple[Passage, ...]:
    """The visual arm, start to finish: ANN over pages, silo boost, floor, resolve to
    chunks, cut to `top_k` (§33.1 item 5).

    The floor is applied on page scores before resolution, for the same reason `rank`
    applies it before the rerank: without one, `empty` is unreachable, because an ANN
    index answers every query with *something*. It gates on the page's own similarity —
    this arm's absolute relevance — and not on the boosted score it orders by (see
    `blend_pages`). `top_k` here counts *passages*, not
    pages — a page contributing three short chunks is three passages toward the cut, so
    the caller's budget means the same thing this arm returns as it does everywhere else.
    """
    candidates = await page_vector_arm(
        session,
        embedding=embedding,
        model=model,
        role=role,
        kinds=kinds,
        user_id=user_id,
        document_ids=document_ids,
        limit=candidate_limit,
    )
    scored = [entry for entry in blend_pages(candidates, silo=silo) if entry[0].similarity >= floor]
    if not scored:
        return ()
    passages = await resolve_page_passages(session, scored, disclosure=disclosure)
    return tuple(passages[:top_k])


__all__ = [
    "LEXICAL_WEIGHT",
    "LOW_CONFIDENCE_PARSE",
    "LOW_CONFIDENCE_PENALTY",
    "QUALITY_FLAG_PENALTY",
    "VECTOR_WEIGHT",
    "Candidate",
    "PageCandidate",
    "as_passage",
    "blend",
    "blend_pages",
    "eligible",
    "lexical_arm",
    "merge",
    "page_eligible",
    "page_vector_arm",
    "rank",
    "rank_pages",
    "relevance",
    "resolve_page_passages",
    "vector_arm",
    "with_match_strengths",
    "with_similarities",
]
