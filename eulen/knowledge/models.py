"""The retrieval tables of §4.2's `knowledge` domain: documents, chunks, their
embeddings, and the per-turn record of what was consulted (§10.4, §10.11, §32.38).

**`(document_id, page, bbox)` is the addressing primitive, and it is why this schema
exists in this shape rather than a simpler one** (§10.4, §32.38). `EULEN_UX_BLUEPRINT.md`
§6.2 promises "the passage, not just a title — exactly where the claim came from", and
that promise silently depends on the parse stage emitting coordinates. Adding the columns
after ingestion means re-ingesting the entire corpus, so they are here from the first
migration that creates the table rather than from the phase that first renders a
highlight.

**`page` and `bbox` are nullable together, never apart.** §4.2 declares both nullable
because not every source is paginated — a cached web page has no page 3 — while §10.4
makes them mandatory on every chunk that *has* a page. The check constraint below is that
distinction expressed once: a bbox without a page addresses nothing, and a page whose
rectangle was lost cannot satisfy §10.12's second verification. Ingestion (Phase 9)
enforces presence for the paginated kinds; the schema enforces coherence for all of them.

**`corpus_chunk_embeddings` is a separate table so re-embedding never rewrites chunk
rows** (§4.2). The opposite choice is the one `user_memories` makes, and both are right
for their own read pattern: a student's memories are few and read whole, so the vector
lives on the row (§11.2); a corpus is millions of chunks re-embedded in bulk whenever the
embedding model changes (§18.9 Group C), and rewriting `corpus_chunks` to do it would
touch every quality flag, bbox and page in the corpus to change a number none of them
depend on. The primary key is `(chunk_id, model)`, which is what lets a re-embedding run
alongside the model it replaces rather than after it.

**`licence_cleared_at` is a schema-enforced correctness mechanism, not a project
dependency** (§10.3.1, plan §0.5). It is `null` until clearance is recorded and **the
retrieval query filters on it unconditionally**: an uncleared document may be ingested and
indexed for internal evaluation and can never be returned to a student. `§29.2`'s
licence-gate test holds that against the query rather than against this paragraph.

**`search_vector` carries the lexical arm** (§10.5). §4.2's column list does not name it
because §4.2 names what a table is *for*; §10.5 requires "Postgres full-text/BM25"
candidate generation with "an Arabic-aware text-search configuration", and a `tsvector`
computed per query rather than stored is a sequential scan of the corpus on every turn.
It is written by whatever inserts the chunk, against the configuration its document's
language selects — see `eulen/knowledge/text.py`, which owns that choice.

**`owner_user_id` exists because §32.21 puts every tenant filter in application code.**
§4.2's `kind` includes `user_upload`, and a user-owned document with no owner column
cannot be filtered — the personal-material rung of §10.1.1 would return every student's
uploads to every student. It is nullable because the book library, papers and cached
pages have no owner, and indexed because the rung's every query filters on it.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from pgvector.sqlalchemy import HALFVEC, Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKeyConstraint,
    Index,
    Integer,
    PrimaryKeyConstraint,
    Text,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from eulen.data.base import Base, UnknownEnumValue, native_enum, read_tolerant_enum

EMBEDDING_DIMENSIONS: Final = 1024
"""The dimensionality of `corpus_chunk_embeddings.embedding` (§10.4's `vector(N)`,
§32.14).

**The same 1024 `user_memories` uses, and deliberately the same number.** §32.14 caps the
dimension at 2000 so a pgvector index remains possible; what fixes it at 1024 is that
every multilingual embedding model the provisioned inference account serves returns
exactly that — `BAAI/bge-m3`, `intfloat/multilingual-e5-large`,
`Qwen/Qwen3-Embedding-0.6B` — and §22.1 makes an English-only embedding unusable by
definition. Choosing the dimension every viable candidate shares is what let B6's switch
from bge-m3 to `Qwen/Qwen3-Embedding-0.6B` stay a configuration change (§30.3) and a bulk
re-embedding (`knowledge.reembed`) rather than a migration.

Two vectors of the same dimension are not interchangeable, which is why `model` is part
of this table's primary key rather than a note about it: a query embedded with one model
and ranked against another's vectors returns confident nonsense.
"""

VISUAL_EMBEDDING_DIMENSIONS: Final = 2048
"""The dimensionality of `corpus_page_embeddings.embedding` (§33.1 item 5, confirmatory run
2026-09-17).

**A second, independent dimension from `EMBEDDING_DIMENSIONS`, and deliberately not the
same number.** `corpus_page_embeddings` holds vectors from `nvidia/llama-nemotron-embed-vl-1b-v2`,
a vision-language document embedder whose native output is 2048-dimensional — confirmed
against real API responses from two independent runs, not the vendor's claim alone
(`eval/pixel/books-v1/cache/page-vectors/` and `eval/pixel/confirmatory-v1/cache/page-vectors/`
both hold `(pages, 2048)` arrays). No `dimensions` truncation parameter is requested (neither
experimental run requested one), so production stores exactly what was measured.

**Stored as `halfvec(2048)`, not `vector(2048)`.** §32.14's `<=2000` ceiling is about
`vector`'s own HNSW-indexability, and this column is a different pgvector type entirely:
pgvector 0.8.1 (confirmed against the deployed extension version, not assumed from a
changelog) indexes `halfvec` with HNSW up to 4000 dimensions, so 2048 native dimensions get
a real approximate-nearest-neighbour index rather than a sequential scan or a truncated,
unmeasured vector. Half-precision (16-bit) floats halve the storage and index-build cost
against full `vector` at this width, and a page-ranking cosine similarity does not need
`vector`'s 32-bit precision to preserve ordering. Two vectors of the same dimension from two
models are still not interchangeable, which is why `model` is part of this table's primary
key exactly as it is on `corpus_chunk_embeddings`.
"""


class PageEmbeddingRole(StrEnum):
    """Which of §33.1 item 5's confirmed formulations produced one row of
    `corpus_page_embeddings`.

    **A closed enum with one member today, not a free-text tag.** The confirmatory run
    (`eval/pixel/confirmatory-v1/PREREGISTRATION.md` §10) found `visual+text` — the page
    image and that page's own extracted text, embedded together — significantly ahead of
    `text`, `visual` alone, `fusion` and `fusion+text` in both languages; that is the only
    formulation production ingests. The enum exists rather than an implicit assumption so a
    future formulation (the confirmatory run's own `fusion+text`, or a later re-run) is a new
    member and a new set of rows living beside these — never a silent redefinition of what
    an existing row already means.
    """

    VISUAL_TEXT = "visual_text"
    """Page image and that page's own OCR/parsed text, embedded together by the model's
    combined image+text input. The confirmed production formulation."""


class DocumentKind(StrEnum):
    """§4.2's `corpus_documents.kind` — what sort of thing this document is.

    The four §4.2 names, and the value is what decides which rung of §10.1.1's hierarchy
    a chunk of it can answer from. It is **not** a retrieval tier and never reaches a
    client (§10.6, §26.3): it says what the document is, not where it sits in a ranking.
    """

    BOOK = "book"
    """A scanned or born-digital textbook from the book library (§10.3)."""

    USER_UPLOAD = "user_upload"
    """A student's own attachment or Library item — theirs, and scoped to them."""

    PAPER = "paper"
    """An academic paper retrieved through the source stack (§10.7, §10.8)."""

    WEB = "web"
    """A fetched page, extracted and cached (§10.9, §10.10)."""


RETRIEVABLE_KINDS: Final[tuple[DocumentKind, ...]] = (
    DocumentKind.BOOK,
    DocumentKind.USER_UPLOAD,
    DocumentKind.PAPER,
    DocumentKind.WEB,
)
"""Every kind a saved Library item can stand for: a book-library chapter, the student's own
upload or imported reference, a retrieved paper, a cached page. What a caller that reads one
named item directly — card generation from a Library item — admits; retrieval itself reads
each through the rung that holds it. A fixed tuple rather than "all kinds", so a kind added
later is a deliberate decision to make it readable this way, not a silent widening.
"""


class CapabilityState(StrEnum):
    """§10.11's four-plus-one states, returned by every source and recorded per turn.

    **`error` is never presented as `empty`, and that is the whole reason this enum has
    five members rather than a boolean** (§32.44). "No such silo exists for this
    university", "the silo exists but is empty", "the silo has content but nothing
    matched", and "the retrieval service errored" are four different truths, and telling
    a student their coursework lacks something when a provider timed out is a false
    statement about their coursework.

    These are **fallback triggers, not terminal conditions** (§10.1.1): every one of them
    means the descent continues to the next rung, and none of them is a failed turn.
    """

    OK = "ok"
    """Consulted, returned results."""

    EMPTY = "empty"
    """Consulted, and genuinely nothing matched."""

    ABSENT = "absent"
    """The scope does not exist — no silo for this university or major, no personal
    material at all."""

    ERROR = "error"
    """The source failed or timed out. Never reported as `empty`."""

    NOT_CHECKED = "not_checked"
    """Deliberately not consulted this turn.

    **A configured-but-unprobed source reports this, never `ok`** (§10.11's standing
    rule). Why it was not consulted is `RetrievalEvent.not_checked_reason`, because
    §10.1.1 requires the rungs that were *skipped* recorded alongside the ones that were
    walked — without that, a quality regression caused by a silently unavailable source
    is indistinguishable from a model regression.
    """


class NotCheckedReason(StrEnum):
    """Why a rung was skipped, for the `not_checked` rows of `retrieval_events`.

    §10.1.1's third implementation requirement — "what was actually consulted is recorded
    per turn... including rungs skipped and why" — as a closed enum rather than free text,
    because the question this column answers is a `GROUP BY`: which rung stopped being
    consulted, and starting when.
    """

    ROUTER_DID_NOT_SELECT = "router_did_not_select"
    """§10.2's classification did not name this source for this turn."""

    NO_PROVIDER_SELECTED = "no_provider_selected"
    """The rung's own plan selected no provider to ask.

    **Distinct from `router_did_not_select`, one level down.** That reason is §10.2's
    source-level classifier declining to name the rung at all; this is a rung that *was*
    named and consulted, whose own plan then found no provider applicable to the turn.
    No provider the plan names was available in the deployment (`external/plans.select`), or the
    message held nothing to search for, so nothing was asked of anybody. A rung whose
    question held only a name that may not leave Eulen reports it too (`names.NamesWithheld`).

    Recorded as `not_checked`, never `empty`, for the same reason `rate_limited` is. No
    provider was queried, so reporting "the literature had nothing" would be §10.11's false
    statement about a student's coursework rather than a vague one.
    """

    SOURCE_UNAVAILABLE = "source_unavailable"
    """The source is not available in this deployment — unconfigured, contractually
    absent, or its health state says so (§10.1.1, §0.5). A skipped rung,
    never a failed process."""

    RUNG_CEILING_REACHED = "rung_ceiling_reached"
    """§10.1.1's per-turn rung ceiling bound before this rung's turn came."""

    BUDGET_EXHAUSTED = "budget_exhausted"
    """The descent's shared deadline passed before this rung's turn came, or before what
    may be asked outside Eulen was known (`names.NamesWithheld`)."""

    SATISFIED_HIGHER = "satisfied_higher"
    """A higher rung already satisfied the turn. §10.1.1: "Descent stops at the first
    rung that satisfies the turn." """

    SCOPE_EXCLUDED = "scope_excluded"
    """§10.6's explicit per-turn scope narrowed the turn to something this rung does not
    hold."""

    SHARED_THREAD = "shared_thread"
    """The answer is read by a whole study group, and this rung holds only the student's own
    material, which no explicit scope named (§16.5, `SourceRequest.shared`).

    Distinct from `scope_excluded`: the student narrowed nothing, and recording it as their
    choice would misdescribe the turn."""

    NOT_ENTITLED = "not_entitled"
    """The account's tier does not include this source, or the student has not enabled it.

    Baseline grounded retrieval is universal (§10.1) — this covers the toggleable and
    tier-gated rungs above it. Web search is the toggleable case (§4.10.1, §10.9): a student
    who has left it switched off gets this rather than an absent row, so an answer that could
    have been better with the web can say so.
    """

    QUOTA_EXHAUSTED = "quota_exhausted"
    """The rung draws a metered pool and this window's budget is spent (§18.2).

    **Distinct from `not_entitled`, and the distinction is §10.11's whole discipline applied
    to metering.** "Your plan does not include this" and "your plan includes this and you
    have used this window's allowance" are two different truths with two different remedies —
    the first is an upgrade and the second is a wait or an overage purchase (§18.7) — and
    collapsing them would tell a paying student their plan lacks something it has.

    Reached only by the web-search rung today, because §18.2's separate quota is the only
    per-rung budget in the hierarchy. **It does not fail the turn**: the general pool paid for
    the turn, this pool paid for one optional source, and §10.1.1's descent continues past a
    rung it could not afford exactly as it continues past one that was unavailable.
    """

    RATE_LIMITED = "rate_limited"
    """Eulen chose not to ask, because asking would have exceeded a rate ceiling of its own.

    **§10.11's distinction applied to politeness rather than to money, and it is a third
    thing again.** `quota_exhausted` is an allowance the *student* spent and can buy past
    (§18.7); `source_unavailable` is a source this deployment cannot reach at all; this is a
    ceiling *Eulen* set for a third party's benefit and expects to clear within seconds.
    Recording it as `error` would blame a vendor that was never called, and as `empty` would
    claim the web had nothing when Eulen never looked.

    Reached from the search vendor's §32.73 pacing ceiling (`pacing.POLICIES`), which refuses
    a discovery call *before* any credit is reserved — so a skipped rung costs nothing and
    its `latency_ms` of zero is truthful rather than a placeholder.

    It is deliberately not what a per-URL `ThrottledError` inside §10.9's fetch loop produces:
    there the rung did answer, with fewer results than it hoped for, which is §10.1.1's
    ordinary tolerance for a missing source rather than a rung nobody consulted.
    """


class CorpusDocument(Base):
    """§4.2's `corpus_documents`: one source document, whatever produced it."""

    __tablename__ = "corpus_documents"
    __table_args__ = (
        ForeignKeyConstraint(
            ["university_id"],
            ["universities.id"],
            name="fk_corpus_documents_university_id_universities",
        ),
        ForeignKeyConstraint(
            ["major_id"], ["majors.id"], name="fk_corpus_documents_major_id_majors"
        ),
        ForeignKeyConstraint(
            ["owner_user_id"], ["users.id"], name="fk_corpus_documents_owner_user_id_users"
        ),
        # §10.5's silo predicate, in the order the query filters: the kind first because
        # every rung names one, then the two scope columns the boost is derived from.
        Index(
            "ix_corpus_documents_kind_university_id_major_id",
            "kind",
            "university_id",
            "major_id",
        ),
        # The personal-material rung's whole read (§10.1.1 rung 2), and the tenant filter
        # §32.21 puts in application code — which makes this the most-used predicate on
        # the table for that rung.
        Index("ix_corpus_documents_owner_user_id", "owner_user_id"),
        # Soft deletion's small side, indexed on `CorpusChunk.superseded_at`'s own reasoning:
        # retrieval asks `deleted_at IS NULL`, which nearly every row satisfies and which
        # rides the indexes above as a cheap filter, while "what is removed" is the fraction
        # worth an index of its own.
        Index(
            "ix_corpus_documents_deleted_at",
            "deleted_at",
            postgresql_where=sql_text("deleted_at IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    kind: Mapped[DocumentKind] = mapped_column(
        native_enum(DocumentKind, "document_kind"), nullable=False
    )

    title: Mapped[str] = mapped_column(nullable=False)
    """What a citation names. Non-null because a passage a student cannot attribute is a
    passage that fails §6.2's promise — an untitled document is given a title at
    ingestion, never left for the citation renderer to invent."""

    language: Mapped[str] = mapped_column(nullable=False)
    """The document's declared language, as a BCP-47 primary subtag (`en`, `ar`).

    Text rather than the `Language` enum of `accounts`: that enum is the two languages
    Eulen's *interface* exists in (§22.1), and a corpus holds documents in languages no
    interface is written for. It selects the text-search configuration for this document's
    chunks (§10.5) and is what §10.3.3's script check compares against.
    """

    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The student this document belongs to, or null where it belongs to no one.

    Non-null for `user_upload` and for a `paper` that is a student's imported reference
    (`workspace/reference_manager/service.py`); null for everything the corpus owns, including
    the cached `paper`s of §10.7. See this module's docstring: §32.21 puts every tenant filter in
    application code, so the column the filter needs has to exist.
    """

    university_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    major_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """§10.5's silo scoping — **metadata predicates on one index, not three indexes**
    (§32.39).

    Both nullable, and the nulls are the global layer: a document scoped to neither is
    the fallback covering everything, which is what makes §4.4.4's graceful degradation a
    ranking property rather than a multi-query orchestration.
    """

    licence_cleared_at: Mapped[datetime | None] = mapped_column(default=None)
    """When this document was cleared for commercial use, or null (§10.3.1).

    **The retrieval query filters on it unconditionally.** §4.3.2's sourcing principle is
    enforced in the schema rather than by process discipline: an uncleared document can be
    ingested and indexed for internal evaluation and can never be returned to a student.
    The clearance record itself is outside this backend; the flag it sets is not.
    """

    born_digital: Mapped[bool] = mapped_column(
        Boolean, server_default=sql_text("true"), nullable=False
    )
    """Whether the source carried a usable text layer, so no OCR was spent on it
    (§10.3.2). Recorded because it is the branch the ingestion cost model turns on."""

    source_name: Mapped[str | None] = mapped_column(Text, default=None)
    """The identifier of the paper this is or is part of, `doi:…` or another scheme's, or `url:…`
    for a web page (`external.materialise.ExternalCandidate.work`).

    **What the document is checked by when it is used again** (`retraction.withdrawn`, §32.164):
    `id` is a hash of an identifier and cannot be turned back. `source_records` has the paper's
    other names. Null for a book and a student's own file, which no outside source gave, and for a
    document stored before the column that has not been met since and that 0118 could not name."""

    stated_dois: Mapped[list[str] | None] = mapped_column(ARRAY(Text), default=None)
    """The DOIs the opening pages of a PDF a student uploaded print, the first few readings of them
    (`uploaded_papers.stated_dois`, §32.167).

    **Not which paper it is**, which is why it is not `source_name`: a comment prints the DOI of
    what it comments on. `retraction.retracted` also asks for the paper's title. Nothing that is
    here is ever sent to an outside service.

    Empty where there is none, or the file is no PDF. Null where nobody has looked: a document that
    is not an upload, and an upload from before the column until `jobs.read_stated_dois` has."""

    preprint: Mapped[bool] = mapped_column(
        Boolean, server_default=sql_text("false"), nullable=False
    )
    """Whether this paper is a preprint server's deposit, and so has not been peer reviewed
    (§22.4).

    **A fact about the document, because its disclosure follows the document and not the rung
    that found it** (`sources.disclosure_for`). It was decided per candidate while a passage was
    being fetched, which left the same paper described as a preprint when an academic rung
    retrieved it and as "peer-reviewed or preprint literature" when the personal-material rung
    served it back from a student's Library. It is set where a paper document is written —
    `external.materialise` from the source's canonical identifier, the reference import from the
    record's DOI (`external.preprints.is_preprint`) — and is only ever read for a `paper`.

    False is "not known to be a preprint", which is the generic description and is still true:
    a preprint under a prefix `is_preprint` does not list stays unlabelled rather than
    mislabelled.
    """

    parse_engine: Mapped[str | None] = mapped_column(default=None)
    """Which engine produced this document's chunks (§10.3.4).

    Text rather than an enum, and null until something parses: §10.3.4's Arabic
    acceptance gate has run and selected `azure-document-intelligence` (`config/base.py`'s
    `ingestion_ocr_engine`), but the engine stays a configuration value and a string here
    so a standing re-measurement (§33.1 item 1) can move it without a migration over rows
    that were accurate when written.
    """

    content_sha256: Mapped[str | None] = mapped_column(default=None)
    """The SHA-256 of the content this document was ingested from, or null where nothing
    recorded one.

    **What makes an incremental re-run incremental** (§10.3, plan §0.5, §10.10). The book
    library is ingested from a manifest that is appended to as universities are scanned, and
    a run that could not tell an unchanged document from a new one would re-OCR the entire
    corpus every time — the largest single item on §18.9's platform-cost register, paid
    again for nothing. Comparing this against the manifest's own digest answers "is this
    document current" without transferring the file to find out. The external rungs ask the
    same question on every meeting of a source (`external/materialise`): for a document
    materialised from text there is no file whose bytes it would be the digest of, so the
    digest is of the text itself — the same one `boundary.ExtractedDocument.content_hash`
    takes, and for the same reason, which is §10.10's `Same`-versus-`Changed`.

    Not named by §4.2's column list, for the reason `corpus_chunks.search_vector` is not:
    §4.2 names what a table is *for*, and this is what an incremental re-run needs to
    exist. Nullable for a document ingested before anything recorded one; the caller that
    cannot answer "is this document current" without it derives the answer once and writes
    the digest, so the column is a cache of a fact about the content rather than the fact.
    """

    parse_confidence: Mapped[float | None] = mapped_column(Float, default=None)
    """§10.3.3's per-page extraction confidence, averaged over the document.

    Null where nothing has measured it. It is a ranking input rather than a gate —
    §10.3.3's standing discipline is **flag rather than delete**, resolved at the
    retrieval boundary where context exists.
    """

    deleted_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the student removed this document from their Library, or null while it is there
    (§16.1, §16.2).

    **Removal hides; it does not destroy.** A student taking a source out of their Library is
    asking for it to stop being *used*, not for the ingestion they paid for to be thrown away:
    the file, its chunks, its vectors and every citation that points at them stay exactly where
    they are, and this single nullable instant is what takes them out of retrieval
    (`ranking.eligible`), out of the Library listing, and out of what a *new* citation may
    point at (`corpus.chunk_texts_readable`).

    **The alternative was the destructive path this replaces**, and it was wrong on two counts.
    It answered a request to stop *using* something by deleting a hosted-OCR bill and a paid
    embedding run, so re-adding the same file meant paying for both again; and it cascaded into
    `document_citations`, leaving a Writer document's citations pointing at chunks that no
    longer existed. Soft deletion keeps the identity, so an identical re-upload restores the
    *same* rows and ids and reconnects those citations by construction.

    **Genuine erasure is a separate, explicit act** (`library.erase_item`): it is the only
    thing that deletes these rows, it is deliberately never what a plain removal does, and only an
    operator runs it, for a legitimate deletion request (`python -m eulen.workspace.erase`).

    Deliberately *not* `corpus_chunks.superseded_at`, which means something else and drives the
    retention sweep (`knowledge/lifecycle.py`): a superseded chunk is retired text awaiting
    deletion, a removed document is live text awaiting a possible restore.
    """

    ingestion_version: Mapped[int] = mapped_column(
        Integer, server_default=sql_text("1"), nullable=False
    )
    """The version of the ingestion pipeline whose output this document is
    (`eulen.knowledge.ingestion.INGESTION_VERSION`).

    **What makes a re-run able to tell "unchanged" from "produced by code we have since
    fixed".** The batch pipeline skips a document whose bytes are unchanged, and that is right
    for a corpus that costs a hosted OCR bill per page to rebuild — but a skip keyed on the
    bytes alone would also freeze every book at the pipeline that first read it, defects
    included. A document whose stored version is below the pipeline's is re-read on the next
    run; a bump is a deliberate, priced decision, made when output-affecting behaviour changes,
    never an accident of a deploy.
    """


class CorpusChunk(Base):
    """§4.2's `corpus_chunks`: the retrieval unit, rectangle-addressed (§10.4)."""

    __tablename__ = "corpus_chunks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["document_id"],
            ["corpus_documents.id"],
            name="fk_corpus_chunks_document_id_corpus_documents",
        ),
        # A bbox without a page addresses nothing, and a page whose rectangle was lost
        # cannot satisfy §10.12's page-span check. They travel together or not at all.
        CheckConstraint(
            "(page IS NULL) = (bbox IS NULL)",
            name="page_and_bbox_together",
        ),
        # The repeat is a prefix of the chunk's own text, so a reader that removes it removes
        # neither nothing nor more than the chunk holds.
        CheckConstraint(
            "carried_characters >= 0 AND carried_characters <= char_length(text)",
            name="carried_within_text",
        ),
        CheckConstraint("starts_at_seconds >= 0", name="starts_at_seconds_not_negative"),
        # Reading a document back in order — what a citation renderer and the ingestion
        # pipeline's own idempotency both do.
        Index("ix_corpus_chunks_document_id_order_index", "document_id", "order_index"),
        # §10.5's lexical arm. GIN over the stored vector, because computing
        # `to_tsvector` per query is a sequential scan of the corpus on every turn.
        Index("ix_corpus_chunks_search_vector", "search_vector", postgresql_using="gin"),
        # Retention's scan, and deliberately the *small* half of `superseded_at`
        # (`knowledge/lifecycle.py`). Retrieval asks `IS NULL`, which matches nearly every
        # row and rides the two indexes above as a cheap filter; indexing that side would
        # pay on every write to serve a predicate that excludes almost nothing. `sweep`
        # asks `IS NOT NULL` and older than a horizon, which is a fraction of the table
        # and the only scan here worth an index of its own.
        Index(
            "ix_corpus_chunks_superseded_at",
            "superseded_at",
            postgresql_where=sql_text("superseded_at IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    document_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    page: Mapped[int | None] = mapped_column(Integer, default=None)
    """The 1-based page this chunk was taken from, or null where the source has no pages.

    §10.12's second verification reads it: a quoted span citing page 14 must come from a
    chunk whose own span contains page 14. A citation to a chunk with no page carries no
    page either, which is the honest shape for a web page rather than a fabricated one.
    """

    bbox: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), default=None)
    """The rectangle on `page` this chunk occupies (§10.4, §32.38).

    `{"top","left","width","height"}` as **fractions of the visible, rotated page**, with
    a top-left origin — the output of `eulen/knowledge/geometry.py`'s `normalise`, and the
    shape `@anaralabs/lector`'s `HighlightRect` consumes. Page rotation (`/Rotate`),
    `CropBox` versus `MediaBox`, and the OCR-versus-native coordinate space are all
    reconciled there, so everything downstream reads one space and no consumer has to know
    which parser produced a chunk.

    Fractions rather than points, because a point value is only meaningful beside the page
    dimensions that produced it: a client rendering at a different zoom or DPI would need
    those dimensions to use it, and a fraction survives every re-render.

    `jsonb` rather than four columns because the frontend counterpart consumes it as an
    object and because a chunk spanning a column break will eventually carry more than one
    rectangle without a migration.

    **`none_as_null=True`, and it is load-bearing rather than tidy.** SQLAlchemy's default
    stores a Python `None` in a JSON column as the JSON value `null`, which is not SQL
    `NULL`: the check constraint pairing this column with `page` would reject an
    unpaginated chunk, and `bbox IS NULL` would be false for every row that has no
    rectangle. Both failures are silent in Python and visible only in Postgres.
    """

    text: Mapped[str] = mapped_column(Text, nullable=False)
    """The chunk's own words, verbatim.

    **This is the string §10.12's substring check runs against**, which is why nothing
    normalises it on the way in: a quote is verified against what the document actually
    says, and a chunk rewritten at ingestion is a chunk no quotation can match.
    """

    token_count: Mapped[int] = mapped_column(Integer, nullable=False)
    """What including this chunk costs the context budget (§8.1, §8.7).

    Measured at ingestion rather than at retrieval, because §8.4's truncation runs on
    every grounded turn and counting a corpus's tokens per turn would be paying the
    ingestion cost again on the request path.
    """

    order_index: Mapped[int] = mapped_column(Integer, nullable=False)
    """This chunk's position within its document, from zero."""

    carried_characters: Mapped[int] = mapped_column(
        Integer, server_default=sql_text("0"), nullable=False
    )
    """How many of `text`'s leading characters repeat the end of the chunk before it.

    Chunks overlap so that a claim straddling a boundary is quotable from one of them
    (`ingestion/chunking.py`), and a reader putting a document back together in
    `order_index` order — an attachment inlined whole (`chat/attachment_context.py`) —
    removes exactly this prefix rather than guessing which text is the repeat: a closing
    fragment matches no whole paragraph, and a line like `}` recurs all through source code.
    Zero for a chunk that repeats nothing, and for every chunk not written by that chunker.
    """

    starts_at_seconds: Mapped[int | None] = mapped_column(Integer, default=None)
    """When a recording reaches this chunk's own words, in whole seconds from its start (§16.1).
    Null for a source that is not a recording, and for one whose transcript came without times."""

    quality_flags: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=sql_text("'{}'"), nullable=False
    )
    """§10.3.3's three quality gates, as flags rather than as deletions.

    The standing discipline is **flag rather than delete**: suspect content is marked and
    resolved at the retrieval boundary where context exists, never dropped silently at
    parse time. An empty array is a chunk nothing objected to.
    """

    superseded_at: Mapped[datetime | None] = mapped_column(default=None)
    """When this chunk stopped being the document's current text, or null while it is.

    **The lifecycle column, and it exists because a citation and a corpus have guarantees
    that pull against each other** (§6.2, §10.12). A released answer's citation must stay
    resolvable for as long as the answer exists — `message_citations.chunk_id` is a real
    foreign key precisely so an unresolvable one cannot be written. Superseded text must
    stop being retrievable the moment the source changes, or a later turn grounds on a
    paragraph the document no longer contains. Deleting the chunk honours the second and
    breaks the first; keeping it citable honours the first and breaks the second.

    Setting this column honours both: the row stays, so every existing citation still
    resolves and still verifies against the text that was actually quoted, and
    `ranking.eligible()` stops returning it, so nothing new can ever ground on it.

    **This is the module's own standing discipline, not a new one.** `quality_flags` above
    records it: "flag rather than delete — suspect content is marked and resolved at the
    retrieval boundary where context exists, never dropped silently". Supersession is that
    rule applied to a chunk's lifetime rather than to its quality.

    A timestamp rather than a boolean because retention needs to know *when*
    (`eulen/knowledge/lifecycle.py` sweeps superseded chunks no citation references), and
    because it matches `messages.deleted_at` and `corpus_documents.licence_cleared_at` —
    the same nullable-instant idiom this schema already uses for "this happened, and here
    is when".

    **Deliberately not paired with a surviving embedding.** `supersede()` deletes the
    chunk's rows in `corpus_chunk_embeddings`: a vector exists only so a chunk can be
    *found*, a superseded chunk must never be found, and a retained vector would leave the
    ANN index carrying an entry that can only ever be filtered back out — the same stale
    entry `ingestion/batch.py` already refuses to leave behind for page embeddings.
    """

    search_vector: Mapped[str | None] = mapped_column(TSVECTOR, default=None)
    """`text`, lexed under the text-search configuration its document's language selects.

    See this module's docstring. Nullable because a chunk is written the moment it is
    known and its vector is computed in the same statement — a null here means something
    inserted a chunk without going through `eulen/knowledge/text.py`, which the lexical
    arm then cannot rank, exactly as a null embedding drops the vector arm.
    """

    search_config: Mapped[str | None] = mapped_column(Text, default=None)
    """The configuration name that lexed `search_vector`, or null where nothing lexed it.

    **The lexeme statistics beside it need a key, and this is the only honest one.** A
    chunk's lexemes are the product of one configuration's dictionary, stop-word list and
    stemmer (`eulen/knowledge/text.py`); the same word lexed under another configuration
    is a different lexeme, so `corpus_lexeme_frequencies` counts `(config_name, lexeme)`
    and retiring a chunk must decrement exactly the rows its write incremented — which
    needs the configuration the row was written under, not one recomputed later from a
    language guess. It is written in the same statement as `search_vector` wherever either is
    written (`corpus.add_chunk`, `corpus.relex`), so the two can never disagree; a row with one
    null has the other null too.

    Nullable, like `search_vector` and for the same reason: a chunk inserted without
    going through `add_chunk` has no lexed vector to account for and no configuration to
    name.
    """


class CorpusLexemeFrequency(Base):
    """How many current chunks carry one lexeme, per text-search configuration.

    **Corpus statistics for `ranking.match_strengths`, and nothing else** (the trailhead
    evaluation's F1, adopted 2026-10-18). A candidate's absolute match strength is the
    idf-weighted share of the query's lexemes it carries, and idf is only idf with a
    document frequency behind it: `ln(1 + N / (1 + df))` over the current chunks of the
    lexing configuration. Without this table the strength would have to be computed by
    counting `search_vector` matches per query lexeme — a count the GIN index serves, but
    at a cost that grows with how common the lexeme is, on the request path, on every turn.

    **Maintained wherever a chunk enters or leaves the current corpus, or is lexed again**
    (`corpus.add_chunk` counts a chunk in, `knowledge/lifecycle.py` counts it out at
    supersession and at purge, `corpus.relex` does both when a document's language is
    corrected), and backfilled by migration `0043`. The invariant is the
    same one `search_vector` itself rests on — every chunk is written through `add_chunk`
    and retired through `supersede`/`purge` — and, like that vector, a row written around
    those functions leaves the statistic wrong for its own lexemes and nothing else.

    "Current" is `superseded_at IS NULL`: a superseded chunk is not retrievable
    (`ranking.eligible`), so it must not inflate the frequency of the lexemes that
    replaced it. `deleted_at` on the *document* deliberately does not enter into it —
    these are corpus statistics about the text the corpus holds, not an access-control
    view of it, and the licence/tenant/deleted gates remain predicates of retrieval
    (`ranking.eligible`) where they belong.

    **"The corpus" is the shared one: chunks of a document with no `owner_user_id`.** A
    student's upload or imported reference is never counted, because every query reads these
    weights and the relevance floor's fall-through is observable — a count private material
    fed would let one student probe whether a rare word is in another's files, and let anyone
    lower a word's weight for everybody (`corpus._count_in`, founders 2026-10-18).

    Rows reaching zero are deleted rather than kept at zero: a lexeme no current chunk
    carries is indistinguishable from a lexeme never seen (`df` 0 in `idf`), and the
    table holds one row per lexeme a corpus has ever used.
    """

    __tablename__ = "corpus_lexeme_frequencies"
    __table_args__ = (
        PrimaryKeyConstraint("config_name", "lexeme", name="pk_corpus_lexeme_frequencies"),
        CheckConstraint("chunk_count > 0", name="lexeme_frequency_is_positive"),
    )

    config_name: Mapped[str] = mapped_column(Text, nullable=False)
    """The text-search configuration whose lexemes these are — `corpus_chunks.search_config`."""

    lexeme: Mapped[str] = mapped_column(Text, nullable=False)
    """One lexeme as that configuration's dictionary stems it, as it appears in a `tsvector`."""

    chunk_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    """How many current chunks carry this lexeme. Never zero — see the class docstring."""


class CorpusLexemeTotal(Base):
    """How many current chunks each text-search configuration has lexed — `idf`'s `N`.

    The denominator every strength is relative to, maintained beside
    `corpus_lexeme_frequencies` at the same points and backfilled by the same
    migration. Per configuration because the statistic it feeds is per configuration:
    an Arabic query's discriminating terms are weighed against the Arabic corpus, and
    §10.13 scores every metric per language for exactly this reason (§22.1).

    A row of zero rather than a missing row is the ordinary state of a configuration
    nothing has been written under yet.
    """

    __tablename__ = "corpus_lexeme_totals"
    __table_args__ = (
        PrimaryKeyConstraint("config_name", name="pk_corpus_lexeme_totals"),
        CheckConstraint("chunk_count >= 0", name="lexeme_total_is_not_negative"),
    )

    config_name: Mapped[str] = mapped_column(Text, nullable=False)
    """The text-search configuration these chunks were lexed under."""

    chunk_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    """How many current chunks that configuration has lexed."""


class CorpusChunkEmbedding(Base):
    """§4.2's `corpus_chunk_embeddings`: pgvector, in its own table (§10.4)."""

    __tablename__ = "corpus_chunk_embeddings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["chunk_id"],
            ["corpus_chunks.id"],
            name="fk_corpus_chunk_embeddings_chunk_id_corpus_chunks",
        ),
        # `(chunk_id, model)` rather than a surrogate key: a chunk has exactly one vector
        # per model, and a re-embedding run writes the new model's rows alongside the old
        # model's rather than after them (§18.9 Group C).
        PrimaryKeyConstraint("chunk_id", "model", name="pk_corpus_chunk_embeddings"),
        Index(
            "ix_corpus_chunk_embeddings_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    chunk_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    model: Mapped[str] = mapped_column(nullable=False)
    """Which embedding model produced this vector.

    Part of the key, not a note: two vectors of the same dimension from two models are
    not interchangeable, and a query embedded with one and ranked against the other's
    rows returns confident nonsense (§32.14).
    """

    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_DIMENSIONS), nullable=False)
    """Non-null, unlike `user_memories.embedding`.

    The asymmetry is the two tables' reliability stories, and both are right. A memory row
    is the record of truth and its vector is a ranking aid that may lag (§11.2); an
    embedding row *is* the vector, so a null one would be a row that exists to say
    nothing. A chunk not yet embedded has no row here, which the vector arm reads as "not
    rankable yet" without a null to interpret.
    """


class CorpusPageEmbedding(Base):
    """`corpus_page_embeddings`: the confirmed `visual+text` page-ranking signal, in its own
    table (§33.1 item 5, `eval/pixel/confirmatory-v1/PREREGISTRATION.md`).

    **Page-keyed, not chunk-keyed, and that is the whole reason this is a second table
    rather than a second `model` row in `corpus_chunk_embeddings`.** The confirmed
    formulation ranks *pages* — a page image and that page's own extracted text, embedded
    together — never chunks; a page commonly holds several chunks, and forcing one vector
    per chunk would either repeat the same page vector under every one of its chunks' ids
    (redundant storage, and a re-embedding run touching every chunk row to change one
    page's vector) or silently redefine what `corpus_chunk_embeddings` addresses. Keeping
    the two tables separate means book-library retrieval can rank pages against this table
    and still resolve each ranked page down to its real, citation-ready chunks in
    `corpus_chunks` — see `eulen/knowledge/library.py`'s `VisualPageSource`.

    **The book library only, by construction rather than by convention.** Nothing filters
    `document_id` to `DocumentKind.BOOK` here — that would duplicate `corpus_documents.kind`
    as a second source of truth — but nothing ever writes a row for another kind either:
    `eulen/knowledge/ingestion/batch.py`'s `BookLibraryIngestor` is the only writer, and it
    only ever ingests `DocumentKind.BOOK` documents. A personal upload or a fetched web page
    has no row here and the rung that would rank against it (`personal_material`) does not
    consult this table at all.
    """

    __tablename__ = "corpus_page_embeddings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["document_id"],
            ["corpus_documents.id"],
            name="fk_corpus_page_embeddings_document_id_corpus_documents",
        ),
        # `(document_id, page, model)` rather than a surrogate key, for the exact reason
        # `corpus_chunk_embeddings` is keyed by `(chunk_id, model)`: a page has exactly one
        # vector per model, and a re-embedding run (a model upgrade, or a re-render at a
        # different resolution) writes the new model's rows alongside the old model's
        # rather than after them.
        PrimaryKeyConstraint("document_id", "page", "model", name="pk_corpus_page_embeddings"),
        Index(
            "ix_corpus_page_embeddings_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "halfvec_cosine_ops"},
        ),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    page: Mapped[int] = mapped_column(Integer, nullable=False)
    """The 1-based page this vector was computed from — `corpus_chunks.page`'s own
    numbering, so a ranked page resolves to its chunks by an equality join and nothing
    downstream needs a second addressing scheme."""

    model: Mapped[str] = mapped_column(nullable=False)
    """Which visual embedding model produced this vector. Part of the key for the same
    reason it is on `corpus_chunk_embeddings`: two vectors of the same dimension from two
    models are not interchangeable."""

    role: Mapped[PageEmbeddingRole] = mapped_column(
        native_enum(PageEmbeddingRole, "page_embedding_role"), nullable=False
    )
    """Which confirmed formulation this vector is. Part of the row, not the key: a future
    formulation is a second row per `(document_id, page, model)` rather than a fourth key
    column every existing row would need to be back-filled with."""

    embedding: Mapped[list[float]] = mapped_column(
        HALFVEC(VISUAL_EMBEDDING_DIMENSIONS), nullable=False
    )
    """Non-null, matching `corpus_chunk_embeddings`'s own reasoning: this row *is* the
    vector, so a book not yet embedded has no rows here, which the book-library rung reads
    as "not visually rankable yet" and falls back to the existing hybrid ranking rather
    than leaving the book out (`library.VisualPageSource`)."""


class CorpusPageImage(Base):
    """`corpus_page_images`: where one page's rendered image is kept (§4.3's `page/`).

    **The index the retained objects were missing.** Pages are rendered once, for OCR and for
    the highlight a citation is drawn over, and stored under their own content address — a key
    that is a hash of the PNG and says nothing about which document or page it belongs to. The
    first build discarded the key it was handed, so the objects were in the bucket and nothing
    could find them: no citation could be drawn over a page and no re-OCR could start from one.
    This row is the address.

    Keyed `(document_id, page)` and not by chunk, because a page is the unit a rendering
    belongs to and a page commonly holds several chunks (`CorpusPageEmbedding`'s own reason).
    The same bytes may be referenced by many rows — two students uploading one scan share one
    object — which is why removing a document removes its rows and only deletes an object that
    no remaining row names (`lifecycle.unnamed_page_objects`).
    """

    __tablename__ = "corpus_page_images"
    __table_args__ = (
        ForeignKeyConstraint(
            ["document_id"],
            ["corpus_documents.id"],
            name="fk_corpus_page_images_document_id_corpus_documents",
        ),
        PrimaryKeyConstraint("document_id", "page", name="pk_corpus_page_images"),
        # "Who still names this object" — the question deleting a document asks of every
        # object it used.
        Index("ix_corpus_page_images_storage_key", "storage_key"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    page: Mapped[int] = mapped_column(Integer, nullable=False)
    """The 1-based page, `corpus_chunks.page`'s own numbering."""

    storage_key: Mapped[str] = mapped_column(nullable=False)
    """`page/<sha256>` — the object the render is stored at."""

    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    """The render's pixel extent, so a client can lay a `bbox` fraction over it without
    fetching the image first."""


class CorpusDocumentPage(Base):
    """`corpus_document_pages`: what is known about one page of a paginated document, whether or
    not it yielded a chunk (§10.3.3, §32.92).

    **The record `corpus_chunks.quality_flags` cannot be.** A flag rides on a chunk, and a page
    that read as nothing - a blank scan, a page OCR returned no text for, a page the parse never
    mentioned - has none, so the flag meant to say so (`sparse_page`) was never written and the
    page was absent from every record the corpus keeps. This row exists for every page of a
    paginated document, written beside its chunks by the same transaction.

    It describes; it does not rank. A chunk's flags still decide how it ranks
    (`ranking.QUALITY_FLAG_PENALTY`) and nothing reads these rows at retrieval. A document
    ingested before the table existed has no rows, which means *not recorded*, never *no
    pages*; a re-read (`ingestion_version`) writes them.

    Keyed `(document_id, page)`, the addressing `corpus_page_images` and the chunk's own `page`
    use. A re-read replaces the document's rows rather than adding to them.
    """

    __tablename__ = "corpus_document_pages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["document_id"],
            ["corpus_documents.id"],
            name="fk_corpus_document_pages_document_id_corpus_documents",
        ),
        PrimaryKeyConstraint("document_id", "page", name="pk_corpus_document_pages"),
        CheckConstraint("page >= 1", name="page_is_one_based"),
        CheckConstraint(
            "character_count >= 0 AND recovered_characters >= 0", name="counts_are_not_negative"
        ),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    page: Mapped[int] = mapped_column(Integer, nullable=False)
    """The 1-based page, `corpus_chunks.page`'s own numbering."""

    character_count: Mapped[int] = mapped_column(Integer, nullable=False)
    """How many characters the page yielded - zero for a page that read as nothing."""

    quality_flags: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=sql_text("'{}'"), nullable=False
    )
    """The flags §10.3.3's gates gave this page, computed exactly as they are for its chunks. An
    empty page carries `sparse_page`, which is the point of the table."""

    from_ocr: Mapped[bool] = mapped_column(
        Boolean, server_default=sql_text("false"), nullable=False
    )
    """Whether an OCR engine read this page, including one the structural parser failed on."""

    recovered_characters: Mapped[int] = mapped_column(
        Integer, server_default=sql_text("0"), nullable=False
    )
    """Characters the layout stage dropped and the text layer supplied (§32.91)."""


class CorpusDocumentReferences(Base):
    """`corpus_document_references`: the reference list Grobid read out of one scholarly PDF
    (§16.4, §32.13).

    **One row per document, replaced on re-ingest, and the thing the BibTeX/RIS export reads.**
    The lane existed to give a student the bibliography of a paper they uploaded; its result
    used to be counted in a log line and discarded, which made the whole service call a cost
    with no product. `entries` is a JSON list of `{title, authors, year, journal, doi, raw}` —
    the `Reference` record's own fields, and nothing a parser invented.
    """

    __tablename__ = "corpus_document_references"
    __table_args__ = (
        ForeignKeyConstraint(
            ["document_id"],
            ["corpus_documents.id"],
            name="fk_corpus_document_references_document_id_corpus_documents",
        ),
        PrimaryKeyConstraint("document_id", name="pk_corpus_document_references"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    entries: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)


class OcrPageResult(Base):
    """`ocr_page_results`: one page a billed OCR engine has been asked to read, and what it
    answered — the checkpoint that lets a scanned book resume (§10.3.4, §18.9 Group C).

    **A billed engine charges for a page whether or not the document survives**, and the
    first build kept nothing: a three-hundred-page scan that failed on page 290 was read again
    from page 1, and paid for again, on every retry. A row here is written the moment a page
    is read (`result`), and — one step earlier — the moment it is submitted (`operation_id`),
    so a page whose analysis finished at the vendor while the worker was dying can be collected
    rather than bought twice. The next run asks first, and only pages with no answer are billed.

    **Keyed by what was read, not by where it sat.** `page_sha256` is the digest of the exact
    PNG the engine was shown, so the key survives a renderer upgrade only when the pixels do
    (a changed render is a different input and a different bill), two identical pages of one
    book (blank leaves, a repeated plate) are read once, and a stale row can never answer for
    different pixels. `fingerprint` names the engine, model, API version and result-mapping
    version that produced `result`: a row written under another fingerprint is ignored and
    pruned, never reused, so a model or mapping change cannot serve yesterday's reading.

    **Scoped to one document** (`scope_id` is the corpus document, attachment or Library
    item id) and removed with it (`lifecycle.purge`). It is a checkpoint and never a shared
    cache: a student's page read is not found by another student who happens to upload the
    same scan, which keeps deletion a single `DELETE` and leaks nothing across accounts. A
    scope with no document and no activity for `ORPHAN_DAYS` is swept (`knowledge.jobs`).
    """

    __tablename__ = "ocr_page_results"
    __table_args__ = (
        PrimaryKeyConstraint("scope_id", "page_sha256", "fingerprint", name="pk_ocr_page_results"),
        Index("ix_ocr_page_results_updated_at", "updated_at"),
    )

    scope_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    page_sha256: Mapped[str] = mapped_column(nullable=False)
    fingerprint: Mapped[str] = mapped_column(nullable=False)

    operation_id: Mapped[str | None] = mapped_column(default=None)
    """The vendor's id for the analysis, recorded as soon as it was submitted. Only a hint: the
    vendor keeps a result for a limited time, so it is used within `RESUME_WINDOW` and a
    lookup that finds nothing falls back to reading the page again."""

    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, default=None)
    """The page as the engine's mapping produced it (`checkpoint.encode`), or null while the
    analysis is only submitted."""

    updated_at: Mapped[datetime] = mapped_column(server_default=sql_text("now()"), nullable=False)


class RetrievalEvent(Base):
    """§4.2's `retrieval_events`: what one turn consulted, and what each source said
    (§10.11, §10.1.1).

    **One row per rung, consulted or skipped.** §10.1.1's third implementation
    requirement is that the skipped rungs are recorded alongside the walked ones, because
    without them a quality regression caused by a silently unavailable source is
    indistinguishable from a model regression. §25.3 monitors the distribution of these
    states for exactly that reason.

    **No `user_id`, for the reason `messages` has none.** §4.2's convention puts an
    indexed `user_id` on every user-scoped table, and the exception it already tolerates
    is a table only ever read through its parent: these rows are read as "the events of
    this generation", whose ownership is checked once at the generation (§32.21), and
    aggregated per source for §25.3 across all students at once. Neither read filters by
    student.
    """

    __tablename__ = "retrieval_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["generation_id"],
            ["generations.id"],
            name="fk_retrieval_events_generation_id_generations",
        ),
        Index("ix_retrieval_events_generation_id", "generation_id"),
        # §25.3's capability-state distribution, which is a scan by source over time.
        Index("ix_retrieval_events_source_created_at", "source", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    generation_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    source: Mapped[str] = mapped_column(nullable=False)
    """Which rung this row is about, as `SourceKind`'s value.

    Text rather than a native enum, deliberately. §10.1.1 requires the hierarchy be
    **configuration, not control flow** — "adding one when a contract lands, or removing
    one when it lapses, is a configuration change" — and a native enum would make
    registering a source an `ALTER TYPE` on the path of that configuration change. The
    application-side enum is `eulen/knowledge/sources.py`'s `SourceKind`.
    """

    rung: Mapped[int] = mapped_column(Integer, nullable=False)
    """This source's priority at the moment the turn ran (§10.1.1).

    Stored rather than joined, because the ordering is configuration and can change: a
    row recording that the book library was rung 1 on the day it ran keeps meaning that
    after the ordering is retuned against §10.13's harness.
    """

    state: Mapped[CapabilityState | UnknownEnumValue] = mapped_column(
        read_tolerant_enum(CapabilityState, "capability_state"), nullable=False
    )

    not_checked_reason: Mapped[NotCheckedReason | UnknownEnumValue | None] = mapped_column(
        read_tolerant_enum(NotCheckedReason, "not_checked_reason"), default=None
    )
    """Why the rung was skipped. Non-null exactly when `state` is `not_checked`."""

    latency_ms: Mapped[int] = mapped_column(Integer, server_default=sql_text("0"), nullable=False)
    """How long this rung took. Zero for a skipped rung, which cost nothing."""

    result_count: Mapped[int] = mapped_column(Integer, server_default=sql_text("0"), nullable=False)
    """How many passages this rung contributed after the relevance floor (§10.11).

    The count that reached the turn, not the count the index returned: a rung whose every
    candidate fell beneath the floor is `empty`, and recording its pre-floor candidate
    count here would make `empty` look like `ok` in the one metric watching for it.
    """


__all__ = [
    "EMBEDDING_DIMENSIONS",
    "RETRIEVABLE_KINDS",
    "VISUAL_EMBEDDING_DIMENSIONS",
    "CapabilityState",
    "CorpusChunk",
    "CorpusChunkEmbedding",
    "CorpusDocument",
    "CorpusDocumentPage",
    "CorpusDocumentReferences",
    "CorpusLexemeFrequency",
    "CorpusLexemeTotal",
    "CorpusPageEmbedding",
    "CorpusPageImage",
    "DocumentKind",
    "NotCheckedReason",
    "OcrPageResult",
    "PageEmbeddingRole",
    "RetrievalEvent",
]
