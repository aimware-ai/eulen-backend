"""Eulen's one email design: the layout every email it sends is rendered in (founder decisions
D20 and D22).

The design is the frontend's `docs/design/components/AuthEmail.md` §3: the app icon, a heading,
the body, one action — a button with its link written out beneath it, or a code set large — and a
hairline rule above a footer that says why the email arrived. One column on the page background,
no card. The account emails (`account_email.py`) and every notification email
(`eulen/services/copy.py`) are written as an `Email` and rendered here, so the two families share
one layout, one set of sizes and colors, and one set of tests rather than two copies that drift.

**Designed HTML and a plain-text part with the same words.** The cost §22.1 named for HTML — an
Arabic template that needs `dir="rtl"` and an English one that does not, of which one gets tested —
is paid once, here: one renderer serves both languages, and the direction, alignment and type sizes
are data per language (`_TYPE`).

**Nothing remote.** No web font, no remote image, no tracking pixel: the app icon travels inside the
message as an inline attachment (`APP_ICON`), and the mail provider's click and open tracking are
off for the sending domain (`OPERATIONS.md`).

**Every value is inserted by name and escaped.** Words are authored with `{named}` placeholders
(`Sentence`), and a value reaches the HTML only through `html.escape` — an address, a task's
name, an institution's name or anything else a person typed cannot add markup. A value that can
be written in either direction is isolated (`Isolated`), so it keeps its own direction inside the
sentence around it: `<bdi>` in HTML, Unicode's isolates in plain text (`AuthEmail.md` §2).

**The kernel owns it** (`EULEN_MODULAR_MONOLITH.md` D3(a)): the account emails are the kernel's and
the notification emails are the platform tier's, and the tier may import the kernel, never the
reverse.
"""

from __future__ import annotations

import html
import re
import string
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib import resources
from typing import Final, Literal

from eulen.accounts.copy import LocalisedText
from eulen.accounts.models import Language

# ----------------------------------------------------------------------------- the message ---


@dataclass(frozen=True, slots=True)
class InlineImage:
    """An image carried inside the message and referenced from its HTML as `cid:<content_id>`."""

    content_id: str
    filename: str
    content_type: str
    data: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class DesignedMessage:
    """One rendered email, ready for a mailer.

    Its address, its parts and its idempotency key are kept out of `repr`: an account email's parts
    carry a one-time link or code, and a message that reached a log line or an exception's text by
    accident would put it there (`FRONTEND_TECH_STACK.md` §8.2).
    """

    to: str = field(repr=False)
    subject: str
    html: str = field(repr=False)
    text: str = field(repr=False)
    inline_images: tuple[InlineImage, ...]
    idempotency_key: str = field(repr=False)
    """The same for every attempt at one message, so a provider that already accepted it does
    not send it twice when the same message is asked for again."""


# ------------------------------------------------------------------------------ the words ---

PRODUCT_NAME: Final = "Eulen"
"""Latin in both languages, and isolated wherever it appears so it keeps its own direction
inside Arabic text (`AuthEmail.md` §2)."""

LEFT_TO_RIGHT_ISOLATE: Final = "⁦"
FIRST_STRONG_ISOLATE: Final = "⁨"
POP_DIRECTIONAL_ISOLATE: Final = "⁩"
"""Unicode's isolates, the plain-text counterpart of `<bdi>` (`AuthEmail.md` §2): left to right
for a value that is always Latin, first-strong for one whose direction is its own."""

FALLBACK_LINE: Final = LocalisedText(
    en="If the button doesn't work, copy this link into your browser:",
    ar="إذا لم يعمل الزر، انسخ هذا الرابط في متصفحك:",
)
"""Shown above the full link in every message that has a button (`AuthEmail.md` §4)."""


@dataclass(frozen=True, slots=True)
class Isolated:
    """A value that keeps its own direction inside the sentence it is inserted into.

    `ltr` for what is always written left to right — an email address. `auto` for what may be
    written in either script — a task's name, an institution's name — which then takes the
    direction of its own first strong character, whatever the language around it.
    """

    value: str
    direction: Literal["ltr", "auto"]


type Value = str | Isolated
"""What fills a placeholder: text inserted as it is (escaped), or an isolated value."""


@dataclass(frozen=True, slots=True)
class Sentence:
    """Authored words in one language, with the values that fill their `{named}` placeholders.

    **Every placeholder filled, and nothing else passed.** A sentence whose placeholders and
    values disagree raises when it is built, rather than rendering a hole or silently dropping a
    value somebody meant to show.
    """

    authored: str
    values: Mapping[str, Value] = field(default_factory=dict)

    def __post_init__(self) -> None:
        named = {name for _literal, name, _spec, _conversion in _parse(self.authored) if name}
        if named != set(self.values):
            raise ValueError(
                f"placeholders {sorted(named)} and values {sorted(self.values)} must match"
            )

    def plain(self) -> str:
        """The sentence with its values as they are and no isolates — for a subject line, which
        the mail client shows as a header rather than as text in a direction. A line break or
        tab a person typed into a value becomes one space, so it cannot reach the header; a
        no-break space a formatter wrote stays."""
        return "".join(
            literal + (_LINE_BREAKS.sub(" ", _raw(self.values[name])) if name else "")
            for literal, name, _spec, _conversion in _parse(self.authored)
        )

    def as_html(self) -> str:
        """Escaped, with the product name and every isolated value in a `<bdi>`."""
        return "".join(
            _isolated_product_html(literal) + (_value_html(self.values[name]) if name else "")
            for literal, name, _spec, _conversion in _parse(self.authored)
        )

    def as_text(self) -> str:
        """Plain, with the product name and every isolated value between Unicode isolates."""
        return "".join(
            _isolated_product_text(literal) + (_value_text(self.values[name]) if name else "")
            for literal, name, _spec, _conversion in _parse(self.authored)
        )


_LINE_BREAKS: Final = re.compile(r"[\r\n\t\v\f\x85\u2028\u2029]+")
"""What may not travel into a header: every line and paragraph separator, and tabs."""


def _parse(authored: str) -> list[tuple[str, str | None, str | None, str | None]]:
    """`authored` as `string.Formatter` reads a format string: literal text, then the field that
    follows it. A field with a format spec or a conversion is refused — words are authored with
    bare names, and every value is formatted for its language before it is inserted."""
    parsed = list(string.Formatter().parse(authored))
    for _literal, name, spec, conversion in parsed:
        if name is not None and (not name.isidentifier() or spec or conversion):
            raise ValueError(f"placeholder {name!r} must be a bare name")
    return parsed


def _raw(value: Value) -> str:
    return value.value if isinstance(value, Isolated) else value


def _isolated_product_html(literal: str) -> str:
    return html.escape(literal, quote=True).replace(
        PRODUCT_NAME, f'<bdi dir="ltr">{PRODUCT_NAME}</bdi>'
    )


def _isolated_product_text(literal: str) -> str:
    return literal.replace(
        PRODUCT_NAME, f"{LEFT_TO_RIGHT_ISOLATE}{PRODUCT_NAME}{POP_DIRECTIONAL_ISOLATE}"
    )


def _value_html(value: Value) -> str:
    if isinstance(value, Isolated):
        return f'<bdi dir="{value.direction}">{html.escape(value.value, quote=True)}</bdi>'
    return html.escape(value, quote=True)


def _value_text(value: Value) -> str:
    if isinstance(value, Isolated):
        opening = LEFT_TO_RIGHT_ISOLATE if value.direction == "ltr" else FIRST_STRONG_ISOLATE
        return f"{opening}{value.value}{POP_DIRECTIONAL_ISOLATE}"
    return value


@dataclass(frozen=True, slots=True)
class Action:
    """The one thing the email asks of its reader: a button, and the same link written out."""

    label: str
    link: str
    """Built by the caller from configuration — the client's origin — never from a request."""


@dataclass(frozen=True, slots=True)
class Email:
    """One email's content in one language, in the order the layout shows it (`AuthEmail.md` §3).

    At most one of `action` and `code`: a message asks for one thing.
    """

    subject: str
    heading: Sentence
    paragraphs: tuple[Sentence, ...]
    footer: Sentence
    action: Action | None = None
    code: str | None = None
    """A code the reader types, set large, in the digits it was issued in."""

    def __post_init__(self) -> None:
        if not self.paragraphs:
            raise ValueError("an email has at least one paragraph")
        if self.action is not None and self.code is not None:
            raise ValueError("an email asks for one thing: a link or a code, never both")


@dataclass(frozen=True, slots=True)
class Rendered:
    """One message in one language: its subject and its two parts."""

    subject: str
    html: str = field(repr=False)
    text: str = field(repr=False)


# ---------------------------------------------------------------------------- the picture ---

APP_ICON: Final = InlineImage(
    content_id="eulen-app-icon",
    filename="eulen-app-icon.png",
    content_type="image/png",
    data=resources.files("eulen.accounts").joinpath("assets", "eulen-app-icon-96.png").read_bytes(),
)
"""The app icon, an Ivory mascot on a Royal Blue tile, as a 96 × 96 PNG shown at 48 × 48
(`AuthEmail.md` §3). Rasterized once from the frontend's `brand/eulen-app-icon.svg`;
`assets/eulen-app-icon-96.provenance.md` records how, and a test holds the file to it. Every email
the layout renders references it, so every message carries it as an inline attachment."""

ICON_DISPLAY_PIXELS: Final = 48


# ----------------------------------------------------------------------------- the layout ---


@dataclass(frozen=True, slots=True)
class _Size:
    """A font size and its line height, in px: email clients do not support `rem` reliably."""

    font: int
    line: int


@dataclass(frozen=True, slots=True)
class _Typography:
    """Everything that differs between an English and an Arabic message (`AuthEmail.md` §2, §3).

    Alignment is written per language rather than with logical properties, because email clients
    do not support logical properties reliably.
    """

    lang: str
    direction: str
    align: str
    fonts: str
    heading: _Size
    body: _Size
    button: _Size
    code: _Size
    secondary: _Size


_TYPE: Final[Mapping[Language, _Typography]] = {
    Language.EN: _Typography(
        lang="en",
        direction="ltr",
        align="left",
        fonts="'Inter',-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif",
        heading=_Size(24, 32),
        body=_Size(16, 26),
        button=_Size(16, 20),
        code=_Size(28, 36),
        secondary=_Size(14, 22),
    ),
    Language.AR: _Typography(
        lang="ar",
        direction="rtl",
        align="right",
        fonts="'Rubik','Segoe UI',Tahoma,'Geeza Pro',Arial,sans-serif",
        heading=_Size(26, 40),
        body=_Size(17, 30),
        # 24 px of line height rather than English's 20: Arabic needs more height than Latin at
        # the same nominal size (`CLAUDE.md` §5), and the button stays at least 48 px tall
        # either way (14 + 24 + 14 = 52).
        button=_Size(17, 24),
        code=_Size(28, 36),
        secondary=_Size(15, 26),
    ),
}

_PAGE: Final = "#FAF9F7"
_TEXT: Final = "#1F1E1B"
_SECONDARY: Final = "#5D5A56"
_RULE: Final = "#DEDCD8"
_DARK_PAGE: Final = "#171613"
_DARK_TEXT: Final = "#FAF9F7"
_DARK_SECONDARY: Final = "#BAB7B2"
_DARK_RULE: Final = "#302F2C"
"""`AuthEmail.md` §3's colors, which are `06-color.md`'s tokens. The button is the text color —
dark on light, light on dark — and never Royal Blue, which appears only in the icon."""

_DARK_STYLES: Final = (
    ":root{color-scheme:light dark;supported-color-schemes:light dark;}"
    "@media (prefers-color-scheme: dark){"
    f".eulen-page{{background-color:{_DARK_PAGE} !important;}}"
    f".eulen-text{{color:{_DARK_TEXT} !important;}}"
    f".eulen-secondary,.eulen-secondary a{{color:{_DARK_SECONDARY} !important;}}"
    f".eulen-rule{{border-top-color:{_DARK_RULE} !important;}}"
    f".eulen-button{{background-color:{_DARK_TEXT} !important;}}"
    f".eulen-button a{{color:{_DARK_PAGE} !important;}}"
    "}"
)
"""The dark values, for the clients that honor `prefers-color-scheme`; the light ones are inline,
so a client that reads no `<style>` still shows a complete, readable message."""


def render(email: Email, language: Language) -> Rendered:
    """`email` as its subject, its designed HTML part and its plain-text part, in `language`."""
    return Rendered(
        subject=email.subject,
        html=_html(email, language),
        text=_text(email, language),
    )


def _text(email: Email, language: Language) -> str:
    """The plain-text part: the same words, the link or the code on a line of its own.

    The link and the code stand alone on their lines, with no isolate around them, so a client
    that turns addresses into links sees the whole address and nothing else; alone on a line,
    each is laid out left to right by its own characters.
    """
    lines = [email.heading.as_text(), ""]
    for paragraph in email.paragraphs:
        lines += [paragraph.as_text(), ""]
    if email.action is not None:
        lines += [f"{Sentence(email.action.label).as_text()}:", email.action.link]
    elif email.code is not None:
        lines.append(email.code)
    else:
        lines.pop()
    lines += ["", email.footer.as_text(), ""]
    return "\n".join(lines)


def _html(email: Email, language: Language) -> str:
    """The designed part (`AuthEmail.md` §3): one column, no card, every table presentational.

    The light colors are inline on every element that shows one, so a client that drops the
    `<style>` block still renders the whole message; the dark values sit in that block for the
    clients that honor `prefers-color-scheme`. Every layout table repeats `lang` and `dir`, which
    some clients read from the table rather than from the document.
    """
    t = _TYPE[language]
    scope = f'lang="{t.lang}" dir="{t.direction}"'
    table = f'role="presentation" cellpadding="0" cellspacing="0" border="0" {scope}'
    font = f"font-family:{t.fonts};"
    subject = html.escape(email.subject, quote=True)
    first = email.paragraphs[0].as_html()

    def text_block(size: _Size, css_class: str, color: str, content: str, extra: str = "") -> str:
        return (
            f'<p class="{css_class}" style="margin:0;{font}font-size:{size.font}px;'
            f'line-height:{size.line}px;color:{color};text-align:{t.align};{extra}">'
            f"{content}</p>"
        )

    def row(content: str, *, css_class: str = "", style: str = "padding:0 0 24px 0;") -> str:
        class_attribute = f' class="{css_class}"' if css_class else ""
        return (
            f'<tr><td{class_attribute} align="{t.align}" style="{style}text-align:{t.align};">'
            f"{content}</td></tr>"
        )

    icon = (
        f'<img src="cid:{APP_ICON.content_id}" width="{ICON_DISPLAY_PIXELS}" '
        f'height="{ICON_DISPLAY_PIXELS}" alt="{PRODUCT_NAME}" style="display:block;'
        f"width:{ICON_DISPLAY_PIXELS}px;height:{ICON_DISPLAY_PIXELS}px;border:0;outline:none;"
        'text-decoration:none;">'
    )
    heading = (
        f'<h1 class="eulen-text" style="margin:0;{font}font-size:{t.heading.font}px;'
        f'line-height:{t.heading.line}px;font-weight:600;color:{_TEXT};text-align:{t.align};">'
        f"{email.heading.as_html()}</h1>"
    )
    rows = [row(icon), row(heading)]
    rows += [
        row(text_block(t.body, "eulen-text", _TEXT, paragraph.as_html()))
        for paragraph in email.paragraphs
    ]
    if email.action is not None:
        href = html.escape(email.action.link, quote=True)
        label = Sentence(email.action.label).as_html()
        button = (
            f"<table {table}><tr>"
            f'<td class="eulen-button" align="center" valign="middle" height="48" '
            f'bgcolor="{_TEXT}" style="border-radius:12px;background-color:{_TEXT};">'
            f'<a href="{href}" style="display:inline-block;padding:14px 24px;{font}'
            f"font-size:{t.button.font}px;line-height:{t.button.line}px;font-weight:600;"
            f'color:{_PAGE};text-decoration:none;border-radius:12px;">{label}</a>'
            "</td></tr></table>"
        )
        fallback = text_block(
            t.secondary,
            "eulen-secondary",
            _SECONDARY,
            Sentence(FALLBACK_LINE.resolve(language)).as_html(),
        ) + (
            f'<p class="eulen-secondary" dir="ltr" style="margin:0;{font}'
            f"font-size:{t.secondary.font}px;line-height:{t.secondary.line}px;"
            f'color:{_SECONDARY};text-align:{t.align};word-break:break-all;">'
            f'<a href="{href}" dir="ltr" style="color:{_SECONDARY};text-decoration:underline;">'
            f"{href}</a></p>"
        )
        rows += [row(button), row(fallback, css_class="eulen-secondary")]
    elif email.code is not None:
        rows.append(
            row(
                f'<p class="eulen-text" dir="ltr" style="margin:0;{font}font-size:{t.code.font}px;'
                f"line-height:{t.code.line}px;font-weight:600;color:{_TEXT};"
                f'text-align:{t.align};">{html.escape(email.code, quote=True)}</p>'
            )
        )
    rows.append(
        row(
            text_block(t.secondary, "eulen-secondary", _SECONDARY, email.footer.as_html()),
            css_class="eulen-rule",
            style=f"padding:24px 0 0 0;border-top:1px solid {_RULE};",
        )
    )
    preview = (
        f'<div style="display:none;max-height:0;max-width:0;overflow:hidden;opacity:0;'
        f'font-size:1px;line-height:1px;color:{_PAGE};mso-hide:all;" {scope}>{first}</div>'
    )
    return (
        "<!DOCTYPE html>"
        f"<html {scope}><head>"
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        '<meta name="supported-color-schemes" content="light dark">'
        f"<title>{subject}</title>"
        f"<style>{_DARK_STYLES}</style>"
        "</head>"
        f'<body class="eulen-page" style="margin:0;padding:0;background-color:{_PAGE};">'
        f"{preview}"
        f'<table {table} class="eulen-page" width="100%" bgcolor="{_PAGE}" '
        f'style="background-color:{_PAGE};"><tr><td align="center" style="padding:32px 24px;">'
        f'<!--[if mso]><table {table} width="560" align="center"><tr><td><![endif]-->'
        f'<table {table} width="100%" style="max-width:560px;">'
        f"{''.join(rows)}"
        "</table>"
        "<!--[if mso]></td></tr></table><![endif]-->"
        "</td></tr></table>"
        "</body></html>"
    )


__all__ = [
    "APP_ICON",
    "FALLBACK_LINE",
    "FIRST_STRONG_ISOLATE",
    "ICON_DISPLAY_PIXELS",
    "LEFT_TO_RIGHT_ISOLATE",
    "POP_DIRECTIONAL_ISOLATE",
    "PRODUCT_NAME",
    "Action",
    "DesignedMessage",
    "Email",
    "InlineImage",
    "Isolated",
    "Rendered",
    "Sentence",
    "Value",
    "render",
]
