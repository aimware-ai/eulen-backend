"""Every user-visible string this phase emits, in both languages (§22.1, §22.3).

**English and MSA are equal, not primary-and-afterthought.** There is no English-only
error path, and no string reaches a client without having been written in both. The
Arabic here is authored MSA translated *contextually* against the English — the way a
skilled localizer works, attentive to phrasing and natural rhythm — not word-for-word
(`EULEN_VOICE.md` §6). It is a different register from the model's own generated
answers, which mirror the student's spoken dialect (§22.3); these two registers are by
design and are not an inconsistency to reconcile.

**Voice, per `EULEN_VOICE.md` §4.4 and §5.** Errors are plain, honest, humor-free, and
never blame the student. First person singular for Eulen, second person for the student,
never an institutional "we" inside the product. Contractions in English. No exclamation
marks reached for, no emoji, no placeholder text.

**§5.6's context-change acknowledgement is here rather than generated** (§32.25).
Generating it would spend a student's credits on a settings edit and would make a short,
high-visibility string non-deterministic. The founder decision fixes the *tone* of the
moment; fixing the words is what makes that decision hold.

Nothing in this module is a template a caller can extend at runtime. A string that can
be assembled from parts by a caller is a string nobody reviewed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from eulen.accounts.models import DEFAULT_LANGUAGE, Language

CONTEXT_CHANGED_SIGNAL: Final = "profile.context_changed"
"""The signal name §5.6 emits on a university or major change.

A signal the client renders in-thread, not a model-generated turn and not a
notification: it belongs to the edit that caused it, so it rides back on that edit's
response rather than through a delivery mechanism that would have to guess when to show
it.
"""


@dataclass(frozen=True, slots=True)
class LocalisedText:
    """One authored string in both languages.

    Both fields are required, which is the enforcement mechanism for §22.1's first
    binding consequence: there is no way to declare a user-visible string in this
    codebase while writing only one language of it.
    """

    en: str
    ar: str

    def resolve(self, language: Language) -> str:
        """The string in `language`."""
        return self.ar if language is Language.AR else self.en


def language_from_accept(header: str | None) -> Language:
    """Best-effort language for a caller with no account yet.

    Used only where there is no `users.preferred_language` to read — an unauthenticated
    rejection, or a request whose account this backend has just declined to create.
    Quality values are deliberately not parsed: the choice is between two languages, and
    the first `ar` tag anywhere in the header is a better signal than a weighting
    algorithm nobody can verify against a real browser's output.
    """
    if not header:
        return DEFAULT_LANGUAGE
    for part in header.split(","):
        tag = part.split(";")[0].strip().lower()
        if tag == "ar" or tag.startswith("ar-"):
            return Language.AR
    return DEFAULT_LANGUAGE


UNAUTHENTICATED: Final = LocalisedText(
    en="You're signed out. Sign in and try again.",
    ar="أنت غير مسجَّل الدخول. سجِّل الدخول وحاول مرة أخرى.",
)
"""No bearer token, or one that did not verify (§5.3).

One message for every rejection reason. Distinguishing "expired" from "wrong audience"
would tell a prober which of their attempts was closer (§21.2).
"""

EMAIL_UNVERIFIED: Final = LocalisedText(
    en="Your email isn't verified yet. There's a link waiting in your inbox — that's all it takes.",
    ar="لم يتم تأكيد بريدك الإلكتروني بعد. ستجد رابط التأكيد في بريدك، وهذا كل المطلوب.",
)
"""§6.2's gate, with copy deliberately distinct from a usage block.

The two are different facts and must not read alike: one is a step the student can
finish in ten seconds, the other is a window that has to refill (§18.8). Copy that
blurred them would send a student to the billing page to fix an unread email.
"""

CAPTCHA_REQUIRED: Final = LocalisedText(
    en="I need to check you're not a bot before setting this up. It only takes a moment.",
    ar="أحتاج إلى التأكد من أنك لست روبوتًا قبل إتمام هذه الخطوة. لن يستغرق الأمر سوى لحظة.",
)
"""§6.3's first rung. Honest about what is happening and why, and short: an abuse control
that makes signup feel adversarial undercuts the whole product's posture (§12.5)."""

ACCOUNT_RESTRICTED: Final = LocalisedText(
    en=(
        "This account is on hold — there's unusual signup activity tied to it. "
        "Reach out to support if that's not what you expected."
    ),
    ar=(
        "هذا الحساب موقوف مؤقتًا بسبب نشاط تسجيل غير معتاد مرتبط به. "
        "تواصل مع الدعم إذا لم يكن هذا ما تتوقعه."
    ),
)
"""§6.3's second rung, the soft block. States what happened and what to do about it, and
does not accuse: the student on the other end of a shared campus NAT did nothing."""

ACCOUNT_DELETED: Final = LocalisedText(
    en="This account was deleted.",
    ar="تم حذف هذا الحساب.",
)
"""§4.6's account soft delete, from the other side.

Plain and short. The account is hidden from the student's own view, so the honest answer
to a request carrying its token is the fact, not an explanation of retention policy.
"""

CONTEXT_CHANGED_UNIVERSITY: Final = LocalisedText(
    en="Got it — {university} now. I'll adjust.",
    ar="حسنًا — {university} الآن. سأعدّل إجاباتي وفق ذلك.",
)
"""§5.6, university only. The English is `EULEN_UX_BLUEPRINT.md` §5.10's own wording."""

CONTEXT_CHANGED_MAJOR: Final = LocalisedText(
    en="Got it — {major} now. I'll adjust.",
    ar="حسنًا — {major} الآن. سأعدّل إجاباتي وفق ذلك.",
)
"""§5.6, major only."""

CONTEXT_CHANGED_BOTH: Final = LocalisedText(
    en="Got it — {major} at {university} now. I'll adjust.",
    ar="حسنًا — {major} في {university} الآن. سأعدّل إجاباتي وفق ذلك.",
)
"""§5.6, both changed in one edit.

Three fixed forms rather than one sentence assembled from clauses. The placeholders
carry the student's own values and nothing else, so what varies is what they typed and
what is fixed is every word Eulen says — which is what §32.25 means by fixed and
voice-reviewed.
"""


def context_changed(
    language: Language,
    *,
    university: str | None,
    major: str | None,
) -> str | None:
    """§5.6's acknowledgement for whichever of the two fields changed.

    Returns `None` when neither did, which is what makes this safe to call on every
    profile edit: a student changing their display name gets no acknowledgement, because
    nothing about their retrieval context moved.
    """
    if university and major:
        return CONTEXT_CHANGED_BOTH.resolve(language).format(university=university, major=major)
    if university:
        return CONTEXT_CHANGED_UNIVERSITY.resolve(language).format(university=university)
    if major:
        return CONTEXT_CHANGED_MAJOR.resolve(language).format(major=major)
    return None
