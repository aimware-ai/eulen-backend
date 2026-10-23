"""§10.5's silo boost and ranking pipeline, and §10.3.3's quality signals resolved at the
retrieval boundary (§10.5, §32.39, §10.11).

**The silo is a scoping and ranking concept, not three indexes** (§32.39), so everything
here is arithmetic over one candidate set. The properties that matter are the ordering §10.5
fixes, the additive shape §10.5's fallback depends on, and the floor that makes `empty`
reachable at all.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import pytest

from eulen.knowledge import ranking
from eulen.knowledge.models import DocumentKind
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import Charge, NoReranker
from eulen.knowledge.silos import (
    GLOBAL_BOOST,
    MAJOR_BOOST,
    UNIVERSITY_AND_MAJOR_BOOST,
    UNIVERSITY_BOOST,
    Coverage,
    Silo,
)
from eulen.knowledge.sources import PREPRINT_NOTE, SourceKind

UNIVERSITY = uuid.uuid4()
MAJOR = uuid.uuid4()
OTHER_UNIVERSITY = uuid.uuid4()


def candidate(
    *,
    lexical: float = 1.0,
    vector: float | None = 0.0,
    strength: float = 0.0,
    university: uuid.UUID | None = None,
    major: uuid.UUID | None = None,
    flags: tuple[str, ...] = (),
    confidence: float | None = None,
    kind: DocumentKind = DocumentKind.BOOK,
    preprint: bool = False,
    listed: bool = True,
) -> ranking.Candidate:
    """A candidate as the rung holds it after `with_similarities`. `vector` is the chunk's
    similarity, `None` for a chunk with no vector; `listed=False` is a chunk the vector arm
    did not list, which carries that similarity but no ordering score."""
    return ranking.Candidate(
        document_kind=kind,
        preprint=preprint,
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_title="A textbook",
        text="Some passage text.",
        page=None,
        bbox=None,
        token_count=10,
        quality_flags=flags,
        university_id=university,
        major_id=major,
        parse_confidence=confidence,
        lexical_score=lexical,
        vector_score=vector if listed and vector is not None else 0.0,
        similarity=vector,
        match_strength=strength,
    )


# ------------------------------------------------------------------- the silo boost ---


def test_the_boost_orders_the_three_layers_as_section_ten_five_does() -> None:
    """university+major > major > university > global. §10.5 fixes the ordering and
    nothing about the magnitudes, which is why the numbers are named constants tuned
    against §10.13's harness."""
    assert UNIVERSITY_AND_MAJOR_BOOST > MAJOR_BOOST > UNIVERSITY_BOOST > GLOBAL_BOOST


def test_a_shared_subject_outranks_a_shared_campus() -> None:
    """Two universities teaching the same first-year physics teach the same physics; one
    university's law and physics material have nothing to do with each other."""
    assert MAJOR_BOOST > UNIVERSITY_BOOST


def test_the_global_layer_is_never_penalised() -> None:
    """§4.4.4's graceful fallback means the global index is the floor every student always
    has, and taxing it would make a sparse-onboarding student's results worse than no boost
    at all."""
    silo = Silo(university_id=UNIVERSITY, major_id=MAJOR)

    assert silo.boost(university_id=None, major_id=None) == 0.0


def test_another_universitys_material_is_not_penalised_either() -> None:
    """It is still a textbook, and the student asking about it may well be asking about
    it."""
    silo = Silo(university_id=UNIVERSITY, major_id=MAJOR)

    assert silo.boost(university_id=OTHER_UNIVERSITY, major_id=None) == 0.0


def test_a_student_who_entered_nothing_boosts_nothing() -> None:
    """Every profile field is independently optional (§5.4), so sparse onboarding is a
    wider silo rather than a refusal."""
    silo = Silo()

    assert not silo.is_specific
    assert silo.boost(university_id=UNIVERSITY, major_id=MAJOR) == 0.0


def test_the_boost_is_additive_rather_than_multiplicative() -> None:
    """A multiplier scales a strong match more than a weak one, so a barely-relevant passage
    from the student's own university would gain *more* than a highly relevant global one —
    which inverts what the boost is for."""
    silo = Silo(university_id=UNIVERSITY, major_id=MAJOR)
    scored = dict(
        ranking.blend(
            [
                candidate(lexical=1.0),
                candidate(lexical=1.0, university=UNIVERSITY, major=MAJOR),
            ],
            silo=silo,
        )
    )
    scores = sorted(scored.values())

    assert pytest.approx(scores[1] - scores[0], abs=1e-9) == UNIVERSITY_AND_MAJOR_BOOST


def test_a_good_global_match_still_beats_a_bad_scoped_one() -> None:
    """The boost is worth a fixed amount of relevance: enough to win a close contest, never
    enough to make a bad match in the right course beat a good match outside it."""
    silo = Silo(university_id=UNIVERSITY, major_id=MAJOR)
    scored = ranking.blend(
        [
            candidate(lexical=1.0),
            candidate(lexical=0.05, university=UNIVERSITY, major=MAJOR),
        ],
        silo=silo,
    )

    assert scored[0][0].university_id is None


# ------------------------------------------------------------------ the two arms ---


def test_a_chunk_found_by_both_arms_keeps_both_scores() -> None:
    """Agreement between an exact-match signal and a semantic one is itself evidence, and
    taking a maximum would discard it."""
    from dataclasses import replace

    shared = candidate(lexical=0.9, vector=None)
    merged = ranking.merge(
        [shared], [replace(shared, lexical_score=0.0, vector_score=0.7, similarity=0.7)]
    )

    assert len(merged) == 1
    assert merged[0].lexical_score == 0.9
    assert merged[0].vector_score == 0.7
    assert merged[0].similarity == 0.7


def test_a_chunk_neither_arm_measured_on_vectors_stays_unmeasured() -> None:
    """`None` is "no vector for this chunk", and merging two lexical views of one chunk
    must not turn that into a measured zero the floor would then weigh."""
    shared = candidate(lexical=0.9, vector=None)

    [merged] = ranking.merge([shared], [shared])

    assert merged.similarity is None


def test_the_arms_are_weighted_and_sum_to_one() -> None:
    assert pytest.approx(ranking.LEXICAL_WEIGHT + ranking.VECTOR_WEIGHT) == 1.0


def test_an_absent_vector_arm_still_ranks() -> None:
    """§11.6's degradation posture one layer out: less precise ranking, never an absent
    one."""
    scored = ranking.blend(
        [candidate(lexical=1.0, vector=None), candidate(lexical=0.2, vector=None)], silo=Silo()
    )

    assert scored[0][1] > scored[1][1]


# -------------------------------------------------- §10.3.3 at the retrieval boundary ---


def test_a_flagged_chunk_is_down_weighted_rather_than_hidden() -> None:
    """§10.3.3's standing discipline is *flag rather than delete*: a penalty large enough to
    hide a flagged chunk would be a deletion with extra steps, and the passage it hid is
    often the only one in the corpus on its topic."""
    scored = dict(
        ranking.blend(
            [candidate(lexical=1.0), candidate(lexical=1.0, flags=("repetition",))],
            silo=Silo(),
        )
    )
    scores = sorted(scored.values())

    assert scores[0] > 0.0
    assert pytest.approx(scores[1] - scores[0], abs=1e-9) == ranking.QUALITY_FLAG_PENALTY


def test_two_flags_cost_more_than_one() -> None:
    """Per flag rather than per flagged chunk, because that is the information the flags
    carry and a boolean would discard it."""
    scored = ranking.blend(
        [
            candidate(lexical=1.0, flags=("repetition",)),
            candidate(lexical=1.0, flags=("repetition", "script_mismatch")),
        ],
        silo=Silo(),
    )

    assert scored[0][0].quality_flags == ("repetition",)


def test_a_badly_extracted_page_is_down_weighted() -> None:
    """A document the parser was not confident about may not say what it appears to say —
    which matters most here, because §10.12 verifies a quotation against exactly these
    bytes."""
    scored = ranking.blend(
        [candidate(lexical=1.0), candidate(lexical=1.0, confidence=0.2)], silo=Silo()
    )

    assert scored[0][0].parse_confidence is None


# ------------------------------------------------------------------- the floor ---


async def test_the_floor_is_what_makes_empty_reachable() -> None:
    """Without it, a vector index answers every query with *something* and a rung that
    always returned its worst matches would satisfy §10.1.1's descent at rung one and never
    fall through."""
    ranked = await ranking.rank(
        [candidate(lexical=0.0, vector=0.0)],
        query="anything",
        silo=Silo(),
        reranker=NoReranker(),
        disclosure="course material",
        top_k=8,
        floor=0.05,
    )

    assert ranked == ()


def test_relevance_weighs_the_two_arms_on_absolute_scales() -> None:
    """The gate's own definition, and its ceiling: two perfect arms agree at one — the
    weights sum to one — and a one-arm match gets its weighted say (measured on the gold
    set: the alternative, `max(strength, vector)`, let the vector arm's incidental-matches
    band through the floor wholesale — `eval/launch/relevance_floor.json`)."""
    assert ranking.relevance(candidate(strength=1.0, vector=1.0)) == 1.0
    assert ranking.relevance(candidate(strength=0.4, vector=0.2)) == pytest.approx(0.29)
    assert ranking.relevance(candidate(strength=0.0, vector=0.7)) == pytest.approx(0.385)
    assert ranking.relevance(candidate(strength=0.7, vector=0.0)) == pytest.approx(0.315)
    assert ranking.relevance(candidate(strength=0.0, vector=-0.2)) == 0.0


def test_a_chunk_with_no_vector_is_judged_on_its_own_scale() -> None:
    """§11.6: no embedding model, no query vector, or no vector written for this chunk yet,
    and the lexical arm speaks alone — "less precise ranking, never absent ranking". The
    weights are shares of *present* evidence, so such a chunk is judged on its own absolute
    scale instead of being capped at `LEXICAL_WEIGHT` beneath a floor derived for two arms.
    A measured zero is different: the vector arm looked and found the chunk dissimilar."""
    assert ranking.relevance(candidate(strength=0.8, vector=None)) == 0.8
    assert ranking.relevance(candidate(strength=0.8, vector=0.0)) == pytest.approx(0.36)
    assert ranking.relevance(candidate(strength=0.8, vector=0.9)) == pytest.approx(0.855)


async def test_an_unlisted_chunk_is_admitted_on_its_similarity_and_ordered_as_unlisted() -> None:
    """The two jobs, kept apart. Admission weighs what the chunk is — its real cosine, though
    the vector arm's nearest-neighbour list stopped before it — and ordering fuses what each
    arm listed, where an unlisted chunk contributes nothing. Ordering by every candidate's
    similarity instead measured worse in Arabic on the gold set."""
    unlisted = candidate(lexical=1.0, strength=0.5, vector=0.8, listed=False)
    listed = candidate(lexical=0.2, strength=0.5, vector=0.8)

    assert ranking.relevance(unlisted) == pytest.approx(0.665)
    ranked = await ranking.rank(
        [unlisted, listed],
        query="anything",
        silo=Silo(),
        reranker=NoReranker(),
        disclosure="course material",
        top_k=8,
        floor=0.42,
    )

    assert [passage.chunk_id for passage in ranked] == [listed.chunk_id, unlisted.chunk_id]


async def test_the_floor_admits_a_strong_lexical_match_in_the_degraded_rung() -> None:
    """The same strength clears the floor where no vector exists and fails it where one does
    and is dissimilar: the weights say how much each present arm claims, and an absent arm
    claims nothing."""
    degraded = await ranking.rank(
        [candidate(lexical=0.0, strength=0.5, vector=None)],
        query="anything",
        silo=Silo(),
        reranker=NoReranker(),
        disclosure="course material",
        top_k=8,
        floor=0.42,
    )
    two_armed = await ranking.rank(
        [candidate(lexical=0.0, strength=0.5)],
        query="anything",
        silo=Silo(),
        reranker=NoReranker(),
        disclosure="course material",
        top_k=8,
        floor=0.42,
    )

    assert len(degraded) == 1
    assert two_armed == ()


async def test_the_floor_reads_relevance_and_not_the_ordering_score() -> None:
    """The defect Phase 2.1 names, in one assertion: a candidate the silo boost lifts to
    the top of the ordering is still not a *result* when no arm claims it. Before this,
    the floor compared the boosted, set-normalised score — a number the best hit cleared
    at `0.45 + 0.55` for every query that matched anything — so `empty` was unreachable
    and the descent never fell through to the academic and web rungs beneath."""
    boosted = candidate(
        lexical=0.1,
        strength=0.02,
        vector=0.03,
        university=UNIVERSITY,
        major=MAJOR,
    )
    silo = Silo(university_id=UNIVERSITY, major_id=MAJOR)
    ordered = ranking.blend([boosted], silo=silo)
    ranked = await ranking.rank(
        [boosted],
        query="anything",
        silo=silo,
        reranker=NoReranker(),
        disclosure="course material",
        top_k=8,
        floor=0.05,
    )

    assert ordered[0][1] > 0.05, "the ordering score alone would have admitted it"
    assert ranked == ()


async def test_the_floor_rejects_the_best_hit_of_an_incidental_set() -> None:
    """Two candidates sharing a rare query term with nothing else still carry the whole
    set to `1.0` under set-normalisation — and are still not results. This is the
    unanswerable condition §10.13's harness scores: the corpus matched incidentally, and
    the honest outcome is `empty`, so the rung beneath gets its turn."""
    incidental = [
        candidate(lexical=0.0008, strength=0.02, vector=0.02),
        candidate(lexical=0.0003, strength=0.01, vector=0.01),
    ]
    ranked = await ranking.rank(
        incidental,
        query="anything",
        silo=Silo(),
        reranker=NoReranker(),
        disclosure="course material",
        top_k=8,
        floor=0.05,
    )

    assert ranked == ()


async def test_a_paraphrase_match_is_admitted_on_its_vector_arm_alone() -> None:
    """The end-to-end risk F1's lexical signal must not create: a genuinely relevant chunk
    that shares no lexeme with the question has strength zero, and the floor still admits
    it on the vector arm's absolute claim."""
    ranked = await ranking.rank(
        [candidate(lexical=0.0, strength=0.0, vector=0.62)],
        query="anything",
        silo=Silo(),
        reranker=NoReranker(),
        disclosure="course material",
        top_k=8,
        floor=0.3,
    )

    assert len(ranked) == 1


async def test_a_penalty_down_weights_but_the_floor_never_hides() -> None:
    """§10.3.3: *flag rather than delete*. The penalties shape the order; the gate sees
    relevance before them, so a flagged chunk the floor would have passed unflagged is
    still returned."""
    flagged = candidate(strength=0.4, flags=("repetition", "script_mismatch", "low_confidence"))
    ranked = await ranking.rank(
        [flagged],
        query="anything",
        silo=Silo(),
        reranker=NoReranker(),
        disclosure="course material",
        top_k=8,
        floor=0.15,
    )

    assert len(ranked) == 1


async def test_top_k_cuts_after_the_rerank() -> None:
    """§10.5's "top ~50 → top k": the candidate limit is set by the query and the cut is set
    here."""
    ranked = await ranking.rank(
        [candidate(lexical=1.0 - index / 20) for index in range(20)],
        query="anything",
        silo=Silo(),
        reranker=NoReranker(),
        disclosure="course material",
        top_k=8,
        floor=0.0,
    )

    assert len(ranked) == 8


class _RecordingReranker:
    """A reranker that records how many candidates it was handed and reorders nothing."""

    def __init__(self) -> None:
        self.seen = 0
        self.deadline: float | None = None

    @property
    def is_configured(self) -> bool:
        return True

    async def rerank(
        self,
        query: str,
        passages: Sequence[Passage],
        *,
        charge: Charge | None = None,
        deadline: float | None = None,
    ) -> tuple[Passage, ...]:
        self.seen = len(passages)
        self.deadline = deadline
        return tuple(passages)


async def test_the_rungs_deadline_reaches_the_reranker() -> None:
    """The stage is bounded by what the rung has left (`rerank.bounded`), so the rung's
    deadline has to arrive there rather than stop at the ranking stage."""
    recording = _RecordingReranker()

    await ranking.rank(
        [candidate(strength=1.0, vector=1.0)],
        query="anything",
        silo=Silo(),
        reranker=recording,
        disclosure="course material",
        top_k=8,
        floor=0.0,
        deadline=123.0,
    )

    assert recording.deadline == 123.0


async def test_the_rerank_ceiling_bounds_what_the_model_is_asked_to_score() -> None:
    """The stage that costs the most per candidate is the one given a bounded, ordered prefix
    rather than the whole merge; the cut is taken from the blended order, so what is discarded
    is what the ranking already put lowest (§10.5)."""
    recording = _RecordingReranker()
    ranked = await ranking.rank(
        [candidate(lexical=1.0 - index / 80) for index in range(40)],
        query="anything",
        silo=Silo(),
        reranker=recording,
        disclosure="course material",
        top_k=8,
        floor=0.0,
        rerank_ceiling=12,
    )

    assert recording.seen == 12
    assert len(ranked) == 8


async def test_a_ranked_passage_carries_its_documents_disclosure() -> None:
    """§22.4's rule as text: a passage cannot be rendered without saying what kind of source
    it is — and what kind it is is a fact about the *document*, not about the rung that found
    it (`sources.disclosure_for`).

    The rung's own words are passed here and must not win: §10.6's scope lets the personal
    rung answer for a saved source of any kind, so a bookmarked web page retrieved through it
    would otherwise be described as the student's own material.
    """
    ranked = await ranking.rank(
        [candidate(lexical=1.0, kind=DocumentKind.WEB)],
        query="anything",
        silo=Silo(),
        reranker=NoReranker(),
        disclosure="course material",
        top_k=8,
        floor=0.0,
    )

    assert ranked[0].disclosure == "a general web page, not an academic source"


async def test_a_ranked_book_is_described_as_course_material() -> None:
    """The other direction, and the one every rung's own description already agreed with."""
    ranked = await ranking.rank(
        [candidate(lexical=1.0, kind=DocumentKind.BOOK)],
        query="anything",
        silo=Silo(),
        reranker=NoReranker(),
        disclosure="the student's own material",
        top_k=8,
        floor=0.0,
    )

    assert ranked[0].disclosure == "course material"


# ---------------------------------------------------------- absent versus empty ---


def test_no_cleared_document_at_all_reads_as_absent() -> None:
    """Before the book library exists, "there is no such material" is true and "your course
    material does not cover this" is false (§10.1.1, §10.11)."""
    coverage = Coverage(any_document=False, scoped_document=False)

    assert coverage.state_for_no_results(Silo(university_id=UNIVERSITY))


def test_a_scope_the_corpus_has_never_heard_of_reads_as_absent() -> None:
    """§10.11's `absent` in its original wording: no silo exists for this university."""
    coverage = Coverage(any_document=True, scoped_document=False)

    assert coverage.state_for_no_results(Silo(university_id=UNIVERSITY, major_id=MAJOR))


def test_documents_in_scope_that_did_not_match_read_as_empty() -> None:
    """Searched, and genuinely nothing on this — which is a different truth from either
    `absent` case and the one a student can act on."""
    coverage = Coverage(any_document=True, scoped_document=True)

    assert not coverage.state_for_no_results(Silo(university_id=UNIVERSITY, major_id=MAJOR))


async def test_a_saved_preprint_is_described_as_one_by_whichever_rung_serves_it() -> None:
    """The Library path: the personal-material rung serves a paper the student saved, and the
    document's own fact (`CorpusDocument.preprint`) decides the words, not the rung's — so the
    same paper reads the same here as when an academic rung retrieves it."""
    [passage] = await ranking.rank(
        [candidate(kind=DocumentKind.PAPER, preprint=True)],
        query="anything",
        silo=Silo(),
        reranker=NoReranker(),
        disclosure="the student's own material",
        top_k=8,
        floor=0.0,
    )

    assert passage.disclosure == PREPRINT_NOTE


async def test_a_paper_that_is_not_a_preprint_keeps_the_generic_description() -> None:
    [passage] = await ranking.rank(
        [candidate(kind=DocumentKind.PAPER)],
        query="anything",
        silo=Silo(),
        reranker=NoReranker(),
        disclosure="the student's own material",
        top_k=8,
        floor=0.0,
    )

    assert passage.disclosure == SourceKind.ACADEMIC.disclosure
