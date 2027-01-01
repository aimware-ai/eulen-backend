"""The two tables Phase 8 adds to §4.2's `knowledge` domain, and the identity rule that
keeps externally-sourced corpus rows shared rather than duplicated (§4.2, §10.7, §10.10,
§32.40).

**`source_records` is what makes §32.40's retraction exclusion a standing fact rather than
a lookup.** §10.7 excludes retracted sources from grounding *entirely* — not down-ranked,
because down-ranking still permits a retracted paper to ground a claim, which is precisely
the failure the signal exists to prevent. A status read once at first encounter would keep
citing a paper withdrawn afterwards, so the row is refreshed on a schedule
(`eulen/knowledge/external/jobs.py`) and the exclusion reads the row rather than the wire.

**`web_cache` is content-scoped and never user-scoped** (§10.10). Nothing user-identifying
is stored in it, which is what makes sharing an extracted page across students leak
nothing — and it is why the table carries no `user_id` despite §4.2's convention of putting
one on every user-scoped table. It is not a user-scoped table; it is a cache of public
pages.

**Externally-sourced corpus documents are identified deterministically, and that is the
whole of how the cache stays a cache** (§10.10, §10.12). A retrieved passage must be a real
`corpus_chunks` row before it can be cited — `message_citations.chunk_id` is a foreign key,
and §10.12 verifies a quotation against the stored chunk rather than against what was put
in front of the model. If each fetch minted a fresh document, two students asking the same
question would produce two copies of one paper, and the "shared cache, not
fetch-per-user-per-query" decision would hold for the extracted text and be false for
everything downstream of it. So `document_identity` derives the document's UUID from the
source's own canonical identifier — a DOI, an OpenAlex work id, a URL hash — and
re-encountering a source lands on the row it already has.

**`licence_cleared_at` on an externally-sourced document is set at write time, and that is
not a weakening of §29.2's gate.** §10.3.1's standing principle governs *textbooks*: Eulen
will not use scanned course material commercially until clearance is recorded, and the
retrieval query filters on the column unconditionally for every kind. What differs is where
the clearance question is answered. For a textbook it is answered by an external legal
process this backend cannot see, so the column stays null until that process reports in.
For an open-access abstract or a fetched page it is answered at the moment of retrieval —
by the source's own terms and by §32.61's recorded fetch posture, whose own boundary
paragraph states that it "has no bearing on §10.3.1's textbook-clearance gate, which is a
separate corpus under a separate, unchanged principle." The exclusions that *do* bind
external content — JSTOR outright, retraction entirely — are enforced before the write
rather than by this column.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Final

from sqlalchemy import Boolean, Index, Integer, Text
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from eulen.data.base import Base

DOCUMENT_NAMESPACE: Final = uuid.UUID("6f4d1f2c-9c1e-5c3a-9b7e-7a1d0c5e8f42")
"""The UUIDv5 namespace every externally-sourced `corpus_documents.id` is derived in.

A fixed constant rather than a generated one, because the identity has to be stable across
processes, deployments and restarts — a namespace regenerated at boot would mint a second
copy of every paper on every deploy, which is the duplication `document_identity` exists to
prevent. It is not a secret and carries no entropy requirement: its job is to keep Eulen's
derived ids from colliding with anybody else's, which any fixed UUID does.
"""


def document_identity(canonical_id: str) -> uuid.UUID:
    """The `corpus_documents.id` a source with this canonical identifier must have.

    **Deterministic, so re-encountering a source updates rather than duplicates.** The
    caller passes a scheme-prefixed identifier — `doi:10.1234/abc`, `openalex:W123`,
    `url:<sha256>` — and the prefix is part of what is hashed, so the same string under two
    schemes is two documents: `openalex:123` and `pmid:123` are two vendors' numberings, and
    merging them on a bare string match would be a guess.

    Case-folded and stripped, because a DOI is case-insensitive by specification and the
    same paper reached through two providers routinely arrives in two casings. Anything
    beyond that is left alone: normalising further would be this function deciding what two
    identifiers mean, which is the provider's job and not a hash's.
    """
    return uuid.uuid5(DOCUMENT_NAMESPACE, canonical_id.strip().casefold())


class SourceRecord(Base):
    """§4.2's `source_records`: academic-source metadata and credibility signals (§10.7).

    **Every column here is a signal Eulen can actually get for free.** §10.7 is explicit
    that credibility is a heuristic proxy *deliberately* — no free, API-accessible
    predatory-journal blocklist exists, Beall's List is defunct and Cabells has no confirmed
    API — so what is built instead is DOAJ membership as a positive legitimacy signal,
    Crossref/Retraction Watch for exclusion, and citation-count and recency re-ranking.
    Those are these columns, and `title`, which is no signal: it tells whether a student's own PDF
    is the retracted work it names (§32.167).
    """

    __tablename__ = "source_records"
    __table_args__ = (
        # The lookup on every academic result: "have we seen this DOI, and is it
        # retracted?" Unique because a DOI names one work — a second row for one DOI would
        # make the retraction answer depend on which row a query happened to read.
        Index("uq_source_records_doi", "doi", unique=True),
        # `external_ids` is queried by containment (`@> {"pmid": "123"}`), because a provider
        # may name by its PMID alone a work another stored under its DOI, so the index is GIN
        # over the document rather than B-tree over one key. Written at once, because a pending
        # list would be read through by every turn's search (0117).
        Index(
            "ix_source_records_external_ids",
            "external_ids",
            postgresql_using="gin",
            postgresql_with={"fastupdate": "off"},
        ),
        # §32.40's scheduled sweep reads the oldest-refreshed rows first, so the schedule
        # bounds staleness rather than re-reading whatever it happens to select.
        Index("ix_source_records_fetched_at", "fetched_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    doi: Mapped[str | None] = mapped_column(Text, default=None)
    """The work's DOI, lower-cased, or null where it has none.

    Nullable because plenty of legitimate scholarship has no DOI — a thesis in a repository, a
    DOAJ article from a journal that does not register — and a schema requiring one would
    exclude exactly the open-access material §10.7's stack is built on.
    Lower-cased because a DOI is case-insensitive by specification and the same paper
    arrives in two casings from two providers.
    """

    external_ids: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=sql_text("'{}'::jsonb"), nullable=False
    )
    """Every other identifier this work is known by — `openalex`, `pmid`, `pmcid`, `arxiv`,
    `doaj`.

    **Each scheme's latest value, and every name the work ever had under a key of its own**:
    `{"pmid": "32", "pmid:31": true, "pmid:32": true}`. A name is kept because a retraction flag
    covers it (`credibility`), and as a key because Postgres's `||` then adds it to whatever
    another writer has just stored. A row written before names were kept so holds the values alone.

    A document rather than a column each, because the set of providers is configuration
    (§10.1.1's hierarchy is registered, not compiled) and adding one must not be a
    migration. What is queried is containment, which the GIN index above serves.
    """

    in_doaj: Mapped[bool | None] = mapped_column(Boolean, default=None)
    """Whether the publishing journal is in the Directory of Open Access Journals — §10.7's
    positive legitimacy signal.

    **Three-valued, and the third value is the point** (§32.44's honesty, applied to a
    credibility signal). `True` is a checked positive, `False` a checked negative, and
    `None` is *not checked* — which is not the same as "not in DOAJ". Collapsing the last
    two would let an unreachable DOAJ turn every source in a result set into an apparent
    non-member and quietly reorder a student's evidence.
    """

    retracted: Mapped[bool] = mapped_column(
        Boolean, server_default=sql_text("false"), nullable=False
    )
    """Whether this work has been retracted (§10.7, §32.40).

    **Not null, unlike `in_doaj`, and the asymmetry is deliberate.** A three-valued
    retraction flag would make "unknown" a state the exclusion has to interpret, and the
    only safe interpretation of an unknown retraction status is "not excluded" — which is
    what `False` already means. The honest reading of this column is therefore *"nothing
    Eulen has seen says this is retracted"*, and `fetched_at` is how recently that was true.
    """

    title: Mapped[str | None] = mapped_column(Text, default=None)
    """A retracted work's title, as Crossref records it, `RETRACTED: ` included (§32.167).

    **Of retracted works alone**, and learnt by the sweep for each of them whether or not anybody
    has it (`jobs._learn_titles`). Empty where Crossref's record has none, `credibility.NO_RECORD`
    where it gave no record, and null where it has not been asked."""

    citation_count: Mapped[int | None] = mapped_column(Integer, default=None)
    """Citations as the provider reported them — §10.7's citation-count re-ranking input.

    Null where no provider supplied one. Never defaulted to zero: an uncited paper and a
    paper nobody counted rank differently, and a zero would make the second look like the
    first.
    """

    year: Mapped[int | None] = mapped_column(Integer, default=None)
    """Publication year — §10.7's recency re-ranking input."""

    fetched_at: Mapped[datetime] = mapped_column(nullable=False)
    """When these signals were last read from their providers.

    **What makes the retraction sweep bounded rather than best-effort.** §32.40 refreshes
    status on a schedule precisely because a source can become retracted after Eulen first
    cited it; this column is what the schedule orders by, so the oldest belief is always the
    next one re-checked.
    """


class WebCacheEntry(Base):
    """§4.2's `web_cache`: the shared scraped-content cache (§10.10).

    **Shared across users by decision, and safe to share by construction.** §4.10.2 decides
    that Firecrawl-sourced content is cached and reused across users rather than fetched per
    user per query; §10.10 adds that the cache is content-scoped and never user-scoped. The
    second is what makes the first safe — nothing user-identifying is stored here, so
    cross-user sharing leaks nothing, and there is no query in this backend that could scope
    an entry to whoever fetched it.
    """

    __tablename__ = "web_cache"
    __table_args__ = (
        # Eviction and the freshness sweep both read by expiry; every other read is by
        # primary key.
        Index("ix_web_cache_expires_at", "expires_at"),
    )

    url_hash: Mapped[str] = mapped_column(Text, primary_key=True)
    """SHA-256 of the normalised URL that was asked for, hex — §10.10's key.

    The hash rather than the URL itself, exactly as §4.2 specifies. A URL has no bounded
    length and is a poor B-tree key at corpus scale; a 64-character digest is fixed width
    and compares in one pass. The URL is kept beside it because an operator debugging a bad
    extraction needs to know *which page*, and a digest answers nothing.
    """

    url: Mapped[str] = mapped_column(Text, nullable=False)
    """The normalised URL the page was read at: where the one asked for leads."""

    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    """SHA-256 of `extracted_text`.

    What makes "the page changed" answerable without a differ: a re-extraction whose digest
    matches did not change the material, so nothing downstream — chunks, embeddings,
    citations — needs rewriting. §10.10 uses Firecrawl's own `changeTracking` for the
    upstream signal; this is the local confirmation of it, and it is what catches a
    `changed` that changed only an advertisement.
    """

    extracted_text: Mapped[str] = mapped_column(Text, nullable=False)
    """The page after §21.4's full pipeline — sanitised and boilerplate-stripped.

    **Post-pipeline, never raw HTML**, and that is a security property rather than a storage
    optimisation. §21.4 requires every byte of externally fetched content to pass one
    function before becoming model-consumable text; caching the raw page would create a
    second route to the model that skips the choke point, which is precisely what §32.60
    exists to make impossible.
    """

    fetched_at: Mapped[datetime] = mapped_column(nullable=False)
    """When the origin was last actually reached."""

    firecrawl_change_status: Mapped[str | None] = mapped_column(Text, default=None)
    """Firecrawl's own `changeTracking` verdict — `new`, `same`, `changed` or `removed`
    (§10.10).

    Text rather than an enum, and null where the fetch did not come from Firecrawl. Rungs 1
    and 3 of §32.43's ladder have no change-tracking signal to report, and a native enum
    with a synthetic "unknown" member would invent a verdict nobody made.

    `removed` is the value this column exists for: §10.10 marks such an entry **unusable for
    grounding and surfaces that honestly rather than serving it stale**, which is §10.11's
    `error`-is-never-`empty` discipline applied to a page that has gone away. **For
    `cache.GONE_TTL`, not for ever**: the origin's `404` is a fact about a moment, and the row
    is an ordinary miss once that moment has passed. Every write sets this column, so a page
    that returns by a rung with no verdict clears the old one.
    """

    expires_at: Mapped[datetime] = mapped_column(nullable=False)
    """When this entry stops being served without revalidation.

    A `same` verdict refreshes it without re-extracting (§10.10), which is the whole saving:
    the expensive part of a fetch is the fetch and the extraction, and a page that has not
    changed needs neither.
    """


__all__ = [
    "DOCUMENT_NAMESPACE",
    "SourceRecord",
    "WebCacheEntry",
    "document_identity",
]
