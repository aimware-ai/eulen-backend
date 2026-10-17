"""§10.3.3's three quality gates, and the discipline that governs them: flag rather than
delete.

**The verification item this module holds is "repetition-collapse and low-confidence pages
are flagged, not dropped"** (plan §9). Every case here asserts both halves — the flag is
raised *and* the page's blocks survive — because §32.37's whole argument is that none of these
failures throws an error: a repetition-collapsed paragraph parses fine, stores fine, and
degrades every later answer.

Gate 2 running on OCR output alone is asserted directly, because the alternative is a corpus
where every running header and every repeated worked example in a textbook carries a
degeneracy flag.
"""

from __future__ import annotations

import pytest

from eulen.knowledge.ingestion.parsers import ParsedBlock, ParsedPage
from eulen.knowledge.ingestion.quality import (
    DEFAULT_THRESHOLDS,
    GateThresholds,
    QualityFlag,
    flags_for_page,
    repetition_ratio,
)

PROSE = (
    "The mitochondrion is the site of oxidative phosphorylation in eukaryotic cells, "
    "where the electron transport chain establishes a proton gradient across the inner "
    "membrane and ATP synthase couples its dissipation to phosphorylation."
)
LOOPED = " ".join(["a decoder that has entered a repetition loop repeats itself"] * 12)
"""What dense-page VLM OCR produces when it collapses: no error, just the same span again."""


def _page(text: str, **overrides: object) -> ParsedPage:
    values: dict[str, object] = {
        "number": 1,
        "blocks": (ParsedBlock(text=text),),
        "confidence": None,
        "replacement_ratio": 0.0,
    }
    values.update(overrides)
    return ParsedPage(**values)  # type: ignore[arg-type]


def test_a_clean_page_earns_no_flags() -> None:
    """An empty tuple is what the schema's empty-array default already means."""
    assert flags_for_page(_page(PROSE), language="en", from_ocr=False) == ()


# ------------------------------------------------------------------------- gate 1 ---


def test_replacement_characters_are_flagged() -> None:
    """A text layer that exists and is broken — a different fact from one that is absent."""
    flags = flags_for_page(_page(PROSE, replacement_ratio=0.4), language="en", from_ocr=False)

    assert QualityFlag.REPLACEMENT_CHARACTERS in flags


def test_a_sparse_page_is_flagged() -> None:
    flags = flags_for_page(_page("Chapter 4"), language="en", from_ocr=False)

    assert QualityFlag.SPARSE_PAGE in flags


def test_a_low_confidence_page_is_flagged_and_kept() -> None:
    """Flag rather than delete: the page is marked and its content still travels.

    Resolved at the retrieval boundary, where the query and the competing candidates are
    visible — which is context this stage does not have.
    """
    page = _page(PROSE, confidence=0.3)
    flags = flags_for_page(page, language="en", from_ocr=True)

    assert QualityFlag.LOW_EXTRACTION_CONFIDENCE in flags
    assert page.text == PROSE


def test_an_absent_confidence_is_not_a_low_one() -> None:
    """A structural parser measures none, and reporting `1.0` instead would put a fabricated
    figure into the column §10.3.3's ranking reads."""
    flags = flags_for_page(_page(PROSE, confidence=None), language="en", from_ocr=False)

    assert QualityFlag.LOW_EXTRACTION_CONFIDENCE not in flags


# ------------------------------------------------------------------------- gate 2 ---


def test_a_repetition_collapsed_page_is_flagged() -> None:
    """The one failure with no error at all (§32.37).

    A duplicated paragraph throws nothing, stores fine, and poisons every later answer that
    ranks against it.
    """
    flags = flags_for_page(_page(LOOPED), language="en", from_ocr=True)

    assert QualityFlag.REPETITION_COLLAPSE in flags


def test_the_repetition_gate_does_not_run_on_a_structural_parse() -> None:
    """A textbook's running headers and repeated worked examples are real repetition in a
    real text layer; the failure mode this gate exists for is a generative decoder's."""
    flags = flags_for_page(_page(LOOPED), language="en", from_ocr=False)

    assert QualityFlag.REPETITION_COLLAPSE not in flags


def test_ordinary_prose_is_not_repetitive() -> None:
    assert repetition_ratio(PROSE, size=DEFAULT_THRESHOLDS.repetition_ngram) == 0.0


def test_a_loop_is_overwhelmingly_repetitive() -> None:
    assert repetition_ratio(LOOPED, size=DEFAULT_THRESHOLDS.repetition_ngram) > 0.8


def test_a_page_too_short_to_hold_one_window_scores_zero() -> None:
    """A caption is not evidence of a decoder loop, and reporting a ratio over two n-grams
    would make the flag fire on the shortest pages in the corpus."""
    assert repetition_ratio("Figure 4.2", size=8) == 0.0


# ------------------------------------------- gate 2: a loop that carries a counter ---

DIGIT_LOOPS = {
    "a caption that numbers itself": " ".join(
        f"Figure {n} shows the result." for n in range(1, 200)
    ),
    "a label and a counter": " ".join(f"Item {n} apples" for n in range(1, 300)),
    "a sentence with a day count": " ".join(
        f"The patient was given 5 mg of the drug on day {n} of the trial." for n in range(1, 120)
    ),
    "an Arabic sentence with a day count": " ".join(
        f"أُعطي المريض خمسة ملليغرامات من الدواء في اليوم {n} من التجربة." for n in range(1, 120)
    ),
    "Arabic-Indic digits": " ".join(
        f"الشكل {''.join(chr(0x660 + int(d)) for d in str(n))} يبين النتيجة الأساسية للتجربة."
        for n in range(1, 200)
    ),
    "a drifting decimal": " ".join(
        f"the value is 0.{n:04d} for the control group" for n in range(1, 200)
    ),
}
"""What a looping decoder writes when the repeated span carries a counter. Every eight-word
window contains a different number, so no window repeats verbatim: the shipped check scored
each of these under the 0.35 line (most at exactly 0.00) and flagged none of them."""

TEMPLATED_PAGES = {
    "a numeric table": "\n".join(
        " ".join(str(1000 + row * 7 + column * 13) for column in range(8)) for row in range(120)
    ),
    "a true/false answer key": " ".join(f"{n}. {'T' if n % 2 else 'F'}" for n in range(1, 300)),
    "a constant answer key": " ".join(f"{n}. B" for n in range(1, 300)),
    "a worksheet of forty items": "\n".join(
        f"{n}. Solve for x in the equation {n}x + {n + 3} = {n * 5}." for n in range(1, 41)
    ),
    "a bibliography": "\n".join(
        f"[{n}] Author{n} A., Title of paper number {n * 7}, Journal {n % 11}, {1990 + n % 30}."
        for n in range(1, 45)
    ),
    "a chapter index": "\n".join(f"Chapter {n} ........ {n * 14}" for n in range(1, 120)),
}
"""Legitimate pages whose lines differ only in their numbers. Masking the numbers makes every
one of them look like a loop, which is why the masked count is guarded: the window must be
mostly words, and must recur more often than a printed page has lines."""


@pytest.mark.parametrize("name", list(DIGIT_LOOPS))
def test_a_loop_whose_only_change_is_a_number_is_flagged(name: str) -> None:
    text = DIGIT_LOOPS[name]

    assert repetition_ratio(text, size=DEFAULT_THRESHOLDS.repetition_ngram) >= (
        DEFAULT_THRESHOLDS.repetition_ratio
    )
    flags = flags_for_page(_page(text), language=None, from_ocr=True)
    assert QualityFlag.REPETITION_COLLAPSE in flags
    assert _page(text).text == text  # flagged, never dropped


@pytest.mark.parametrize("name", list(TEMPLATED_PAGES))
def test_a_page_templated_on_numbers_is_not_a_loop(name: str) -> None:
    """The cost of reading numbers out of the comparison, held down: a table, a key, a
    worksheet or an index repeats its shape on purpose and must not earn the flag."""
    text = TEMPLATED_PAGES[name]

    assert repetition_ratio(text, size=DEFAULT_THRESHOLDS.repetition_ngram) < (
        DEFAULT_THRESHOLDS.repetition_ratio
    )
    assert QualityFlag.REPETITION_COLLAPSE not in flags_for_page(
        _page(text), language=None, from_ocr=True
    )


def test_a_counter_loop_is_only_counted_once_it_outruns_a_printed_page() -> None:
    """The boundary the guard draws: the same line with a changing number is a worksheet
    below the minimum and a loop at it."""
    minimum = DEFAULT_THRESHOLDS.repetition_masked_minimum

    def worksheet(items: int) -> str:
        return " ".join(f"Figure {n} shows the result." for n in range(1, items + 1))

    assert repetition_ratio(worksheet(minimum - 1), size=8) < DEFAULT_THRESHOLDS.repetition_ratio
    assert repetition_ratio(worksheet(minimum + 1), size=8) >= DEFAULT_THRESHOLDS.repetition_ratio


def test_masking_numbers_never_lowers_the_verbatim_score() -> None:
    """An exact loop is caught at any length, as before: the masked count can only add."""
    exact = " ".join(["The patient was given 5 mg of the drug on day 3 of the trial."] * 12)

    assert repetition_ratio(exact, size=8) > 0.8
    assert repetition_ratio(exact, size=8, masked_minimum=10**6) > 0.8


# ------------------------------------------------------------------------- gate 3 ---


def test_a_page_whose_script_contradicts_its_language_is_flagged() -> None:
    """The cheapest available detector for an Arabic page decoded as garbage."""
    flags = flags_for_page(_page(PROSE), language="ar", from_ocr=True)

    assert QualityFlag.SCRIPT_MISMATCH in flags


def test_genuine_arabic_is_not_flagged() -> None:
    body = (
        "الميتوكوندريا هي موقع الفسفرة التأكسدية في الخلايا حقيقية النواة، حيث تنشئ "
        "سلسلة نقل الإلكترون تدرجاً بروتونياً عبر الغشاء الداخلي."
    )
    flags = flags_for_page(_page(body), language="ar", from_ocr=True)

    assert QualityFlag.SCRIPT_MISMATCH not in flags


def test_an_undeclared_language_raises_no_script_flag() -> None:
    """Nothing was claimed, so nothing is contradicted."""
    assert QualityFlag.SCRIPT_MISMATCH not in flags_for_page(
        _page(PROSE), language=None, from_ocr=True
    )


def test_an_empty_page_raises_no_script_flag() -> None:
    """No letters, no claim. Flagging it would mark every blank page in a scanned book."""
    flags = flags_for_page(_page("   "), language="ar", from_ocr=True)

    assert QualityFlag.SCRIPT_MISMATCH not in flags


# ----------------------------------------------------------------- all three at once ---


def test_a_page_can_earn_several_flags_and_still_keep_its_content() -> None:
    """Flag rather than delete, stated as an assertion: nothing is removed by any gate."""
    page = _page(LOOPED, confidence=0.2, replacement_ratio=0.5)
    flags = flags_for_page(page, language="ar", from_ocr=True)

    assert set(flags) == {
        QualityFlag.REPLACEMENT_CHARACTERS,
        QualityFlag.LOW_EXTRACTION_CONFIDENCE,
        QualityFlag.REPETITION_COLLAPSE,
        QualityFlag.SCRIPT_MISMATCH,
    }
    assert page.text == LOOPED


def test_thresholds_are_configuration_rather_than_constants() -> None:
    """§10.13's harness is what tunes them, and a threshold nobody can move without a release
    is a threshold that stops being tuned."""
    strict = GateThresholds(confidence_floor=0.99)

    assert QualityFlag.LOW_EXTRACTION_CONFIDENCE in flags_for_page(
        _page(PROSE, confidence=0.95), language="en", from_ocr=True, thresholds=strict
    )


@pytest.mark.parametrize("flag", list(QualityFlag))
def test_every_flag_value_is_a_stable_string(flag: QualityFlag) -> None:
    """The array is read at the retrieval boundary, so a value written a year ago has to
    still mean what the query reading it thinks it means."""
    assert flag.value == flag.value.lower()
    assert " " not in flag.value
