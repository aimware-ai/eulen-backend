"""The shared tail of §10.5's pipeline for every rung whose evidence is an externally
sourced, DOI-identifiable bibliographic record (§10.7, §10.9, §32.40).

**Extracted from `AcademicSource._rank`, not reimplemented.** Rung 3 (the academic stack)
and rung 4 (Firecrawl's paper index, since §33.1 item 6's redesign) both produce
`ExternalCandidate`s that carry a scheme-prefixed identity and, where a provider said
something about the work, `CredibilitySignals`. From that point on — exclude what Crossref has
marked retracted, refine by §10.7's credibility signals, rerank, cut to what was asked for,
resolve the declared language against the actual text, write the corpus — the two rungs need to do
*the same thing*, for the same reason in each case: a retracted DOI must not ground an answer
regardless of which vendor happened to surface it, and a candidate whose text is labelled with the
wrong language must not either. Two independent implementations of that recipe are two places it
can silently drift apart, which is exactly
the duplicate-evidence-path failure §10.1.1's registry model exists to avoid one layer up.
A rung that generates a different *kind* of evidence — the book library's ANN search, the
web-search ladder's fetched pages — has no reason to call this; it is specific to the
provider-candidate shape `ExternalCandidate` describes, not a general ranking stage.

**The order of the stages is the order of the guarantees, and the write comes last:**

1. **Exclude retracted sources** (§32.40) — before ranking, because exclusion is not a
   penalty and a retracted paper must not be able to rank at all. What the store knows and what
   every provider just reported are joined first (`credibility.known`), so the exclusion and the
   credibility below read one record of it, and neither waits for that record to be written.
2. **Refine by credibility** (§10.7) — DOAJ membership, citation count and recency order the
   passages whose relevance scores are identical; they never reorder one the spine separates.
3. **Rerank** with the cross-encoder, then cut to what was asked for. A paper whose stored text
   will stand (`materialise.standing_text`) is ranked by that text and not by the printing just
   found, because the stored chunk is what a passage is cited as.
4. **Resolve language** (§10.7.1), of the papers that are left: the label is corrected from the
   paper's own text. It selects the text-search configuration a new paper is chunked under and
   nothing before the write reads it, so no paper is dropped or moved for its language. Every
   paper found used to be read for it, first of all; that is a letter-by-letter reading on the
   event loop, which held up every other turn of the process as well as this one.
5. **Materialise what is left** into `corpus_chunks`, so a passage can be cited and §10.12 can
   verify against the stored text — and so a preprint under a general repository is described as
   the preprint it is (§22.4).

**Only the papers an answer will carry are written (2026-12-30).** Every paper found used to be
written before the rerank, which reads nothing of the corpus but the text it was just handed. A
new paper takes about seventeen statements, so the fifty a search returns took longer than the
second or so the paper rung has left once it has read its papers; the rung's deadline then
cancelled the whole stage, and a question whose papers had been found was answered from none.

**Each paper is written in a transaction of its own**, the ones that need no write first and then
the best first, and those stored when the time runs out are what the answer gets. Every writer of
the shared corpus waits for one lock (`corpus.lock_lexeme_statistics`), so turns that meet new
papers at the same moment write one after another. In one transaction for all of them, a turn that
got the lock late lost the papers it had written with the one it had not, and a paper stored as it
was found, which takes no lock, waited behind a new one that did. A write that fails costs its own
paper alone. With none stored this raises, because papers that were found and could not be kept
are a failure and not an empty result.

**The registrants are asked beside the ranking, never before it.** What a work is decides how a
passage is described and nothing about its order, so the lookup shares the ranking's time, ends at
`REGISTRANT_SHARE` of it and `LABELS_END_SECONDS` before the deadline, whichever is sooner, is not
made at all with less left than that, and costs the works their label, never the works. It runs
outside the transactions, because it is network I/O and must not sit inside one holding row locks,
and most candidates never make it to the network at all: the venue rung decides them offline, and
a candidate Crossref's own search produced already carries the answer it would be asked for.

**The catalogue is written beside the ranking too** (`_catalogue`). Nothing in this turn reads it,
and another writer can hold one of its rows for longer than the turn has, so the turn waits for it
only briefly. A retraction reported just now is the one part a later turn could need and might not
be told again, so it is written first and by itself, with whatever links it to the paper's other
names, and goes on being tried after the turn has its papers. **Until it is written it is kept in
memory** (`_unfiled`) and read with the stored records, because the next turn, or the second
attempt of this one, may find the paper by another name within the second. A rung asked beside this
one may have given it already, which is what `PapersMet` is for. Another process does not see it
until it is written: there the paper is excluded only if a provider reports the retraction again.
One that could not be written is kept until a later turn that meets a retracted paper writes it,
after its own and apart from them, this process ends, or `UNFILED_REPORTS` newer ones push it out.
One whose values the database refuses is let go, because it would be refused every time. The rest
is optional: a work that is not catalogued carries no boost, and is catalogued by the next turn
that meets it.

**Bounded by the caller, and it knows by when.** `AcademicSource.search` wraps its call to
this stage in its own `asyncio.wait_for` against the rung's remaining budget, and
`PaperPassageSource.search` does the same. Timeout policy — what "out of time" means for a
rung, and what state that produces — belongs to the rung. What `deadline` changes here is what
is given up first: the label, then the rerank, which ends `WRITE_SECONDS` before it, then the papers
not yet written, so that running short costs the papers their best order before it costs any paper.

**Disclosure travels on the candidate when the candidate has one, and on the call
otherwise.** `materialise_each` takes one `disclosure` string as its default, which is all
every existing caller has ever needed — a whole rung's output described one way. Rung 4 is
the first caller whose own candidates are not uniform: an abstract found by `search_papers`
and a passage found by `read_paper` are different kinds of evidence about the same paper,
and telling them apart in front of the model is exactly §10.8's generalised rule — *never
imply full-text access that was not actually retrieved.* `ExternalCandidate.disclosure`
being an optional per-item override, resolved inside `materialise`, is what lets one
candidate list carry both without a second call to this function and without every other
caller changing.

**A preprint is described as one, from the document** (`preprints`). A rung's batch disclosure
cannot say it — the academic rung's covers peer-reviewed and preprint literature alike — so
`materialise` records on the document that it is a preprint server's deposit and describes its
passages accordingly, on top of whatever the rung had set. That is the same fact the Library
reads when it serves the document back. Which works those are is decided by the two rungs of
`external.preprints`, and the second of them — what the registrant says — is the `preprints`
collaborator, consulted here rather than in each rung so both get the same answer for the same
work. A caller without one gets the venue rung alone, and a preprint under a general repository
keeps the label its document has.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.data.engine import Database
from eulen.knowledge.external.boundary import chunk_text
from eulen.knowledge.external.credibility import (
    PUBLIC_SCHEMES,
    CredibilitySignals,
    CredibilityStore,
    PapersMet,
    adjustment,
    by_paper,
    excluded,
    known,
)
from eulen.knowledge.external.fusion import merge
from eulen.knowledge.external.language import LanguageResolver
from eulen.knowledge.external.materialise import (
    ExternalCandidate,
    Standing,
    materialise_each,
    needs_a_write,
    standing_text,
)
from eulen.knowledge.external.models import SourceRecord, document_identity
from eulen.knowledge.external.preprint_resolution import PreprintResolver
from eulen.knowledge.models import CorpusDocument
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import Charge, Reranker
from eulen.knowledge.scope import saved_documents

logger = logging.getLogger(__name__)

REGISTRANT_SHARE: Final = 0.5
"""The most of the rung's remaining time that asking the registrants may take. They are asked
beside the ranking, so this is waited out only where the ranking is done sooner; a label waited
for past it would spend what the write needs."""

WRITE_SECONDS: Final = 0.5
"""What the rung's deadline keeps from the rerank for writing the papers an answer will carry.

A rerank that is given up leaves the order the papers already had; an unwritten paper leaves
nothing, because it cannot be cited. Eight papers nobody has met before take about 0.2 s to write
on an idle developer's machine, and stored ones a quarter of that."""

HANDOVER_SECONDS: Final = 0.1
"""What the write leaves of the rung's time for closing its session and returning what it has. The
rung discards everything at its deadline, the papers already written included."""

LABELS_END_SECONDS: Final = 2 * WRITE_SECONDS
"""How long before the rung's deadline the registrants stop being waited for. Twice what the write
is thought to need, because a write slower than that must not lose its papers to a label."""

CATALOGUE_SECONDS: Final = 0.5
"""How long the catalogue may take, and the most a turn waits for it. A page of works is two or
three statements, so more than this is another writer holding one of the rows."""

FLAG_SECONDS: Final = 30.0
"""How long a retraction reported just now may wait for its row, after the turn if need be, and
then how long those held from earlier turns may."""

UNFILED_REPORTS: Final = 256
"""The most reports kept in memory because a flag on their works is not written yet. A turn has a
few; more than this is a database that has taken no writes for a long time."""

REFUSED: Final = frozenset({"22", "23", "54"})
"""The classes of SQLSTATE that are about the values given: data, constraints, and size limits."""

UNREAD_LOGGED: Final = 20
"""How many of the identifiers that name too many works one warning carries."""

_unfiled: Final[list[CredibilitySignals]] = []
"""The reports of this process that a flag covers, as they were given, until they are written
(`_catalogue`). The oldest first."""

_cataloguing: Final[set[asyncio.Task[None]]] = set()
"""The catalogue writes under way. The event loop keeps no reference of its own."""


async def rank(
    *,
    database: Database,
    store: CredibilityStore,
    reranker: Reranker,
    resolver: LanguageResolver,
    candidates: Sequence[ExternalCandidate],
    query: str,
    wanted: int,
    met: PapersMet,
    saved_by: object | None = None,
    disclosure: str,
    english_configuration: str,
    arabic_configuration: str,
    retractions: Sequence[CredibilitySignals] = (),
    rerank_ceiling: int = 0,
    charge: Charge | None = None,
    preprints: PreprintResolver | None = None,
    deadline: float | None = None,
) -> tuple[Passage, ...]:
    """§10.5's stages 3 through 7, over one rung's candidates.

    `deadline` is the `time.monotonic()` instant the rung stops waiting at.

    `met` is told what this rung learnt of its papers and which of them it may give
    (`retrieval.descend` reads it once every rung has answered).

    `saved_by` is the student whose own Library may hold a paper found here. One they saved is kept
    once it is retracted, and the descent says that it was (§32.166).

    `retractions` are works a provider says are retracted and gives no text of. They are learnt and
    catalogued as a candidate's own signals are, and are ranked nowhere.

    `rerank_ceiling` bounds how many candidates the cross-encoder sees, taking the
    highest-scoring prefix of the ordered list. Zero means unbounded, which is right for a rung
    whose candidate set is small by construction and wrong for one that fans out to six
    providers at fifty candidates each.

    `preprints` asks the registrants what the works are (§22.4), and is optional so a caller
    that has no resolver still ranks — with the venue rung alone, which is the behaviour every
    caller had before this existed. Both rungs pass one, because a work's review status is a
    fact about the work and not about which rung happened to find it.
    """
    now = datetime.now(UTC)

    if not candidates and not retractions:
        return ()

    write_by = stop_asking = None
    if deadline is not None:
        began = time.monotonic()
        write_by = deadline - WRITE_SECONDS
        stop_asking = min(
            began + (deadline - began) * REGISTRANT_SHARE, deadline - LABELS_END_SECONDS
        )
        if stop_asking <= began:
            preprints = None
    # §22.4's record rung. Most candidates never reach the network at all — the venue rung
    # decides them offline, and a candidate Crossref's own search produced already carries
    # `registrant_preprint` — so what is left is the residue of works under mixed registrant
    # prefixes, which is exactly the gap this closes. Asked as the request path asks
    # (`background` is false): a student is inside the turn, and this takes the token a student
    # is waiting for rather than the one a sweep cannot spend (§32.73).
    asked = (
        asyncio.create_task(
            preprints.resolve(
                [
                    candidate.work
                    for candidate in candidates
                    if candidate.registrant_preprint is None
                ],
                until=stop_asking,
            )
        )
        if preprints is not None
        else None
    )
    try:
        reported = [
            *(candidate.signals for candidate in candidates if candidate.signals is not None),
            *retractions,
        ]
        # Read before the rows are, so that a flag being written meanwhile is in one or the other.
        told = [*_unfiled, *reported]
        async with database.session() as session:
            linked = await store.linked(session, (key for each in told for key in each.keys))
            met.learn(linked, told)
            records = known(linked, told)
            covered = [each for each in reported if _covered(each, records)]
            # What another turn could not write is written after them, and then let go.
            held = [*_unfiled] if covered else []
            _keep(covered)
            # §32.40: exclusion, not down-ranking, and *before* ranking. A retracted paper must
            # not be able to reach a student at all, so it is removed from the candidate set
            # rather than penalised inside it. It is looked for by every identifier the paper
            # carries, because the flag may have been filed by a provider that names it another
            # way.
            names = [_identities(candidate, records) for candidate in candidates]
            # Of every paper, because another source may be told of one after this has answered.
            await learn_saved(
                session,
                {document_identity(name) for each in names for name in each},
                saved_by,
                met=met,
            )
            saved_as: dict[str, str] = {}
            for each_known_as in names:
                for name in each_known_as:
                    if document_identity(name) in met.saved:
                        saved_as.setdefault(each_known_as[0], name)
            admissible = _each_once(
                [
                    candidate
                    for candidate, (filed_as, *_) in zip(candidates, names, strict=True)
                    if filed_as in saved_as or not _retracted(candidate, records)
                ],
                records,
                saved_as,
            )
            for candidate in admissible:
                if candidate.signals is not None:
                    met.give(document_identity(candidate.canonical_id), candidate.signals)
            standing = await standing_text(session, admissible)
        if linked.unread:
            logger.warning(
                "Some identifiers name too many works to follow; the papers they link are left out",
                extra={
                    "identifiers": sorted(linked.unread)[:UNREAD_LOGGED],
                    "identifier_count": len(linked.unread),
                    "papers": len(covered),
                },
            )
        others = [each for each in reported if not _covered(each, records)]
        catalogue = asyncio.create_task(_catalogue(database, store, covered, held, others, now=now))
        _cataloguing.add(catalogue)
        catalogue.add_done_callback(_cataloguing.discard)
        catalogue_by = time.monotonic() + CATALOGUE_SECONDS

        ordered = _ordered(admissible, records, standing, now_year=now.year)
        # Bound what the cross-encoder is asked to score. Six providers at
        # `retrieval_candidate_limit` each is up to three hundred candidates, and a multilingual
        # cross-encoder scoring three hundred pairs inside half of an eight-second descent budget
        # is not a thing that happens — so the stage that costs the most per candidate is given a
        # bounded, *ordered* prefix rather than everything. The order it is given is the rung's
        # relevance order, so the cut discards the candidates least likely to matter.
        shortlist = ordered[: max(1, rerank_ceiling)] if rerank_ceiling else ordered
        reranked = (
            await reranker.rerank(query, shortlist, charge=charge, deadline=write_by)
            if shortlist
            else ()
        )
        answers = await asked if asked is not None and reranked else {}
    finally:
        if asked is not None:
            asked.cancel()

    wanted = max(1, wanted)
    chosen = dict.fromkeys(passage.document_id for passage in reranked[:wanted])
    found = {document_identity(paper.canonical_id): paper for paper in admissible}
    papers = _preprinted(_resolved(resolver, [found[each] for each in chosen]), answers)
    papers.sort(key=lambda paper: needs_a_write(paper, standing))
    written = await materialise_each(
        database,
        papers,
        until=None if deadline is None else deadline - HANDOVER_SECONDS,
        disclosure=disclosure,
        english_configuration=english_configuration,
        arabic_configuration=arabic_configuration,
        now=now,
    )
    # A second attempt of this descent reads what this one catalogued, so it is worth the moment it
    # takes, and no more than that. The write itself goes on (`_catalogue`).
    wait_until = catalogue_by if write_by is None else min(catalogue_by, write_by)
    await asyncio.wait({catalogue}, timeout=max(0.0, wait_until - time.monotonic()))
    return _cited(reranked, written, wanted=wanted)


async def learn_saved(
    session: AsyncSession,
    document_ids: Collection[uuid.UUID],
    saved_by: object | None,
    *,
    met: PapersMet,
) -> None:
    """Tell `met` which of these documents `saved_by` has saved in their own Library (§32.166)."""
    if saved_by is not None and document_ids:
        found = await session.scalars(
            select(CorpusDocument.id).where(
                CorpusDocument.id.in_(document_ids),
                CorpusDocument.id.in_(saved_documents(saved_by)),
            )
        )
        met.saved.update(found)


async def look_up(
    session: AsyncSession,
    store: CredibilityStore,
    papers: Mapping[uuid.UUID, Sequence[CredibilitySignals]],
    *,
    met: PapersMet,
) -> None:
    """Tell `met` what is known of these papers, each by the document it would be given as, and
    each in every way it can be read (`PapersMet.give`).

    For a source that finds papers and says nothing of them itself: a web page can be one.
    """
    told = [*_unfiled]
    named = [*told, *(each for readings in papers.values() for each in readings)]
    linked = await store.linked(session, (key for each in named for key in each.keys))
    met.learn(linked, told)
    for document_id, readings in papers.items():
        met.give(document_id, *readings)


def _covered(signals: CredibilitySignals, records: Mapping[str, SourceRecord]) -> bool:
    """Whether a flag covers this work under any of its names (`credibility`)."""
    return any(excluded(records.get(key)) for key in signals.keys)


def _keep(flagged: Sequence[CredibilitySignals]) -> None:
    """Hold these until they are written (`_unfiled`), except one that says no more than one held.

    Past the bound the oldest paper goes, with everything that names it: half of it would be a
    flag that no longer covers all its names. One without a flag here goes first, because its flag
    is stored and only a further name of it is forgotten."""
    held = [(each.retracted, {*each.keys}) for each in _unfiled]
    for each in flagged:
        names = {*each.keys}
        if not any(flag >= each.retracted and known_by >= names for flag, known_by in held):
            _unfiled.append(each)
            held.append((each.retracted, names))
    excess = len(_unfiled) - UNFILED_REPORTS
    if excess <= 0:
        return
    gone: set[str] = set()
    # The sort keeps the order of age among those with a flag, and among those without.
    for paper in sorted(by_paper(_unfiled), key=lambda paper: any(e.retracted for e in paper)):
        if excess <= 0:
            break
        excess -= len(paper)
        gone.update(each.keys[0] for each in paper)
    _unfiled[:] = [each for each in _unfiled if each.keys[0] not in gone]


async def _catalogue(
    database: Database,
    store: CredibilityStore,
    flagged: Sequence[CredibilitySignals],
    held: Sequence[CredibilitySignals],
    others: Sequence[CredibilitySignals],
    *,
    now: datetime,
) -> None:
    """File what the providers said of these works: those a flag covers, then what an earlier turn
    could not file of such works, then the rest.

    Each part is written by itself, so one that is cut short takes nothing else with it, and a
    failure is logged and raised to nobody: the turn's papers do not depend on it.
    """
    for signals, seconds, session_of in (
        # They may wait long for a row, and never behind the turns' papers.
        (flagged, FLAG_SECONDS, database.queued_first),
        (held, FLAG_SECONDS, database.queued_first),
        (others, CATALOGUE_SECONDS, database.session),
    ):
        try:
            async with asyncio.timeout(seconds):
                await _file(session_of, store, signals, now=now)
        except Exception:
            logger.warning(
                "What the providers said about some works could not be catalogued",
                exc_info=True,
                extra={"works": len(signals), "retracted": signals is not others},
            )


async def _file(
    session_of: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    store: CredibilityStore,
    signals: Sequence[CredibilitySignals],
    *,
    now: datetime,
) -> None:
    """Write these together and let go of them (`_unfiled`); one by one where the database refuses
    what one of them says, so that it keeps none of the others from being stored.

    One that is refused by itself is let go too, because it would be refused every time. A database
    that is away or busy has refused nothing, and the error is the caller's.
    """
    if not signals:
        return
    try:
        async with session_of() as session:
            await store.record(session, signals, now=now)
    except DBAPIError as error:
        if (getattr(error.orig, "sqlstate", None) or "")[:2] not in REFUSED:
            raise
        if len(signals) > 1:
            for each in signals:
                await _file(session_of, store, [each], now=now)
            return
        logger.warning(
            "The database refuses what a provider said about a work; it is not catalogued",
            exc_info=True,
            extra={"identifiers": signals[0].keys, "retracted": signals[0].retracted},
        )
    _unfiled[:] = [each for each in _unfiled if each not in signals]


def _cited(
    ranked: Sequence[Passage], written: Sequence[Passage], *, wanted: int
) -> tuple[Passage, ...]:
    """The first `wanted` of `ranked`, each as the stored chunk that holds its text.

    By its text and never by its place: a chunk cited under a score that another text earned would
    be evidence nobody ranked. Where another turn rewrote the paper in between, no chunk holds the
    text; the passage is left out, and the next ranked one that is stored takes its place.
    """
    held = {(chunk.document_id, chunk.text): chunk for chunk in written}
    cited = [
        replace(chunk, score=passage.score)
        for passage in ranked
        if (chunk := held.get((passage.document_id, passage.text))) is not None
    ]
    return tuple(cited[:wanted])


def _ordered(
    candidates: Sequence[ExternalCandidate],
    records: Mapping[str, SourceRecord],
    standing: Mapping[uuid.UUID, Standing],
    *,
    now_year: int,
) -> list[Passage]:
    """Every quotable piece of `candidates`, the most relevant first, cut as the corpus cuts it.

    Not chunks yet: a `chunk_id` here only tells the pieces of one ranking apart (`_cited`). A
    piece that a paper repeats is one piece, so that it takes one place in the answer.

    **§10.7's credibility signals refine the relevance order; they are not a term in it.**

    The two rungs' scores do not share a calibrated scale — the academic rung's is a
    reciprocal-rank sum of about `1/60` (fusion.py), and the paper rung's is one vendor's own
    relevance number — so there is no scale on which a credibility figure could be *added* to
    them. The previous additive form did exactly that on the strength of a `[0, 1]` premise
    that holds for the internal corpus rungs (`ranking.blend` normalises its arms) and not
    for these, which made a signal about the *source* the dominant term of the order.

    What the signals decide instead is the order within a set of passages the relevance spine
    cannot separate: identical scores. There the comparison is exactly the question the
    signals answer — two equally relevant works, the vetted or better-cited one first — and
    the spine's order survives everywhere it expresses a preference. That is also what keeps
    the student-visible order a function of the retrieved evidence, and therefore measurable:
    an order decided by unrecorded citation counts cannot be replayed from an evaluation's
    evidence at all.

    The sort is stable, so candidates that tie on *both* keep the order their rung produced:
    the fused order's identifier tie-break for rung 3, and the vendor's own ranking (and
    passage order) for rung 4's.
    """
    ranked = sorted(
        candidates,
        key=lambda candidate: (
            -_relevance(candidate.score),
            -adjustment(records.get(candidate.work), now_year=now_year),
        ),
    )
    pieces: list[Passage] = []
    for candidate in ranked:
        document_id = document_identity(candidate.canonical_id)
        stored = standing.get(document_id)
        texts = stored.texts if stored is not None else chunk_text(candidate.text.strip())
        pieces.extend(
            Passage(
                chunk_id=uuid.uuid4(),
                document_id=document_id,
                document_title=candidate.title,
                text=text,
                disclosure=candidate.disclosure or "",
                score=candidate.score,
            )
            for text in dict.fromkeys(texts)
        )
    return pieces


def _resolved(
    resolver: LanguageResolver, candidates: Sequence[ExternalCandidate]
) -> list[ExternalCandidate]:
    """`candidates`, each labelled with the language its own text is written in.

    **The count of corrections is logged per turn, out of the papers the answer will carry**
    (`papers`), because a label that is wrong more often than it used to be is the first sign a
    provider has changed what it publishes. A wrong label on a paper that was found and not chosen
    is not counted, and costs nothing: it was never used.
    """
    resolved: list[ExternalCandidate] = []
    corrected: Counter[str] = Counter()
    for candidate in candidates:
        resolution = resolver.resolve(
            candidate.language, title=candidate.title, abstract=candidate.text
        )
        if resolution.relabelled:
            corrected[f"{resolution.declared}->{resolution.language}"] += 1
            candidate = replace(candidate, language=resolution.language)
        resolved.append(candidate)
    if corrected:
        logger.info(
            "Candidate languages resolved from their own text",
            extra={
                "papers": len(resolved),
                "language_corrections": dict(sorted(corrected.items())),
            },
        )
    return resolved


def _preprinted(
    candidates: Sequence[ExternalCandidate], answers: dict[str, bool]
) -> list[ExternalCandidate]:
    """`candidates`, each carrying what a registrant said about it where one spoke.

    A work neither registrant spoke about keeps `None`, which is **not** `False`: `materialise`
    reads the difference, and a silence leaves the label the document has — the asymmetry
    `external.preprints` states, that a registrant's explicit type is evidence *for* a preprint
    and its absence is evidence for nothing. This is the only place that answer is attached to a
    candidate, and a passage read from inside a paper takes the paper's.
    """
    return [
        replace(candidate, registrant_preprint=answers[candidate.work])
        if candidate.work in answers
        else candidate
        for candidate in candidates
    ]


def _retracted(candidate: ExternalCandidate, records: Mapping[str, SourceRecord]) -> bool:
    """Whether any record of this work, or the provider that returned it, says it is retracted.

    The provider's own word is read too because a work with no identifier has no record."""
    signals = candidate.signals
    return signals is not None and (signals.retracted or _covered(signals, records))


def _named(candidate: ExternalCandidate, records: Mapping[str, SourceRecord]) -> ExternalCandidate:
    """`candidate` under its DOI, where a record of it holds one. A passage read from inside a paper
    keeps its own identity."""
    record = records.get(candidate.work)
    if record is None or not record.doi or candidate.signals is None:
        return candidate
    named = replace(candidate, signals=replace(candidate.signals, doi=record.doi))
    if candidate.canonical_id != candidate.work:
        return named
    return replace(named, canonical_id=named.work)


def _identities(
    candidate: ExternalCandidate, records: Mapping[str, SourceRecord]
) -> tuple[str, ...]:
    """What `candidate` can have been stored as: first what it is filed under now (`_named`), then
    what it was found as, and then its PMID and PMC number.

    A paper is stored under the best identifier known that day, and its record may have a better one
    since. **No other DOI its record is linked to is among them**: a preprint and the article it
    became are linked, and are two texts."""
    filed_as = _named(candidate, records).canonical_id
    if candidate.signals is None or candidate.canonical_id != candidate.work:
        return (filed_as,)
    record = records.get(candidate.work)
    held = {**((record and record.external_ids) or {}), **candidate.signals.external_ids}
    numbers = {
        scheme: number for scheme in PUBLIC_SCHEMES if isinstance(number := held.get(scheme), str)
    }
    return tuple(
        dict.fromkeys(
            (filed_as, candidate.canonical_id, *CredibilitySignals(external_ids=numbers).keys)
        )
    )


def _each_once(
    candidates: Sequence[ExternalCandidate],
    records: Mapping[str, SourceRecord],
    saved_as: Mapping[str, str],
) -> list[ExternalCandidate]:
    """`candidates`, each paper once, and under its DOI where a record of it holds one (`_named`).

    The paper index knows some papers by their PMID alone. Filed under that, one that another
    provider names by its DOI would be two sources in one answer, and a preprint, which its DOI
    or its registrant tells, would not be called one.

    `saved_as` is, for a paper the student has saved, the identity it was saved under, which it
    keeps (§32.166). Where it was found under that one too, nothing found under another is added to
    it: a number two papers share can be an index's mistake, and the text of one would be stored as
    the other's.
    """
    found_as_saved = {candidate.canonical_id for candidate in candidates} & {
        name for filed_as, name in saved_as.items() if name != filed_as
    }
    found: dict[str, ExternalCandidate] = {}
    for given in candidates:
        candidate = _named(given, records)
        name = saved_as.get(candidate.canonical_id, candidate.canonical_id)
        if name in found_as_saved and given.canonical_id != name:
            continue
        if name != candidate.canonical_id:
            by_doi = given.signals is not None and given.signals.doi is not None
            # Its own DOI, where it has one, and not that of the record it is linked to.
            candidate = replace(given if by_doi else candidate, canonical_id=name)
        held = found.get(candidate.canonical_id)
        if held is not None:
            candidate = replace(merge(held, candidate), score=held.score)
        found[candidate.canonical_id] = candidate
    return list(found.values())


def _relevance(score: float) -> float:
    """A candidate's relevance score, with a non-finite value read as zero and a negative one
    clamped to zero.

    A provider that returned `nan` contributed nothing, and letting the value into
    the sort would make every comparison against it false and the order nondeterministic. The
    clamp is what the previous additive form's `max(0.0, ...)` guaranteed and the spine still
    needs — a negative score is not a preference for a paper.
    """
    return max(0.0, score) if math.isfinite(score) else 0.0


__all__ = ["rank"]
