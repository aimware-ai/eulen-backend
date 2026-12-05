"""`Content-Language`'s value, and the language a reference name is shown in.

The routes that set the header are tested where they are (`test_routes.py`, the skills,
announcements, memory and seat-fallback tests); these pin the two pieces they share.
"""

from __future__ import annotations

from starlette.datastructures import MutableHeaders

from eulen.accounts import content_language
from eulen.accounts.models import Language, University
from eulen.accounts.reference import display_language, display_name


def test_the_value_names_each_language_once_in_a_fixed_order() -> None:
    assert content_language.content_language([Language.AR]) == "ar"
    assert content_language.content_language([Language.EN, Language.AR, Language.EN]) == "ar, en"
    assert content_language.content_language([]) is None


def test_marking_with_no_language_leaves_the_header_unset() -> None:
    headers = MutableHeaders()
    content_language.mark(headers, [])
    assert "content-language" not in headers

    content_language.mark(headers, [Language.EN])
    assert headers["content-language"] == "en"


def test_a_name_is_in_the_language_it_is_shown_in() -> None:
    """Arabic only where there is an Arabic name to show an Arabic reader; English otherwise."""
    curated = University(canonical_name_en="JUST", canonical_name_ar="جامعة العلوم والتكنولوجيا")
    uncurated = University(canonical_name_en="A College", canonical_name_ar=None)

    assert display_language(curated, arabic=True) is Language.AR
    assert display_name(curated, arabic=True) == "جامعة العلوم والتكنولوجيا"
    assert display_language(curated, arabic=False) is Language.EN
    assert display_language(uncurated, arabic=True) is Language.EN
    assert display_name(uncurated, arabic=True) == "A College"
