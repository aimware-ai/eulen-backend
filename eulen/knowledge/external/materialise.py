"""Turning an external result into the `corpus_chunks` row a citation must reference
(§4.2, §10.4, §10.8, §10.10, §10.12, §32.38).

**A passage that is not a chunk cannot be cited, and that is a schema fact rather than a
convention.** `message_citations.chunk_id` is a foreign key onto `corpus_chunks`, and
§10.12's enforcer verifies a quotation against the chunk **read back from the corpus** —
deliberately, because *"verifying against the corpus proves the claim is true of the
document"* rather than merely proving the model copied what it was handed. An external rung
that returned passages carrying no chunk id would produce answers whose citations could not
be stored and whose quotations could not be verified. So everything a rung retrieves is
written here first, and the `Passage` it returns points at a real row.

**Identity is derived, not generated** (`models.document_identity`). Two students asking the
same question meet the same paper, and a fresh UUID per fetch would give one paper two
documents, two chunk sets and two embeddings — turning §10.10's *"shared cache, not
fetch-per-user-per-query"* into a statement that holds for the extracted text and is false
for everything downstream of it. A derived id makes re-encounter an update.

**Whether the update is needed is a hash, not a reassembly** (`CorpusDocument.content_sha256`).
§10.10's `Same`-versus-`Changed` is the same question here as in the cache: an unchanged body
must leave the corpus exactly as it found it, or every meeting of a popular source deletes its
embeddings and mints new chunk ids — which loses a citation a released answer already carries
and pays for a re-embed of text nothing changed. The obvious test, joining the stored chunks
back into one string, cannot work: those chunks are **overlapping retrieval windows**
(`boundary.chunk_text`), deliberately, so a claim straddling a boundary is quotable from one
side (§10.12) — so the join duplicates every overlap and matched the body on no re-encounter
at all.

**`licence_cleared_at` is set at write time, and §29.2's gate is unaffected.** §10.3.1's
sourcing principle governs *textbooks*: clearance is recorded by an external legal process
this backend cannot see, so the column stays null until that process reports in, and
`ranking.eligible` filters on it unconditionally for every kind. For an open-access abstract
or a page fetched under §32.61's recorded posture, the clearance question is answered at the
moment of retrieval — and §32.61's own boundary paragraph says it "has no bearing on
§10.3.1's textbook-clearance gate, which is a separate corpus under a separate, unchanged
principle." The exclusions that bind external content are enforced before this module runs:
JSTOR is never queried, and a retracted DOI never reaches it.

**Abstract-only material stays abstract-only, visibly** (§10.9, §32.41). What is written is
the span actually retrieved and nothing is inferred beyond it — an abstract from
`search_papers` is written as an abstract, a passage `read_paper` found inside the paper's
body is written as a passage, and each carries its own `disclosure` saying which
(`ExternalCandidate.disclosure`) rather than the two being indistinguishable once stored.
The citation enforcer then verifies against that exact span, which is what stops a grounded
answer implying full-text access Eulen does not have. This generalises a rule first written
for Elicit's `Paper` schema, which had no `fullText` field and was abstract-only unless the
item was open access; Elicit is removed (§10.8), and the rule outlived it because the same
shape of gap — a provider that sometimes gives you the whole document and sometimes only a
summary of it — recurs with every abstract-and-full-text source, Firecrawl included.

**No page, no bbox** — and both together, as `corpus_chunks`' check constraint requires. A
paper abstract and a web page have no page 3, and inventing one would produce a citation
that renders a highlight nobody can open. §10.4's rectangle addressing belongs to the
paginated corpus Phase 9 ingests.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.data.engine import Database, storable
from eulen.knowledge import corpus, lifecycle
from eulen.knowledge.external.boundary import chunk_text
from eulen.knowledge.external.credibility import CredibilitySignals
from eulen.knowledge.external.models import document_identity
from eulen.knowledge.external.preprints import is_preprint
from eulen.knowledge.models import CorpusChunk, CorpusDocument, DocumentKind
from eulen.knowledge.passages import Passage, letters
from eulen.knowledge.sources import preprint_disclosure

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ExternalCandidate:
    """One result from an external source, before it is anything Eulen can cite.

    Deliberately provider-neutral: OpenAlex, DOAJ, PubMed, arXiv, Springer, Firecrawl
    and the web-search providers all produce this shape, so the materialisation, the
    credibility join and the ranking are written once rather than seven times. What differs
    between providers is how the fields are found, which is each provider module's business.
    """

    canonical_id: str
    """The scheme-prefixed identifier this candidate is stored under — `doi:…`, `pmid:…`,
    `openalex:…`, `url:…`. See `models.document_identity`."""

    title: str
    text: str
    """What may be quoted: an abstract, or an extracted page. **The span actually
    retrieved**, never a summary of it — §10.12 verifies a quotation against these exact
    bytes, so text rewritten on the way in is text no quotation can be proved against."""

    language: str
    kind: DocumentKind
    url: str = ""
    signals: CredibilitySignals | None = None
    """What the provider said about this work's credibility, or `None` where it said
    nothing. Merged into `source_records` by the rung, not here — this module writes the
    corpus, and mixing the two writes would make a credibility refresh a corpus write."""

    score: float = 0.0
    """The provider's own ordering, carried so a rung can rank before the reranker sees the
    candidates and so a passage's origin ordering survives into `Passage.score`."""

    external_ids: dict[str, str] = field(default_factory=dict)

    registrant_preprint: bool | None = None
    """What the registrant's own record asserts about this work's content type, where a
    registrant was consulted — `True` only on an explicit `posted-content` (Crossref) or
    `Preprint` (DataCite), `False` on an explicit answer of anything else, and **`None`
    where none was consulted, which is not an answer** (`external.preprints`). Eulen never
    decides a source's review status from absence: a registrant that cannot be reached, or
    that holds no record, has said nothing, and the source keeps the label it has."""

    disclosure: str | None = None
    """This candidate's own §22.4 disclosure, overriding whatever `materialise_each`'s
    caller passed as the batch default — or `None` to take that default, which is every
    candidate every rung produced before §33.1 item 6.

    **Exists because one rung's output stopped being uniform.** Every rung before Firecrawl's
    paper index describes its whole result set one way — "peer-reviewed or preprint
    literature", "a general web page" — so a single `disclosure` argument to
    `materialise_each` was always the whole story. Rung 4 is the first rung whose own
    candidates are not one kind of evidence: `search_papers` gives an abstract and
    `read_paper` gives a passage from inside the same paper, and §10.8's generalised rule —
    never imply full-text access that was not actually retrieved — means those two need
    different words in front of the model. Carrying the override on the candidate rather
    than splitting one rung's materialisation into two calls keeps one write path for every
    rung, including this one."""

    lent: bool = False
    """Whether it was found under a number, and `canonical_id` is the DOI a stored record lends it
    (`candidate_ranking._each_once`). An index can give a paper the number of another, and the
    document of that DOI is every student's, so what is stored there already is left as it is
    (§32.161)."""

    def __post_init__(self) -> None:
        """In the characters it will be stored in (`data.engine.storable`). A JSON body can decode
        to half of a surrogate pair, which has no UTF-8 form: hashing one paper that carried it
        lost every paper of the turn, and a passage ranked with it matches no stored chunk."""
        for name in ("canonical_id", "title", "text"):
            object.__setattr__(self, name, storable(getattr(self, name)))

    @property
    def work(self) -> str:
        """The identity of the work this is, or is part of: what its credibility record and its
        review status belong to.

        `canonical_id` for every candidate but one kind. A passage read from inside a paper is
        stored under an identity of its own, so that a second question about the paper does not
        overwrite the first one's text, and its paper is named by its `signals`."""
        return (self.signals.key if self.signals is not None else None) or self.canonical_id


async def _existing_chunks(session: AsyncSession, document_id: uuid.UUID) -> list[CorpusChunk]:
    """The document's **current** chunks, in order.

    `superseded_at IS NULL` is load-bearing rather than tidy: these are what the passages
    point at and what the derivation fallback compares against. Including superseded chunks
    would mix every historical version of the document into either use.
    """
    rows = await session.execute(
        select(CorpusChunk)
        .where(CorpusChunk.document_id == document_id, CorpusChunk.superseded_at.is_(None))
        .order_by(CorpusChunk.order_index)
    )
    return list(rows.scalars())


_Chunks = list[tuple[str, datetime | None]]
"""Every chunk a document has had, in order: its text, and when it was superseded."""


async def _every_chunk(
    session: AsyncSession, document_ids: Collection[uuid.UUID]
) -> defaultdict[uuid.UUID, _Chunks]:
    found: defaultdict[uuid.UUID, _Chunks] = defaultdict(list)
    for document_id, text, superseded_at in await session.execute(
        select(CorpusChunk.document_id, CorpusChunk.text, CorpusChunk.superseded_at)
        .where(CorpusChunk.document_id.in_(document_ids))
        .order_by(CorpusChunk.document_id, CorpusChunk.order_index)
    ):
        found[document_id].append((text, superseded_at))
    return found


def _printed_before(stored: _Chunks, body: str) -> bool:
    """Whether a paper has already held `body`, and holds a text no shorter now.

    Every index prints an abstract its own way, and which of them finds a paper changes from
    turn to turn. A text the paper has not held may be a correction, so it is taken. One that
    comes back is not news, and rewriting it at every meeting would retire chunks without end:
    it is taken again only where it is the fuller one.
    """
    retired = {text for text, superseded_at in stored if superseded_at is not None}
    current = sum(len(text) for text, superseded_at in stored if superseded_at is None)
    pieces = chunk_text(body)
    return retired.issuperset(pieces) and sum(map(len, pieces)) <= current


@dataclass(frozen=True, slots=True)
class Standing:
    """A stored document whose text `materialise` would leave as it is."""

    texts: tuple[str, ...]
    """Its current chunks."""
    title: str
    preprint: bool
    another_printing: bool
    """Whether the candidate's text is not the one stored, in which case its title is not taken
    either."""

    def changed_by(self, candidate: ExternalCandidate) -> bool:
        """Whether `materialise` would still write this candidate's title or preprint label, and
        so wait for the corpus's lock."""
        if candidate.lent:
            return False
        if self.another_printing:
            candidate = replace(candidate, title=self.title)
        return _described_otherwise(
            self, candidate, preprint=_label(candidate, stored=self.preprint)
        )


async def standing_text(
    session: AsyncSession, candidates: Sequence[ExternalCandidate]
) -> dict[uuid.UUID, Standing]:
    """The current chunks of each stored document whose text `materialise` would leave as it is.

    What a ranking must read for such a paper, whose found text may be another index's printing:
    a passage is cited as the stored chunk (§10.12), so that is what has to be scored. A document
    that is absent here will be stored as its candidate's own text.
    """
    met = {document_identity(candidate.canonical_id): candidate for candidate in candidates}
    lent = [document_id for document_id, candidate in met.items() if candidate.lent]
    documents = (
        await session.execute(
            select(
                CorpusDocument.id,
                CorpusDocument.content_sha256,
                CorpusDocument.title,
                CorpusDocument.preprint,
            ).where(
                CorpusDocument.id.in_(met),
                or_(CorpusDocument.content_sha256.is_not(None), CorpusDocument.id.in_(lent)),
            )
        )
    ).all()
    if not documents:
        return {}
    chunks = await _every_chunk(session, [document.id for document in documents])
    standing: dict[uuid.UUID, Standing] = {}
    for document_id, digest, title, preprint in documents:
        candidate, stored = met[document_id], chunks[document_id]
        body = candidate.text.strip()
        same = digest == _digest(body)
        if (
            same
            or candidate.lent
            or (candidate.kind is DocumentKind.PAPER and _printed_before(stored, body))
        ):
            standing[document_id] = Standing(
                texts=tuple(text for text, retired_at in stored if not retired_at),
                title=title,
                preprint=preprint,
                another_printing=not same,
            )
    return standing


def needs_a_write(candidate: ExternalCandidate, standing: Mapping[uuid.UUID, Standing]) -> bool:
    """Whether storing this candidate writes anything. `standing` is `standing_text`'s answer."""
    stored = standing.get(document_identity(candidate.canonical_id))
    return stored is None or stored.changed_by(candidate)


def mistaken(candidate: ExternalCandidate, standing: Mapping[uuid.UUID, Standing]) -> bool:
    """Whether `candidate` was lent the DOI of a stored paper that has another title.

    The stored text is what would be given (`ExternalCandidate.lent`), on the score that the text
    found has earned, and nothing shows that it answers the question."""
    stored = standing.get(document_identity(candidate.canonical_id))
    return (
        candidate.lent and stored is not None and letters(candidate.title) != letters(stored.title)
    )


def _digest(body: str) -> str:
    """§10.10's content hash of a body — the same digest `boundary.ExtractedDocument.content_hash`
    takes of the text a rung retrieved.

    Stored on `CorpusDocument.content_sha256`, which is what makes an external document as
    incremental as the book library already is: "is this document current" answered from the
    row, without re-chunking the body to find out."""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _changes(
    document: CorpusDocument, candidate: ExternalCandidate, *, digest: str | None, preprint: bool
) -> bool:
    """Whether meeting this stored document again writes anything to it.

    These are the three things `materialise`'s reuse branch can change: the preprint label, the
    body (a digest that differs, or none recorded yet) and the title. A fourth there needs a fourth
    here. Missing one would corrupt nothing, because the write still happens, but it would happen
    without `corpus.lock_lexeme_statistics` held first, and that order is what the lock is for.
    Naming a document that has no `source_name` needs none: it is the transaction's last write.
    """
    return document.content_sha256 != digest or _described_otherwise(
        document, candidate, preprint=preprint
    )


def _described_otherwise(
    stored: CorpusDocument | Standing, candidate: ExternalCandidate, *, preprint: bool
) -> bool:
    title = candidate.title.strip()
    return stored.preprint != preprint or bool(title and stored.title != title)


def _label(candidate: ExternalCandidate, *, stored: bool) -> bool:
    """Whether this work is a preprint, for a document whose label is `stored`.

    Venue first, record only where the venue is silent (§22.4). `is_preprint` is decisive wherever
    it fires; the registrant's own type is what reaches the preprints a general repository holds.
    An unconsulted registrant is `None`, and silence must not decide the label either way, so the
    stored one stands.
    """
    stated = is_preprint(candidate.work) or candidate.registrant_preprint
    return stated if stated is not None else stored


async def materialise(
    session: AsyncSession,
    candidate: ExternalCandidate,
    *,
    disclosure: str,
    english_configuration: str,
    arabic_configuration: str,
    now: datetime,
) -> tuple[Passage, ...]:
    """Write one candidate into the corpus and return its citable passages.

    **Idempotent by derived identity.** A document that already exists is reused rather than
    rewritten, and its stored chunks are returned — so a paper met by three students in one
    afternoon is written once and cited three times against the same rows. Only a genuinely
    changed body rewrites, which is the `changed`-versus-`same` distinction §10.10 already
    draws for the cache, applied to the corpus the cache feeds. Another index's printing of a
    paper's abstract is not a change (`_printed_before`), and nothing of one whose identity was lent
    is (`ExternalCandidate.lent`).

    **One new document to a transaction** (`materialise_alone`). A new one takes the statistics
    lock last, so a transaction that already holds it must not go on to insert another: that key
    may be held by a writer that is waiting for the lock.

    Returns an empty tuple for a candidate with nothing quotable. That is `empty` from the
    rung's side, not an error: a record whose abstract is missing is a real record with
    nothing to ground on, and §10.11 keeps that distinct from a source that failed.
    """
    body = candidate.text.strip()
    if not body:
        return ()

    document_id = document_identity(candidate.canonical_id)
    digest: str | None = _digest(body)
    document = await session.get(CorpusDocument, document_id)
    preprint = _label(candidate, stored=document is not None and document.preprint)
    chunks: Sequence[CorpusChunk]

    if (
        document is not None
        and candidate.kind is DocumentKind.PAPER
        and document.content_sha256 is not None
        and document.content_sha256 != digest
        and _printed_before((await _every_chunk(session, [document_id]))[document_id], body)
    ):
        # The text that is stored stands, and so does the title it came with.
        digest = document.content_sha256
        candidate = replace(candidate, title=document.title)

    if document is not None and candidate.lent:
        digest, preprint = document.content_sha256, document.preprint
        candidate = replace(candidate, title=document.title)

    if document is not None and _changes(document, candidate, digest=digest, preprint=preprint):
        # Before the first write to rows that another writer may want too, so the turn holds none
        # of them while it waits (`corpus.lock_lexeme_statistics`). A stored, unchanged result
        # writes nothing and waits for no one.
        await corpus.lock_lexeme_statistics(session)

    if document is None:
        document = await corpus.add_document(
            session,
            kind=candidate.kind,
            title=candidate.title.strip() or candidate.url or candidate.canonical_id,
            language=candidate.language,
            # See this module's docstring. An open-access record or a page fetched under
            # §32.61's posture has its clearance question answered at retrieval; a textbook's
            # is answered elsewhere and this column stays null until it is.
            licence_cleared_at=now,
            preprint=preprint,
            content_sha256=digest,
            source_name=candidate.work,
            document_id=document_id,
        )
        # The lock is taken in here, once the chunks are written and lexed: only the counting and
        # the commit are done while every other writer waits. Nobody who holds it can want this
        # document's key, because a holder has done its inserting.
        chunks = await corpus.add_chunks(
            session,
            document,
            chunk_text(body),
            english_configuration=english_configuration,
            arabic_configuration=arabic_configuration,
        )
    else:
        if document.preprint != preprint:
            # A document written before the column existed, or before `is_preprint` named its
            # server: meeting it again is what brings its description up to date.
            document.preprint = preprint
            await session.flush()
        chunks = await _existing_chunks(session, document_id)
        if candidate.lent:
            unchanged = True
        elif document.content_sha256 is None:
            # A row written before anything recorded a digest. Its body is not recoverable
            # from its chunks — they are overlapping retrieval windows (§10.12), so joining
            # them back duplicated every overlap and matched the body on no re-encounter at
            # all — so derive the chunks `body` would cut to and compare those instead. That
            # is the only faithful answer available here, and it is paid once: the digest is
            # recorded below, so the next meeting compares two hashes.
            unchanged = tuple(piece.text for piece in chunks) == chunk_text(body)
        else:
            unchanged = document.content_sha256 == digest
        if not unchanged:
            # The source changed. The old chunks are superseded rather than deleted
            # (`knowledge/lifecycle.py`): they stop being retrievable, so nothing can ground
            # on text the document no longer contains, and they stay resolvable, so a
            # citation a released answer already carries still resolves and still verifies.
            #
            # This is the request path, and deleting here was §3.6's defect: a source whose
            # body had changed since a student cited it raised a foreign-key violation on
            # `message_citations.chunk_id`, `materialise_each` logged "an external result
            # could not be materialised", and that source was lost for that student on
            # every subsequent turn, because the body would still differ next time.
            await lifecycle.supersede(session, document_id, now=now)
            chunks = await corpus.add_chunks(
                session,
                document,
                chunk_text(body),
                english_configuration=english_configuration,
                arabic_configuration=arabic_configuration,
            )
        document.content_sha256 = digest
        if candidate.title.strip() and document.title != candidate.title.strip():
            document.title = candidate.title.strip()
        if document.source_name is None:
            # Stored before the column, and not named by 0118. Once, and last (`_changes`).
            document.source_name = candidate.work
        await session.flush()

    return tuple(
        Passage(
            chunk_id=chunk.id,
            document_id=document.id,
            document_title=document.title,
            text=chunk.text,
            # The candidate's own disclosure wins where it set one; see
            # `ExternalCandidate.disclosure`. Every candidate before §33.1 item 6 leaves it
            # `None`, so this is the batch default for all of them, unchanged. A preprint is
            # then described as one, from the document's own fact (`CorpusDocument.preprint`)
            # so that it reads the same here as when the Library serves it back.
            disclosure=(
                preprint_disclosure(candidate.disclosure or disclosure)
                if document.preprint
                else candidate.disclosure or disclosure
            ),
            score=candidate.score,
            page=None,
            bbox=None,
            token_count=chunk.token_count,
        )
        for chunk in chunks
    )


def raise_if_cancelled(error: Exception) -> None:
    """Raise the cancellation that `error` arrived in the place of, if there was one.

    A turn can be cancelled twice, by the time for its papers and then by the rung's own, the
    second while the driver is still giving up the connection the first interrupted. The error
    from closing it is what the caller sees then. Taken for a bad record, it would leave the turn
    running past its time.
    """
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError from error


async def materialise_alone(
    database: Database,
    candidate: ExternalCandidate,
    *,
    disclosure: str,
    english_configuration: str,
    arabic_configuration: str,
    now: datetime,
) -> tuple[Passage, ...]:
    """`materialise` in a transaction of its own, committed when this returns.

    One to a transaction, so what is written when a rung's time runs out is kept, the corpus's
    statistics lock is given back between documents, and no writer inserts a document while it
    holds that lock (`corpus.lock_lexeme_statistics`).

    **Tried once more if another turn wrote the document first.** Two turns that meet one new
    document at the same moment both find none. The second waits on the first's key until it
    commits, its insert then fails, and a second attempt finds that document and reuses it. A
    second conflict is not this race, and is a failure like any other.

    **A stored result that needs no write is only read**, in an ordinary session, or given the name
    it lacks (`CorpusDocument.source_name`): it takes no corpus lock, so it does not wait for a
    place among the writers that do (`Database.queued`).
    """

    async def write(session: AsyncSession) -> tuple[Passage, ...]:
        return await materialise(
            session,
            candidate,
            disclosure=disclosure,
            english_configuration=english_configuration,
            arabic_configuration=arabic_configuration,
            now=now,
        )

    async def attempt() -> tuple[Passage, ...]:
        async with database.session() as session:
            if not needs_a_write(candidate, await standing_text(session, [candidate])):
                return await write(session)
        async with database.queued() as session:
            return await write(session)

    try:
        return await attempt()
    except IntegrityError as error:
        raise_if_cancelled(error)
        return await attempt()


async def materialise_each(
    database: Database,
    candidates: Sequence[ExternalCandidate],
    *,
    until: float | None,
    disclosure: str,
    english_configuration: str,
    arabic_configuration: str,
    now: datetime,
) -> list[Passage]:
    """A rung's results, written one after another in the order given (`materialise_alone`), and
    the passages of those that were stored by `until`, a `time.monotonic()` instant.

    **A failed write costs its own result and no other**, and running out of time costs those not
    yet written. §10.1.1 makes an unavailable source a skipped rung rather than a failed process,
    and the same reasoning holds one level down: four usable results out of five is four usable
    results.

    **With nothing stored, what went wrong is raised.** Found and not kept is a source that
    failed, not one that holds nothing (§10.11).
    """
    written: list[Passage] = []
    failure: Exception | None = None
    try:
        async with asyncio.timeout(None if until is None else until - time.monotonic()):
            for candidate in candidates:
                try:
                    stored = await materialise_alone(
                        database,
                        candidate,
                        disclosure=disclosure,
                        english_configuration=english_configuration,
                        arabic_configuration=arabic_configuration,
                        now=now,
                    )
                except Exception as error:
                    raise_if_cancelled(error)
                    failure = error
                    logger.warning(
                        "An external result could not be materialised; the rung continues",
                        exc_info=True,
                        extra={"external_source": candidate.canonical_id.split(":", 1)[0]},
                    )
                else:
                    written += stored
    except TimeoutError as error:
        failure = error
        logger.warning(
            "The time ran out before every external result was written; those that were are kept",
            extra={"results": len(candidates), "passages": len(written)},
        )
    if failure is not None and not written:
        raise failure
    return written


__all__ = [
    "ExternalCandidate",
    "Standing",
    "materialise",
    "materialise_alone",
    "materialise_each",
    "mistaken",
    "needs_a_write",
    "standing_text",
]
