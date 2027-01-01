"""Every authored string exists in both languages, and reads like Eulen (§22.1, §22.3).

§22.1's first binding consequence is that **every user-visible string this backend emits
exists in both languages, resolved by `users.preferred_language`** — there is no
English-only error path. `LocalisedText` makes that structurally true by requiring both
fields, and this module holds the rest: that the pair is actually two different strings,
that the Arabic is Arabic, and that the voice rules of `EULEN_VOICE.md` §4.4 and §5 hold
across the whole set rather than in the one string somebody remembered to review.

The notification emails' words (`eulen.services.copy`) are held to the same checks, discovered
the same way, so an email string is reviewed by the same mechanical rules as an error message.

`CountedText`, the count-bearing sibling defined beside it, is held to the same standard —
every authored form is checked, and its category selection is `babel`'s CLDR rules rather
than this project's (the type's docstring records why). The type's only instances today
are §17.2's streak strings in `eulen.services.copy`, imported rather than duplicated,
because a style check that ran over nothing would be a check that cannot fail.

The house-style checks are deliberately mechanical. They cannot judge whether a sentence
is *good*, and they are not trying to — what they catch is the class of regression that a
reviewer skims past: an exclamation mark, an "unlock", an institutional "we", a
placeholder that shipped.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Final

import pytest
from babel import Locale

from eulen.accounts import copy as copy_module
from eulen.accounts.copy import (
    CONTEXT_CHANGED_BOTH,
    CONTEXT_CHANGED_MAJOR,
    CONTEXT_CHANGED_SIGNAL,
    CONTEXT_CHANGED_UNIVERSITY,
    CountedText,
    LocalisedText,
    context_changed,
    count_text,
    language_from_accept,
    price_text,
)
from eulen.accounts.email_layout import PRODUCT_NAME
from eulen.accounts.models import DEFAULT_LANGUAGE, Language
from eulen.services import copy as notification_copy


def _notification_strings() -> dict[str, LocalisedText]:
    """Every `LocalisedText` the notification emails author, whether it stands alone or is filed
    in a mapping by pool or by category (`USAGE_APPROACHING`, `FOOTERS`)."""
    found: dict[str, LocalisedText] = {}
    for name, value in vars(notification_copy).items():
        if isinstance(value, LocalisedText):
            found[f"services.copy.{name}"] = value
        elif isinstance(value, Mapping):
            for key, entry in value.items():
                for index, text in enumerate(entry if isinstance(entry, tuple) else (entry,)):
                    if isinstance(text, LocalisedText):
                        found[f"services.copy.{name}[{key}][{index}]"] = text
    return found


def _account_strings() -> dict[str, LocalisedText]:
    """Every `LocalisedText` this module authors, whether it stands alone or is one of a set
    filed in order (`INSTITUTION_EXPORT_HEADERS`)."""
    found: dict[str, LocalisedText] = {}
    for name, value in vars(copy_module).items():
        if isinstance(value, LocalisedText):
            found[name] = value
        elif isinstance(value, tuple):
            for index, text in enumerate(value):
                if isinstance(text, LocalisedText):
                    found[f"{name}[{index}]"] = text
    return found


AUTHORED: Final[dict[str, LocalisedText]] = {
    **_account_strings(),
    **_notification_strings(),
}
"""Every authored string in the two modules, discovered rather than listed.

A hand-kept list would be the thing that goes stale the first time a string is added, and
the point of these checks is that they cover the *set*.
"""

COUNTED: Final[dict[str, CountedText]] = {
    name: value for name, value in vars(notification_copy).items() if isinstance(value, CountedText)
}
"""Every authored instance of the count-bearing type: §17.2's streak heading and sentence, and
§17.4's cards due in a study reminder. The
rung-by-rung agreement checks, which need the milestone ladder, live beside the copy that uses
it, in `tests/eulen/services/test_notification_email.py`.
"""

_ARABIC = re.compile(r"[؀-ۿ]")
_LATIN = re.compile(r"[A-Za-z]")

PLACEHOLDER_MARKERS: Final = ("lorem", "tbd", "todo", "xxx", "fixme", "placeholder")
"""`EULEN_VOICE.md` §5: placeholder text never ships."""

FORBIDDEN_CTA_WORDS: Final = ("unlock", "claim", "get started free")
"""§5's button rule, applied to prose too: verbs describing what happens, never the
growth-marketing register the voice document rules out."""


def test_the_set_is_not_empty() -> None:
    """A guard on every parametrised check below, each of which passes vacuously against
    an empty mapping."""
    assert len(AUTHORED) >= 5
    assert len(_notification_strings()) >= 20
    assert len(COUNTED) == 3


@pytest.mark.parametrize("name", sorted(AUTHORED), ids=sorted(AUTHORED))
def test_every_string_exists_in_both_languages(name: str) -> None:
    """§22.1. `LocalisedText` requires both fields, so this is really asserting that
    neither was filled in with the other."""
    text = AUTHORED[name]

    assert text.en.strip()
    assert text.ar.strip()
    assert text.en != text.ar


@pytest.mark.parametrize("name", sorted(AUTHORED), ids=sorted(AUTHORED))
def test_the_arabic_is_arabic(name: str) -> None:
    """The failure this catches is an English string pasted into the `ar` field, which
    passes every other check in this module."""
    assert _ARABIC.search(AUTHORED[name].ar)


@pytest.mark.parametrize("name", sorted(AUTHORED), ids=sorted(AUTHORED))
def test_the_arabic_carries_no_stray_english(name: str) -> None:
    """Beyond the `{placeholder}` names, which are substituted before a student sees
    them. §22.1: no surface is "good enough" in Arabic if it would not be acceptable in
    English, and a half-translated sentence is the clearest form of that failure. The product
    name is one of two Latin words Arabic copy carries: "Eulen" stays in Latin script in both
    languages (`AuthEmail.md` §2). The other is "UTC", the time-standard abbreviation, which a
    spreadsheet heading names in Latin script in both languages (`INSTITUTION_EXPORT_HEADERS`).
    "Eulen Kit" is a product's name as "Eulen" is (founder, 2027-01-02)."""
    stripped = (
        re.sub(r"\{[a-z_]+\}", "", AUTHORED[name].ar)
        .replace(f"{PRODUCT_NAME} Kit", "")
        .replace(PRODUCT_NAME, "")
        .replace("UTC", "")
    )

    assert not _LATIN.search(stripped)


@pytest.mark.parametrize("name", sorted(AUTHORED), ids=sorted(AUTHORED))
def test_no_string_reaches_for_an_exclamation_mark(name: str) -> None:
    """§5: the character is understated. A rare earned one is not a violation — none of
    these is that moment."""
    text = AUTHORED[name]

    assert "!" not in text.en
    assert "!" not in text.ar


@pytest.mark.parametrize("name", sorted(AUTHORED), ids=sorted(AUTHORED))
def test_no_string_uses_an_institutional_we(name: str) -> None:
    """§5: first person singular for Eulen, second person for the student. Never a
    third-person self-reference, and never an institutional "we" inside the product."""
    words = re.findall(r"[a-z']+", AUTHORED[name].en.lower())

    assert "we" not in words
    assert "our" not in words
    assert "us" not in words


@pytest.mark.parametrize("name", sorted(AUTHORED), ids=sorted(AUTHORED))
def test_no_string_ships_a_placeholder_or_a_growth_word(name: str) -> None:
    text = AUTHORED[name]

    for marker in (*PLACEHOLDER_MARKERS, *FORBIDDEN_CTA_WORDS):
        assert marker not in text.en.lower()
        assert marker not in text.ar.lower()


@pytest.mark.parametrize("name", sorted(AUTHORED), ids=sorted(AUTHORED))
def test_no_string_blames_the_student(name: str) -> None:
    """§4.4: errors are plain, honest, humor-free, and never blame the student."""
    lowered = AUTHORED[name].en.lower()

    for accusation in ("you failed", "invalid", "illegal", "you must", "error:"):
        assert accusation not in lowered


@pytest.mark.parametrize("name", sorted(AUTHORED), ids=sorted(AUTHORED))
def test_no_string_discloses_an_internal(name: str) -> None:
    """§21.2 and §26.3: no model name, no vendor, no retrieval tier, no tool name. A
    refusal is the most likely place for one to slip out, because it is written while
    thinking about the mechanism rather than about the student."""
    for language in (AUTHORED[name].en.lower(), AUTHORED[name].ar.lower()):
        for internal in ("supabase", "cloudflare", "turnstile", "redis", "postgres", "jwt"):
            assert internal not in language


def test_resolution_picks_the_language_asked_for() -> None:
    text = LocalisedText(en="English", ar="عربي")

    assert text.resolve(Language.EN) == "English"
    assert text.resolve(Language.AR) == "عربي"


# ------------------------------------------------------- the count-bearing sibling ---


@pytest.mark.parametrize("name", sorted(COUNTED), ids=sorted(COUNTED))
def test_every_counted_form_exists_in_both_languages(name: str) -> None:
    """The same §22.1 obligation as above, for a string that carries more than one Arabic
    form: a mapping filled in one language only, or with an English form filed under `ar`,
    fails here before any check below ever runs."""
    text = COUNTED[name]

    assert text.en
    assert text.ar
    assert all(form.strip() for form in (*text.en.values(), *text.ar.values()))
    assert not set(text.en.values()) & set(text.ar.values())


@pytest.mark.parametrize("name", sorted(COUNTED), ids=sorted(COUNTED))
def test_the_counted_arabic_is_arabic(name: str) -> None:
    """The failure this catches is an English form filed under an Arabic plural category,
    which passes every other check in this module."""
    for form in COUNTED[name].ar.values():
        assert _ARABIC.search(form)


@pytest.mark.parametrize("name", sorted(COUNTED), ids=sorted(COUNTED))
def test_the_counted_arabic_carries_no_stray_english(name: str) -> None:
    """Beyond the `{placeholder}` names, which are substituted before a student sees them
    (§22.1: no surface is "good enough" in Arabic if it would not be acceptable in
    English)."""
    for form in COUNTED[name].ar.values():
        stripped = re.sub(r"\{[a-z_]+\}", "", form)

        assert not _LATIN.search(stripped)


@pytest.mark.parametrize("name", sorted(COUNTED), ids=sorted(COUNTED))
def test_no_counted_form_reaches_for_an_exclamation_mark(name: str) -> None:
    """§5: the character is understated — §17.2's milestone states a count and stops."""
    text = COUNTED[name]

    for form in (*text.en.values(), *text.ar.values()):
        assert "!" not in form


@pytest.mark.parametrize("name", sorted(COUNTED), ids=sorted(COUNTED))
def test_no_counted_form_uses_an_institutional_we(name: str) -> None:
    """§5: first person singular for Eulen, second person for the student. Never an
    institutional "we" inside the product."""
    for form in COUNTED[name].en.values():
        words = re.findall(r"[a-z']+", form.lower())

        assert "we" not in words
        assert "our" not in words
        assert "us" not in words


@pytest.mark.parametrize("name", sorted(COUNTED), ids=sorted(COUNTED))
def test_no_counted_form_ships_a_placeholder_or_a_growth_word(name: str) -> None:
    """`EULEN_VOICE.md` §5's rules reach the count-bearing forms too, in both languages."""
    text = COUNTED[name]

    for form in (*text.en.values(), *text.ar.values()):
        for marker in (*PLACEHOLDER_MARKERS, *FORBIDDEN_CTA_WORDS):
            assert marker not in form.lower()


@pytest.mark.parametrize("name", sorted(COUNTED), ids=sorted(COUNTED))
def test_no_counted_form_blames_the_student(name: str) -> None:
    """§4.4: errors are plain, honest, humor-free, and never blame the student — a missed
    rung is not an error, and the copy cannot read like one."""
    for form in COUNTED[name].en.values():
        lowered = form.lower()

        for accusation in ("you failed", "invalid", "illegal", "you must", "error:"):
            assert accusation not in lowered


@pytest.mark.parametrize("name", sorted(COUNTED), ids=sorted(COUNTED))
def test_no_counted_form_discloses_an_internal(name: str) -> None:
    """§21.2 and §26.3: no model name, no vendor, no retrieval tier, no tool name."""
    text = COUNTED[name]

    for form in (*text.en.values(), *text.ar.values()):
        for internal in ("supabase", "cloudflare", "turnstile", "redis", "postgres", "jwt"):
            assert internal not in form.lower()


CATEGORIES: Final[tuple[str, ...]] = ("zero", "one", "two", "few", "many", "other")
"""CLDR's six categories, as `babel` spells them, for the synthetic strings below."""


def _labelled(language: str) -> dict[str, str]:
    """One distinguishable form per category, so a check can see which was selected."""
    return {category: f"{language}-{category}-{{n}}" for category in CATEGORIES}


@pytest.mark.parametrize("count", [0, 1, 2, 3, 11, 100, 101, 200])
def test_the_form_a_count_selects_is_the_one_babel_files_it_under(count: int) -> None:
    """The catalog owns the grammar: selection must be exactly `babel`'s rule for the
    language and the number — `Locale(language).plural_form(count)` — rather than any
    table written here. The expectation is derived from babel at run time, so a CLDR rule
    change moves the assertion with the rule instead of leaving a stale list behind."""
    text = CountedText(en=_labelled("en"), ar=_labelled("ar"))

    for language in Language:
        category = Locale(language.value).plural_form(count)
        rendered = str(count).translate(_ARABIC_INDIC) if language is Language.AR else str(count)

        assert text.format(language, count, n=count) == f"{language.value}-{category}-{rendered}"


_ARABIC_INDIC: Final = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")


@pytest.mark.parametrize("count", [0, 1, 2, 3, 11, 100, 101, 200])
def test_select_returns_the_unformatted_form_format_fills(count: int) -> None:
    """`select` is `format` without the substitution, for the email layout, which inserts and
    escapes its own values."""
    text = CountedText(en=_labelled("en"), ar=_labelled("ar"))

    for language in Language:
        category = Locale(language.value).plural_form(count)
        assert text.select(language, count) == f"{language.value}-{category}-{{n}}"


@pytest.mark.parametrize(
    ("count", "english", "arabic"),
    [(3, "3", "٣"), (14, "14", "١٤"), (365, "365", "٣٦٥"), (1000, "1,000", "١٬٠٠٠")],
)
def test_a_count_is_written_in_its_languages_digits_and_grouping(
    count: int, english: str, arabic: str
) -> None:
    assert count_text(count, Language.EN) == english
    assert count_text(count, Language.AR) == arabic


@pytest.mark.parametrize(
    ("count", "expected"), [(3, "٣ أيام"), (11, "١١ يومًا"), (100, "١٠٠ يوم"), (1000, "١٬٠٠٠ يوم")]
)
def test_arabic_writes_a_count_in_arabic_indic_digits(count: int, expected: str) -> None:
    """Eulen's Arabic interface writes numbers in Arabic-Indic digits (founder decision,
    2026-11-21), so authored Arabic does too, grouping included: a streak email and the
    screen it links to must not spell one number two ways. English is unchanged."""
    text = CountedText(
        en={"one": "{n} day", "other": "{n} days"},
        ar={"few": "{n} أيام", "many": "{n} يومًا", "other": "{n} يوم"},
    )

    assert text.format(Language.AR, count, n=count) == expected
    assert text.format(Language.EN, count, n=count) == f"{count} days"


@pytest.mark.parametrize(
    ("amount", "currency", "language", "expected"),
    [
        ("10.00", "USD", Language.EN, "$10.00"),
        ("1200.50", "USD", Language.EN, "$1,200.50"),
        ("1200.50", "EUR", Language.EN, "1,200.50 EUR"),
        ("10.00", "USD", Language.AR, "\u200f١٠٫٠٠\xa0US$\u200e"),
        ("1200.50", "USD", Language.AR, "\u200f١٬٢٠٠٫٥٠\xa0US$\u200e"),
    ],
)
def test_a_price_is_written_the_way_its_language_writes_one(
    amount: str, currency: str, language: Language, expected: str
) -> None:
    """English is CLDR's `en` form, thousands grouped; another currency is named by its code.
    Arabic takes CLDR's own currency form for `ar` — the right-to-left mark, the Arabic decimal
    and grouping separators — in Arabic-Indic digits, so the price in a consent or a notice is
    written the way the rest of the Arabic interface writes numbers, followed by a left-to-right
    mark so the `US$` it ends in is not drawn as `$US` before the Arabic word after it."""
    assert price_text(Decimal(amount), currency, language) == expected


def test_only_numbers_are_rewritten_in_arabic() -> None:
    """Digits a value already carries as text — a name, a code — are content, not a count,
    and pass through untouched; a boolean is not a number to write."""
    text = CountedText(en={"other": "{n} {label}"}, ar={"few": "{n} {label} {flag}"})

    assert text.format(Language.AR, 3, n=3, label="CS101", flag=True) == "٣ CS101 True"


def test_a_count_with_no_authored_form_raises_rather_than_reusing_one() -> None:
    """The defect being replaced is silent substitution, so the absent case is the
    mapping's own `KeyError` — the same loud failure `_BODIES` gives a category without a
    body — never a fallthrough to whichever form happens to be filed."""
    text = CountedText(en={"other": "{n} things"}, ar={"few": "{n} أشياء"})

    with pytest.raises(KeyError):
        text.format(Language.AR, 2)  # `two` is unauthored
    with pytest.raises(KeyError):
        text.format(Language.EN, 1)  # `one` is unauthored


def test_a_language_needing_one_form_authors_one_entry() -> None:
    """The type is not Arabic-special-cased: selection is by category, not by number, so a
    language whose rules reach a single category answers every count in it from one entry
    (`CountedText`'s docstring)."""
    text = CountedText(en={"other": "{n} days"}, ar={"other": "{n} يومًا"})

    for count in (2, 3, 100, 200):
        assert text.format(Language.EN, count, n=count) == f"{count} days"


# ------------------------------------------------ the language of an unknown caller ---


@pytest.mark.parametrize("header", ["ar", "ar-JO", "ar-JO,ar;q=0.9,en;q=0.8", "en-GB,ar;q=0.7"])
def test_an_arabic_accept_header_resolves_to_arabic(header: str) -> None:
    """Used only where there is no `users.preferred_language` to read — an
    unauthenticated rejection. Quality values are deliberately not parsed: the choice is
    between two languages, and the first `ar` tag anywhere is a better signal than a
    weighting algorithm nobody can verify against a real browser's output."""
    assert language_from_accept(header) is Language.AR


@pytest.mark.parametrize("header", [None, "", "en", "en-GB,fr;q=0.8", "*", "arabic"])
def test_anything_else_resolves_to_the_default(header: str | None) -> None:
    """`arabic` is the case worth naming: a prefix check would match it, and a tag check
    does not."""
    assert language_from_accept(header) is DEFAULT_LANGUAGE


# ------------------------------------------------------- §5.6's acknowledgement ---


def test_the_signal_name_is_the_one_the_architecture_names() -> None:
    assert CONTEXT_CHANGED_SIGNAL == "profile.context_changed"


def test_the_english_wording_is_the_blueprints_own() -> None:
    """`EULEN_UX_BLUEPRINT.md` §5.10 fixes this sentence. The founder decision fixed the
    *tone* of the moment; keeping the words is what makes that decision hold rather than
    drift (§32.25)."""
    assert (
        CONTEXT_CHANGED_MAJOR.resolve(Language.EN).format(major="Mechanical Engineering")
        == "Got it — Mechanical Engineering now. I'll adjust."
    )


@pytest.mark.parametrize(
    ("university", "major", "expected"),
    [
        ("Yarmouk University", None, CONTEXT_CHANGED_UNIVERSITY),
        (None, "Physics", CONTEXT_CHANGED_MAJOR),
        ("Yarmouk University", "Physics", CONTEXT_CHANGED_BOTH),
    ],
)
def test_the_right_form_is_chosen_for_what_changed(
    university: str | None, major: str | None, expected: LocalisedText
) -> None:
    """Three fixed forms rather than one sentence assembled from clauses: what varies is
    what the student typed, and every word Eulen says is fixed."""
    message = context_changed(Language.EN, university=university, major=major)

    assert message == expected.resolve(Language.EN).format(university=university, major=major)


def test_nothing_is_said_when_nothing_changed() -> None:
    """Which is what makes this safe to call on every profile edit: a student changing
    their display name gets no acknowledgement, because nothing about their retrieval
    context moved."""
    assert context_changed(Language.EN, university=None, major=None) is None


@pytest.mark.parametrize("language", list(Language))
def test_the_acknowledgement_exists_in_both_languages(language: Language) -> None:
    message = context_changed(language, university="جامعة اليرموك", major="الفيزياء")

    assert message is not None
    assert "جامعة اليرموك" in message
