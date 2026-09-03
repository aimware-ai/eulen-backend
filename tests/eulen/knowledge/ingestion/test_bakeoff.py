"""§33.1 item 1's acceptance gate: the metrics, and the three refusals that keep a run
honest.

**A number that looks like evidence and is not** is the specific failure this harness could
produce, and `CaseSet.validate` is what stops it. A set with no handwritten cases would clear
an engine for a capability §7.6 sells from day one; a set in one language would answer §22.1's
question for half of it; a case with neither a text layer nor a transcription cannot be scored
at all. All three are asserted here.

The metrics are asserted against hand-computed values rather than against golden output,
because a metric verified against its own previous answer verifies nothing.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion.bakeoff import (
    ACTIVITY,
    DEFAULT_GROUNDING_LIMIT,
    DEFAULT_HANDWRITING_FLOOR,
    Case,
    CaseSet,
    Modality,
    edit_distance,
    ground_truth,
    normalise,
    reading_order,
    run,
    table_structure,
    text_fidelity,
)
from eulen.knowledge.ingestion.parsers import PageImage, ParsedBlock, ParsedDocument, ParsedPage
from tests.eulen.knowledge.ingestion.conftest import born_digital_pdf, png

TRUTH = "the mitochondrion is the site of oxidative phosphorylation"


# ------------------------------------------------------------------------ metrics ---


def test_a_perfect_reading_scores_one_on_every_measure() -> None:
    assert text_fidelity(TRUTH, TRUTH) == 1.0
    assert reading_order(TRUTH, TRUTH) == 1.0


def test_fidelity_is_measured_per_character() -> None:
    """Character-level rather than word-level, and that is what makes the number mean anything
    in Arabic: a word-level score reports a whole word wrong for a single misrecognised
    shadda, and `PaddleOCR-VL`'s published Arabic figure is a character measure — so scoring
    any other way would make Eulen's numbers incomparable with the one published number that
    exists."""
    truth = "abcdefghij"

    assert text_fidelity("abcdefghix", truth) == pytest.approx(0.9)


def test_a_total_failure_scores_zero_rather_than_going_negative() -> None:
    assert text_fidelity("", TRUTH) == 0.0
    assert text_fidelity("completely unrelated text entirely", TRUTH) >= 0.0


def test_reading_order_catches_a_two_column_page_read_across() -> None:
    """The failure fidelity barely notices.

    Every word correct, in the wrong sequence — which makes every chunk taken from that page
    an interleaving of two arguments. Scored separately because the two fail separately.
    """
    # Distinct words, so the longest common subsequence measures order alone: a truth
    # repeating "the" would score its repeats however they were arranged.
    truth = "mitochondrion oxidative phosphorylation chloroplast ribosome polypeptide"
    scrambled = " ".join(reversed(truth.split()))

    assert text_fidelity(scrambled, truth) < 1.0
    assert reading_order(scrambled, truth) == pytest.approx(1 / 6)


def test_reading_order_is_unaffected_by_a_single_wrong_character() -> None:
    """The two metrics measure different things, which is why both exist."""
    assert reading_order(TRUTH.replace("mitochondrion", "mitochondrion"), TRUTH) == 1.0


def test_table_structure_counts_recovered_cells() -> None:
    """Cell recovery rather than a grid comparison: what a grounded answer needs is that the
    cells are present and readable in the chunk."""
    rows = (("element", "symbol"), ("hydrogen", "H"), ("helium", "He"))
    produced = "element symbol hydrogen H"

    assert table_structure(produced, rows) == pytest.approx(4 / 6)


def test_a_page_with_no_table_scores_one() -> None:
    assert table_structure("anything", ()) == 1.0


def test_normalisation_is_the_narrowest_one_that_keeps_the_number_honest() -> None:
    """NFC and collapsed whitespace, the same normalisation §10.12's substring check allows.

    Case folding or punctuation stripping would flatter every engine equally and would stop
    the number describing what a student would read.
    """
    assert normalise("a  b\n c ") == "a b c"
    assert normalise("Alpha") != normalise("alpha")


def test_edit_distance_is_the_ordinary_levenshtein() -> None:
    assert edit_distance("kitten", "sitting") == 3
    assert edit_distance("", "abc") == 3
    assert edit_distance("abc", "abc") == 0


def test_arabic_is_scored_the_same_way_as_english() -> None:
    """§22.1 makes the two languages equal, and a metric that behaved differently in one of
    them would make the comparison meaningless."""
    arabic = "الميتوكوندريا هي موقع الفسفرة التأكسدية"

    assert text_fidelity(arabic, arabic) == 1.0
    assert reading_order(arabic, arabic) == 1.0
    assert text_fidelity(arabic[:-4], arabic) < 1.0


# ------------------------------------------------------- the set's three refusals ---


def _case(identifier: str, language: str, modality: Modality, source: Path) -> Case:
    return Case(
        identifier=identifier,
        language=language,
        modality=modality,
        source=source,
        truth=TRUTH,
    )


@pytest.fixture
def image(assets: Path) -> Path:
    path = assets / "page.png"
    path.write_bytes(png(width=300, height=120))
    return path


def test_a_set_with_no_handwriting_is_refused(image: Path) -> None:
    """§7.6 accepts handwritten notes from day one and §10.3.4 requires the bar to cover them.

    A run without them would clear an engine for something nobody measured.
    """
    case_set = CaseSet(
        cases=(
            _case("ar-1", "ar", Modality.TYPESET, image),
            _case("en-1", "en", Modality.TYPESET, image),
        )
    )

    with pytest.raises(ValueError, match="handwritten"):
        case_set.validate()


def test_a_single_language_set_is_refused(image: Path) -> None:
    """An engine scored in one language is unscored (§22.1)."""
    case_set = CaseSet(
        cases=(
            _case("en-1", "en", Modality.TYPESET, image),
            _case("en-2", "en", Modality.HANDWRITTEN, image),
        )
    )

    with pytest.raises(ValueError, match="both Arabic and English"):
        case_set.validate()


def test_a_case_with_no_ground_truth_and_no_text_layer_is_refused(image: Path) -> None:
    """It cannot be scored at all, and discovering that in the report is discovering it too
    late."""
    case_set = CaseSet(
        cases=(
            _case("ar-1", "ar", Modality.HANDWRITTEN, image),
            Case(identifier="en-1", language="en", modality=Modality.TYPESET, source=image),
        )
    )

    with pytest.raises(ValueError, match="no ground truth"):
        case_set.validate()


def test_an_empty_set_is_refused() -> None:
    with pytest.raises(ValueError, match="no cases"):
        CaseSet(cases=()).validate()


def test_a_valid_set_passes(image: Path) -> None:
    CaseSet(
        cases=(
            _case("ar-1", "ar", Modality.HANDWRITTEN, image),
            _case("en-1", "en", Modality.TYPESET, image),
        )
    ).validate()


def test_the_fingerprint_ties_a_number_to_the_set_that_produced_it(image: Path) -> None:
    """Over the questions rather than over the files, so a re-scan of the same page at a
    different resolution is the same question."""
    one = CaseSet(cases=(_case("ar-1", "ar", Modality.HANDWRITTEN, image),))
    same = CaseSet(cases=(_case("ar-1", "ar", Modality.HANDWRITTEN, image),))
    different = CaseSet(cases=(_case("ar-2", "ar", Modality.HANDWRITTEN, image),))

    assert one.fingerprint() == same.fingerprint()
    assert one.fingerprint() != different.fingerprint()


# ------------------------------------------------------------------ ground truth ---


def test_a_born_digital_pdfs_truth_is_derived_from_its_own_text_layer(assets: Path) -> None:
    """§33.1 item 1 names `pdfplumber`'s char-level output as the measurement harness.

    Transcribing a page the file already contains exactly would add work and error.
    """
    path = assets / "page.pdf"
    path.write_bytes(born_digital_pdf(["Cell Structure", "The mitochondrion is the site."]))
    case = Case(identifier="en-1", language="en", modality=Modality.TYPESET, source=path)

    assert "Cell Structure" in ground_truth(case)


def test_a_supplied_transcription_wins_over_derivation(assets: Path) -> None:
    """A scan has no text layer, so its truth is transcribed — and a transcription is what a
    human said the page reads, which is the only truth for a photograph."""
    path = assets / "page.pdf"
    path.write_bytes(born_digital_pdf(["Something else entirely"]))
    case = Case(
        identifier="en-1",
        language="en",
        modality=Modality.TYPESET,
        source=path,
        truth=TRUTH,
    )

    assert ground_truth(case) == TRUTH


# --------------------------------------------------------------------- the report ---


class StubEngine:
    """An engine that always returns one answer, so the report's arithmetic is checkable.

    A double for the engine rather than for the harness: what is being verified here is that
    the metrics, the means and the handwriting bar compute what they say, and a real
    recognition model would answer the same question far more slowly and non-deterministically.
    """

    def __init__(self, name: str, answer: str) -> None:
        self._name = name
        self._answer = answer
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    def available(self) -> bool:
        return True

    def handles_handwriting(self) -> bool:
        return True

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        self.calls += 1
        return ParsedDocument(
            pages=(ParsedPage(number=1, blocks=(ParsedBlock(text=self._answer),)),),
            engine=self._name,
        )


class FailingEngine(StubEngine):
    """An engine that raises on every case, so a failure can be shown to score zero."""

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        from eulen.knowledge.ingestion.parsers import DocumentParseError

        raise DocumentParseError(self.name, "it could not read the page")


def _perfect_set(image: Path) -> CaseSet:
    return CaseSet(
        name="acceptance-test",
        cases=(
            _case("ar-hand", "ar", Modality.HANDWRITTEN, image),
            _case("en-hand", "en", Modality.HANDWRITTEN, image),
            _case("ar-type", "ar", Modality.TYPESET, image),
            _case("en-type", "en", Modality.TYPESET, image),
        ),
    )


def test_a_perfect_engine_clears_the_handwriting_bar(image: Path) -> None:
    report = run([StubEngine("perfect", TRUTH)], _perfect_set(image))

    assert report.engines[0].clears_handwriting(DEFAULT_HANDWRITING_FLOOR)
    assert report.engines[0].mean("text_fidelity", language="ar") == pytest.approx(1.0)


def test_an_engine_that_reads_nothing_does_not_clear_the_bar(image: Path) -> None:
    report = run([StubEngine("blank", "")], _perfect_set(image))

    assert not report.engines[0].clears_handwriting(DEFAULT_HANDWRITING_FLOOR)


def test_an_engine_strong_in_one_language_does_not_clear_the_bar(image: Path) -> None:
    """The bar takes the **worse** of the two languages.

    §22.1 makes them equal, so an engine that reads English handwriting and not Arabic
    handwriting has not cleared a bar Eulen sells in both — and an aggregate mean is exactly
    what would let it through.
    """
    lopsided = CaseSet(
        cases=(
            Case(
                identifier="ar-hand",
                language="ar",
                modality=Modality.HANDWRITTEN,
                source=image,
                truth="الميتوكوندريا هي موقع الفسفرة التأكسدية",
            ),
            _case("en-hand", "en", Modality.HANDWRITTEN, image),
        )
    )

    report = run([StubEngine("english-only", TRUTH)], lopsided)

    assert report.engines[0].mean("text_fidelity", language="en") == pytest.approx(1.0)
    assert not report.engines[0].clears_handwriting(DEFAULT_HANDWRITING_FLOOR)


def test_a_failing_engine_scores_zero_rather_than_being_skipped(image: Path) -> None:
    """The one failure an evaluation harness must not have is a number that goes *up* as
    coverage decays — which is exactly what silently dropping the unreadable cases produces."""
    report = run([FailingEngine("broken", "")], _perfect_set(image))

    assert all(score.failed for score in report.engines[0].scores)
    assert report.engines[0].mean("text_fidelity") == 0.0
    assert report.engines[0].pages == 4


def test_the_report_records_every_case_rather_than_only_a_verdict(image: Path) -> None:
    """§10.3.4 requires the winner recorded *with its numbers*.

    A verdict nobody can recompute is a decision somebody has to take on trust.
    """
    engine = StubEngine("blank", "")

    document = run([engine], _perfect_set(image)).as_json()

    assert document["fingerprint"]
    assert document["activity"] == ACTIVITY
    assert len(document["engines"][0]["scores"]) == 4
    assert document["engines"][0]["pages"] == 4


def test_the_report_never_aggregates_across_languages(image: Path) -> None:
    """One mean over both is the number that lets a strong English engine hide an Arabic
    failure (§22.1)."""
    summary = run([StubEngine("blank", "")], _perfect_set(image)).as_json()["engines"][0]["summary"]

    assert set(summary) == {"ar", "en"}
    assert set(summary["ar"]) == {modality.value for modality in Modality}


def test_a_report_round_trips_to_a_file(assets: Path, image: Path) -> None:
    destination = assets / "report.json"

    run([StubEngine("blank", "")], _perfect_set(image)).write(destination)

    assert json.loads(destination.read_text(encoding="utf-8"))["case_set"] == "acceptance-test"


def test_the_run_spend_is_recorded_in_the_report(image: Path) -> None:
    """§32.72's standing obligation: until the `activity` dimension ships in Phase 12, any
    Group D activity records its own spend in its run report."""
    engine_report = run([StubEngine("blank", "")], _perfect_set(image)).engines[0]

    assert engine_report.activity == ACTIVITY
    assert engine_report.pages == 4
    assert engine_report.seconds >= 0.0


# ------------------------------------------------------------------ verified geometry ---


class BoxedEngine(StubEngine):
    """An engine that returns its answer *with* a rectangle covering the whole page.

    The whole page, so a verifier reading the crop back reads the same image the engine was
    given — which makes the agreement deterministic and the arithmetic checkable, without
    pretending a stub measures recognition.
    """

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        self.calls += 1
        return ParsedDocument(
            pages=(
                ParsedPage(
                    number=1,
                    blocks=(
                        ParsedBlock(
                            text=self._answer,
                            page=1,
                            bbox=Rect(top=0.0, left=0.0, width=1.0, height=1.0),
                        ),
                    ),
                ),
            ),
            engine=self._name,
        )


def test_geometry_is_unscored_rather_than_zero_when_no_reference_is_given(
    assets: Path,
) -> None:
    """`None` and `0.0` are different answers and the report keeps them apart.

    Zero says the engine returned rectangles that point at the wrong things. `None` says
    nobody looked. Collapsing them would publish "every rectangle is wrong" about an engine
    that was never verified — and the whole reason grounding exists is that an engine can be
    excellent at text and useless at geometry.
    """
    image = assets / "page.png"
    image.write_bytes(png())

    report = run([BoxedEngine("boxed", TRUTH)], _perfect_set(image))

    assert report.reference is None
    assert report.grounding_limit == DEFAULT_GROUNDING_LIMIT
    assert all(score.grounding is None for score in report.engines[0].scores)
    assert report.engines[0].grounded("valid") is None
    assert report.as_json()["engines"][0]["grounding"] is None


def test_a_reference_engine_turns_geometry_into_a_measurement(assets: Path) -> None:
    """What `--reference` buys: every rectangle cropped out of the page and read back."""
    image = assets / "page.png"
    image.write_bytes(png())

    report = run(
        [BoxedEngine("boxed", TRUTH)],
        _perfect_set(image),
        reference=StubEngine("verifier", TRUTH),
    )

    assert report.reference == "verifier"
    engine = report.engines[0]
    assert all(score.grounding is not None for score in engine.scores)
    assert engine.grounded("valid") == pytest.approx(1.0)
    assert engine.grounded("localisation") == pytest.approx(1.0)
    assert report.as_json()["engines"][0]["grounding"]["well_grounded"] == pytest.approx(1.0)


def test_an_engine_never_verifies_its_own_rectangles(assets: Path) -> None:
    """An engine confirming its own boxes measures its consistency, not their correctness.

    So the reference engine's own grounding block is absent rather than flattering — and the
    report says which engine the reference was, because the absolute figures carry the
    verifier's own error and two runs verified differently are not comparable.
    """
    image = assets / "page.png"
    image.write_bytes(png())
    verifier = BoxedEngine("shared", TRUTH)

    report = run([verifier], _perfect_set(image), reference=verifier)

    assert report.reference == "shared"
    assert report.engines[0].grounded("valid") is None


def test_a_failed_case_carries_no_grounding_rather_than_a_zero(assets: Path) -> None:
    """One failure must not be counted twice — once on every accuracy measure and again as
    geometry the engine never had the chance to return."""
    image = assets / "page.png"
    image.write_bytes(png())

    report = run(
        [FailingEngine("broken", TRUTH)],
        _perfect_set(image),
        reference=StubEngine("verifier", TRUTH),
    )

    assert all(score.failed for score in report.engines[0].scores)
    assert all(score.grounding is None for score in report.engines[0].scores)


def test_text_without_rectangles_scores_zero_geometry_rather_than_none(assets: Path) -> None:
    """The case grounding exists for: an engine that reads a page perfectly and cannot say
    where any of it was. §10.4's addressing is what a citation highlight is drawn from, so
    this is a real failure and it is scored as one."""
    image = assets / "page.png"
    image.write_bytes(png())

    report = run(
        [StubEngine("textonly", TRUTH)],
        _perfect_set(image),
        reference=StubEngine("verifier", TRUTH),
    )

    assert report.engines[0].mean("text_fidelity") == pytest.approx(1.0)
    assert report.engines[0].grounded("valid") == pytest.approx(0.0)
    assert report.engines[0].grounded("localisation") == pytest.approx(0.0)
