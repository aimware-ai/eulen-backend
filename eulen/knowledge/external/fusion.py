"""Reciprocal-rank fusion for the academic rung: one ranking over several providers.

**The defect this replaces.** Every provider in the stack leaves `ExternalCandidate.score` at
its default, so the rung's pre-rerank ordering was
`sorted(candidates, key=(-credibility_boost, str(chunk_id)))` — credibility first, then a UUID.
That is not a relevance signal; it is an arbitrary but stable permutation, and with the
cross-encoder unconfigured (as it was in this deployment) it was the *only* ordering the
academic rung had. A student's results arrived in UUID order.

**Why reciprocal rank and not the providers' own scores.** The six vendors do not publish
comparable numbers: OpenAlex returns a `relevance_score` with its search results, Crossref
returns a per-item relevance `score`, DOAJ returns nothing, and the two that do publish a score
are not on a common scale with each other. Crossref's `score` is an unbounded similarity number
— probed 2026-10-18 against `api.crossref.org`, `query.bibliographic=transformer attention`
returned `score: 21.126053` for its top work, and `select=score` is accepted rather than refused
with `select-not-available` (this docstring said Crossref "returns nothing" until that probe) —
while OpenAlex's is its own text score. Rank position, by contrast, *is* comparable — every
provider sorts its own results by its own notion of relevance, and position is the only claim
they all make in the same units. RRF therefore sums `weight / (k + rank)` across the providers
that returned a work.

**The fused score is an ordinal signal, and nothing may be added to it.** The sum orders works;
its units are reciprocal ranks, not a relevance scale, and they share no scale with `[0, 1]`
numbers — the internal corpus rungs' normalised arms, or any calibrated signal such as §10.7's
credibility figures. `candidate_ranking.rank` therefore composes credibility as a *refinement* of
this order — it decides ties, which the score genuinely cannot separate — and never as an
additive term; adding a `[0, 1]` number to a `1/60` one is a unit error that silently makes the
smaller term dominant.

**Deduplication and fusion are one operation, deliberately.** A work returned by three providers
is one work that three independent systems agreed on, so the three contributions are summed onto
one candidate rather than three being kept and counted as three observations. This is the
property that stops the rung from rewarding duplicate retrieval as if it were corroboration, and
it is why grouping happens here rather than in a separate pass. **It holds inside one provider's
list too**, which is the same rule rather than a second one: a provider that returns a work twice
is corroborating itself, and self-agreement is the one thing the sum must never read as
agreement. See `_distinct`.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Final

from eulen.knowledge.external.credibility import CredibilitySignals
from eulen.knowledge.external.materialise import ExternalCandidate

RRF_K: Final = 60
"""The rank constant, from the original reciprocal-rank-fusion formulation.

Large enough that the difference between rank 1 and rank 2 is small compared with the difference
between being returned and not being returned, which is the property that makes fusion robust to
one provider's ranking being wrong. Sixty is the published value and is not tuned here: a
different `k` would change the relative weight of a provider's top result against its tenth, and
picking one to suit a measurement would be fitting the constant to the answer.
"""


def _ordered(candidates: Sequence[ExternalCandidate]) -> tuple[ExternalCandidate, ...]:
    """`candidates` in the order the provider ranked them.

    Providers return their own order and nothing here re-sorts it — the score a provider attaches
    is deliberately ignored, because it is not comparable across providers and rank position is.
    A provider that returned malformed input, however, arrives as an empty tuple and contributes
    nothing rather than being given a default rank.
    """
    return tuple(candidate for candidate in candidates if candidate.canonical_id)


def _distinct(candidates: Sequence[ExternalCandidate]) -> tuple[ExternalCandidate, ...]:
    """One entry per work, holding the position the highest-ranked copy of it held.

    **A provider that returns the same work twice has made one claim about it, not two.** The
    fused score sums `weight / (k + position)` across the systems that returned a work, and a
    system's own repeat is that system corroborating itself — the one thing the sum must not read
    as agreement, since agreement between independent systems is the whole reason the sum exists.
    Counting the repeat also charged the provider's *other* works for it: every work below a
    repeat was scored one position worse than the position its own list gave it, so one duplicate
    row quietly demoted the rest of that provider's page.

    The first copy holds the position, because a provider's order is a claim about relevance and
    its best claim about a work is the one it made first. Nothing is lost by dropping the later
    copies here: `fuse` merges every copy a provider returned, repeats included, so the longest
    rendering and every reported signal still reach the survivor. What is dropped is the second
    contribution to the score, and only that.
    """
    seen: set[str] = set()
    kept: list[ExternalCandidate] = []
    for candidate in candidates:
        if candidate.canonical_id in seen:
            continue
        seen.add(candidate.canonical_id)
        kept.append(candidate)
    return tuple(kept)


def fuse(
    ranked: Mapping[str, Sequence[ExternalCandidate]],
    *,
    weights: Mapping[str, float],
) -> tuple[ExternalCandidate, ...]:
    """One fused, deduplicated, score-ordered candidate list.

    `ranked` maps a provider name to its own ordered results, and `weights` gives each provider's
    contribution per position — `plans.ProviderPlan.weight`. A provider absent from `weights`
    still contributes its results; it does so at weight 1.0, because the alternative (dropping a
    provider someone wired up but forgot to weight) fails by returning nothing, and this function
    is not allowed to be the place a provider silently disappears.

    **One work is one contribution per provider.** A provider's list is scored over its distinct
    works, so a duplicate row inside one list cannot score twice — nor push the works below it down
    the page, which it did by occupying a position they were then ranked behind. `_distinct` is
    where that rule lives, and it drops only the extra score: every copy a provider returned is
    still merged into the survivor below. Across providers nothing changes, because three systems
    agreeing is exactly what the sum is for.

    The returned candidates are ordered by fused score descending, ties broken by canonical
    identifier, so the result is deterministic for identical input. Each survivor carries the
    fused score in `score`, which is what makes the rung's existing pre-rerank sort meaningful
    and what the passage records downstream.

    On ties in *content* — the same work from three providers with three different abstract
    renderings — the longest text wins, and its signals are merged. That is the rule the previous
    deduplication applied, kept because it is right for the same reason: what gets stored is the
    span a student may be shown, and a longer one is more likely to contain the answer.
    """
    if not ranked:
        return ()

    scores: dict[str, float] = {}
    best: dict[str, ExternalCandidate] = {}

    for provider, candidates in ranked.items():
        weight = weights.get(provider, 1.0)
        ordered = _ordered(candidates)
        for position, candidate in enumerate(_distinct(ordered)):
            key = candidate.canonical_id
            scores[key] = scores.get(key, 0.0) + weight / (RRF_K + position)
        # Every copy is merged, repeats included: the loop above is about what a provider's list
        # *scores*, and says nothing about discarding what the provider reported about the work.
        for candidate in ordered:
            key = candidate.canonical_id
            held = best.get(key)
            best[key] = candidate if held is None else _merge(held, candidate)

    fused = [replace(candidate, score=scores[key]) for key, candidate in best.items()]
    fused.sort(key=lambda candidate: (-candidate.score, candidate.canonical_id))
    return tuple(fused)


def _merge(left: ExternalCandidate, right: ExternalCandidate) -> ExternalCandidate:
    """The better of two records for the same work.

    Signals merge per field with `None` meaning "this provider did not say", so a provider that
    does not report a citation count cannot overwrite one that does with a null. `retracted` is
    sticky in the true direction for §32.40's reason: one provider reporting a retraction is
    enough to stop the work grounding anything, and no provider's silence clears it.

    A candidate with no signals at all is not an error — `ExternalCandidate.signals` is optional,
    and the web rungs produce candidates without any — so a merge between a signalled and an
    unsignalled record keeps the signals it has rather than discarding them.

    The fused score is *not* set here: it depends on every provider's contribution and is applied
    once, in `fuse`, after all of them have been seen.
    """
    longer, shorter = (left, right) if len(left.text) >= len(right.text) else (right, left)
    return replace(
        longer,
        url=longer.url or shorter.url,
        external_ids={**shorter.external_ids, **longer.external_ids},
        signals=_merge_signals(longer.signals, shorter.signals),
    )


def _merge_signals(
    left: CredibilitySignals | None, right: CredibilitySignals | None
) -> CredibilitySignals | None:
    """Two records' credibility signals, field by field, preferring whichever was reported.

    `None` on the left is a provider that said nothing rather than a provider that said "no", so
    it never overwrites a value; where both said nothing the answer is `None`, not a default.
    """
    if left is None:
        return right
    if right is None:
        return left
    return replace(
        left,
        doi=left.doi or right.doi,
        external_ids={**right.external_ids, **left.external_ids},
        in_doaj=left.in_doaj if left.in_doaj is not None else right.in_doaj,
        retracted=bool(left.retracted or right.retracted),
        citation_count=_larger(left.citation_count, right.citation_count),
        year=_earlier(left.year, right.year),
    )


def _larger(left: int | None, right: int | None) -> int | None:
    """The larger of two optional counts, preferring the one that was actually reported.

    A citation count is a fact that grows, so where two providers disagree the larger is the more
    recent reading rather than the more optimistic one — the opposite of a maximising heuristic.
    """
    if left is None:
        return right
    if right is None:
        return left
    return max(left, right)


def _earlier(left: int | None, right: int | None) -> int | None:
    """The earlier of two optional years, for the recency boost's sake.

    The year of record is the year of publication, and a provider that reports the online-first
    year alongside one that reports the issue year disagree by months, never by a revision. Taking
    the earlier is stable against a provider that re-dates a record on re-index.
    """
    if left is None:
        return right
    if right is None:
        return left
    return min(left, right)


def score_of(candidate: ExternalCandidate) -> float:
    """A candidate's fused score, for a caller that wants to log or assert on it.

    Exists so nothing downstream has to know that the fused score is stored on the candidate's
    own `score` field, and so the "missing score means zero contribution" case is expressed once
    rather than at each call site. Non-finite values are reported as zero: a provider that
    returned `nan` is a provider that contributed nothing, and letting the value through would
    make every comparison against it false and the sort non-deterministic.
    """
    value = candidate.score
    return value if math.isfinite(value) else 0.0


__all__ = ["RRF_K", "fuse", "score_of"]
