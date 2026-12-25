"""`titles.clean`, against the degenerate strings that reach a rendered column (§18.3).

The harness evaluation executed all nine of the cases below against the previous
implementation and found **every control and directional character retained in the stored
title** (`docs/evaluations/dossier/deepseek-harness.md` §3.2, P8). A title is stored once, shown to
whoever reads the thread, and — in a shared thread (§16.5) — shown to people who did not type it, so
this is the one place in the turn's post-processing where "it came from the model" is not an
excuse for rendering it raw.

The other half of the file matters just as much: a normaliser that is too eager is a
normaliser that rewrites Arabic. `deepseek-harness` strips the directional *marks*, and its own
rule was rejected here on exactly that ground (`docs/evaluations/dossier/deepseek-harness.md` §2,
R19).
"""

from __future__ import annotations

import pytest

from eulen.chat import titles

# ------------------------------------------------------------------- what must not survive ---


@pytest.mark.parametrize(
    ("raw", "removed"),
    [
        ("first line\nsecond line", "\n"),
        ("a tab\there", "\t"),
        ("esc \x1b[31mred\x1b[0m", "\x1b"),
        ("carriage\r\nreturn", "\r"),
        ("nul\x00byte", "\x00"),
        ("bell\x07", "\x07"),
        ("c1\x85control", "\x85"),
        ("del\x7f", "\x7f"),
        ("right-to-left \u202eevil", "\u202e"),
        ("override \u202dhere", "\u202d"),
        ("embed \u202apush", "\u202a"),
        ("pop \u202c", "\u202c"),
        ("isolate \u2066wrapped\u2069", "\u2066"),
        ("\u2067rl isolate\u2068", "\u2067"),
        ("zero\u200bwidth", "\u200b"),
        ("word\u2060joiner", "\u2060"),
        ("\ufeffbyte order mark", "\ufeff"),
    ],
)
def test_no_control_or_invisible_character_is_stored(raw: str, removed: str) -> None:
    """Every character P8 found retained, and the whole class each one belongs to."""
    cleaned = titles.safe(raw)

    assert removed not in cleaned
    assert all(character.isprintable() or character == " " for character in cleaned), repr(cleaned)


def test_a_multi_line_answer_becomes_one_line() -> None:
    """The column is rendered on one line; an instruction is not a guarantee (§18.3).

    A model that answers a one-line request with a line of prose and a blank line under it
    would otherwise store a value the client renders as two, which is how a title overflows
    the row it sits in.
    """
    assert titles.safe("Titration curves\n\nand pH") == "Titration curves and pH"


def test_a_title_of_nothing_but_controls_is_unusable() -> None:
    """`None`, never an empty string: an untitled thread is honest, a blank name is not."""
    assert titles.clean("\x00\x1b\u202e\u200b") is None
    assert titles.clean("   \n\t  ") is None
    assert titles.clean("\u200f \u200c") is None


def test_non_breaking_spaces_fold_like_ordinary_whitespace() -> None:
    """A title whose words cannot wrap where they should is a title that breaks a layout.

    `U+00A0` is `Zs`, not a control, so nothing else in this module would have touched it.
    """
    assert titles.safe("a\u00a0b") == "a b"


# ---------------------------------------------------------------- what must be left alone ---


def test_the_directional_marks_arabic_needs_are_kept() -> None:
    """LRM, RLM and ALM are display *fixes*, not overrides, and Arabic output uses them.

    R19 measured two of 981 real Arabic answers carrying one, and rejected the reference
    implementation's rule on this ground: stripping them damages the language this product
    is half written in, to remove a hazard they do not create.
    """
    for mark in ("\u200e", "\u200f", "\u061c"):
        assert mark in titles.safe(f"مرحبا{mark}world")


def test_the_joiners_are_kept_because_they_change_what_a_word_says() -> None:
    """ZWNJ decides whether Arabic-script letters ligate, so removing one misspells a word."""
    for joiner in ("\u200c", "\u200d"):
        assert joiner in titles.safe(f"می{joiner}رود")


def test_letters_punctuation_and_emoji_are_all_text() -> None:
    """Nothing beyond the unsafe set is rewritten, in either script or either numeral system."""
    assert titles.safe("مذاكرة الرياضيات ١٢٣") == "مذاكرة الرياضيات ١٢٣"
    assert titles.safe("Chem 101: exam prep") == "Chem 101: exam prep"
    assert titles.safe("Stats review 📊") == "Stats review 📊"


# ----------------------------------------------------------------- §18.3's other rules ---


def test_quoting_prefixes_and_trailing_punctuation_are_still_stripped() -> None:
    """The rules that predate the normaliser, unchanged — it runs before them, not over them.

    Both languages, because the instruction asks for a title *in the language the student is
    writing in* (§18.3, §22.3): a rule that only knew the English spelling of `Title:` would
    store the one thing the instruction asked the model not to write, and the Arabic question
    mark is the counterpart of the `?` the list already carried.
    """
    assert titles.clean('"Titration curves"') == "Titration curves"
    assert titles.clean("Title: Titration curves") == "Titration curves"
    assert titles.clean("tItLe: Titration curves") == "Titration curves"
    assert titles.clean("Titration curves.") == "Titration curves"
    assert titles.clean("عنوان: منحنى المعايرة.") == "منحنى المعايرة"
    assert titles.clean("ما هو منحنى المعايرة؟") == "ما هو منحنى المعايرة"


def test_the_length_ceiling_still_binds() -> None:
    """A model that ignored "at most six words" must not write a paragraph into the column."""
    cleaned = titles.clean("word " * 40)

    assert cleaned is not None
    assert len(cleaned) <= titles.MAX_TITLE_LENGTH


def test_normalising_happens_before_the_rules_that_read_the_string() -> None:
    """Order is load-bearing, and this is the case that shows it.

    A bidi override sits *inside* the quoting, so a rule that trimmed quotes first would be
    deciding where the title ends using a character that lies about where it ends. The
    override is gone before the trim, and the quotes around it still come off.
    """
    assert titles.clean('"Titration\u202ecurves"') == "Titrationcurves"
