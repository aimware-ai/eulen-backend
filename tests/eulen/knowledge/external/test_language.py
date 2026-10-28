"""§10.7.1's language resolution: a candidate is labelled with the language its own text is
written in, and nothing is dropped for being in a different language from the question (C4).

**What the earlier check got wrong, and what these pin down.** Phase 8's fifth verification item
required that *"Arabic language re-verification suppresses known false positives from both
upstream sources without dropping genuine Arabic results."* The false positives were real — both
records sampled from OpenAlex's `filter=language:ar` on 2026-08-21 were English works ("ggplot2",
and a 2006 paper on electrical impedance tomography), and the first article sampled from a DOAJ
Arabic-designated journal was Indonesian — but the remedy dropped them, and it applied the same
test to every English abstract a provider that publishes no language had stamped with the turn's
language. On the held-out Arabic questions that removed 3 401 of 3 401 PubMed works, 177 of 177
arXiv works and 839 of 855 Crossref works. English scholarship is the ordinary evidence for an
Arabic question; what has to be correct is the *label*, because the label selects the
text-search configuration a candidate is chunked under.

So the same cases now pin the opposite outcome: the English work is kept and labelled `en`, the
genuine Arabic work is kept and labelled `ar`, and the bilingual paper — the shape a naive
threshold gets wrong — stays `ar`.
"""

from __future__ import annotations

import sys

import pytest

from eulen.inference import tokens
from eulen.knowledge.external.language import (
    LATIN_MAJORITY,
    MINIMUM_SAMPLE_LETTERS,
    LanguageResolver,
    latin_ratio,
    letter_count,
    primary,
    script_ratio,
)

# The two records §10.7.1 names, and the DOAJ case beside them.
GGPLOT2 = ("ggplot2", "Elegant graphics for data analysis using the grammar of graphics in R.")
IMPEDANCE = (
    "Electrical impedance tomography",
    "We present a reconstruction algorithm for electrical impedance tomography applied to "
    "biomedical imaging of the human thorax.",
)
INDONESIAN = (
    "Studi Kasus Pendidikan Islam",
    "Penelitian ini bertujuan untuk mengetahui pengaruh model pembelajaran terhadap hasil "
    "belajar siswa di sekolah menengah.",
)

ARABIC_PAPER = (
    "أثر التعليم الإلكتروني على التحصيل الدراسي",
    "هدفت الدراسة إلى معرفة أثر التعليم الإلكتروني في الجامعات الأردنية على تحصيل الطلبة.",
)
BILINGUAL_ARABIC = (
    "الطب البديل / Alternative Medicine",
    "Abstract in English follows. ملخص: تناولت هذه الدراسة الطب البديل واستخداماته السريرية "
    "في المملكة الأردنية الهاشمية خلال عام 2024.",
)
ARABIC_WITH_CITATION_FURNITURE = (
    "التحليل الإحصائي للبيانات التعليمية",
    "تناولت الدراسة التحليل الإحصائي للبيانات التعليمية (Amman, Jordan, 2024) "
    "DOI: 10.1234/example.2024 وقد أظهرت النتائج فروقًا دالة إحصائيًا.",
)
CYRILLIC = ("Исследование образования", "Настоящее исследование посвящено вопросам образования.")


@pytest.fixture
def resolver() -> LanguageResolver:
    """The configured threshold, from `ARABIC_VERIFICATION_RATIO`'s default."""
    return LanguageResolver(arabic_ratio=0.25)


# ------------------------------------------------- the false positives §10.7.1 names ---


@pytest.mark.parametrize(
    ("title", "abstract"),
    [GGPLOT2, IMPEDANCE, INDONESIAN],
    ids=["openalex-ggplot2", "openalex-impedance-tomography", "doaj-indonesian"],
)
def test_the_documented_mislabelled_records_are_relabelled_not_dropped(
    title: str, abstract: str, resolver: LanguageResolver
) -> None:
    """The records that made §10.7.1 mandatory: returned by an Arabic-scoped query, labelled
    Arabic, and not Arabic. Under the principle that retrieval language is not constrained by
    the student's, they are ordinary Latin-script works whose label was wrong — corrected."""
    resolution = resolver.resolve("ar", title=title, abstract=abstract)

    assert resolution.checked
    assert resolution.language == "en"
    assert resolution.relabelled


@pytest.mark.parametrize(
    ("title", "abstract"),
    [ARABIC_PAPER, BILINGUAL_ARABIC, ARABIC_WITH_CITATION_FURNITURE],
    ids=["arabic", "bilingual-arabic", "arabic-with-latin-furniture"],
)
def test_genuine_arabic_results_stay_arabic(
    title: str, abstract: str, resolver: LanguageResolver
) -> None:
    """**The half a naive threshold fails.**

    A genuine Arabic abstract routinely carries Latin script — an English title beside the
    Arabic one, transliterated names, a DOI, a year, a chemical formula — while an English text
    carries essentially no Arabic. A threshold set to require *mostly* Arabic would relabel the
    bilingual paper `en`, which is a real and common shape in Jordanian scholarship.
    """
    resolution = resolver.resolve("ar", title=title, abstract=abstract)

    assert resolution.checked
    assert resolution.language == "ar"
    assert not resolution.relabelled


def test_an_english_abstract_stamped_with_the_questions_language_is_the_ordinary_case(
    resolver: LanguageResolver,
) -> None:
    """PubMed and arXiv publish no language, so on an Arabic turn every record arrived labelled
    `ar`. The label is the placeholder; the text decides."""
    resolution = resolver.resolve("ar", title=IMPEDANCE[0], abstract=IMPEDANCE[1])

    assert (resolution.declared, resolution.language) == ("ar", "en")


def test_an_arabic_text_declared_english_is_relabelled_arabic(resolver: LanguageResolver) -> None:
    resolution = resolver.resolve("en", title=ARABIC_PAPER[0], abstract=ARABIC_PAPER[1])

    assert resolution.language == "ar"
    assert resolution.relabelled


# --------------------------------------------------------------- the measurement itself ---


def test_the_ratio_counts_letters_and_ignores_everything_else() -> None:
    """Counting digits, punctuation and whitespace would make the measurement mostly about
    formatting rather than about script."""
    assert script_ratio("مرحبا") == pytest.approx(1.0)
    assert script_ratio("hello") == pytest.approx(0.0)
    assert script_ratio("2024 (10.1234/x) — [] !!") == pytest.approx(0.0)
    assert script_ratio("") == pytest.approx(0.0)


def test_the_latin_share_is_measured_on_the_same_terms() -> None:
    assert latin_ratio("hello") == pytest.approx(1.0)
    assert latin_ratio("مرحبا") == pytest.approx(0.0)
    assert latin_ratio("2024 (10.1234/x) — [] !!") == pytest.approx(1.0)  # only the `x`
    assert latin_ratio("") == pytest.approx(0.0)
    assert latin_ratio("café naïve") == pytest.approx(1.0)


def test_presentation_forms_count_as_arabic() -> None:
    """Plenty of scraped and OCR'd Arabic arrives as presentation forms rather than as the
    canonical letters.

    A detector that knew only `U+0600`–`U+06FF` would score genuine Arabic at zero on exactly
    the sources most likely to be messy, and label it English.
    """
    assert script_ratio("ﺍﻟﻄﺐ") == pytest.approx(1.0)


def test_letter_count_ignores_non_letters() -> None:
    assert letter_count("ab 12 -- cd") == 4


# ----------------------------------------------------------------------- abstention ---


def test_a_sample_too_short_to_measure_keeps_its_declared_label(
    resolver: LanguageResolver,
) -> None:
    """**Abstention is a third state, not a guess in either direction.**

    "Measured and Arabic", "measured and English" and "not enough text to say" are three
    different facts. A three-word title is not evidence — one transliterated author name would
    swing the ratio from one to zero — so the declared label stands and `checked` says why.
    """
    short = resolver.resolve("ar", title="ab", abstract="")
    long_english = resolver.resolve("ar", title=GGPLOT2[0], abstract=GGPLOT2[1])

    assert (short.checked, short.language) == (False, "ar")
    assert (long_english.checked, long_english.language) == (True, "en")
    assert not short.relabelled


def test_the_minimum_sample_is_small_enough_to_admit_a_real_title() -> None:
    """A guard against the floor drifting somewhere that abstains on ordinary records."""
    assert 0 < MINIMUM_SAMPLE_LETTERS <= 20


# ------------------------------------------------------------------- other languages ---


def test_a_text_in_neither_script_keeps_its_declared_label(resolver: LanguageResolver) -> None:
    """There is nothing to correct a Cyrillic abstract with, so the claim stands unchecked —
    an unverifiable claim is not a false one, and it is still not dropped."""
    resolution = resolver.resolve("ru", title=CYRILLIC[0], abstract=CYRILLIC[1])

    assert resolution.language == "ru"
    assert not resolution.checked


@pytest.mark.parametrize(
    ("declared", "expected"), [("ar-JO", "ar"), ("EN-gb", "en"), (" fr ", "fr"), ("", "")]
)
def test_a_subtag_is_compared_by_its_primary_part(declared: str, expected: str) -> None:
    assert primary(declared) == expected


def test_a_regional_declaration_of_the_resolved_language_is_not_a_relabel(
    resolver: LanguageResolver,
) -> None:
    """`ar-JO` over Arabic text is the same language: the label count that is logged per turn must
    not fill with regional variants of a correct label."""
    resolution = resolver.resolve("ar-JO", title=ARABIC_PAPER[0], abstract=ARABIC_PAPER[1])

    assert resolution.language == "ar"
    assert not resolution.relabelled


def test_the_threshold_is_configuration_rather_than_a_literal() -> None:
    """§33.1 item 8 is a standing instruction to tune this against the gold set, so the
    number has to be movable without a release."""
    strict = LanguageResolver(arabic_ratio=0.95)
    lenient = LanguageResolver(arabic_ratio=0.05)

    title, abstract = BILINGUAL_ARABIC

    assert strict.resolve("en", title=title, abstract=abstract).language != "ar"
    assert lenient.resolve("en", title=title, abstract=abstract).language == "ar"
    assert 0.0 < LATIN_MAJORITY <= 1.0


# ---------------------------------------------------------------- a student's message ---


def test_a_students_message_is_detected_by_script_without_a_model(
    resolver: LanguageResolver,
) -> None:
    assert resolver.detect("ما هي أسباب الحرب العالمية الأولى وما نتائجها؟") == "ar"
    assert resolver.detect("Why do plants need sunlight to grow?") == "en"


def test_a_message_too_short_to_measure_is_not_guessed_at(resolver: LanguageResolver) -> None:
    assert resolver.detect("مرحبا") is None
    assert resolver.detect("hi") is None
    assert resolver.detect("") is None


# ------------------------------------------------- against the token estimate's table ---


def test_arabic_extended_b_counts_as_arabic() -> None:
    """The newest Arabic block (Unicode 14) is in the detector's table; the token estimate's
    table omits it and prices it identically anyway (`inference.tokens.ARABIC_BLOCKS`)."""
    assert script_ratio("".join(chr(point) for point in range(0x0870, 0x0888))) == 1.0


def test_a_latin_letter_outside_the_table_lowers_the_share_rather_than_guessing() -> None:
    """Latin Extended-C and -D sit outside the detector's table (`_LATIN_BLOCKS` says why): a
    sample made of them is not relabelled English, and keeps its declared label."""
    sample = "ⱥⱡꜧꞃ ⱥⱡꜧꞃ ⱥⱡꜧꞃ ⱥⱡꜧꞃ"
    resolution = LanguageResolver(arabic_ratio=0.25).resolve("fr", abstract=sample)

    assert latin_ratio(sample) == 0.0
    assert resolution.language == "fr"
    assert not resolution.checked


def test_the_two_script_tables_differ_only_where_each_errs_on_its_own_safe_side() -> None:
    """The detector here and the token estimate (`inference.tokens`) keep different tables.

    That is harmless only while, for every letter Unicode defines, what the detector reads as
    Arabic is priced at the Arabic end and what it reads as Latin is priced at the Latin end —
    so the estimate never prices cheaply a letter the detector would call Arabic, and never
    over-prices one it would call English. Checked over the whole code space rather than
    sampled, because a block added to either table is exactly the edit this guards.
    """
    letters = [chr(point) for point in range(sys.maxunicode + 1) if chr(point).isalpha()]

    arabic_priced_latin = [
        f"U+{ord(letter):04X}"
        for letter in letters
        if script_ratio(letter) == 1.0 and tokens._script_share(letter) != 1.0
    ]
    latin_priced_arabic = [
        f"U+{ord(letter):04X}"
        for letter in letters
        if latin_ratio(letter) == 1.0 and tokens._script_share(letter) != 0.0
    ]

    assert not arabic_priced_latin
    assert not latin_priced_arabic
