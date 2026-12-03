"""Account emails: the words, the two parts, the links, the language and the icon (§32.115, D20).

The design is the frontend's `docs/design/components/AuthEmail.md`, and these tests hold the
renderer to it in both languages: direction and alignment per language, the product name and
every address isolated, links and codes left to right, the sizes and colors of §3, nothing remote,
no letter-spacing on Arabic, and every inserted value escaped.
"""

from __future__ import annotations

import hashlib
import re
import struct
from html.parser import HTMLParser
from importlib import resources
from pathlib import Path

import pytest

from eulen.accounts.account_email import (
    NEW_EMAIL,
    WORDS,
    MessageKind,
    VerificationType,
    choose_language,
    render,
    sign_up_language,
    verification_link,
)
from eulen.accounts.email_layout import (
    APP_ICON,
    FALLBACK_LINE,
    LEFT_TO_RIGHT_ISOLATE,
    POP_DIRECTIONAL_ISOLATE,
    PRODUCT_NAME,
    Rendered,
)
from eulen.accounts.models import DEFAULT_LANGUAGE, Language

ORIGIN = "https://eulen.test"
TOKEN_HASH = "pkce_" + "ab12" * 14
LINK = verification_link(ORIGIN, TOKEN_HASH, VerificationType.SIGN_UP)
NEW_ADDRESS = "new.student@example.edu.jo"
CODE = "042917"

LINK_KINDS = [kind for kind in MessageKind if WORDS[kind].action is not None]


def _render(kind: MessageKind, language: Language, new_email: str = NEW_ADDRESS) -> str:
    rendered = _rendered(kind, language, new_email)
    return rendered.html


def _rendered(kind: MessageKind, language: Language, new_email: str = NEW_ADDRESS) -> Rendered:
    if kind is MessageKind.VERIFICATION_CODE:
        return render(kind, language, code=CODE)
    if kind is MessageKind.CONFIRM_EMAIL_CHANGE:
        return render(kind, language, link=LINK, new_email=new_email)
    return render(kind, language, link=LINK)


class _Structure(HTMLParser):
    """Every start tag with its attributes, and whether the open and close tags balance."""

    VOID = frozenset({"meta", "img", "br", "hr", "link"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.open: list[str] = []
        self.balanced = True
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        if tag not in self.VOID:
            self.open.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self.open or self.open.pop() != tag:
            self.balanced = False

    def handle_data(self, data: str) -> None:
        self.text.append(data)


def _structure(markup: str) -> _Structure:
    parser = _Structure()
    parser.feed(markup)
    parser.close()
    return parser


# ---------------------------------------------------------------------------------- words ---


def test_every_message_has_its_words_in_both_languages() -> None:
    assert set(WORDS) == set(MessageKind)
    for kind, words in WORDS.items():
        texts = [words.subject, words.heading, words.body, words.footer]
        if words.action is not None:
            texts.append(words.action)
        for text in texts:
            assert text.en.strip(), kind
            assert re.search(r"[؀-ۿ]", text.ar), (kind, "Arabic is written in Arabic")


def test_only_the_code_has_no_button_and_only_the_change_names_the_new_address() -> None:
    assert [kind for kind in MessageKind if WORDS[kind].action is None] == [
        MessageKind.VERIFICATION_CODE
    ]
    for kind, words in WORDS.items():
        names_it = kind is MessageKind.CONFIRM_EMAIL_CHANGE
        assert (NEW_EMAIL in words.body.en) is names_it
        assert (NEW_EMAIL in words.body.ar) is names_it


def test_no_message_promises_how_long_its_link_lasts() -> None:
    """The lifetime is the identity provider's setting; copy repeating it would drift."""
    for words in WORDS.values():
        for text in (words.body, words.footer):
            assert not re.search(r"\d|hour|minute|expire|ساعة|دقيقة|تنتهي", text.en + text.ar)


# --------------------------------------------------------------------------------- the HTML ---


@pytest.mark.parametrize("kind", list(MessageKind))
@pytest.mark.parametrize(
    ("language", "direction", "align", "opposite"),
    [(Language.EN, "ltr", "left", "right"), (Language.AR, "rtl", "right", "left")],
)
def test_the_document_and_every_layout_table_carry_the_language_and_direction(
    kind: MessageKind, language: Language, direction: str, align: str, opposite: str
) -> None:
    markup = _render(kind, language)
    structure = _structure(markup)

    assert markup.startswith(f'<!DOCTYPE html><html lang="{language.value}" dir="{direction}">')
    tables = [attributes for tag, attributes in structure.tags if tag == "table"]
    assert tables
    for attributes in tables:
        assert attributes.get("role") == "presentation"
        assert attributes.get("lang") == language.value
        assert attributes.get("dir") == direction
    assert f"text-align:{align}" in markup
    assert f"text-align:{opposite}" not in markup
    assert structure.balanced


@pytest.mark.parametrize("kind", list(MessageKind))
@pytest.mark.parametrize("language", list(Language))
def test_the_product_name_is_always_isolated(kind: MessageKind, language: Language) -> None:
    markup = _render(kind, language)
    visible = re.sub(r"<title>.*?</title>", "", markup)
    visible = visible.replace(f'alt="{PRODUCT_NAME}"', "")

    assert visible.count(PRODUCT_NAME) == visible.count(f'<bdi dir="ltr">{PRODUCT_NAME}</bdi>')


@pytest.mark.parametrize("kind", LINK_KINDS)
@pytest.mark.parametrize("language", list(Language))
def test_the_button_and_the_fallback_carry_the_same_escaped_link_left_to_right(
    kind: MessageKind, language: Language
) -> None:
    markup = _render(kind, language)
    structure = _structure(markup)
    escaped = LINK.replace("&", "&amp;")

    anchors = [attributes for tag, attributes in structure.tags if tag == "a"]
    assert [anchor["href"] for anchor in anchors] == [LINK, LINK]
    assert f">{escaped}</a>" in markup, "the full link is shown, for clients without the button"
    assert anchors[1].get("dir") == "ltr"
    assert '<p class="eulen-secondary" dir="ltr"' in markup
    assert FALLBACK_LINE.resolve(language).replace("'", "&#x27;") in markup
    action = WORDS[kind].action
    assert action is not None
    assert action.resolve(language) in "".join(structure.text)


@pytest.mark.parametrize("language", list(Language))
def test_a_code_is_set_large_left_to_right_and_keeps_the_digits_the_server_issued(
    language: Language,
) -> None:
    markup = _render(MessageKind.VERIFICATION_CODE, language)

    assert re.search(
        rf'<p class="eulen-text" dir="ltr" style="[^"]*font-size:28px;line-height:36px;'
        rf'font-weight:600;[^"]*">{CODE}</p>',
        markup,
    )
    assert "<a " not in markup, "a code has no link and no button"
    assert "٠٤٢٩١٧" not in markup, "the student types it as written"


@pytest.mark.parametrize(
    ("language", "heading", "body", "button", "secondary"),
    [
        (Language.EN, (24, 32), (16, 26), (16, 20), (14, 22)),
        (Language.AR, (26, 40), (17, 30), (17, 24), (15, 26)),
    ],
)
def test_the_sizes_are_the_specified_ones_per_language(
    language: Language,
    heading: tuple[int, int],
    body: tuple[int, int],
    button: tuple[int, int],
    secondary: tuple[int, int],
) -> None:
    markup = _render(MessageKind.CONFIRM_SIGN_UP, language)

    assert f"font-size:{heading[0]}px;line-height:{heading[1]}px;font-weight:600" in markup
    assert f"font-size:{body[0]}px;line-height:{body[1]}px;color:#1F1E1B" in markup
    assert (
        "padding:14px 24px;" in markup
        and f"font-size:{button[0]}px;line-height:{button[1]}px;font-weight:600" in markup
    )
    assert 14 + button[1] + 14 >= 48, "the button is at least 48 px tall"
    assert f"font-size:{secondary[0]}px;line-height:{secondary[1]}px;color:#5D5A56" in markup
    assert 'height="48"' in markup and "border-radius:12px" in markup
    assert "max-width:560px" in markup and "padding:32px 24px" in markup


def test_each_language_names_its_own_font_stack_and_downloads_none() -> None:
    english = _render(MessageKind.CONFIRM_SIGN_UP, Language.EN)
    arabic = _render(MessageKind.CONFIRM_SIGN_UP, Language.AR)

    assert "font-family:'Inter',-apple-system,'Segoe UI',Roboto," in english
    assert "font-family:'Rubik','Segoe UI',Tahoma,'Geeza Pro',Arial," in arabic
    for markup in (english, arabic):
        assert "@import" not in markup and "@font-face" not in markup and "url(" not in markup
        assert "<link" not in markup


@pytest.mark.parametrize("kind", list(MessageKind))
@pytest.mark.parametrize("language", list(Language))
def test_nothing_remote_and_the_icon_is_the_inline_attachment(
    kind: MessageKind, language: Language
) -> None:
    structure = _structure(_render(kind, language))

    images = [attributes for tag, attributes in structure.tags if tag == "img"]
    assert images == [
        {
            "src": f"cid:{APP_ICON.content_id}",
            "width": "48",
            "height": "48",
            "alt": PRODUCT_NAME,
            "style": images[0]["style"],
        }
    ]
    for tag, attributes in structure.tags:
        if tag in {"img", "script", "iframe", "link", "source", "video", "audio"}:
            assert not str(attributes.get("src", "")).startswith(("http", "//"))
    assert not [tag for tag, _attributes in structure.tags if tag in {"script", "iframe", "form"}]


@pytest.mark.parametrize("kind", list(MessageKind))
@pytest.mark.parametrize("language", list(Language))
def test_no_letter_spacing_synthetic_italics_or_case_transforms(
    kind: MessageKind, language: Language
) -> None:
    markup = _render(kind, language).lower()

    for forbidden in ("letter-spacing", "font-style:italic", "text-transform", "<i>", "<em>"):
        assert forbidden not in markup


def test_light_values_inline_dark_values_for_clients_that_honour_them_and_no_royal_blue() -> None:
    markup = _render(MessageKind.RESET_PASSWORD, Language.EN)

    assert '<meta name="color-scheme" content="light dark">' in markup
    assert "color-scheme:light dark" in markup
    assert "@media (prefers-color-scheme: dark)" in markup
    for light in ("#FAF9F7", "#1F1E1B", "#5D5A56", "#DEDCD8"):
        assert light in markup
    for dark in ("#171613", "#BAB7B2", "#302F2C"):
        assert dark in markup
    assert 'bgcolor="#1F1E1B"' in markup, "a table-based button that works without CSS"
    assert "#0035d0" not in markup.lower(), "Royal Blue appears only in the icon"


@pytest.mark.parametrize("language", list(Language))
def test_the_heading_is_a_heading_and_the_preview_repeats_the_body_and_nothing_else(
    language: Language,
) -> None:
    markup = _render(MessageKind.CONFIRM_SIGN_UP, language)
    structure = _structure(markup)
    body = WORDS[MessageKind.CONFIRM_SIGN_UP].body.resolve(language)
    isolated = body.replace(PRODUCT_NAME, f'<bdi dir="ltr">{PRODUCT_NAME}</bdi>')

    assert [tag for tag, _attributes in structure.tags].count("h1") == 1
    preview = re.search(r'<div style="display:none;[^"]*"[^>]*>(.*?)</div>', markup)
    assert preview is not None
    assert preview.group(1) == isolated
    assert f"<title>{WORDS[MessageKind.CONFIRM_SIGN_UP].subject.resolve(language)}" in markup


@pytest.mark.parametrize("language", list(Language))
def test_every_inserted_value_is_escaped(language: Language) -> None:
    hostile = 'x"><script>alert(1)</script>@example.com'
    markup = render(
        MessageKind.CONFIRM_EMAIL_CHANGE,
        language,
        link='https://eulen.test/verify?token_hash=a"onmouseover="x&type=<b>',
        new_email=hostile,
    ).html

    assert "<script>" not in markup and "<b>" not in markup
    assert 'onmouseover="x' not in markup
    assert "&lt;script&gt;" in markup
    assert '<bdi dir="ltr">x&quot;&gt;&lt;script&gt;' in markup


def test_the_address_is_isolated_inside_arabic_text() -> None:
    markup = _render(MessageKind.CONFIRM_EMAIL_CHANGE, Language.AR)

    assert f'إلى <bdi dir="ltr">{NEW_ADDRESS}</bdi>.' in markup


# --------------------------------------------------------------------------- the plain text ---


@pytest.mark.parametrize("kind", LINK_KINDS)
@pytest.mark.parametrize("language", list(Language))
def test_the_plain_text_part_has_the_same_words_and_the_link_on_its_own_line(
    kind: MessageKind, language: Language
) -> None:
    text = _rendered(kind, language).text
    words = WORDS[kind]
    lines = text.splitlines()

    def isolated(value: str) -> str:
        return value.replace(
            PRODUCT_NAME, f"{LEFT_TO_RIGHT_ISOLATE}{PRODUCT_NAME}{POP_DIRECTIONAL_ISOLATE}"
        ).replace(NEW_EMAIL, f"{LEFT_TO_RIGHT_ISOLATE}{NEW_ADDRESS}{POP_DIRECTIONAL_ISOLATE}")

    assert lines[0] == isolated(words.heading.resolve(language))
    assert isolated(words.body.resolve(language)) in lines
    assert words.action is not None
    assert lines.index(LINK) == lines.index(f"{isolated(words.action.resolve(language))}:") + 1
    assert isolated(words.footer.resolve(language)) in lines
    assert "<" not in text.replace(LINK, ""), "no markup in the plain-text part"
    assert LEFT_TO_RIGHT_ISOLATE not in LINK and LINK in lines, "the link line carries no isolate"


@pytest.mark.parametrize("language", list(Language))
def test_the_plain_text_code_stands_alone_and_the_address_is_isolated(language: Language) -> None:
    code_text = render(MessageKind.VERIFICATION_CODE, language, code=CODE).text
    change_text = render(
        MessageKind.CONFIRM_EMAIL_CHANGE, language, link=LINK, new_email=NEW_ADDRESS
    ).text

    assert CODE in code_text.splitlines()
    assert f"{LEFT_TO_RIGHT_ISOLATE}{NEW_ADDRESS}{POP_DIRECTIONAL_ISOLATE}" in change_text
    assert f"{LEFT_TO_RIGHT_ISOLATE}{PRODUCT_NAME}{POP_DIRECTIONAL_ISOLATE}" in change_text


@pytest.mark.parametrize("kind", list(MessageKind))
@pytest.mark.parametrize("language", list(Language))
def test_the_subject_is_the_authored_line_and_nothing_else(
    kind: MessageKind, language: Language
) -> None:
    assert _rendered(kind, language).subject == WORDS[kind].subject.resolve(language)


@pytest.mark.parametrize(
    ("kind", "arguments"),
    [
        (MessageKind.CONFIRM_SIGN_UP, {}),
        (MessageKind.CONFIRM_SIGN_UP, {"link": LINK, "code": CODE}),
        (MessageKind.VERIFICATION_CODE, {"link": LINK}),
        (MessageKind.VERIFICATION_CODE, {}),
        (MessageKind.CONFIRM_EMAIL_CHANGE, {"link": LINK}),
        (MessageKind.RESET_PASSWORD, {"link": LINK, "new_email": NEW_ADDRESS}),
    ],
)
def test_a_message_with_a_hole_in_it_is_refused(
    kind: MessageKind, arguments: dict[str, str]
) -> None:
    with pytest.raises(ValueError, match=kind.value):
        render(kind, Language.EN, **arguments)


# -------------------------------------------------------------------------------- the links ---


@pytest.mark.parametrize("kind", list(VerificationType))
def test_a_link_is_the_client_verify_route_with_the_hash_and_the_type_only(
    kind: VerificationType,
) -> None:
    link = verification_link(ORIGIN, TOKEN_HASH, kind)

    assert link == f"{ORIGIN}/verify?token_hash={TOKEN_HASH}&type={kind.value}"


def test_the_types_are_the_ones_the_identity_provider_verifies() -> None:
    """`POST /verify` accepts these for an email link (`verify.go:644-658`)."""
    assert {kind.value for kind in VerificationType} == {
        "signup",
        "recovery",
        "magiclink",
        "email_change",
    }


# ----------------------------------------------------------------------------- the language ---


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({"locale": "ar"}, Language.AR),
        ({"locale": "en"}, Language.EN),
        ({"locale": "AR"}, None),
        ({"locale": "ar-JO"}, None),
        ({"locale": "fr"}, None),
        ({"locale": ["ar"]}, None),
        ({"locale": 1}, None),
        ({"locale": None}, None),
        ({"language": "ar"}, None),
        ({}, None),
        (None, None),
    ],
)
def test_only_exactly_ar_or_en_is_a_sign_up_language(
    metadata: dict[str, object] | None, expected: Language | None
) -> None:
    assert sign_up_language(metadata) is expected


@pytest.mark.parametrize(
    ("saved", "signed_up_in", "expected"),
    [
        (Language.AR, Language.EN, Language.AR),
        (Language.EN, Language.AR, Language.EN),
        (None, Language.AR, Language.AR),
        (None, Language.EN, Language.EN),
        (None, None, DEFAULT_LANGUAGE),
    ],
)
def test_the_saved_preference_then_the_sign_up_language_then_the_default(
    saved: Language | None, signed_up_in: Language | None, expected: Language
) -> None:
    assert choose_language(saved, signed_up_in) is expected


# ------------------------------------------------------------------------------- the icon ---

PROVENANCE = Path(str(resources.files("eulen.accounts").joinpath("assets"))) / (
    "eulen-app-icon-96.provenance.md"
)


def test_the_icon_is_the_recorded_96_pixel_png() -> None:
    record = PROVENANCE.read_text(encoding="utf-8")
    digest = hashlib.sha256(APP_ICON.data).hexdigest()

    assert f"| Result SHA-256 | `{digest}` |" in record
    assert APP_ICON.data[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", APP_ICON.data[16:24])
    assert (width, height) == (96, 96)
    assert "`dbb6aa8`" in record and "eulen-app-icon.svg" in record
    assert APP_ICON.content_type == "image/png"
