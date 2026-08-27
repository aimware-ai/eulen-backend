"""Silo selection and fallback — metadata scoping and a scope-derived boost, never three
indexes (§10.5, §32.39, §4.4.4).

**Textbook content is indexed across three simultaneous layers**: a per-university silo, a
per-major silo, and a global index with metadata filtering covering everything. Retrieval
prefers the most specific available layer and **falls back gracefully** as onboarding data
gets sparser, rather than requiring complete onboarding to function — which is §4.6.2's
non-blocking onboarding, honoured by the retrieval layer instead of contradicted by it.

**One query with metadata predicates and a scope-derived boost, not three physical
indexes** (§32.39). Physical separation would triple index maintenance and turn the
fallback into a multi-query orchestration, for no retrieval-quality gain: the silo is a
*scoping and ranking* concept, and metadata filtering expresses it exactly.

Three consequences follow, and each is why this module is arithmetic rather than routing:

1. **There is no "which silo do I query" decision to make.** Every layer is in the same
   index. A student with a university and a major on file gets a boost on matching rows;
   a student with neither gets no boost and the same corpus.
2. **The fallback is not a retry.** A university+major query that finds nothing specific
   has already ranked the global rows in the same pass, so "falling back" costs no second
   round trip and cannot half-fail.
3. **A silo that does not exist is `absent`, not `empty`** (§10.11). Whether any document
   is scoped to this student's university at all is a different question from whether one
   matched, and `Coverage` below is what lets the descent answer it without a second
   query shape.

**The weights are delegated engineering, tuned against §10.13's harness.** §10.5 fixes the
*ordering* — university+major above major above global — and nothing about the magnitudes.
They are named constants here so tuning them is an edit to one place with a stated
rationale rather than a hunt through a query.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Final

UNIVERSITY_AND_MAJOR_BOOST: Final = 0.30
MAJOR_BOOST: Final = 0.18
UNIVERSITY_BOOST: Final = 0.12
GLOBAL_BOOST: Final = 0.0
"""§10.5's ordering, as four numbers on the same scale the ranking arms use.

**Additive on a `[0, 1]` relevance score, not multiplicative**, and the choice is
load-bearing. A multiplier scales a strong match more than a weak one, so a barely-relevant
passage from the student's own university would gain more than a highly relevant global one
— which inverts what the boost is for. Additive means the silo is worth a fixed amount of
relevance: enough that a good match in the right course wins a close contest, never enough
that a bad match in the right course beats a good match outside it.

0.30 for the most specific layer is the largest gap the harness has to justify, and it is
the one §10.13 checks directly through silo-fallback correctness: "a university+major query
resolving to the global index when a specific silo existed" is a scored metric, not a
judgement call.

`UNIVERSITY_BOOST` is below `MAJOR_BOOST` because a shared subject is a better predictor of
a passage's usefulness than a shared campus — two universities teaching the same
first-year physics course teach the same physics, while one university's law and physics
material have nothing to do with each other.
"""


@dataclass(frozen=True, slots=True)
class Silo:
    """The scope one turn ranks against — as much of it as onboarding supplied (§5.4).

    Both fields independently optional, because every profile field is (§4.6.4). A student
    who entered nothing produces `Silo()`, which boosts nothing and ranks the global layer
    — the correct output rather than a degraded one.
    """

    university_id: uuid.UUID | None = None
    major_id: uuid.UUID | None = None

    @property
    def is_specific(self) -> bool:
        """Whether anything about this student narrows the corpus at all."""
        return self.university_id is not None or self.major_id is not None

    def boost(self, *, university_id: uuid.UUID | None, major_id: uuid.UUID | None) -> float:
        """What a document scoped to `(university_id, major_id)` earns for this student.

        A document scoped to neither is the global layer and earns nothing — not a
        penalty. §4.4.4's graceful fallback means the global index is the floor every
        student always has, and taxing it would make a sparse-onboarding student's results
        worse than no boost at all.

        A document scoped to a *different* university or major also earns nothing rather
        than a penalty, for the same reason one step out: it is still a textbook, and the
        student asking about it may well be asking about it.
        """
        matches_university = university_id is not None and university_id == self.university_id
        matches_major = major_id is not None and major_id == self.major_id
        if matches_university and matches_major:
            return UNIVERSITY_AND_MAJOR_BOOST
        if matches_major:
            return MAJOR_BOOST
        if matches_university:
            return UNIVERSITY_BOOST
        return GLOBAL_BOOST


@dataclass(frozen=True, slots=True)
class Coverage:
    """What the corpus actually holds for one student's scope (§10.11).

    **The difference between `absent` and `empty`, as data.** "No silo exists for this
    university" and "the silo exists and nothing matched" are two of the four truths
    §10.11 refuses to collapse, and they are answerable only by asking a question the
    ranking query does not: *is there any cleared document scoped here at all?*

    Cheap, because it is a bounded existence check rather than a count — and it runs only
    when the ranking query came back with nothing, which is the one case where the
    distinction changes what a student is told.
    """

    any_document: bool
    """Whether any licence-cleared document exists that this rung could ever return."""

    scoped_document: bool
    """Whether any exists inside this student's own university or major scope."""

    def state_for_no_results(self, silo: Silo) -> bool:
        """Whether "no results" means `absent` rather than `empty`.

        `True` — absent — in exactly two situations, and both are honest answers a count
        of zero could not distinguish:

        - **Nothing is cleared at all.** The book library is a months-long scanning
          operation and is explicitly not a launch blocker (§10.1.1): before it exists,
          "there is no such material" is true and "your course material does not cover
          this" is false.
        - **The student named a scope the corpus has never heard of.** A university with no
          documents has no silo, which is §10.11's `absent` in its original wording.

        Where documents exist inside the student's scope and none matched, the answer is
        `empty` — searched, and genuinely nothing on this.
        """
        if not self.any_document:
            return True
        return silo.is_specific and not self.scoped_document


__all__ = [
    "GLOBAL_BOOST",
    "MAJOR_BOOST",
    "UNIVERSITY_AND_MAJOR_BOOST",
    "UNIVERSITY_BOOST",
    "Coverage",
    "Silo",
]
