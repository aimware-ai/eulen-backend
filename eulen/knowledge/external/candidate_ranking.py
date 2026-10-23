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

**The order of the stages is the order of the guarantees, unchanged from where this was
extracted:**

1. **Resolve language** (§10.7.1) — before anything else touches the candidate: the label is
   corrected from the candidate's own text, and nothing is dropped for being in a different
   language from the question.
2. **Exclude retracted sources** (§32.40) — before ranking, because exclusion is not a
   penalty and a retracted paper must not be able to rank at all.
3. **Ask the registrants what each work is, then materialise** into `corpus_chunks`, so a
   passage can be cited and §10.12 can verify against the stored text — and so a preprint
   under a general repository is described as the preprint it is (§22.4). The lookup runs
   *before* the transaction opens, because it is network I/O and must not sit inside one
   holding row locks, and most candidates never make it to the network at all: the venue rung
   decides them offline, and a candidate Crossref's own search produced already carries the
   answer it would be asked for.
4. **Refine by credibility** (§10.7) — DOAJ membership, citation count and recency order the
   passages whose relevance scores are identical; they never reorder one the spine separates.
5. **Rerank** with the cross-encoder, then cut to what was asked for.

**Bounded by the caller, not by this function.** `AcademicSource.search` wraps its call to
this stage in its own `asyncio.wait_for` against the rung's remaining budget, and
`PaperPassageSource.search` does the same. Timeout policy — what "out of time" means for a
rung, and what state that produces — belongs to the rung; this module is the ranking work
that runs inside whatever window the caller allows it.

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
work. A caller without one gets the venue rung alone, which is where this was before, and a
preprint under a general repository goes back to being unnamed.
"""

from __future__ import annotations

import logging
import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime

from eulen.data.engine import Database
from eulen.knowledge.external.credibility import CredibilityStore, adjustment, excluded
from eulen.knowledge.external.language import LanguageResolver
from eulen.knowledge.external.materialise import ExternalCandidate, materialise_all
from eulen.knowledge.external.preprint_resolution import PreprintResolver
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import Charge, Reranker

logger = logging.getLogger(__name__)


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

    # §22.4's record rung, and it runs **before** the session opens: asking a registrant is
    # network I/O, and network I/O inside a transaction is a lock held for the length of a
    # round trip to somebody else's server. Most candidates never reach the network at all —
    # the venue rung decides them offline, and a candidate Crossref's own search produced
    # already carries `registrant_preprint` — so what is left is the residue of works under
    # mixed registrant prefixes, which is exactly the gap this closes.
    #
    # `background=False` because both of this stage's callers are the request path: a student
    # is inside the turn, and this takes the token a student is waiting for rather than the one
    # a sweep cannot spend (§32.73).
    answers = (
        await preprints.resolve(
            [
                candidate.canonical_id
                for candidate in verified
                if candidate.registrant_preprint is None
            ]
        )
        if preprints is not None
        else {}
    )
    labelled = _preprinted(verified, answers)

    async with database.session() as session:
        keys = [
            key
            for candidate in verified
            if candidate.signals is not None and (key := candidate.signals.key) is not None
        ]
        known = await store.load(session, keys)

        # §32.40: exclusion, not down-ranking, and *before* ranking. A retracted paper must
        # not be able to reach a student at all, so it is removed from the candidate set
        # rather than penalised inside it.
        #
        # Two sources of the fact, and both are read. The store knows what an earlier turn or
        # the scheduled sweep recorded; the candidate's own signals know what a provider said
        # about it just now. Reading only the store let a paper a provider flagged retracted
        # on first encounter ground that turn's answer — the upsert below catalogued it
        # *after* this check had already passed it — and excluded it only from the next turn on.
        #
        # The flagged paper is still catalogued: `unexcluded` is what the store has not already
        # refused, `admissible` is what may rank. Cataloguing is what makes the exclusion hold
        # on a later turn that meets the same paper through a provider that does not report the
        # flag, and it is skipped only for a paper the store already excludes, whose row is
        # neither news nor to be refreshed (its `fetched_at` orders the sweep).
        unexcluded = [
            candidate for candidate in labelled if not excluded(known.get(_key_of(candidate) or ""))
        ]
        admissible = [
            candidate
            for candidate in unexcluded
            if not (candidate.signals is not None and candidate.signals.retracted)
        ]

        # In key order, not result order: two turns sharing papers then lock the shared rows
        # in the same sequence, so one waits for the other instead of both waiting on each
        # other. Nothing reads the order back — `records` is re-loaded by key.
        for signals in sorted(
            (candidate.signals for candidate in unexcluded if candidate.signals is not None),
            key=lambda signals: signals.key or "",
        ):
            await store.upsert(session, signals, now=now)
        if not admissible:
            return ()
        records = await store.load(
            session, [key for candidate in admissible if (key := _key_of(candidate))]
        )

        passages = await materialise_all(
            session,
            admissible,
            disclosure=disclosure,
            english_configuration=english_configuration,
            arabic_configuration=arabic_configuration,
            now=now,
        )

    if not passages:
        return ()

    # §10.7's credibility signals refine the relevance order; they are not a term in it.
    #
    # The two rungs' scores do not share a calibrated scale — the academic rung's is a
    # reciprocal-rank sum of about `1/60` (fusion.py), and the paper rung's is one vendor's own
    # relevance number — so there is no scale on which a credibility figure could be *added* to
    # them. The previous additive form did exactly that on the strength of a `[0, 1]` premise
    # that holds for the internal corpus rungs (`ranking.blend` normalises its arms) and not
    # for these, which made a signal about the *source* the dominant term of the order.
    #
    # What the signals decide instead is the order within a set of passages the relevance spine
    # cannot separate: identical scores. There the comparison is exactly the question the
    # signals answer — two equally relevant works, the vetted or better-cited one first — and
    # the spine's order survives everywhere it expresses a preference. That is also what keeps
    # the student-visible order a function of the retrieved evidence, and therefore measurable:
    # an order decided by unrecorded citation counts cannot be replayed from an evaluation's
    # evidence at all.
    #
    # The sort is stable, so passages that tie on *both* keep the order their rung produced:
    # the fused order's identifier tie-break for rung 3, and the vendor's own ranking (and
    # passage order) for rung 4's candidates.
    by_document = {
        candidate.canonical_id: records.get(_key_of(candidate) or "") for candidate in admissible
    }
    credibility = {
        passage.chunk_id: adjustment(
            by_document.get(_document_key(passage, admissible)), now_year=now.year
        )
        for passage in passages
    }
    ordered = sorted(
        passages,
        key=lambda passage: (-_relevance(passage), -credibility[passage.chunk_id]),
    )
    # Bound what the cross-encoder is asked to score. Six providers at
    # `retrieval_candidate_limit` each is up to three hundred candidates, and a multilingual
    # cross-encoder scoring three hundred pairs inside half of an eight-second descent budget is
    # not a thing that happens — so the stage that costs the most per candidate is given a
    # bounded, *ordered* prefix rather than everything. The order it is given is the fused order
    # (`fusion.fuse`), which is a real relevance signal rather than the UUID ordering this used
    # to be, so the cut discards the candidates least likely to matter.
    shortlist = ordered[: max(1, rerank_ceiling)] if rerank_ceiling else ordered
    reranked = await reranker.rerank(query, shortlist, charge=charge, deadline=deadline)
    return tuple(reranked[: max(1, wanted)])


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

    An identifier neither registrant spoke about keeps `None`, which is **not** `False`.
    `materialise`'s `is True` test is what reads the difference, so a silence leaves the venue
    rung's label alone rather than deciding against it — the asymmetry `external.preprints`
    states, that a registrant's explicit type is evidence *for* a preprint and its absence is
    evidence for nothing. This is the only place that answer is attached to a candidate.
    """
    if not answers:
        return list(candidates)
    return [
        replace(candidate, registrant_preprint=answers[candidate.canonical_id])
        if candidate.canonical_id in answers
        else candidate
        for candidate in candidates
    ]


def _key_of(candidate: ExternalCandidate) -> str | None:
    """The identifier a candidate's credibility record is looked up and written under.

    **Deliberately not always `candidate.canonical_id`.** Every rung-3 provider sets them
    equal — a DOI is both what the document is stored under and what `source_records`
    remembers it by. Rung 4 is the first caller where they can differ on purpose: a passage
    read from inside a paper is stored under its own passage-specific identity (so a second
    question about the same paper does not overwrite the first question's stored text), but
    its retraction status is still the *paper's*, carried on `signals` separately from
    `canonical_id`. This function reads whichever identity credibility actually attaches
    to, and the caller decides what document identity the evidence itself is stored under.
    """
    return candidate.signals.key if candidate.signals is not None else None


def _document_key(passage: Passage, candidates: Sequence[ExternalCandidate]) -> str:
    """Which candidate a materialised passage came from.

    Matched on the document title rather than on an identifier, because `Passage`
    deliberately carries no provider identity — it is what the *model* reads, and §26.3
    forbids disclosing retrieval internals. The lookup is small (tens of candidates) and
    only decides a credibility boost, so a miss costs a passage its boost rather than its
    place.
    """
    for candidate in candidates:
        if candidate.title.strip() == passage.document_title:
            return candidate.canonical_id
    return ""


def _relevance(passage: Passage) -> float:
    """A passage's relevance score, with a non-finite value read as zero and a negative one
    clamped to zero.

    `fusion.score_of` states the rule for candidates; this is its passage-side twin, for the
    same reason: a provider that returned `nan` contributed nothing, and letting the value into
    the sort would make every comparison against it false and the order nondeterministic. The
    clamp is what the previous additive form's `max(0.0, ...)` guaranteed and the spine still
    needs — a negative score is not a preference for a passage.
    """
    value = passage.score
    return max(0.0, value) if math.isfinite(value) else 0.0


__all__ = ["rank"]
