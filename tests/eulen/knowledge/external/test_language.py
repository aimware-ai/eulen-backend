"""§10.7.1's mandatory local language re-verification.

Phase 8's fifth verification item: *"Arabic language re-verification suppresses known false
positives from both upstream sources without dropping genuine Arabic results."* Both halves
are load-bearing, and the second is the one a naive detector fails: a threshold tuned only
to reject English would also reject the bilingual Arabic papers that carry an English title
beside the Arabic one.

**The false positives here are the ones §10.7.1 actually documents**, not invented ones. Both
records sampled at random from OpenAlex's `filter=language:ar` during the 2026-08-21
verification were English-language false positives — one titled "ggplot2", one a 2006 paper
on electrical impedance tomography — and the first article sampled from a DOAJ
Arabic-designated journal was written in Indonesian.

§33.1 item 8 is the standing instruction to tune the threshold against §10.13's gold set;
these cases are the floor it must not fall below.
"""

from __future__ import annotations

import pytest

from eulen.knowledge.external.language import (
    MINIMUM_SAMPLE_LETTERS,
    LanguageVerifier,
    letter_count,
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


@pytest.fixture
def verifier() -> LanguageVerifier:
    """The configured threshold, from `ARABIC_VERIFICATION_RATIO`'s default."""
    return LanguageVerifier(arabic_ratio=0.25)


# ------------------------------------------------- the false positives §10.7.1 names ---


@pytest.mark.parametrize(
    ("title", "abstract"),
    [GGPLOT2, IMPEDANCE, INDONESIAN],
    ids=["openalex-ggplot2", "openalex-impedance-tomography", "doaj-indonesian"],
)
def test_the_documented_false_positives_are_suppressed(
    title: str, abstract: str, verifier: LanguageVerifier
) -> None:
    """The records that made §10.7.1 mandatory rather than advisory.

    OpenAlex's `language` is `langdetect` over an abstract and DOAJ's article filter is the
    *journal's* declared language — both of these were returned by an Arabic-scoped query and
    neither is Arabic. §10.7.1 requires such a record dropped from the Arabic result set
    rather than surfaced.
    """
    verdict = verifier.verify("ar", title=title, abstract=abstract)

    assert verdict.checked
    assert not verdict.verified


@pytest.mark.parametrize(
    ("title", "abstract"),
    [ARABIC_PAPER, BILINGUAL_ARABIC, ARABIC_WITH_CITATION_FURNITURE],
    ids=["arabic", "bilingual-arabic", "arabic-with-latin-furniture"],
)
def test_genuine_arabic_results_survive(
    title: str, abstract: str, verifier: LanguageVerifier
) -> None:
    """**The half a naive threshold fails.**

    A genuine Arabic abstract routinely carries Latin script — an English title beside the
    Arabic one, transliterated names, a DOI, a year, a chemical formula — while an English
    false positive carries essentially no Arabic. A threshold set to require *mostly* Arabic
    would reject the bilingual paper, which is a real and common shape in Jordanian
    scholarship.
    """
    verdict = verifier.verify("ar", title=title, abstract=abstract)

    assert verdict.checked
    assert verdict.verified


# --------------------------------------------------------------- the measurement itself ---


def test_the_ratio_counts_letters_and_ignores_everything_else() -> None:
    """Counting digits, punctuation and whitespace would make the measurement mostly about
    formatting rather than about script."""
    assert script_ratio("مرحبا") == pytest.approx(1.0)
    assert script_ratio("hello") == pytest.approx(0.0)
    assert script_ratio("2024 (10.1234/x) — [] !!") == pytest.approx(0.0)
    assert script_ratio("") == pytest.approx(0.0)


def test_presentation_forms_count_as_arabic() -> None:
    """Plenty of scraped and OCR'd Arabic arrives as presentation forms rather than as the
    canonical letters.

    A detector that knew only `U+0600`–`U+06FF` would score genuine Arabic at zero on exactly
    the sources most likely to be messy, and drop it.
    """
    assert script_ratio("ﺍﻟﻄﺐ") == pytest.approx(1.0)


def test_letter_count_ignores_non_letters() -> None:
    assert letter_count("ab 12 -- cd") == 4


# ----------------------------------------------------------------------- abstention ---


def test_a_sample_too_short_to_measure_is_admitted_rather_than_dropped(
    verifier: LanguageVerifier,
) -> None:
    """**The direction is chosen rather than defaulted.**

    §10.7.1's aim is to suppress false positives *"without dropping genuine Arabic results"*,
    and a short-abstract Arabic paper is exactly the genuine result a strict abstention would
    discard. The cost of the other direction is one mislabelled English record surviving into
    a set where the reranker scores it against an Arabic query and it ranks last anyway.
    """
    verdict = verifier.verify("ar", title="مقال", abstract="")

    assert not verdict.checked
    assert verdict.verified


def test_abstention_is_a_third_state_rather_than_a_collapsed_boolean(
    verifier: LanguageVerifier,
) -> None:
    """§32.44's honesty, one more time: "checked and Arabic", "checked and not", and "not
    enough text to check" are three different facts.

    Which of the first two a boolean collapsed the third into would decide whether Eulen
    silently drops short-abstract Arabic papers or silently admits English ones.
    """
    short = verifier.verify("ar", title="ab", abstract="")
    long_english = verifier.verify("ar", title=GGPLOT2[0], abstract=GGPLOT2[1])

    assert (short.checked, short.verified) == (False, True)
    assert (long_english.checked, long_english.verified) == (True, False)


def test_the_minimum_sample_is_small_enough_to_admit_a_real_title() -> None:
    """A guard against the floor drifting somewhere that abstains on ordinary records."""
    assert 0 < MINIMUM_SAMPLE_LETTERS <= 20


# ------------------------------------------------------------------- other languages ---


@pytest.mark.parametrize("language", ["en", "en-GB", "fr", "", "id"])
def test_a_non_arabic_declaration_is_returned_unchecked(
    language: str, verifier: LanguageVerifier
) -> None:
    """An unverifiable claim is not a false one.

    §10.7.1's mandate is specific to the two Arabic surfaces whose flags were measured and
    found noisy; asserting something about a French declaration Eulen has no script test for
    would be inventing a signal.
    """
    verdict = verifier.verify(language, title=GGPLOT2[0], abstract=GGPLOT2[1])

    assert verdict.verified
    assert not verdict.checked


def test_the_threshold_is_configuration_rather_than_a_literal() -> None:
    """§33.1 item 8 is a standing instruction to tune this against the gold set, so the
    number has to be movable without a release."""
    strict = LanguageVerifier(arabic_ratio=0.95)
    lenient = LanguageVerifier(arabic_ratio=0.05)

    title, abstract = BILINGUAL_ARABIC

    assert not strict.verify("ar", title=title, abstract=abstract).verified
    assert lenient.verify("ar", title=title, abstract=abstract).verified
