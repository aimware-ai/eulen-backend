"""§10.4's other half: whether a rectangle points at the text attached to it.

**The hole this closes is specific.** Until these measures existed, an engine could return a
flawless transcription against rectangles covering the wrong part of the page and every score
in `test_bakeoff.py` would have risen. `text_fidelity`, `reading_order` and `table_structure`
all read the produced string and none of them looks at the geometry, so geometry was the one
thing the acceptance gate could not see — while `corpus_chunks.bbox`,
`eulen/knowledge/geometry.py` and `EULEN_UX_BLUEPRINT.md` §6.2's highlight all depend on it.

Every measure here is asserted against a hand-computed value on a page whose layout the test
itself defines, because a grounding metric checked against an engine's own output would only
confirm that the engine agrees with itself.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from eulen.knowledge.ingestion.bakeoff import (
    GROUNDED_FLOOR,
    Case,
    GroundedBlock,
    Modality,
    box_validity,
    coverage,
    localisation,
    score_grounding,
)
from eulen.knowledge.ingestion.parsers import PageImage, ParsedBlock, ParsedDocument

WIDTH, HEIGHT = 400.0, 200.0


class Verifier:
    """An OCR engine standing in for the independent reader `localisation` crops against.

    It answers from a map of rectangle to text, which is what lets a test state "this region
    of the page really says X" without rendering a page and depending on a real recogniser's
    accuracy — the thing under test is the comparison, not the recognition.
    """

    name = "verifier"

    def __init__(self, reads: Sequence[str]) -> None:
        self.reads = list(reads)
        self.calls = 0

    def available(self) -> bool:
        return True

    def handles_handwriting(self) -> bool:
        return False

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        text = self.reads[min(self.calls, len(self.reads) - 1)]
        self.calls += 1
        return ParsedDocument(engine=self.name, blocks=(ParsedBlock(text=text),))


@pytest.fixture
def page(tmp_path: Path) -> Path:
    from PIL import Image

    target = tmp_path / "page.png"
    Image.new("RGB", (int(WIDTH), int(HEIGHT)), (255, 255, 255)).save(target)
    return target


def case_for(page: Path, truth: str) -> Case:
    return Case(
        identifier="ar-1",
        language="ar",
        modality=Modality.TYPESET,
        source=page,
        truth=truth,
    )


# ------------------------------------------------------------------------ validity ---


def test_a_rectangle_outside_the_page_is_invalid() -> None:
    """§10.4's check constraint would refuse the row, so the gate must refuse the score."""
    blocks = [
        GroundedBlock("inside", (10.0, 10.0, 100.0, 50.0)),
        GroundedBlock("past the right edge", (380.0, 10.0, 900.0, 50.0)),
    ]

    assert box_validity(blocks, WIDTH, HEIGHT) == 0.5


def test_an_inverted_or_empty_rectangle_is_invalid() -> None:
    """A rectangle enclosing nothing addresses nothing — it is not a near miss."""
    blocks = [
        GroundedBlock("inverted", (100.0, 50.0, 10.0, 10.0)),
        GroundedBlock("zero height", (10.0, 50.0, 100.0, 50.0)),
        GroundedBlock("fine", (10.0, 10.0, 100.0, 50.0)),
    ]

    assert box_validity(blocks, WIDTH, HEIGHT) == pytest.approx(1 / 3)


def test_an_engine_that_returned_no_rectangles_scores_zero_validity() -> None:
    """Not an absence of evidence — evidence of absence, and the distinction the whole
    measure exists to make."""
    assert box_validity([GroundedBlock("text with no geometry")], WIDTH, HEIGHT) == 0.0


# ------------------------------------------------------------------------ coverage ---


def test_coverage_counts_only_words_that_sit_inside_a_rectangle() -> None:
    """An engine that boxes one confident line and drops the rest reads well and cites
    badly."""
    blocks = [
        GroundedBlock("alpha beta", (0.0, 0.0, 100.0, 20.0)),
        GroundedBlock("gamma delta", None),
    ]

    assert coverage(blocks, "alpha beta gamma delta") == 0.5


def test_coverage_is_one_when_every_word_is_addressable() -> None:
    blocks = [GroundedBlock("alpha beta gamma", (0.0, 0.0, 100.0, 20.0))]

    assert coverage(blocks, "alpha beta gamma") == 1.0


def test_a_page_with_no_truth_is_fully_covered_rather_than_zero() -> None:
    """Dividing by an empty truth would report the worst possible score for a case that
    asked nothing."""
    assert coverage([], "") == 1.0


# -------------------------------------------------------------------- localisation ---


def test_a_rectangle_whose_region_reads_back_the_same_text_scores_one(page: Path) -> None:
    blocks = [GroundedBlock("mitochondrion", (10.0, 10.0, 200.0, 60.0))]

    mean, cleared = localisation(blocks, page, Verifier(["mitochondrion"]))

    assert mean == pytest.approx(1.0)
    assert cleared == 1.0


def test_a_rectangle_over_the_wrong_region_scores_near_zero(page: Path) -> None:
    """The failure the measure exists for: correct prose, wrong geometry.

    Nothing in `text_fidelity` can see this, because the string the engine returned is right.
    """
    blocks = [GroundedBlock("mitochondrion", (10.0, 10.0, 200.0, 60.0))]

    mean, cleared = localisation(blocks, page, Verifier(["ribosome assembly"]))

    assert mean < GROUNDED_FLOOR
    assert cleared == 0.0


def test_the_two_aggregates_separate_blurry_from_misplaced(page: Path) -> None:
    """A mean alone cannot tell one engine slightly wrong everywhere from another exactly
    right on half its boxes and pointing elsewhere on the rest."""
    blocks = [
        GroundedBlock("alpha", (0.0, 0.0, 200.0, 100.0)),
        GroundedBlock("beta", (0.0, 100.0, 200.0, 200.0)),
    ]

    mean, cleared = localisation(blocks, page, Verifier(["alpha", "zzzzz"]))

    assert cleared == 0.5
    assert 0.0 < mean < 1.0


def test_the_largest_rectangles_are_the_ones_scored(page: Path) -> None:
    """`limit` samples by area, because the biggest blocks carry most of the page's text and
    a page can hold more rectangles than there is time to verify."""
    verifier = Verifier(["big"])
    blocks = [
        GroundedBlock("small", (0.0, 0.0, 20.0, 10.0)),
        GroundedBlock("big", (0.0, 20.0, 300.0, 150.0)),
    ]

    mean, _ = localisation(blocks, page, verifier, limit=1)

    assert verifier.calls == 1
    assert mean == pytest.approx(1.0)


def test_a_verifier_that_cannot_read_the_crop_scores_zero_rather_than_raising(
    page: Path,
) -> None:
    """Arabic handwriting is the real case: the crop is legible to a person and not to the
    reference engine, and the run has to continue and say so."""

    class Refuses(Verifier):
        def recognise(self, images, *, language=None):  # type: ignore[no-untyped-def]
            raise ValueError("cannot read this")

    mean, cleared = localisation([GroundedBlock("x", (0.0, 0.0, 100.0, 50.0))], page, Refuses([]))

    assert mean == 0.0
    assert cleared == 0.0


# ----------------------------------------------------------------- the whole score ---


def test_text_without_geometry_scores_zero_on_every_grounding_measure(page: Path) -> None:
    """The measured shape of the engine that won the previous round on accuracy.

    It returns blocks, so it is not a failure to read; it returns no rectangles, so it is a
    total failure to address, and the gate now says so in a number instead of a footnote.
    """
    case = case_for(page, "alpha beta")
    score = score_grounding(
        [GroundedBlock("alpha beta")], case, Verifier(["alpha beta"]), width=WIDTH, height=HEIGHT
    )

    assert score.blocks == 1
    assert score.boxed == 0
    assert (score.valid, score.localisation, score.well_grounded, score.coverage) == (
        0.0,
        0.0,
        0.0,
        0.0,
    )


def test_a_well_grounded_page_scores_one_throughout(page: Path) -> None:
    case = case_for(page, "alpha beta")
    score = score_grounding(
        [GroundedBlock("alpha beta", (10.0, 10.0, 200.0, 60.0))],
        case,
        Verifier(["alpha beta"]),
        width=WIDTH,
        height=HEIGHT,
    )

    assert score.boxed == 1
    assert score.valid == 1.0
    assert score.localisation == 1.0
    assert score.well_grounded == 1.0
    assert score.coverage == 1.0
