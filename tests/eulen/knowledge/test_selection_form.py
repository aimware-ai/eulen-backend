"""`knowledge.text.selection_form` and `selection_spans`: whether text a student selected in a
PDF viewer is in their file's stored text (§16.1).

The two strings are the same words drawn from the same page by two extractors, so they differ
in white space, line-end hyphenation, ligatures, quotation marks and invisible characters — and
in nothing else. Each tolerance is a test here, and so is each thing that must still refuse:
another word, another letter, another case, another dash.
"""

from __future__ import annotations

import pytest

from eulen.knowledge.text import comparable, selection_form, selection_spans

STORED = (
    "Ribosomes translate messenger RNA into protein. The \ufb01rst step, initi-\n"
    "ation, needs the small subunit\u2019s \u201ccap\u201d."
)


def _matched(haystack: str, needle: str) -> list[str]:
    return [haystack[start:end] for start, end in selection_spans(haystack, needle)]


def test_an_exact_selection_is_its_own_span() -> None:
    assert _matched(STORED, "translate messenger RNA") == ["translate messenger RNA"]


@pytest.mark.parametrize(
    "selection",
    [
        # White space: a line break for a space, runs of spaces, a space inside a glyph run.
        "Ribosomes translate\nmessenger  RNA",
        "Ribo somes translate messenger RNA",
        "Ribosomestranslate messenger RNA",
    ],
)
def test_white_space_does_not_decide(selection: str) -> None:
    assert _matched(STORED, selection) == ["Ribosomes translate messenger RNA"]


def test_a_line_end_hyphen_on_either_side_does_not_decide() -> None:
    # The file keeps the line-end hyphen; the viewer joined the word.
    assert _matched(STORED, "step, initiation, needs") == ["step, initi-\nation, needs"]
    # The viewer kept a line-end hyphen the stored text had joined.
    assert _matched("the translation begins", "transla-\ntion begins") == ["translation begins"]
    # A Unicode hyphen, a non-breaking one and a soft one are hyphens too.
    assert _matched("well\u2011known fact", "well-known fact") == ["well\u2011known fact"]
    assert _matched("trans\u00adla\u00adtion", "translation") == ["trans\u00adla\u00adtion"]


def test_a_ligature_matches_its_letters_in_both_directions() -> None:
    assert _matched(STORED, "The first step") == ["The \ufb01rst step"]
    assert _matched("The first step", "The \ufb01rst step") == ["The first step"]


def test_curly_quotation_marks_match_straight_ones() -> None:
    assert _matched(STORED, 'small subunit\'s "cap"') == ["small subunit\u2019s \u201ccap\u201d"]


def test_arabic_presentation_forms_and_the_tatweel_match_the_letters() -> None:
    stored = "\u0642\u0627\u0644 \u0627\u0644\u0637\u0627\u0644\u0628 \u064a\u0642\u0631\u0623"
    # The same two words as a viewer may give them: each letter as its contextual presentation
    # form, and the second word drawn long with the tatweel.
    selected = "\ufe8d\ufedf\ufec4\ufe8e\ufedf\ufe90 \u064a\u0640\u0642\u0631\u0623"
    expected = "\u0627\u0644\u0637\u0627\u0644\u0628 \u064a\u0642\u0631\u0623"
    assert _matched(stored, selected) == [expected]


@pytest.mark.parametrize(
    "selection",
    [
        "Ribosomes transcribe messenger RNA",  # another word
        "ribosomes translate messenger RNA",  # another case
        "into protein \u2013 The",  # a dash the file does not have
        "translate messenger RNA into proteins",  # one letter more
    ],
)
def test_anything_but_the_same_characters_in_order_is_not_found(selection: str) -> None:
    assert selection_spans(STORED, selection) == ()


@pytest.mark.parametrize("selection", ["", "   \n\t", "- \u2010 -", "\u200b\u200e"])
def test_a_selection_of_nothing_occurs_nowhere(selection: str) -> None:
    """Otherwise it would match at every position, and anything would be "in the file"."""
    assert selection_spans(STORED, selection) == ()


def test_every_occurrence_is_reported_in_order() -> None:
    assert selection_spans("cell. A cell. The cell.", "cell") == ((0, 4), (8, 12), (18, 22))


def test_the_citation_check_is_not_widened() -> None:
    """`comparable` keeps §10.12's literal guarantee: a ligature is not its letters there."""
    assert comparable("\ufb01rst") != comparable("first")
    assert selection_form("\ufb01rst") == selection_form("first")
