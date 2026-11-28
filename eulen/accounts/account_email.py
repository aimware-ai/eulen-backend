"""Account emails: the messages the identity provider asks Eulen to send (§32.115, founder
decision D20 of 2026-11-23).

Confirming an address at sign-up, resetting a password, and every other account message the
identity provider can send under Eulen's configuration. They are the first thing a new student
receives from Eulen, so they carry the identity and the student's language from the first line.
The design is the frontend's `docs/design/components/AuthEmail.md`; this module is its
implementation, and the hook that receives the provider's request is `send_email_hook.py`.

**Designed HTML and a plain-text part with the same words.** Notification email stays plain
text by §22.1's decision; D20 makes these account messages the exception, because they are the
product's first impression and the founders asked for them to look like Eulen. The cost §22.1
named — an Arabic template that needs `dir="rtl"` and an English one that does not, of which
one gets tested — is paid here deliberately: one renderer serves both languages, the direction,
alignment and type sizes are data per language (`_TYPE`), and the tests render every message in
both.

**Nothing remote.** No web font, no remote image, no tracking pixel: the app icon travels inside
the message as an inline attachment (`APP_ICON`), and the mail provider's click tracking is
switched off for the sending domain (`OPERATIONS.md`), because a rewritten link would carry the
one-time value through a third party.

**The only values inserted are the link, the new address and the code**, each escaped for
HTML. The link is built from the configured client origin and the client's `/verify` route
(`verification_link`), never from anything the request carries.

**The kernel declares what it needs from a mailer** (`AccountMailer`), and the composition root
hands it the platform's mailer (`eulen.services.mail`), which is the same Resend integration
every other email goes through (§32.15). The port is here, beneath the tier, so the tier can
implement it without the kernel importing upward (D3(a)).
"""

from __future__ import annotations

import html
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from importlib import resources
from typing import Final, Protocol
from urllib.parse import urlencode

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.copy import LocalisedText
from eulen.accounts.identity import LAUNCH_PROVIDER
from eulen.accounts.models import DEFAULT_LANGUAGE, Language
from eulen.accounts.service import find_by_identity

# ------------------------------------------------------------------------- the mail port ---


@dataclass(frozen=True, slots=True)
class InlineImage:
    """An image carried inside the message and referenced from its HTML as `cid:<content_id>`."""

    content_id: str
    filename: str
    content_type: str
    data: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class DesignedMessage:
    """One rendered account email, ready for a mailer.

    Its address, its parts and its idempotency key are kept out of `repr`: the parts carry a
    one-time link or code, and a message that reached a log line or an exception's text by
    accident would put it there (`FRONTEND_TECH_STACK.md` §8.2).
    """

    to: str = field(repr=False)
    subject: str
    html: str = field(repr=False)
    text: str = field(repr=False)
    inline_images: tuple[InlineImage, ...]
    idempotency_key: str = field(repr=False)
    """The same for every attempt at one message, so a provider that already accepted it does
    not send it twice when the identity provider retries a request whose answer it lost."""


class Delivery(StrEnum):
    """What became of one message, as the mailer can tell — and what the hook may say about it."""

    SENT = "sent"
    RATE_LIMITED = "rate_limited"
    """The provider's per-second limit: worth trying again in a moment."""

    UNAVAILABLE = "unavailable"
    """A timeout, a lost connection, the provider's own failure or a spent quota: the student
    can retry, and an operator may have something to fix."""

    REFUSED = "refused"
    """The provider refused the request itself — a key, a sender domain, a field. A
    configuration fault: retrying the same request cannot change the answer."""

    NOT_CONFIGURED = "not_configured"
    """No mail provider in this deployment, so nothing was attempted."""


class AccountMailer(Protocol):
    """What account emails need from a mailer (§32.15), filled with the platform's own."""

    @property
    def is_configured(self) -> bool:
        """Whether this deployment can send at all — no I/O."""
        ...

    async def send_designed(self, message: DesignedMessage, *, timeout: float) -> Delivery:
        """Send one designed message once, within `timeout` seconds. Never raises."""
        ...


# ------------------------------------------------------------------------------ the words ---


class MessageKind(StrEnum):
    """Every account message Eulen sends (`AuthEmail.md` §4)."""

    CONFIRM_SIGN_UP = "confirm_sign_up"
    RESET_PASSWORD = "reset_password"
    SIGN_IN_LINK = "sign_in_link"
    CONFIRM_NEW_EMAIL = "confirm_new_email"
    """Sent to the address a student is changing to."""

    CONFIRM_EMAIL_CHANGE = "confirm_email_change"
    """Sent to the address a student is changing from, naming the new one."""

    VERIFICATION_CODE = "verification_code"


@dataclass(frozen=True, slots=True)
class Words:
    """One message's words, in the order the layout shows them (`AuthEmail.md` §3, §4)."""

    subject: LocalisedText
    heading: LocalisedText
    body: LocalisedText
    action: LocalisedText | None
    """The button's label. `None` for a message whose action is a code rather than a link."""

    footer: LocalisedText


PRODUCT_NAME: Final = "Eulen"
"""Latin in both languages, and isolated wherever it appears so it keeps its own direction
inside Arabic text (`AuthEmail.md` §2)."""

NEW_EMAIL: Final = "{new_email}"
"""The one placeholder the words carry: the address a student is changing to."""

FALLBACK_LINE: Final = LocalisedText(
    en="If the button doesn't work, copy this link into your browser:",
    ar="إذا لم يعمل الزر، انسخ هذا الرابط في متصفحك:",
)
"""Shown above the full link in every message that has a button (`AuthEmail.md` §4)."""

WORDS: Final[Mapping[MessageKind, Words]] = {
    MessageKind.CONFIRM_SIGN_UP: Words(
        subject=LocalisedText(
            en="Confirm your email for Eulen",
            ar="أكِّد بريدك الإلكتروني لحسابك في Eulen",
        ),
        heading=LocalisedText(en="Confirm your email", ar="أكِّد بريدك الإلكتروني"),
        body=LocalisedText(
            en="Confirm this address to finish setting up your Eulen account.",
            ar="أكِّد هذا العنوان لإكمال إعداد حسابك في Eulen.",
        ),
        action=LocalisedText(en="Confirm email", ar="تأكيد البريد الإلكتروني"),
        footer=LocalisedText(
            en="If you didn't sign up for Eulen, you can ignore this email.",
            ar="إذا لم تُنشئ حسابًا في Eulen، يمكنك تجاهل هذه الرسالة.",
        ),
    ),
    MessageKind.RESET_PASSWORD: Words(
        subject=LocalisedText(
            en="Reset your Eulen password", ar="إعادة تعيين كلمة المرور في Eulen"
        ),
        heading=LocalisedText(en="Reset your password", ar="أعِد تعيين كلمة المرور"),
        body=LocalisedText(
            en="Choose a new password for your Eulen account.",
            ar="اختر كلمة مرور جديدة لحسابك في Eulen.",
        ),
        action=LocalisedText(en="Choose a new password", ar="اختيار كلمة مرور جديدة"),
        footer=LocalisedText(
            en=(
                "If you didn't ask to reset your password, you can ignore this email. "
                "Your password stays the same."
            ),
            ar=(
                "إذا لم تطلب إعادة تعيين كلمة المرور، يمكنك تجاهل هذه الرسالة، "
                "وستبقى كلمة مرورك كما هي."
            ),
        ),
    ),
    MessageKind.SIGN_IN_LINK: Words(
        subject=LocalisedText(en="Your Eulen sign-in link", ar="رابط تسجيل الدخول إلى Eulen"),
        heading=LocalisedText(en="Sign in to Eulen", ar="سجِّل الدخول إلى Eulen"),
        body=LocalisedText(
            en="Use this link to sign in to your account.",
            ar="استخدم هذا الرابط لتسجيل الدخول إلى حسابك.",
        ),
        action=LocalisedText(en="Sign in", ar="تسجيل الدخول"),
        footer=LocalisedText(
            en="If you didn't try to sign in, you can ignore this email.",
            ar="إذا لم تحاول تسجيل الدخول، يمكنك تجاهل هذه الرسالة.",
        ),
    ),
    MessageKind.CONFIRM_NEW_EMAIL: Words(
        subject=LocalisedText(
            en="Confirm your new email for Eulen",
            ar="أكِّد بريدك الإلكتروني الجديد لحسابك في Eulen",
        ),
        heading=LocalisedText(en="Confirm your new email", ar="أكِّد بريدك الإلكتروني الجديد"),
        body=LocalisedText(
            en="Confirm this address to use it for your Eulen account.",
            ar="أكِّد هذا العنوان لاستخدامه في حسابك في Eulen.",
        ),
        action=LocalisedText(en="Confirm new email", ar="تأكيد البريد الجديد"),
        footer=LocalisedText(
            en="If you didn't ask to change your email, you can ignore this email.",
            ar="إذا لم تطلب تغيير بريدك الإلكتروني، يمكنك تجاهل هذه الرسالة.",
        ),
    ),
    MessageKind.CONFIRM_EMAIL_CHANGE: Words(
        subject=LocalisedText(
            en="Confirm the change to your email", ar="أكِّد تغيير بريدك الإلكتروني"
        ),
        heading=LocalisedText(
            en="Confirm the change to your email", ar="أكِّد تغيير بريدك الإلكتروني"
        ),
        body=LocalisedText(
            en=(
                "Your Eulen account's email is changing to {new_email}. "
                "Confirm the change from this address too."
            ),
            ar=(
                "سيتغيّر البريد الإلكتروني لحسابك في Eulen إلى {new_email}. "
                "أكِّد التغيير من هذا العنوان أيضًا."
            ),
        ),
        action=LocalisedText(en="Confirm the change", ar="تأكيد التغيير"),
        footer=LocalisedText(
            en="If you didn't ask for this, don't confirm. Your email stays the same.",
            ar="إذا لم تطلب ذلك، فلا تؤكِّد التغيير، وسيبقى بريدك الإلكتروني كما هو.",
        ),
    ),
    MessageKind.VERIFICATION_CODE: Words(
        subject=LocalisedText(en="Your Eulen verification code", ar="رمز التحقق الخاص بك في Eulen"),
        heading=LocalisedText(en="Your verification code", ar="رمز التحقق الخاص بك"),
        body=LocalisedText(en="Enter this code to continue:", ar="أدخل هذا الرمز للمتابعة:"),
        action=None,
        footer=LocalisedText(
            en="If you didn't ask for a code, you can ignore this email.",
            ar="إذا لم تطلب رمزًا، يمكنك تجاهل هذه الرسالة.",
        ),
    ),
}
"""`AuthEmail.md` §4, word for word, in both languages.

No message says how long its link or code lasts: the lifetime is the identity provider's setting,
and repeating it here would be a second source that can drift (`CLAUDE.md` §6, item 3)."""


# ------------------------------------------------------------------------------ the links ---


class VerificationType(StrEnum):
    """The `type` the client's `/verify` route hands back to the identity provider with the
    token hash, exactly as the provider's `POST /verify` names it."""

    SIGN_UP = "signup"
    RECOVERY = "recovery"
    MAGIC_LINK = "magiclink"
    EMAIL_CHANGE = "email_change"


VERIFY_PATH: Final = "/verify"
"""The client's route that consumes `token_hash` and `type` once (`FRONTEND_TECH_STACK.md`
§3.15, §8.2)."""


def verification_link(client_origin: str, token_hash: str, kind: VerificationType) -> str:
    """`<client_origin>/verify?token_hash=…&type=…`, and nothing else.

    **Why the client's route and not the identity provider's.** The provider's own templates link
    to its `GET /verify` on the provider's host (`templatemailer.go:224-235`: the URL path resolved
    against `API_EXTERNAL_URL`), which consumes the value server-side and redirects with tokens. The
    client instead posts `token_hash` and `type` to the provider's `POST /verify` itself, which
    accepts exactly those two fields (`verify.go:83-86`) and finds the token by its hash, the
    `pkce_` prefix included (`verify.go:644-658`), so the hash goes into the link verbatim.

    **No `redirect_to`.** The provider passes the caller's `redirect_to` through to the hook, but a
    link built from a request value would let a caller choose where a one-time value lands; the
    client decides where a verified student goes next.
    """
    return f"{client_origin}{VERIFY_PATH}?{urlencode({'token_hash': token_hash, 'type': kind})}"


# ---------------------------------------------------------------------------- the language ---

SIGN_UP_LOCALE_KEY: Final = "locale"
"""The key the client puts the interface language under at sign-up, `options.data.locale`, which
the identity provider stores as `user_metadata.locale` (`AuthEmail.md` §6).

For an account that signed in through an OAuth provider the same key may hold that provider's
`locale` claim instead: GoTrue merges the provider's claims into `user_metadata` when it links the
identity (`internal/api/external.go:326`, `provider/provider.go:107`). That value is used under the
same rule — exactly `ar` or `en`, or not at all — and only until the Eulen account exists, which
for such a student is their first authenticated request."""


def sign_up_language(user_metadata: Mapping[str, object] | None) -> Language | None:
    """The interface language the client sent at sign-up, or `None`.

    Exactly `"ar"` or `"en"`, and nothing else: the value is whatever a caller wrote into its own
    sign-up request, so anything that is not one of Eulen's two languages is ignored rather than
    guessed at (`AuthEmail.md` §6).
    """
    if user_metadata is None:
        return None
    value = user_metadata.get(SIGN_UP_LOCALE_KEY)
    for language in Language:
        if value == language.value:
            return language
    return None


def choose_language(saved: Language | None, signed_up_in: Language | None) -> Language:
    """`AuthEmail.md` §2's order: the Eulen account's saved preference, then the sign-up
    language, then `DEFAULT_LANGUAGE`."""
    if saved is not None:
        return saved
    if signed_up_in is not None:
        return signed_up_in
    return DEFAULT_LANGUAGE


async def resolve_language(
    session: AsyncSession, subject: uuid.UUID, user_metadata: Mapping[str, object] | None
) -> Language:
    """The language a student's account email is written in.

    `subject` is the identity provider's id for the student — the `sub` every token carries, which
    is what `user_identities` records (§5.2). A Eulen account exists only once the student has made
    an authenticated request, so a sign-up confirmation never finds one and falls back to the
    language the client sent; a password reset usually does.
    """
    account = await find_by_identity(session, LAUNCH_PROVIDER, str(subject))
    saved = account.preferred_language if account is not None else None
    return choose_language(saved, sign_up_language(user_metadata))


# ---------------------------------------------------------------------------- the picture ---

APP_ICON: Final = InlineImage(
    content_id="eulen-app-icon",
    filename="eulen-app-icon.png",
    content_type="image/png",
    data=resources.files("eulen.accounts").joinpath("assets", "eulen-app-icon-96.png").read_bytes(),
)
"""The app icon, an Ivory mascot on a Royal Blue tile, as a 96 × 96 PNG shown at 48 × 48
(`AuthEmail.md` §3). Rasterized once from the frontend's `brand/eulen-app-icon.svg`;
`assets/eulen-app-icon-96.provenance.md` records how, and a test holds the file to it."""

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
        fonts="'IBM Plex Sans',-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif",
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
        fonts="'IBM Plex Sans Arabic','Segoe UI',Tahoma,'Geeza Pro',Arial,sans-serif",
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

LEFT_TO_RIGHT_ISOLATE: Final = "⁦"
POP_DIRECTIONAL_ISOLATE: Final = "⁩"
"""Unicode's isolates, the plain-text counterpart of `<bdi>` (`AuthEmail.md` §2)."""


@dataclass(frozen=True, slots=True)
class Rendered:
    """One message in one language: its subject and its two parts."""

    subject: str
    html: str = field(repr=False)
    text: str = field(repr=False)


def render(
    kind: MessageKind,
    language: Language,
    *,
    link: str | None = None,
    code: str | None = None,
    new_email: str | None = None,
) -> Rendered:
    """`kind` in `language`, with its link or its code, and the new address where it names one.

    A message with a button needs a link and takes no code; the verification code is the reverse;
    the email-change message to the current address needs the new address. Any other combination
    is a caller's mistake and raises, rather than rendering a message with a hole in it.
    """
    words = WORDS[kind]
    if (words.action is None) != (link is None) or (words.action is None) == (code is None):
        raise ValueError(f"{kind} takes a link or a code, never both and never neither")
    if (NEW_EMAIL in words.body.en) != (new_email is not None):
        raise ValueError(f"{kind} names the new address if and only if its words do")
    return Rendered(
        subject=words.subject.resolve(language),
        html=_html(words, language, link=link, code=code, new_email=new_email),
        text=_text(words, language, link=link, code=code, new_email=new_email),
    )


def _isolated_html(authored: str, new_email: str | None) -> str:
    """Authored words as HTML: escaped, with the product name and the address isolated."""
    escaped = html.escape(authored, quote=True).replace(
        PRODUCT_NAME, f'<bdi dir="ltr">{PRODUCT_NAME}</bdi>'
    )
    if new_email is None:
        return escaped
    return escaped.replace(NEW_EMAIL, f'<bdi dir="ltr">{html.escape(new_email, quote=True)}</bdi>')


def _isolated_text(authored: str, new_email: str | None) -> str:
    """Authored words as plain text, the product name and the address isolated."""
    text = authored.replace(
        PRODUCT_NAME, f"{LEFT_TO_RIGHT_ISOLATE}{PRODUCT_NAME}{POP_DIRECTIONAL_ISOLATE}"
    )
    if new_email is None:
        return text
    return text.replace(NEW_EMAIL, f"{LEFT_TO_RIGHT_ISOLATE}{new_email}{POP_DIRECTIONAL_ISOLATE}")


def _text(
    words: Words,
    language: Language,
    *,
    link: str | None,
    code: str | None,
    new_email: str | None,
) -> str:
    """The plain-text part: the same words, the link or the code on a line of its own.

    The link and the code stand alone on their lines, with no isolate around them, so a client
    that turns addresses into links sees the whole address and nothing else; alone on a line,
    each is laid out left to right by its own characters.
    """
    lines = [
        _isolated_text(words.heading.resolve(language), None),
        "",
        _isolated_text(words.body.resolve(language), new_email),
        "",
    ]
    if words.action is not None and link is not None:
        lines += [f"{_isolated_text(words.action.resolve(language), None)}:", link]
    elif code is not None:
        lines.append(code)
    lines += ["", _isolated_text(words.footer.resolve(language), None), ""]
    return "\n".join(lines)


def _html(
    words: Words,
    language: Language,
    *,
    link: str | None,
    code: str | None,
    new_email: str | None,
) -> str:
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
    subject = html.escape(words.subject.resolve(language), quote=True)
    body = _isolated_html(words.body.resolve(language), new_email)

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
        f"{_isolated_html(words.heading.resolve(language), None)}</h1>"
    )
    rows = [
        row(icon),
        row(heading),
        row(text_block(t.body, "eulen-text", _TEXT, body)),
    ]
    if words.action is not None and link is not None:
        href = html.escape(link, quote=True)
        label = _isolated_html(words.action.resolve(language), None)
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
            _isolated_html(FALLBACK_LINE.resolve(language), None),
        ) + (
            f'<p class="eulen-secondary" dir="ltr" style="margin:0;{font}'
            f"font-size:{t.secondary.font}px;line-height:{t.secondary.line}px;"
            f'color:{_SECONDARY};text-align:{t.align};word-break:break-all;">'
            f'<a href="{href}" dir="ltr" style="color:{_SECONDARY};text-decoration:underline;">'
            f"{href}</a></p>"
        )
        rows += [row(button), row(fallback, css_class="eulen-secondary")]
    elif code is not None:
        rows.append(
            row(
                f'<p class="eulen-text" dir="ltr" style="margin:0;{font}font-size:{t.code.font}px;'
                f"line-height:{t.code.line}px;font-weight:600;color:{_TEXT};"
                f'text-align:{t.align};">{html.escape(code, quote=True)}</p>'
            )
        )
    rows.append(
        row(
            text_block(
                t.secondary,
                "eulen-secondary",
                _SECONDARY,
                _isolated_html(words.footer.resolve(language), None),
            ),
            css_class="eulen-rule",
            style=f"padding:24px 0 0 0;border-top:1px solid {_RULE};",
        )
    )
    preview = (
        f'<div style="display:none;max-height:0;max-width:0;overflow:hidden;opacity:0;'
        f'font-size:1px;line-height:1px;color:{_PAGE};mso-hide:all;" {scope}>{body}</div>'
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
    "ICON_DISPLAY_PIXELS",
    "LEFT_TO_RIGHT_ISOLATE",
    "NEW_EMAIL",
    "POP_DIRECTIONAL_ISOLATE",
    "PRODUCT_NAME",
    "SIGN_UP_LOCALE_KEY",
    "VERIFY_PATH",
    "WORDS",
    "AccountMailer",
    "Delivery",
    "DesignedMessage",
    "InlineImage",
    "MessageKind",
    "Rendered",
    "VerificationType",
    "Words",
    "choose_language",
    "render",
    "resolve_language",
    "sign_up_language",
    "verification_link",
]
