"""The shared tail of §10.5's pipeline for every rung whose evidence is an externally
sourced, DOI-identifiable bibliographic record (§10.7, §10.9, §32.40).

**Extracted from `AcademicSource._rank`, not reimplemented.** Rung 3 (the academic stack)
and rung 4 (Firecrawl's paper index, since §33.1 item 6's redesign) both produce
`ExternalCandidate`s that carry a scheme-prefixed identity and, where a provider said
something about the work, `CredibilitySignals`. From that point on — resolve the declared
language against the actual text, exclude what Crossref has marked retracted, write the
corpus, refine by §10.7's credibility signals, rerank, cut to what was asked for — the two
rungs need to do *the same thing*, for the same reason in each case: a retracted DOI must
not ground an answer regardless of which vendor happened to surface it, and a candidate
whose text is labelled with the wrong language must not either. Two independent
implementations of that recipe are two places it can silently drift apart, which is exactly
the duplicate-evidence-path failure §10.1.1's registry model exists to avoid one layer up.
A rung that generates a different *kind* of evidence — the book library's ANN search, the
web-search ladder's fetched pages — has no reason to call this; it is specific to the
provider-candidate shape `ExternalCandidate` describes, not a general ranking stage.

**The order of the stages is the order of the guarantees, and the write comes last:**

1. **Resolve language** (§10.7.1) — before anything else touches the candidate: the label is
   corrected from the candidate's own text, and nothing is dropped for being in a different
   language from the question.
2. **Exclude retracted sources** (§32.40) — before ranking, because exclusion is not a
   penalty and a retracted paper must not be able to rank at all. What every provider reported
   is catalogued first, so the exclusion and the credibility below read one record of it.
3. **Refine by credibility** (§10.7) — DOAJ membership, citation count and recency order the
   passages whose relevance scores are identical; they never reorder one the spine separates.
4. **Rerank** with the cross-encoder, then cut to what was asked for.
5. **Materialise what is left** into `corpus_chunks`, so a passage can be cited and §10.12 can
   verify against the stored text — and so a preprint under a general repository is described as
   the preprint it is (§22.4).

**Only the papers an answer will carry are written (2026-12-30).** Every paper found used to be
written before the rerank, which reads nothing of the corpus but the text it was just handed. A
new paper takes about seventeen statements, so the fifty a search returns took longer than the
second or so the paper rung has left once it has read its papers; the rung's deadline then
cancelled the whole stage, and a question whose papers had been found was answered from none.

**The registrants are asked beside the ranking, never before it.** What a work is decides how a
passage is described and nothing about its order, so the lookup shares the ranking's time, is cut
at `REGISTRANT_SHARE` of it, and costs the works their label, never the works. It runs outside
the transactions, because it is network I/O and must not sit inside one holding row locks, and
most candidates never make it to the network at all: the venue rung decides them offline, and a
candidate Crossref's own search produced already carries the answer it would be asked for.

**Bounded by the caller, and it knows by when.** `AcademicSource.search` wraps its call to
this stage in its own `asyncio.wait_for` against the rung's remaining budget, and
`PaperPassageSource.search` does the same. Timeout policy — what "out of time" means for a
rung, and what state that produces — belongs to the rung. What `deadline` changes here is what
is given up first: the label, then the rerank, which ends `WRITE_SECONDS` before it, so that
running short costs the papers their best order and not the student the papers.

**Disclosure travels on the candidate when the candidate has one, and on the call
otherwise.** `materialise_all` takes one `disclosure` string as its default, which is all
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
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Final

from eulen.data.engine import Database
from eulen.knowledge.external.boundary import chunk_text
from eulen.knowledge.external.credibility import CredibilityStore, adjustment, excluded
from eulen.knowledge.external.fusion import merge
from eulen.knowledge.external.language import LanguageResolver
from eulen.knowledge.external.materialise import ExternalCandidate, materialise_all
from eulen.knowledge.external.models import SourceRecord, document_identity
from eulen.knowledge.external.preprint_resolution import PreprintResolver
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import Charge, Reranker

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


async def rank(
    *,
    database: Database,
    store: CredibilityStore,
    reranker: Reranker,
    resolver: LanguageResolver,
    candidates: Sequence[ExternalCandidate],
    query: str,
    wanted: int,
    disclosure: str,
    english_configuration: str,
    arabic_configuration: str,
    rerank_ceiling: int = 0,
    charge: Charge | None = None,
    preprints: PreprintResolver | None = None,
    deadline: float | None = None,
) -> tuple[Passage, ...]:
    """§10.5's stages 3 through 7, over one rung's candidates.

    `deadline` is the `time.monotonic()` instant the rung stops waiting at.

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

    # §10.7.1: before anything else touches the candidate, its language label is resolved from
    # its own text. Nothing is dropped here: a candidate in another language from the question is
    # the ordinary case for an English-native literature, and the label matters only for the
    # text-search configuration the candidate is chunked under.
    verified = _resolved(resolver, candidates)
    if not verified:
        return ()

    write_by = stop_asking = None
    if deadline is not None:
        write_by = deadline - WRITE_SECONDS
        stop_asking = deadline - (deadline - time.monotonic()) * (1 - REGISTRANT_SHARE)
    # §22.4's record rung. Most candidates never reach the network at all — the venue rung
    # decides them offline, and a candidate Crossref's own search produced already carries
    # `registrant_preprint` — so what is left is the residue of works under mixed registrant
    # prefixes, which is exactly the gap this closes. Asked as the request path asks
    # (`background` is false): a student is inside the turn, and this takes the token a student
    # is waiting for rather than the one a sweep cannot spend (§32.73).
    asked = (
        asyncio.create_task(
            preprints.resolve(
                [candidate.work for candidate in verified if candidate.registrant_preprint is None],
                until=stop_asking,
            )
        )
        if preprints is not None
        else None
    )
    try:
        async with database.session() as session:
            # What each provider reported is catalogued first, a retracted paper included, so that
            # one question to the store answers for all of it: what an earlier turn or the
            # scheduled sweep recorded, and what any provider said just now.
            records = await store.record(
                session,
                [candidate.signals for candidate in verified if candidate.signals is not None],
                now=now,
            )

        # §32.40: exclusion, not down-ranking, and *before* ranking. A retracted paper must
        # not be able to reach a student at all, so it is removed from the candidate set
        # rather than penalised inside it. The store is asked by every identifier the paper
        # carries, because the flag may have been filed by a provider that names it another way.
        admissible = _each_once(
            [candidate for candidate in verified if not _retracted(candidate, records)], records
        )
        ordered = _ordered(admissible, records, now_year=now.year)
        if not ordered:
            return ()

        # Bound what the cross-encoder is asked to score. Six providers at
        # `retrieval_candidate_limit` each is up to three hundred candidates, and a multilingual
        # cross-encoder scoring three hundred pairs inside half of an eight-second descent budget
        # is not a thing that happens — so the stage that costs the most per candidate is given a
        # bounded, *ordered* prefix rather than everything. The order it is given is the rung's
        # relevance order, so the cut discards the candidates least likely to matter.
        shortlist = ordered[: max(1, rerank_ceiling)] if rerank_ceiling else ordered
        pieces = {piece.passage.chunk_id: piece for piece in shortlist}
        reranked = await reranker.rerank(
            query, [piece.passage for piece in shortlist], charge=charge, deadline=write_by
        )
        chosen = reranked[: max(1, wanted)]
        papers = {
            pieces[passage.chunk_id].candidate.canonical_id: pieces[passage.chunk_id].candidate
            for passage in chosen
        }
        answers = await asked if asked is not None else {}
    finally:
        if asked is not None:
            asked.cancel()

    async with database.session() as session:
        written = await materialise_all(
            session,
            _preprinted(tuple(papers.values()), answers),
            disclosure=disclosure,
            english_configuration=english_configuration,
            arabic_configuration=arabic_configuration,
            now=now,
        )
    stored: defaultdict[uuid.UUID, list[Passage]] = defaultdict(list)
    for passage in written:
        stored[passage.document_id].append(passage)

    # Each chosen piece as the chunk it was stored as. A paper another index printed first keeps
    # the text it has (`materialise`), which may be cut into fewer pieces than this one's.
    answer: dict[uuid.UUID, Passage] = {}
    for passage in chosen:
        held = stored.get(passage.document_id)
        if held:
            chunk = held[min(pieces[passage.chunk_id].index, len(held) - 1)]
            answer.setdefault(chunk.chunk_id, replace(chunk, score=passage.score))
    return tuple(answer.values())


@dataclass(frozen=True, slots=True)
class _Piece:
    """One passage of a candidate, cut as the corpus will cut it but not yet written there."""

    candidate: ExternalCandidate
    index: int
    passage: Passage
    """What the reranker reads. Its `chunk_id` only tells the pieces of one ranking apart: the
    passage an answer cites is the stored chunk's."""


def _ordered(
    candidates: Sequence[ExternalCandidate],
    records: Mapping[str, SourceRecord],
    *,
    now_year: int,
) -> list[_Piece]:
    """Every quotable piece of `candidates`, the most relevant first.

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
    return [
        _Piece(
            candidate=candidate,
            index=index,
            passage=Passage(
                chunk_id=uuid.uuid4(),
                document_id=document_identity(candidate.canonical_id),
                document_title=candidate.title,
                text=text,
                disclosure=candidate.disclosure or "",
                score=candidate.score,
            ),
        )
        for candidate in ranked
        for index, text in enumerate(chunk_text(candidate.text.strip()))
    ]


def _resolved(
    resolver: LanguageResolver, candidates: Sequence[ExternalCandidate]
) -> list[ExternalCandidate]:
    """`candidates`, each labelled with the language its own text is written in.

    **The count of corrections is logged per turn**, because a label that is wrong more often than
    it used to be is the first sign a provider has changed what it publishes — and because the
    step this replaced dropped candidates without saying how many, which is how a defect that
    removed every English abstract from every Arabic turn went unseen.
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
                "candidates": len(resolved),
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
    return signals is not None and (
        signals.retracted or any(excluded(records.get(key)) for key in signals.keys)
    )


def _each_once(
    candidates: Sequence[ExternalCandidate], records: Mapping[str, SourceRecord]
) -> list[ExternalCandidate]:
    """`candidates`, each paper once, and under its DOI where a record of it holds one.

    The paper index knows some papers by their PMID alone. Filed under that, one that another
    provider names by its DOI would be two sources in one answer, and a preprint, which its DOI
    or its registrant tells, would not be called one. A passage read from inside a paper keeps
    its own identity.
    """
    found: dict[str, ExternalCandidate] = {}
    for candidate in candidates:
        record = records.get(candidate.work)
        if record is not None and record.doi and candidate.signals is not None:
            named = replace(candidate, signals=replace(candidate.signals, doi=record.doi))
            whole = candidate.canonical_id == candidate.work
            candidate = replace(named, canonical_id=named.work) if whole else named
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
