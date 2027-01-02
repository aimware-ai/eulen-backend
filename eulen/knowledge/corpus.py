"""Writing and describing the corpus: documents, chunks, their lexical vectors and their
embeddings (§10.3.1, §10.4, §10.5, §10.11).

**Every chunk is written through `add_chunk`, and that is what keeps `search_vector`
truthful.** §10.5's lexical arm ranks over a stored `tsvector`, lexed under the
configuration its *document's* language selects — a chunk inserted by a caller that built
its own `INSERT` would be a chunk the lexical arm cannot rank, and it would fail silently
because a null `tsvector` matches nothing rather than raising. The same is true of
`token_count`, which is measured here once rather than recomputed per reader. **It does not
size a turn**: §8.4's truncation costs the *rendered* passage block live, through the same
estimator, so a stored count cannot go stale against the constants it was written under.
What reads it are the ranking and workspace layers, which need a chunk's size without
rendering it.

**This module writes; Phase 9's pipeline decides what to write.** §10.3's ingestion — the
born-digital/scanned branch, the three quality gates, the parser bake-off — is Phase 9's,
and it will call these functions with what it produced. What is here is the schema-facing
half that everything needs: the evaluation harness loads its gold corpus through it, the
tests build their fixtures through it, and ingestion will too. Building two write paths so
that one of them could be "the real one" is how the two diverge.

**`licence_cleared_at` is a parameter with no default, and that is deliberate** (§10.3.1,
§4.3.2). A default of "cleared" would make the gate opt-out; a default of "uncleared"
would make a caller that forgot it wonder why its corpus is invisible. Requiring it makes
clearance a decision taken at every write, which is what a standing sourcing principle
enforced in the schema actually needs.
"""

from __future__ import annotations

import logging
import math
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import (
    ColumnElement,
    Uuid,
    and_,
    bindparam,
    case,
    column,
    exists,
    func,
    literal,
    or_,
    select,
    table,
    update,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import ARRAY, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.ledger import ComputePurpose, ModelCall
from eulen.inference.client import InferenceClient, InferenceError, failed_embedding_calls
from eulen.inference.tokens import count_text
from eulen.knowledge import text as text_config
from eulen.knowledge.models import (
    EMBEDDING_DIMENSIONS,
    VISUAL_EMBEDDING_DIMENSIONS,
    CorpusChunk,
    CorpusChunkEmbedding,
    CorpusDocument,
    CorpusPageEmbedding,
    DocumentKind,
    PageEmbeddingRole,
)
from eulen.knowledge.silos import Coverage, Silo

logger = logging.getLogger(__name__)

HALF_PRECISION_MAXIMUM: Final = 65504.0
"""The largest magnitude a `halfvec` column holds *exactly* — binary16's largest finite value.

pgvector refuses what the format cannot represent: 70000 raises `value out of range: overflow`,
and `NaN` and infinities are refused outright — both measured against the deployed 0.8.1 in
`tests/eulen/knowledge/test_corpus.py`. A magnitude between this and the format's rounding
boundary is instead stored *rounded down* to it (65505 arrives as 65504), and this constant
deliberately does not lean on that: it is what the column represents exactly, so the predicate
and the write boundaries round in the safe direction — they drop the vector rather than sending
the database something whose value depends on its rounding rule.

`corpus_page_embeddings.embedding` is `halfvec(2048)`, so one element past this aborts the
statement that carries it — inside the transaction that also carries a document's chunks
(`docs/evaluations/tessera/EVALUATION.md` problem 4)."""

FLOAT4_MAXIMUM: Final = 3.4028234663852886e38
"""The same bound for `vector` columns, whose elements are 32-bit.

`corpus_chunk_embeddings.embedding` is `vector(1024)`: a magnitude past this is the same
overflow one column over, and `storable_embedding` states both bounds in one place."""


class UnstorableEmbeddingError(ValueError):
    """A vector a column cannot hold reached a writer, and the writer refused it.

    **Raised before the statement runs, so the failure names its cause.** Without it these
    arrive as a pgvector error — "expected 2048 dimensions, not 1024", or an overflow — in
    the middle of a transaction that then rolls back everything written with it. That is the
    failure `docs/evaluations/tessera/EVALUATION.md` problem 4 records: a bad vector aborting
    the write and taking a document's chunks with it.

    The provider paths never reach this. `build_embedder` and
    `ingest.build_page_embedder` drop an unstorable vector as the degradation they already
    have (a document without vectors, a page without a vector), and `batch.py` leaves the
    page — or the document's vectors — out before writing. This is the last line of defence
    for everything else, including a harness or a tool handing over a vector from its own
    evidence.
    """


def storable_embedding(
    values: Sequence[float], *, dimensions: int, half_precision: bool = False
) -> bool:
    """Whether `values` is a vector its column can hold: length, finiteness, magnitude.

    The three ways a provider's answer can fail the schema, and the only three — a length the
    column was not declared with, a value that is not finite, and a magnitude past the type's
    ceiling (`HALF_PRECISION_MAXIMUM`, `FLOAT4_MAXIMUM`). One predicate rather than a check at
    every caller: `tests/eulen/knowledge/test_corpus.py` holds it against the database's own
    behaviour at each boundary, so this states what "storable" means rather than guessing it.
    """
    if len(values) != dimensions:
        return False
    ceiling = HALF_PRECISION_MAXIMUM if half_precision else FLOAT4_MAXIMUM
    return all(math.isfinite(value) and abs(value) <= ceiling for value in values)


@dataclass(frozen=True, slots=True)
class Embedded:
    """What an embedding produced, and what it cost (§18.9).

    `vectors` is `None` where the provider could not produce them — a value the caller
    branches on rather than an exception every call site has to catch, and §11.6's
    degradation rather than an ingestion that failed (§32.44). `calls` is every embedding
    call the provider billed along the way, **including when `vectors` is `None`**: a
    document whose third batch failed still paid for its first two, and whoever caused the
    work is charged for them — the student for an upload or a query, Eulen for a textbook.
    """

    vectors: tuple[list[float], ...] | None
    calls: tuple[ModelCall, ...]


type EmbedManyFn = Callable[[Sequence[str]], Awaitable[Embedded]]
"""How a batch of texts becomes vectors — chunks being ingested, or one query.

**Batched rather than one call per chunk**, because a 900-page textbook is tens of thousands
of chunks and an embedding endpoint takes an array — one round trip per batch rather than
one per paragraph, on the workload §18.9 Group C calls the largest single item on the
platform-cost register.
"""

EMBEDDING_BATCH: Final = 256
"""The most chunks one embeddings request carries.

**Measured on the configured route, not assumed:** it answers 1,024 inputs and refuses 2,048
with a 422 (`eval/launch/pixel_retrieval.json`). A textbook is thousands of chunks, and every
caller hands this function a whole document — so before the bound, a large book's single
request was refused, the refusal became `None`, and the book was indexed lexically only
behind one warning. 256 sits well inside the limit and keeps each request's payload bounded
whatever the chunk size.
"""


def build_embedder(client: InferenceClient, model: str | None) -> EmbedManyFn | None:
    """How a batch of chunks becomes vectors, or `None` where nothing can make one.

    `None` rather than a function that raises, so the absence is a value the ingestor branches
    on instead of an exception every call site has to catch (§32.44). A corpus ingested without
    embeddings is a corpus §10.5's lexical arm still ranks — §11.6's degradation applied to the
    two arms rather than a run that failed.

    **Sent in `EMBEDDING_BATCH`-sized requests, and all or nothing.** A document either gets a
    vector for every chunk or none: half-embedded, its embedded chunks would outrank its own
    unembedded ones on the vector arm for no reason but which batch they fell in. A reply with
    a different number of vectors than texts is refused for the same reason — the callers zip
    vectors onto chunks, and a short reply would put every vector after the gap on the wrong
    chunk.

    **Every batch the provider answered is reported, whatever happened after it** (§18.9): a
    document whose third batch failed still paid for its first two, and the caller charges
    them to whoever caused the work.
    """
    if model is None or not client.is_configured:
        return None

    async def embed(texts: Sequence[str]) -> Embedded:
        vectors: list[list[float]] = []
        calls: list[ModelCall] = []
        try:
            for start in range(0, len(texts), EMBEDDING_BATCH):
                batch = texts[start : start + EMBEDDING_BATCH]
                started = datetime.now(UTC)
                try:
                    answered = await client.embed(
                        batch, model=model, dimensions=EMBEDDING_DIMENSIONS
                    )
                except InferenceError as error:
                    # Billed for its input or not, the record cannot tell: upper bound (§32.110).
                    calls.extend(
                        failed_embedding_calls(
                            error,
                            model=model,
                            estimated_input_tokens=sum(count_text(text) for text in batch),
                            purpose=ComputePurpose.EMBEDDING,
                            occurred_at=started,
                        )
                    )
                    raise
                calls.extend(answered.as_model_calls(ComputePurpose.EMBEDDING, occurred_at=started))
                if len(answered.vectors) != len(batch):
                    logger.warning(
                        "Embedding answered the wrong number of vectors; the document is "
                        "indexed lexically only",
                        extra={
                            "embedding_sent": len(batch),
                            "embedding_received": len(answered.vectors),
                        },
                    )
                    return Embedded(vectors=None, calls=tuple(calls))
                if not all(
                    storable_embedding(vector, dimensions=EMBEDDING_DIMENSIONS)
                    for vector in answered.vectors
                ):
                    # A vector the column cannot hold — a wrong length, a `NaN`, an overflow —
                    # is refused here rather than at the write, where it would abort the
                    # transaction that also holds the document's chunks
                    # (`docs/evaluations/tessera/EVALUATION.md` problem 4). All or nothing, for the
                    # reason the count check above is: half-embedded, the embedded chunks would
                    # outrank the document's own unembedded ones on the vector arm.
                    logger.warning(
                        "Embedding answered a vector this schema cannot store; the document "
                        "is indexed lexically only",
                        extra={"embedding_dimensions": EMBEDDING_DIMENSIONS},
                    )
                    return Embedded(vectors=None, calls=tuple(calls))
                vectors.extend(answered.vectors)
        except InferenceError:
            logger.warning("Embedding unavailable; the corpus is indexed lexically only")
            return Embedded(vectors=None, calls=tuple(calls))
        return Embedded(vectors=tuple(vectors), calls=tuple(calls))

    return embed


@dataclass(frozen=True, slots=True)
class PageEmbedded:
    """One page's visual vector, or `None` where it could not be made, and the call it cost
    — `None` only where no call was billed."""

    vector: list[float] | None
    call: ModelCall | None


type PageEmbedFn = Callable[[bytes, str | None], Awaitable[PageEmbedded]]
"""How one rendered page becomes the confirmed `visual_text` vector (§33.1 item 5).

**One page at a time, not batched** — the unavoidable difference from `EmbedManyFn`. The
confirmed model's route takes one `multimodal_inputs` message per call
(`eval/launch/pixel_retrieval.json`'s `model_capability_verified`); there is no array
form to exploit the way the text embeddings route has one. Concurrency is therefore the
caller's job (`eulen/knowledge/ingestion/batch.py`'s bounded fan-out over a document's
pages), not this function's."""


async def add_document(
    session: AsyncSession,
    *,
    kind: DocumentKind,
    title: str,
    language: str,
    licence_cleared_at: datetime | None,
    owner_user_id: uuid.UUID | None = None,
    university_id: uuid.UUID | None = None,
    major_id: uuid.UUID | None = None,
    born_digital: bool = True,
    preprint: bool = False,
    parse_engine: str | None = None,
    parse_confidence: float | None = None,
    content_sha256: str | None = None,
    source_name: str | None = None,
    stated_dois: Sequence[str] | None = None,
    document_id: uuid.UUID | None = None,
) -> CorpusDocument:
    """Record one source document (§4.2, §10.3.1).

    `owner_user_id` is what makes the personal-material rung tenant-safe (§32.21) and is
    expected to be non-null exactly for `USER_UPLOAD`. It is not constrained to that in
    the schema, because the honest constraint — "a user upload has an owner" — is the one
    ingestion enforces when it knows whose upload it is, and a check constraint here would
    also have to encode which future kinds may be owned.

    `document_id` is supplied where the caller already holds the identity this row must
    have — §10.13's harness labels documents in a JSON file that knows nothing about
    Postgres, and re-ingesting a document that already exists has to land on the same row
    rather than beside it. Absent, the id is generated as everywhere else (§32.67 keeps it
    application-side).
    """
    document = CorpusDocument(
        id=document_id if document_id is not None else uuid.uuid4(),
        kind=kind,
        title=title,
        language=language,
        licence_cleared_at=licence_cleared_at,
        owner_user_id=owner_user_id,
        university_id=university_id,
        major_id=major_id,
        born_digital=born_digital,
        preprint=preprint,
        parse_engine=parse_engine,
        parse_confidence=parse_confidence,
        content_sha256=content_sha256,
        source_name=source_name,
        stated_dois=None if stated_dois is None else [*stated_dois],
    )
    session.add(document)
    await session.flush()
    return document


async def opening_pages(
    session: AsyncSession, document_ids: Collection[uuid.UUID], *, pages: int, characters: int
) -> dict[uuid.UUID, list[str]]:
    """The text of each of the first `pages` pages of these documents that has any, in order, as the
    file has it: what a chunk repeats of the one before it is left out.

    **What a document holds does not decide what this costs.** Only its first chunks are read, which
    are its first pages' (`chunking`), three for each full one that `characters` of a page take; a
    file whose first page is in more pieces than that gives less of it. No more than `characters` of
    a page leaves the database.
    """
    document = (
        func.unnest(literal([*document_ids], ARRAY(Uuid)))
        .table_valued(column("document_id", Uuid), name="document")
        .render_derived()
    )
    body = case(
        (
            CorpusChunk.carried_characters > 0,
            func.substr(CorpusChunk.text, CorpusChunk.carried_characters + 1, characters),
        ),
        else_=func.concat("\n\n", func.left(CorpusChunk.text, characters)),
    )
    first = (
        select(body.label("text"), CorpusChunk.page, CorpusChunk.order_index)
        .where(
            CorpusChunk.document_id == document.c.document_id,
            CorpusChunk.superseded_at.is_(None),
        )
        .order_by(CorpusChunk.order_index)
        .limit(pages * characters // 500)
        .lateral("first")
    )
    joined = func.string_agg(first.c.text, aggregate_order_by(literal(""), first.c.order_index))
    found = await session.execute(
        select(document.c.document_id, func.left(joined, characters))
        .select_from(document)
        .join(first, first.c.page <= pages)
        .group_by(document.c.document_id, first.c.page)
        .order_by(document.c.document_id, first.c.page)
    )
    texts: dict[uuid.UUID, list[str]] = {}
    for document_id, text in found.tuples():
        texts.setdefault(document_id, []).append(text)
    return texts


async def add_chunk(
    session: AsyncSession,
    document: CorpusDocument,
    *,
    body: str,
    order_index: int,
    page: int | None = None,
    bbox: Mapping[str, float] | None = None,
    quality_flags: Sequence[str] = (),
    chunk_id: uuid.UUID | None = None,
    english_configuration: str,
    arabic_configuration: str,
    language: str | None = None,
    carried: int = 0,
    starts_at_seconds: int | None = None,
) -> CorpusChunk:
    """Write one retrieval unit, lexed and measured (§10.4, §10.5).

    `carried` is how many of `body`'s leading characters repeat the chunk before it
    (`chunking.Chunk.carried`): what ingestion's chunker carried forward as overlap, and zero
    for any chunk written whole. `starts_at_seconds` is when a recording reaches it.

    **`page` and `bbox` travel together.** The schema's check constraint says so and this
    is where a caller finds out: §10.4 makes `(document_id, page, bbox)` the addressing
    primitive, a bbox without a page addresses nothing, and a page whose rectangle was lost
    cannot satisfy §10.12's second check. Ingestion supplies both for a paginated source
    and neither for a web page.

    The `tsvector` is computed by Postgres rather than in Python, because the configuration
    that lexes it at write time must be the same one that parses the query at read time —
    the same dictionary, the same stop-word list, the same stemmer — and there is exactly
    one implementation of that: the database's own.

    `chunk_id` is supplied for the same reason `add_document` takes one: a labelled pair in
    §10.13's gold set names a chunk by an identifier the file owns, and the row has to
    answer to it.

    `language` overrides the document's for this chunk's lexing only. A student's upload
    declares nothing, and a bilingual one is two languages: each chunk is lexed under the
    language its own text is written in, which is the one a query in that language is lexed
    under. Absent, the document's language decides, as it does for a book whose manifest
    declared it.
    """
    configuration = text_config.configuration(
        language if language is not None else document.language,
        english=english_configuration,
        arabic=arabic_configuration,
        sample=body,
    )
    chunk = CorpusChunk(
        id=chunk_id if chunk_id is not None else uuid.uuid4(),
        document_id=document.id,
        page=page,
        bbox=dict(bbox) if bbox is not None else None,
        text=body,
        token_count=count_text(body),
        order_index=order_index,
        quality_flags=list(quality_flags),
        carried_characters=carried,
        starts_at_seconds=starts_at_seconds,
    )
    session.add(chunk)
    await session.flush()
    await session.execute(
        update(CorpusChunk)
        .where(CorpusChunk.id == chunk.id)
        .values(
            search_vector=text_config.to_tsvector(configuration, literal(body)),
            search_config=configuration,
        )
    )
    if document.owner_user_id is None:
        await _count_in(session, [chunk.id])
    await session.refresh(chunk)
    return chunk


async def add_chunks(
    session: AsyncSession,
    document: CorpusDocument,
    bodies: Sequence[str],
    *,
    english_configuration: str,
    arabic_configuration: str,
) -> list[CorpusChunk]:
    """Write a whole document's text as its chunks, lexed and measured as `add_chunk` does it.

    For a document written while a turn waits (`external.materialise`). `add_chunk` is four
    statements or more for each chunk, so a long web page was hundreds of round trips: 1.0 to
    1.7 s of the web rung's time (measured 2026-12-31). This is a handful of statements however long
    the text is, and `lock_lexeme_statistics`, for which every other new paper and page waits, is
    taken only for the last two.
    """
    chunks: list[CorpusChunk] = []
    lexed_under: dict[str, list[uuid.UUID]] = {}
    for index, body in enumerate(bodies):
        configuration = text_config.configuration(
            document.language,
            english=english_configuration,
            arabic=arabic_configuration,
            sample=body,
        )
        chunk = CorpusChunk(
            id=uuid.uuid4(),
            document_id=document.id,
            text=body,
            token_count=count_text(body),
            order_index=index,
        )
        chunks.append(chunk)
        lexed_under.setdefault(configuration, []).append(chunk.id)
    session.add_all(chunks)
    await session.flush()
    for configuration, chunk_ids in lexed_under.items():
        await session.execute(
            update(CorpusChunk)
            .where(CorpusChunk.id.in_(chunk_ids))
            .values(
                search_vector=text_config.to_tsvector(configuration, CorpusChunk.text),
                search_config=configuration,
            )
        )
    if chunks and document.owner_user_id is None:
        await _count_in(session, [chunk.id for chunk in chunks])
    return chunks


async def relex(session: AsyncSession, document: CorpusDocument, *, configuration: str) -> None:
    """Lex a document's current chunks again under `configuration`, after its declared language
    was corrected (§10.3.7, §10.5).

    Counted out under the configuration that lexed them and back in under the new one, so the
    shared statistics end as if the document had been written this way.
    """
    chunk_ids = list(
        await session.scalars(
            select(CorpusChunk.id).where(
                CorpusChunk.document_id == document.id, CorpusChunk.superseded_at.is_(None)
            )
        )
    )
    await retire_chunk_lexemes(session, chunk_ids)
    await session.execute(
        update(CorpusChunk)
        .where(CorpusChunk.id.in_(chunk_ids))
        .values(
            search_vector=text_config.to_tsvector(configuration, CorpusChunk.text),
            search_config=configuration,
        )
    )
    if document.owner_user_id is None:
        await _count_in(session, chunk_ids)


_LEXEME_STATISTICS_LOCK: Final = "corpus-lexeme-statistics"
"""What `lock_lexeme_statistics` is keyed on: the shared corpus's statistics as a whole."""


async def lock_lexeme_statistics(session: AsyncSession) -> None:
    """Take the shared lexeme statistics for this transaction, before writing any of them.

    **Why every writer takes one lock first.** A chunk's words are one upsert into
    `corpus_lexeme_frequencies` and its total another into `corpus_lexeme_totals`, and a writer
    holds each row it counted until it commits. Two writers that each count more than one
    chunk then take the same rows in opposite orders, and Postgres breaks the cycle by aborting
    one of them (hold-calibration run 41648773612, 2026-11-03: a turn lost an external result to
    it). Taken first, this lock means a statistics row is only ever held by the one transaction
    holding the lock, so those rows can no longer be part of a cycle. Writers of one
    configuration already waited for each other, on its total row from their first chunk to
    their commit. They now wait before their first row instead of in the middle of their own.

    **One lock for the whole corpus, not one per configuration**, because a chunk's
    configuration follows its own text (`text.configuration`'s `sample`), so one transaction can
    count chunks in both. Two per-configuration locks taken in chunk order would be a cycle of
    their own. The price is that an Arabic writer now also waits for an English one.

    **A transaction that waits here must hold nothing a holder may still want.** One that changes a
    stored document takes the lock before it touches the row. One that inserts a new document takes
    it last, after the document and its chunks, so that nobody waits while those are written; that
    is safe because no transaction inserts a shared document once it holds the lock, so none can be
    waiting for the key (`external.materialise.materialise_alone`; a book is one document,
    inserted before its chunks, `ingestion.batch`).

    Transaction-scoped (`pg_advisory_xact_lock`), so it ends with the commit or the rollback and
    there is nothing to release. Taking it again in the same transaction returns at once, so
    each writer takes it without knowing whether its caller already has. Keyed the way
    `workspace/jobs.py` keys a student's imports.
    """
    await session.execute(
        sql_text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": _LEXEME_STATISTICS_LOCK},
    )


async def _count_in(session: AsyncSession, chunk_ids: Sequence[uuid.UUID]) -> None:
    """Chunks' lexemes, counted into `corpus_lexeme_frequencies` and their totals.

    **Called only for a document that belongs to no one** — a book, a cached page, a paper
    a rung fetched; never a student's upload or imported reference (`owner_user_id` set).
    The statistics weigh every student's query, and the relevance floor's fall-through is
    something a student can observe, so a count that private material fed would let one
    student probe whether a rare word (a name, an identifier) sits in another's files, and
    let anyone lower a word's weight for everybody by uploading it over and over. A private
    document's chunks are still ranked by strength, against the shared statistics; they
    only never move them. The floor was measured on books alone, so this is the corpus it
    was calibrated on (founders, 2026-10-18). `retire_chunk_lexemes` and migration 0043's
    backfill apply the same test, and `owner_user_id` is never rewritten, so the three agree
    for the life of a chunk.

    **An atomic counter upsert, deliberately unlike `add_embedding`'s hand-rolled one.**
    That upsert replaces a row, where a lost race means one of two writes wins and either
    is correct; here a lost race means one chunk's lexemes were silently never counted and
    every strength computed afterwards is wrong in a direction nothing can see. So the
    two `ON CONFLICT` clauses below — PostgreSQL's own atomic upsert, in a statement the
    text-search surface around it already keeps PostgreSQL-specific (`ts_rank_cd`,
    `unnest(tsvector)`, `set_config`).

    One statement per table, over the `search_vector` and `search_config` the rows hold — so
    the counts and the vectors can never describe different words, and what
    `retire_chunk_lexemes` later reads from the same columns is what was counted here.

    **Under `lock_lexeme_statistics`**, taken here before either statement, so every writer
    holds it before it holds a statistics row.
    """
    await lock_lexeme_statistics(session)
    parameters = {"ids": list(chunk_ids)}
    await session.execute(
        sql_text(
            """
            INSERT INTO corpus_lexeme_frequencies (config_name, lexeme, chunk_count)
            SELECT c.search_config, t.word, count(*)
            FROM corpus_chunks AS c
            JOIN unnest(c.search_vector) AS t(word, positions, weights) ON TRUE
            WHERE c.id IN :ids
            GROUP BY c.search_config, t.word
            ON CONFLICT (config_name, lexeme) DO UPDATE
            SET chunk_count = corpus_lexeme_frequencies.chunk_count + excluded.chunk_count
            """
        ).bindparams(bindparam("ids", expanding=True)),
        parameters,
    )
    await session.execute(
        sql_text(
            """
            INSERT INTO corpus_lexeme_totals (config_name, chunk_count)
            SELECT c.search_config, count(*)
            FROM corpus_chunks AS c
            WHERE c.id IN :ids
            GROUP BY c.search_config
            ON CONFLICT (config_name) DO UPDATE
            SET chunk_count = corpus_lexeme_totals.chunk_count + excluded.chunk_count
            """
        ).bindparams(bindparam("ids", expanding=True)),
        parameters,
    )


async def retire_chunk_lexemes(session: AsyncSession, chunk_ids: Sequence[uuid.UUID]) -> None:
    """Chunks' lexemes, counted back out — the mirror of `_count_in`.

    **Called exactly once per chunk, at the moment it leaves the current corpus**: a
    document's first supersession of it, or its purge while still current. (`relex` calls it
    too, and counts the same chunks straight back in.) The statement selects only rows that are
    still `superseded_at IS NULL`, which is what makes the contract self-enforcing — a caller
    that passes a mixed set retires exactly the current half, and a caller that passes the same
    chunk twice counts it out once, because the second call finds nothing current to retake.

    `eulen/knowledge/lifecycle.py` calls this **before** it stamps `superseded_at` or
    deletes rows, for the same reason: the counts are about the *current* corpus, and the
    rows must still be current when the books close. `sweep` does not call it — the chunks
    it finally deletes left the current corpus at supersession, and were counted out then.

    A row that would fall to zero is deleted instead: zero rows would be indistinguishable
    from a lexeme never seen, and the table's check constraint says a frequency is a
    positive count. A phantom decrement — a chunk written around `add_chunk` and later
    retired — can take a real row to zero early and no further, which is the smallest
    distortion that invariant's violation can cause.

    **Under `lock_lexeme_statistics`, and only where a counted chunk departs.** A student's
    own document was never counted, so its retirement touches no statistics row. Without
    that check its supersession or purge would wait behind a book's ingestion for nothing.
    """
    if not chunk_ids:
        return
    parameters = {"ids": list(chunk_ids)}
    counted = await session.scalar(
        sql_text(
            "SELECT EXISTS (SELECT 1 FROM corpus_chunks AS c "
            "JOIN corpus_documents AS d ON d.id = c.document_id AND d.owner_user_id IS NULL "
            "WHERE c.id IN :ids AND c.superseded_at IS NULL AND c.search_config IS NOT NULL)"
        ).bindparams(bindparam("ids", expanding=True)),
        parameters,
    )
    if not counted:
        return
    await lock_lexeme_statistics(session)
    # Only chunks `_count_in` counted: those of a document that belongs to no one.
    # The lexemes being retired, one row per (configuration, lexeme) with the number of
    # departing chunks carrying it — the count matters because one `UPDATE` matches each
    # target row at most once, so a set of chunks sharing a lexeme would otherwise count
    # that lexeme out once instead of once per chunk. The rows must still be
    # `superseded_at IS NULL` (see the docstring), which is also the filter that makes a
    # repeated call harmless.
    #
    # **Delete first, then decrement, and the order is the correctness.** Both statements
    # read the same threshold — a row whose count is at most what departs goes, the rest
    # fall by what departs — and run the other way round the decrement would hand every
    # row to the delete: a count of two with one departing becomes one, and one is at most
    # one. Measured: a live lexeme shared with another document vanished.
    departing = (
        "SELECT c.search_config AS config_name, t.word AS lexeme, count(*) AS retiring "
        "FROM corpus_chunks AS c "
        "JOIN corpus_documents AS d ON d.id = c.document_id AND d.owner_user_id IS NULL "
        "JOIN unnest(c.search_vector) AS t(word, positions, weights) ON TRUE "
        "WHERE c.id IN :ids AND c.superseded_at IS NULL AND c.search_config IS NOT NULL "
        "GROUP BY c.search_config, t.word"
    )
    await session.execute(
        sql_text(
            "DELETE FROM corpus_lexeme_frequencies AS f "
            "USING ("
            + departing
            + ") AS l WHERE f.config_name = l.config_name AND f.lexeme = l.lexeme "
            "AND f.chunk_count <= l.retiring"
        ).bindparams(bindparam("ids", expanding=True)),
        parameters,
    )
    await session.execute(
        sql_text(
            "UPDATE corpus_lexeme_frequencies AS f SET chunk_count = f.chunk_count - l.retiring "
            "FROM ("
            + departing
            + ") AS l WHERE f.config_name = l.config_name AND f.lexeme = l.lexeme"
        ).bindparams(bindparam("ids", expanding=True)),
        parameters,
    )
    await session.execute(
        sql_text(
            "UPDATE corpus_lexeme_totals AS t "
            "SET chunk_count = GREATEST(t.chunk_count - l.retiring, 0) "
            "FROM ("
            "SELECT c.search_config AS config_name, count(*) AS retiring "
            "FROM corpus_chunks AS c "
            "JOIN corpus_documents AS d ON d.id = c.document_id AND d.owner_user_id IS NULL "
            "WHERE c.id IN :ids AND c.superseded_at IS NULL AND c.search_config IS NOT NULL "
            "GROUP BY c.search_config"
            ") AS l WHERE t.config_name = l.config_name"
        ).bindparams(bindparam("ids", expanding=True)),
        parameters,
    )


def unembedded(model: str) -> ColumnElement[bool]:
    """Whether a chunk is current and has no vector of `model` yet."""
    return and_(
        CorpusChunk.superseded_at.is_(None),
        ~exists().where(
            CorpusChunkEmbedding.chunk_id == CorpusChunk.id, CorpusChunkEmbedding.model == model
        ),
    )


async def add_embedding(
    session: AsyncSession,
    chunk: CorpusChunk,
    *,
    model: str,
    embedding: Sequence[float],
) -> CorpusChunkEmbedding:
    """Attach a vector to a chunk under a named model (§10.4, §32.14).

    Upserted by hand rather than through a dialect-specific `ON CONFLICT`, because §32.67
    keeps the schema to standard PostgreSQL and this is not a hot path — corpus embedding
    is a bulk operation (§18.9 Group C), not something a turn does.

    A vector the `vector(1024)` column cannot hold is refused here, before the statement —
    see `UnstorableEmbeddingError`. Callers degrade before reaching it: the ingestion
    adapters drop an unstorable answer, and `batch._embed` leaves the document's vectors out.
    """
    if not storable_embedding(embedding, dimensions=EMBEDDING_DIMENSIONS):
        raise UnstorableEmbeddingError(
            f"A chunk embedding must be {EMBEDDING_DIMENSIONS}-dimensional, finite and within "
            f"the column's magnitude range; this one is not."
        )
    existing = await session.get(CorpusChunkEmbedding, (chunk.id, model))
    if existing is not None:
        existing.embedding = list(embedding)
        await session.flush()
        return existing
    row = CorpusChunkEmbedding(chunk_id=chunk.id, model=model, embedding=list(embedding))
    session.add(row)
    await session.flush()
    return row


async def add_page_embedding(
    session: AsyncSession,
    document: CorpusDocument,
    *,
    page: int,
    model: str,
    role: PageEmbeddingRole,
    embedding: Sequence[float],
) -> CorpusPageEmbedding:
    """Attach a page's visual-ranking vector under a named model and formulation
    (§33.1 item 5, `eulen/knowledge/models.py`'s `CorpusPageEmbedding`).

    Upserted by hand, mirroring `add_embedding`'s own reasoning: page embedding is a bulk
    ingestion operation, not a hot path, so a dialect-specific `ON CONFLICT` buys nothing
    §32.67's standard-PostgreSQL discipline would have to spend on.

    A vector the `halfvec(2048)` column cannot hold is refused here, before the statement —
    see `UnstorableEmbeddingError`. `batch._retain_batch` leaves such a page out of the
    table before reaching it, which is §10.3.3's degrade-rather-than-fail posture applied
    to a page's visual rankability.
    """
    if not storable_embedding(
        embedding, dimensions=VISUAL_EMBEDDING_DIMENSIONS, half_precision=True
    ):
        raise UnstorableEmbeddingError(
            f"A page embedding must be {VISUAL_EMBEDDING_DIMENSIONS}-dimensional, finite and "
            f"within the half-precision column's magnitude range; this one is not."
        )
    existing = await session.get(CorpusPageEmbedding, (document.id, page, model))
    if existing is not None:
        existing.role = role
        existing.embedding = list(embedding)
        await session.flush()
        return existing
    row = CorpusPageEmbedding(
        document_id=document.id, page=page, model=model, role=role, embedding=list(embedding)
    )
    session.add(row)
    await session.flush()
    return row


_ATTACHMENTS = table("attachments", column("id"), column("owner_user_id"), column("kit_key_id"))
"""`attachments`, by name because `chat` depends on `knowledge`. An attachment's id is its
document's."""


def not_from_kit(user_id: uuid.UUID) -> ColumnElement[bool]:
    """A document that is no file a program brought with this student's Eulen Kit key (§16.7).

    For every query that finds a student's own documents without being told which, and every one of
    the app's: whoever holds the key chose that file, so it answers only where that key names it
    (`attachments.kit_key_id`)."""
    return CorpusDocument.id.not_in(
        select(_ATTACHMENTS.c.id).where(
            _ATTACHMENTS.c.owner_user_id == user_id, _ATTACHMENTS.c.kit_key_id.is_not(None)
        )
    )


async def coverage(
    session: AsyncSession,
    *,
    kinds: Sequence[DocumentKind],
    silo: Silo,
    owner_user_id: uuid.UUID | None,
) -> Coverage:
    """Whether this rung holds anything at all, and anything in this student's scope.

    **The query that makes `absent` distinguishable from `empty`** (§10.11, §32.44). The
    ranking query answers "did anything match"; this answers "was there anything to match",
    and collapsing the two is the ungrounded-confidence failure §6.2 forbids relocated one
    layer down. It runs only when ranking came back with nothing, which is the one case
    where the distinction changes what a student is told.

    Two bounded existence checks rather than counts: the number is never used, only whether
    it is zero, and `EXISTS` stops at the first row while `count(*)` reads every one.
    """
    base = (
        select(literal(1))
        .select_from(CorpusDocument)
        .where(
            CorpusDocument.licence_cleared_at.is_not(None),
            # A removed document is not material this rung holds (§16.1). Without this, a
            # student whose only upload they had just removed would be told their personal
            # material exists and matched nothing — `empty` — when the honest answer is
            # `absent`: there is nothing there.
            CorpusDocument.deleted_at.is_(None),
            CorpusDocument.kind.in_(tuple(kinds)),
        )
    )
    if owner_user_id is not None:
        base = base.where(
            CorpusDocument.owner_user_id == owner_user_id, not_from_kit(owner_user_id)
        )
    else:
        base = base.where(CorpusDocument.owner_user_id.is_(None))

    any_document = bool(await session.scalar(select(base.exists())))

    # Either one, as either earns the silo's boost: a book of the student's major is in their
    # scope whichever university it came from.
    layers: list[ColumnElement[bool]] = []
    if silo.university_id is not None:
        layers.append(CorpusDocument.university_id == silo.university_id)
    if silo.major_id is not None:
        layers.append(CorpusDocument.major_id == silo.major_id)
    scoped_document = (
        bool(await session.scalar(select(base.where(or_(*layers)).exists())))
        if layers
        else any_document
    )
    return Coverage(any_document=any_document, scoped_document=scoped_document)


async def chunk_texts(
    session: AsyncSession, chunk_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, tuple[str, int | None]]:
    """The verbatim text and page of each named chunk, for §10.12's verification.

    Read back from the corpus rather than taken from the passages the turn assembled, and
    the difference is the whole guarantee. A quotation verified against the string that was
    put in front of the model proves the model copied what it was given; verifying against
    the corpus proves the *claim* is true of the document — which is what a citation
    asserts and what a student clicking through to page 14 will see.
    """
    if not chunk_ids:
        return {}
    rows = await session.execute(
        select(CorpusChunk.id, CorpusChunk.text, CorpusChunk.page).where(
            CorpusChunk.id.in_(tuple(chunk_ids))
        )
    )
    return {row.id: (row.text, row.page) for row in rows}


@dataclass(frozen=True, slots=True)
class CitableChunk:
    """A passage a new citation may point at, with the source it belongs to (§10.12, §16.2):
    one a Writer document quotes, or one an earlier answer cited and a later turn is given again
    (`retrieval.recover`).

    The source's id and title travel with the text because a citation keeps a **snapshot** of
    them: when the source is later erased its chunks are purged and the citation's pointer to
    them goes with it, and what keeps the bibliography honest afterwards is the title captured
    at the moment the citation was verified.
    """

    text: str
    page: int | None
    document_id: uuid.UUID
    document_title: str
    document_kind: DocumentKind
    preprint: bool
    bbox: dict[str, Any] | None
    token_count: int


async def chunk_texts_readable(
    session: AsyncSession, *, user_id: uuid.UUID | None, chunk_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, CitableChunk]:
    """Every named chunk **this caller may cite**, with its source (§10.12, §32.21).

    `chunk_texts` resolves a citation already written — a released answer whose footnote must
    keep pointing at what it pointed at, so it applies no filter at all. A *new* citation is
    a different question: it asserts a source the student can stand behind, and §32.21 puts
    the tenant filter in application code, so the predicates retrieval already applies are
    applied here too — the document is ownerless or the student's own, it is licence-cleared
    (§10.3.1), and it has not been removed from the student's Library (§16.1). A chunk that
    fails any of them is absent from the result, which the caller reads as "no such source"
    exactly as it reads a chunk that never existed.

    Supersession is deliberately not filtered: a passage the corpus has since re-ingested is
    still what the answer quoted, and refusing it would make an old document uneditable for a
    reason the student cannot see. This mirrors `chunk_texts`'s resolution semantics while
    adding the authorization `chunk_texts` never needed.
    """
    if not chunk_ids:
        return {}
    owned: ColumnElement[bool] = CorpusDocument.owner_user_id.is_(None)
    if user_id is not None:
        owned = or_(owned, CorpusDocument.owner_user_id == user_id)
    rows = await session.execute(
        select(
            CorpusChunk.id.label("chunk_id"),
            CorpusChunk.text,
            CorpusChunk.page,
            CorpusChunk.bbox,
            CorpusChunk.token_count,
            CorpusDocument.id.label("document_id"),
            CorpusDocument.title,
            CorpusDocument.kind,
            CorpusDocument.preprint,
        )
        .join(CorpusDocument, CorpusDocument.id == CorpusChunk.document_id)
        .where(
            CorpusChunk.id.in_(tuple(chunk_ids)),
            owned,
            CorpusDocument.licence_cleared_at.is_not(None),
            # A third predicate, on the same terms as the other two: a source the student has
            # removed from their Library is not one a *new* citation may point at (§16.1). Its
            # row is still here — that is what lets the removal be undone — so nothing but this
            # filter stands between a removed document and a fresh claim about it.
            CorpusDocument.deleted_at.is_(None),
        )
    )
    return {
        row.chunk_id: CitableChunk(
            text=row.text,
            page=row.page,
            document_id=row.document_id,
            document_title=row.title,
            document_kind=row.kind,
            preprint=row.preprint,
            bbox=row.bbox,
            token_count=row.token_count,
        )
        for row in rows
    }


__all__ = [
    "EMBEDDING_BATCH",
    "FLOAT4_MAXIMUM",
    "HALF_PRECISION_MAXIMUM",
    "CitableChunk",
    "EmbedManyFn",
    "Embedded",
    "PageEmbedFn",
    "PageEmbedded",
    "UnstorableEmbeddingError",
    "add_chunk",
    "add_chunks",
    "add_document",
    "add_embedding",
    "add_page_embedding",
    "build_embedder",
    "chunk_texts",
    "chunk_texts_readable",
    "coverage",
    "lock_lexeme_statistics",
    "opening_pages",
    "retire_chunk_lexemes",
    "storable_embedding",
    "unembedded",
]
