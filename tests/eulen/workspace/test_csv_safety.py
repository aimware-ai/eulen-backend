"""CSV injection defence: a field a spreadsheet would evaluate is neutralised (§16.3, §16.4).

**Independent of the formula validator, deliberately.** A CSV has no formula *field* — every
field is text — so the sheet schema's rules never see it, and this module is the only thing
between a model-written card or cell and a live formula in the spreadsheet that opens the file.
Two controls, two mechanisms: if one is bypassed the other still stands.
"""

from __future__ import annotations

import pytest

from eulen.workspace.csv_safety import looks_like_formula, neutralise


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ('=HYPERLINK("http://evil.test","x")', "a live link the student never wrote"),
        ('=WEBSERVICE("http://evil.test")', "a request made when the file opens"),
        ("=1+1", "the plainest formula there is"),
        ("+1+1", "Excel reads a leading + as a formula"),
        ("+cmd|' /C calc'!A0", "the DDE form, prefixed with +"),
        ("=cmd|' /C calc'!A0", "the DDE form"),
        ("@SUM(A1)", "Excel reads a leading @ as a formula"),
        ("\t=1+1", "a leading tab hides the trigger from a reader"),
        ("\r=1+1", "a leading carriage return does the same"),
        ("-1+1", "a leading - that is not a plain number"),
        ("-", "- alone is text, not a number"),
    ],
)
def test_a_field_a_spreadsheet_would_evaluate_is_neutralised(text: str, why: str) -> None:
    """A leading apostrophe is the neutraliser every spreadsheet reads as "show this
    literally", and nothing else in the field is altered."""
    assert looks_like_formula(text), why
    assert neutralise(text) == f"'{text}"


@pytest.mark.parametrize("text", ["-5", "-1.5", "-1.5e3", "-0.25", "-42.0", "0", "1e5", "100%"])
def test_a_number_is_left_exactly_as_it_is(text: str) -> None:
    """`-5` is a number in every spreadsheet; mangling it to `'-5` would turn data into an
    artefact, which is the failure mode this refinement exists to avoid."""
    assert not looks_like_formula(text)
    assert neutralise(text) == text


@pytest.mark.parametrize("text", ["plain", "", "Total 50%", "a_b", "Mitosis"])
def test_ordinary_text_is_left_alone(text: str) -> None:
    assert not looks_like_formula(text)
    assert neutralise(text) == text
