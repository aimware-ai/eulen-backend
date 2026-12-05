"""Account emails: the messages the identity provider asks Eulen to send (§32.115, founder
decision D20 of 2026-11-23).

Confirming an address at sign-up, resetting a password, and every other account message the
identity provider can send under Eulen's configuration. They are the first thing a new student
receives from Eulen, so they carry the identity and the student's language from the first line.
The design is the frontend's `docs/design/components/AuthEmail.md`; this module is its
implementation, and the hook that receives the provider's request is `send_email_hook.py`.

**The layout is Eulen's one email design** (`email_layout.py`), shared with every notification
email (founder decision D22): this module supplies the words, the language and the link, and the
layout renders them as designed HTML beside a plain-text part with the same words. Nothing remote
travels with either: the app icon is an inline attachment, and the mail provider's click tracking
is switched off for the sending domain (`OPERATIONS.md`), because a rewritten link would carry the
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

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Protocol
from urllib.parse import urlencode

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.copy import LocalisedText
from eulen.accounts.email_layout import (
    Action,
    DesignedMessage,
    Email,
    Isolated,
    Rendered,
    Sentence,
    Value,
)
from eulen.accounts.email_layout import render as render_email
from eulen.accounts.identity import LAUNCH_PROVIDER, SIGN_UP_LOCALE_KEY, sign_up_language
from eulen.accounts.models import DEFAULT_LANGUAGE, Language
from eulen.accounts.service import find_by_identity

# ------------------------------------------------------------------------- the mail port ---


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


NEW_EMAIL: Final = "{new_email}"
"""The one placeholder the words carry: the address a student is changing to."""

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


# ------------------------------------------------------------------------------ rendering ---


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
    values: dict[str, Value] = (
        {} if new_email is None else {"new_email": Isolated(new_email, "ltr")}
    )
    return render_email(
        Email(
            subject=words.subject.resolve(language),
            heading=Sentence(words.heading.resolve(language)),
            paragraphs=(Sentence(words.body.resolve(language), values),),
            action=(
                Action(words.action.resolve(language), link)
                if words.action is not None and link is not None
                else None
            ),
            code=code,
            footer=Sentence(words.footer.resolve(language)),
        ),
        language,
    )


__all__ = [
    "NEW_EMAIL",
    "SIGN_UP_LOCALE_KEY",
    "VERIFY_PATH",
    "WORDS",
    "AccountMailer",
    "Delivery",
    "MessageKind",
    "VerificationType",
    "Words",
    "choose_language",
    "render",
    "resolve_language",
    "sign_up_language",
    "verification_link",
]
