"""Every authored string exists in both languages, and reads like Eulen (§22.1, §22.3).

§22.1's first binding consequence is that **every user-visible string this backend emits
exists in both languages, resolved by `users.preferred_language`** — there is no
English-only error path. `LocalisedText` makes that structurally true by requiring both
fields, and this module holds the rest: that the pair is actually two different strings,
that the Arabic is Arabic, and that the voice rules of `EULEN_VOICE.md` §4.4 and §5 hold
across the whole set rather than in the one string somebody remembered to review.

The house-style checks are deliberately mechanical. They cannot judge whether a sentence
is *good*, and they are not trying to — what they catch is the class of regression that a
reviewer skims past: an exclamation mark, an "unlock", an institutional "we", a
placeholder that shipped.
"""

from __future__ import annotations

import re
from typing import Final

import pytest

from eulen.accounts import copy as copy_module
from eulen.accounts.copy import (
    CONTEXT_CHANGED_BOTH,
    CONTEXT_CHANGED_MAJOR,
    CONTEXT_CHANGED_SIGNAL,
    CONTEXT_CHANGED_UNIVERSITY,
    LocalisedText,
    context_changed,
    language_from_accept,
)
from eulen.accounts.models import DEFAULT_LANGUAGE, Language

AUTHORED: Final[dict[str, LocalisedText]] = {
    name: value for name, value in vars(copy_module).items() if isinstance(value, LocalisedText)
}
"""Every authored string in the module, discovered rather than listed.

A hand-kept list would be the thing that goes stale the first time a string is added, and
the point of these checks is that they cover the *set*.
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
    English, and a half-translated sentence is the clearest form of that failure."""
    stripped = re.sub(r"\{[a-z_]+\}", "", AUTHORED[name].ar)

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
