"""The sentences the API answers a student with, in both languages (§22.1, §22.3).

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

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from babel import Locale
from babel.numbers import format_currency, format_decimal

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


@dataclass(frozen=True, slots=True)
class CountedText:
    """One authored count-bearing string, written once per plural category it can meet.

    **Why a second type rather than a second field on `LocalisedText`.** Arabic renders a
    count differently depending on the number: MSA agrees the counted noun with it —
    3–10 take the plural, 11–99 the singular accusative, and 100 with its multiples the
    singular genitive — so a single `ar` string interpolating a count is wrong for most
    counts the moment it is written, and wrong for the rest once the number moves. Here
    each category holds its own authored form and the count selects between them.

    **The category is CLDR's, not this project's.** `format` asks `babel` which category
    the count falls in — `babel.Locale(language).plural_form(count)`, exactly the rules
    CLDR publishes — and returns the form filed under that category. A table written here
    would be a second source of truth for grammar, and would drift the first time the two
    disagreed. `babel` ships the catalog and is already in the locked tree (a dependency
    of `trafilatura`'s `courlan`), so this costs the dependency graph nothing new.

    **A category with no authored form raises.** The lookup is the mapping's own, so a
    count whose category nobody wrote is a `KeyError` naming it — the same loud failure
    `services/copy.py`'s `_BODIES` gives a category without copy — never a sentence that
    quietly reuses a neighbouring category's noun form, which is the defect this type
    exists to make impossible.

    **English goes through the same mechanism.** `en` is a category mapping like `ar`, so
    the type is not Arabic-special-cased; it simply authors the categories English's rules
    reach, and a language with one form would have one entry.

    **The one thing CLDR cannot say, checked rather than assumed.** `ar`'s rules put both
    100 and 200 in the one category `other`, and they are not in conflict about the
    counted noun: after مئة and مئتان alike the noun is a singular genitive (مئة يومٍ،
    مئتا يومٍ) — the dual is the numeral مئتان itself, and the numeral is the `{days}`
    value, which never appears in a form as a word. Every count the ladder reaches
    therefore renders a form its own number selected. If a form ever spells the numeral
    out rather than substituting the count, this is the paragraph to revisit: the two
    numerals differ even though the noun does not, and no CLDR category can index that.

    Both mappings are keyed by CLDR's category names — `zero`, `one`, `two`, `few`,
    `many`, `other` — as `babel` spells them.
    """

    en: Mapping[str, str]
    ar: Mapping[str, str]

    def format(self, language: Language, count: int, **values: object) -> str:
        """The form `language`'s rules select for `count`, with `values` substituted.

        `count` is the number the form's placeholder carries; selection is by category,
        so every count in one category renders the same authored form. In Arabic, every
        number substituted is written in Arabic-Indic digits (`_arabic_number`).
        """
        form = self.select(language, count)
        if language is Language.AR:
            values = {
                name: _arabic_number(value)
                if isinstance(value, int) and not isinstance(value, bool)
                else value
                for name, value in values.items()
            }
        return form.format(**values)

    def select(self, language: Language, count: int) -> str:
        """The authored form `language`'s rules select for `count`, unformatted — for a caller
        that inserts its values itself, as the email layout does (`eulen.accounts.email_layout`).
        """
        forms = self.ar if language is Language.AR else self.en
        return forms[Locale(language).plural_form(count)]


_ARABIC_INDIC_DIGITS: Final = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")


def in_arabic_digits(text: str) -> str:
    """`text` with its digits written as Eulen's Arabic interface writes them: Arabic-Indic
    (founder decision, 2026-11-21), so an email and the screen it points back to spell one
    number the same way.

    For text this module formatted itself — a count, a date, a price. `babel` writes CLDR's
    `arab` symbols but keeps Western digits, so the digits are mapped here; the mapping is
    fixed by Unicode (U+0660–U+0669), not a rule that can drift. Never for content a student
    or a source supplied, whose digits are theirs.
    """
    return text.translate(_ARABIC_INDIC_DIGITS)


def _arabic_number(value: int) -> str:
    """`value` as Arabic writes a number: Arabic-Indic digits and the Arabic grouping
    separator."""
    return in_arabic_digits(format_decimal(value, locale="ar", numbering_system="arab"))


def count_text(value: int, language: Language) -> str:
    """A count as `language` writes it: Arabic-Indic digits and the Arabic grouping separator in
    Arabic, and English's own grouping in English."""
    if language is Language.AR:
        return _arabic_number(value)
    return format_decimal(value, locale="en")


LEFT_TO_RIGHT_MARK: Final = "\u200e"


def price_text(amount: Decimal, currency: str, language: Language) -> str:
    """A price as the consent wording and the seat notice show it, in `language`.

    English is CLDR's own form for `en`, grouping included — `$1,234.50` — for dollars, and for
    any other currency the same grouped number followed by its code, since a symbol for a
    currency Eulen does not sell in would be a guess.

    Arabic is CLDR's own currency form for `ar` (the right-to-left mark, the Arabic grouping and
    decimal separators, the symbol after the number) in Arabic-Indic digits, **followed by a
    left-to-right mark**. The form ends in the Latin `US$`, and every Arabic sentence that
    names a price goes on after it in Arabic; the `$` — a neutral between the Latin `S` and the
    Arabic word after it — would otherwise take the sentence's direction and be drawn before
    the letters, as `$US` (seen in a browser, 2026-12-03). The mark keeps the symbol with its
    letters and leaves the number first, where CLDR puts it.
    """
    if language is Language.AR:
        return (
            in_arabic_digits(
                format_currency(amount, currency, locale="ar", numbering_system="arab")
            )
            + LEFT_TO_RIGHT_MARK
        )
    if currency == "USD":
        return format_currency(amount, currency, locale="en")
    return format_currency(amount, currency, format="#,##0.00 ¤¤", locale="en")


def language_from_accept(header: str | None) -> Language:
    """Best-effort language for a caller with no account yet.

    Used only where there is no `users.preferred_language` to read — an unauthenticated
    rejection, a request whose account this backend has just declined to create, or the request
    that creates one whose sign-up named no language (an OAuth sign-up,
    `dependencies._provision`).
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

ACCOUNT_SUSPENDED: Final = LocalisedText(
    en=(
        "This account is suspended. The reason is in the email we sent you. "
        "To have it looked at again, write to support@eulen.ai."
    ),
    ar=(
        "هذا الحساب موقوف. السبب في الرسالة التي أرسلناها إلى بريدك الإلكتروني. "
        "لإعادة النظر في الأمر، اكتب إلى support@eulen.ai."
    ),
)
ACCOUNT_CLOSED: Final = LocalisedText(
    en=(
        "This account is closed. The reason is in the email we sent you. "
        "To have it looked at again, write to support@eulen.ai."
    ),
    ar=(
        "هذا الحساب مغلق. السبب في الرسالة التي أرسلناها إلى بريدك الإلكتروني. "
        "لإعادة النظر في الأمر، اكتب إلى support@eulen.ai."
    ),
)
"""An operator has shut the account out (§5.8). Where the reason is and who looks again, as the
Terms promise (15.2, 15.5). The reason itself stays in the email: this shows on whatever screen is
open."""

ACCOUNT_DELETED: Final = LocalisedText(
    en="This account was deleted.",
    ar="تم حذف هذا الحساب.",
)
"""§4.6's account soft delete, from the other side.

Plain and short. The account is hidden from the student's own view, so the honest answer
to a request carrying its token is the fact, not an explanation of retention policy.
"""

CONSENT_REQUIRED: Final = LocalisedText(
    en="Please accept the Terms and the Privacy Policy to continue.",
    ar="للمتابعة، يُرجى قبول الشروط وسياسة الخصوصية.",
)
"""§5.7: the account has not accepted the version in force. Its work is still there to read."""

CONSENT_VERSION_OUTDATED: Final = LocalisedText(
    en="The Terms and the Privacy Policy have changed. Please read the new version.",
    ar="تغيّرت الشروط وسياسة الخصوصية. يُرجى قراءة النسخة الجديدة.",
)
"""§5.7: what was accepted is not the version in force, because the page was open across the
change."""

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


# --------------------------------------------------------- metering & billing (§18) ---
#
# §18.8's third obligation: "a hard block is a distinct, honest response carrying the
# window that bound, the reset instant, and whether overage is available — never a
# generic error." The strings below are the *authored* half of that; the window, the
# exact reset instant and the overage flag ride in the error's typed details, because
# they are facts a client branches on rather than words a student reads.
#
# **The reset instant is deliberately not in the copy.** `EULEN_UX_BLUEPRINT.md` §10.4's
# own example reads "Back at 4:20pm", and a local time is not this backend's to render:
# `users.timezone` is stored (§14.2, migration 0009), but a reset is a per-device instant
# and the device's zone is the honest one. The instant is carried exactly, and the client —
# which knows the device's timezone — renders it. That split is what keeps the promise
# precise instead of approximately right.
#
# **Two pools mean two exhaustion messages, and that is the point** (§18.2). "The UI
# reflects two independent budgets, not one combined bar, so a student who is out of web
# search but not out of messages is never told they are 'out.'" A single string here
# would undo that at the last step.
#
# **Overage is named only where it exists.** §18.7 presents overage plainly at the moment
# of the block and never pre-sells it, so the clause appears in the blocked message and
# nowhere else — and only in the variant used when a deployment can actually sell it.
# Offering a remedy that does not exist is the same failure as hiding one that does.

WINDOW_EXHAUSTED_GENERAL: Final = LocalisedText(
    en="You're out of messages for now. Back when your window refills.",
    ar="لقد استنفدت رسائلك في الوقت الحالي. سأعود حالما يتجدد رصيدك.",
)
"""§18.8's hard block on the general pool, where overage cannot be bought."""

WINDOW_EXHAUSTED_GENERAL_WITH_OVERAGE: Final = LocalisedText(
    en=(
        "You're out of messages for now. Back when your window refills — "
        "or add credits if you can't wait that long."
    ),
    ar=(
        "لقد استنفدت رسائلك في الوقت الحالي. سأعود حالما يتجدد رصيدك — "
        "أو يمكنك إضافة رصيد إن لم تستطع الانتظار."
    ),
)
"""The same block where overage is for sale. `EULEN_UX_BLUEPRINT.md` §10.4's own wording,
minus the local time the client renders."""

WINDOW_EXHAUSTED_WEB_SEARCH: Final = LocalisedText(
    en=(
        "You're out of web searches for now. Everything else still works — "
        "I just can't search the web until that budget refills."
    ),
    ar=(
        "لقد استنفدت عمليات البحث في الويب في الوقت الحالي. كل شيء آخر ما زال يعمل — "
        "لكنني لن أتمكن من البحث في الويب حتى يتجدد ذلك الرصيد."
    ),
)
"""§18.2's separate quota, exhausted.

The second sentence is the whole reason this string exists: a student out of web search
is **not** out of messages, and saying so is what stops a capped budget reading as a
dead product.
"""

WINDOW_EXHAUSTED_WEB_SEARCH_WITH_OVERAGE: Final = LocalisedText(
    en=(
        "You're out of web searches for now. Everything else still works — "
        "I just can't search the web until that budget refills, or you add credits."
    ),
    ar=(
        "لقد استنفدت عمليات البحث في الويب في الوقت الحالي. كل شيء آخر ما زال يعمل — "
        "لكنني لن أتمكن من البحث في الويب حتى يتجدد ذلك الرصيد أو تضيف رصيدًا."
    ),
)
"""The same, where overage is for sale."""

EXCEEDS_WINDOW: Final = LocalisedText(
    en=(
        "This needs more than your plan's allowance can hold at once, so waiting won't "
        "make room for it. Everything else is still open to you."
    ),
    ar=(
        "يحتاج هذا إلى أكثر مما يتسع له رصيد خطتك دفعةً واحدة، لذا لن يُتيحه الانتظار. "
        "وكل ما عداه ما زال متاحًا لك."
    ),
)
"""An action larger than a window can ever hold, where overage cannot be bought (§18.8).

Worded against both of its neighbours. Not "you're out of messages" — the student may have
full windows, and nothing is used up. Not "back when your window refills" — a window refills
only to its capacity, and this is above it. And not "your plan doesn't include this" — it
does, and saying otherwise would be the tier gate's sentence for a different fact."""

EXCEEDS_WINDOW_WITH_OVERAGE: Final = LocalisedText(
    en=(
        "This needs more than your plan's allowance can hold at once, so waiting won't "
        "make room for it. Adding credits lets you run it."
    ),
    ar=(
        "يحتاج هذا إلى أكثر مما يتسع له رصيد خطتك دفعةً واحدة، لذا لن يُتيحه الانتظار. "
        "يمكنك تشغيله بإضافة رصيد."
    ),
)
"""The same, where overage is for sale — true because §18.7's overage is drawn whole, so a
purchased balance at least the size of the action pays for it."""

NOT_ENTITLED: Final = LocalisedText(
    en="Your plan doesn't include this one. Everything else is still open to you.",
    ar="خطتك الحالية لا تشمل هذه الميزة. وكل ما عداها ما زال متاحًا لك.",
)
"""§5.3's tier gate, and deliberately **not** worded like an exhaustion block.

The two are different facts with different remedies — one is waiting, the other is
upgrading — and copy that blurred them would send a student to wait for a window that
was never going to open. It names no tier and no price: what a plan costs belongs on the
pricing surface, not inside a refusal.
"""

OVERAGE_UNAVAILABLE: Final = LocalisedText(
    en="Extra credits can't be bought on this account. Contact support if this looks wrong.",
    ar="لا يمكن شراء أرصدة إضافية على هذا الحساب. تواصل مع الدعم إذا بدا لك هذا خطأً.",
)
"""A lost payment dispute ended this account's overage purchases (§18.7).

Says what is unavailable and where to go, and nothing about the dispute: the student knows
what they disputed, and the copy is read on a screen others may see."""

BILLING_UNAVAILABLE: Final = LocalisedText(
    en="Billing isn't available right now. Nothing was charged — try again shortly.",
    ar="خدمة الدفع غير متاحة في الوقت الحالي. لم يُخصم أي مبلغ — حاول مرة أخرى بعد قليل.",
)
"""The processor is unconfigured or unreachable (§32.44).

"Nothing was charged" is the sentence that matters. A student who tried to pay and saw
an error needs to know whether their card was touched before they try again, and the
honest answer here is always no: this refusal happens before Stripe is called.
"""

ACTIVATION_KEY_INVALID: Final = LocalisedText(
    en=(
        "That activation key didn't work. Check it with whoever gave it to you — "
        "it may already have been used."
    ),
    ar=("لم ينجح مفتاح التفعيل هذا. راجِعه مع الجهة التي زوّدتك به، فقد يكون استُخدم من قبل."),
)
"""§19.6's redeem refusal — one message for every cause.

Unknown, already redeemed, and belonging to a lapsed institution are three different
facts and one response, on the same reasoning §5.3's sign-in refusal gives: telling
someone probing keys which of their guesses was closer is telling them how to keep going
(§21.2). The copy still helps the student who has a real key, because the likely honest
cause — someone else already used it — is the one it names.
"""

SEAT_ALREADY_HELD: Final = LocalisedText(
    en=(
        "Your account is already covered by an institution's seat. This key hasn't been "
        "used — contact support if you're changing institutions."
    ),
    ar=(
        "حسابك مشمول بالفعل بمقعد من مؤسسة تعليمية. لم يُستخدم هذا المفتاح — "
        "تواصل مع الدعم إذا كنت تنتقل إلى مؤسسة أخرى."
    ),
)
"""A second activation key offered by an account already on an institutional seat (§19.6).

Distinct from `ALREADY_SUBSCRIBED` because the remedy is: a card subscription is managed in
billing settings, and a seat is not. There is no self-service way to give a seat back, so
the only honest next step is a person — and naming support is better than copy that
implies a screen exists where the seat can be dropped.

**It says the key is unspent** for `ALREADY_SUBSCRIBED_REDEEM`'s reason: the refusal
happens before the claim, so the key survives it. And it names no institution, which is
not the student's business in a response another party may see.
"""

# -------------------------------------------------------------- inference (§20) ---

PROVIDER_UNAVAILABLE: Final = LocalisedText(
    en=(
        "Something went wrong on my end and I couldn't finish that. "
        "Nothing was charged — try again."
    ),
    ar="حدث خطأ من جهتي ولم أتمكن من إكمال ذلك. لم يُخصم من رصيدك شيء — حاول مرة أخرى.",
)
"""§20.5's honest, retryable provider failure.

**"Nothing was charged" is the load-bearing half**, and it is true rather than
reassuring: §20.5 releases the reservation on a failed generation, so a student who tries
again is spending the credits they still have. Without the sentence, a student watching a
turn fail has to guess whether it cost them anything, and the safe guess is the wrong one.

**It blames nobody and explains nothing.** Not the provider, which §26.3 and §21.2 keep
out of every response — no vendor, no model name, no internal mechanic — and not the
student, who did nothing. "Something went wrong on my end" is the whole of what can
honestly be said.

**Distinct from a queued turn, which is not an error at all.** Saturation is absorbed by
queueing (§20.1) and surfaces as §20.3's status event; this string is only for a turn
that genuinely failed.
"""


# ------------------------------------------------------ conversation (§7, §8) ---

NOT_FOUND: Final = LocalisedText(
    en="I can't find that.",
    ar="لا أستطيع العثور على ذلك.",
)
"""A thread, message or generation that is not this student's, or does not exist.

**One message for both**, deliberately. Telling a caller that a resource exists but is
not theirs is telling them it exists, and §21.2 keeps the boundary from confirming
anything to someone probing it. Short, because there is nothing else honest to say.
"""

NOT_EDITABLE: Final = LocalisedText(
    en="You can only edit your own messages.",
    ar="يمكنك تعديل رسائلك أنت فقط.",
)
"""§7.3's edit applies to a student's own turn.

Editing an assistant message would be rewriting what Eulen said rather than forking the
conversation, and the product has no such operation — asking for another answer does
(§7.3's alternative response), which is a different route.
"""

VERSION_CONFLICT: Final = LocalisedText(
    en=(
        "This document changed somewhere else since you opened it. "
        "Reload to get the latest version, then save your change again."
    ),
    ar=(
        "تغيّر هذا المستند في مكان آخر بعد فتحه. "
        "أعِد التحميل للحصول على أحدث نسخة، ثم احفظ تغييرك مرة أخرى."
    ),
)
"""§16.2's optimistic concurrency: a save aimed at a version another device has moved past.

**Honest about what happened and never blaming the student.** Two devices — or two tabs —
is the ordinary case rather than a mistake, so it says the document moved and what to do
next. It does not claim the save was wrong, and it does not promise the student's edit was
stored: nothing was written, and reloading is what gets them back to a state they can save
from.
"""

READ_ONLY: Final = LocalisedText(
    en="Your role in this group is to read, so you can see this conversation but not post in it.",
    ar="دورك في هذه المجموعة هو القراءة، لذا يمكنك الاطلاع على هذه المحادثة دون المشاركة فيها.",
)
"""§16.5's `reader` role, met at a thread they can see and tried to post in.

**Not the plan's fault, and deliberately not worded like `NOT_ENTITLED`.** A reader's plan
may include everything; what limits them is the role they were invited at, and copy that
suggested an upgrade would be selling something that cannot help. It states the role and
promises no remedy, because no route changes a member's role.
"""

NOT_GROUP_OWNER: Final = LocalisedText(
    en="Only this group's owner can do that.",
    ar="لا يمكن القيام بذلك إلا لمالك هذه المجموعة.",
)
"""§16.5's owner permission — invite, remove, delete, read reports — asked for by another
member. States who can, and nothing about plans: no upgrade makes a member an owner."""

STUDY_GROUP_FULL: Final = LocalisedText(
    en=(
        "This group already has as many members and open invites as it can hold. "
        "Remove a member or withdraw an invite to make room."
    ),
    ar=(
        "بلغت هذه المجموعة أقصى عدد من الأعضاء والدعوات المفتوحة. "
        "أزل عضوًا أو ألغِ دعوة لإفساح المجال."
    ),
)
"""§16.5's group size, reached when its owner asks for one more invite. Says what makes room,
and nothing about plans: no upgrade changes it."""

STUDY_GROUP_LIMIT: Final = LocalisedText(
    en=(
        "You already own as many study groups as one account can. "
        "Delete one you no longer use to create another."
    ),
    ar=(
        "تملك بالفعل أقصى عدد من مجموعات الدراسة يمكن لحساب واحد امتلاكه. "
        "احذف مجموعة لم تعد تستخدمها لإنشاء مجموعة أخرى."
    ),
)
"""§16.5's cap on the groups one account owns, reached when it asks to create another."""

ALREADY_MEMBER: Final = LocalisedText(
    en="You're already a member of this group.",
    ar="أنت عضو في هذه المجموعة بالفعل.",
)
"""§16.5: an invite redeemed by someone already in its group. States the fact and nothing
else — the response names the group, so a client takes them there, and the invite stays
unused for whoever it was meant for."""

QUEUE_FULL: Final = LocalisedText(
    en=(
        "This conversation already has as many messages waiting as it can hold. "
        "Send yours once one of them has been answered."
    ),
    ar="لدى هذه المحادثة أقصى عدد من الرسائل المنتظرة. أرسل رسالتك بعد الإجابة عن إحداها.",
)
"""§7.9's queue caps, reached. Says what to do and when, and nothing about who filled it."""

STEER_NOT_PERMITTED: Final = LocalisedText(
    en=(
        "Stopping or redirecting someone else's answer isn't turned on in this group. "
        "You can add your message to the queue instead."
    ),
    ar=(
        "إيقاف إجابة شخص آخر أو إعادة توجيهها غير مفعّل في هذه المجموعة. "
        "يمكنك إضافة رسالتك إلى قائمة الانتظار بدلًا من ذلك."
    ),
)
"""§7.9's Stop and Steer on another participant's turn, where the owner has not allowed it.

Offers the thing that does work — the queue — because the student's message is not the
problem, only its urgency."""

TURN_ALREADY_STARTED: Final = LocalisedText(
    en="That message is no longer waiting, so it can't be changed or withdrawn now.",
    ar="لم تعد هذه الرسالة في الانتظار، لذا لا يمكن تعديلها أو سحبها الآن.",
)
"""§7.9: a queued message stops being editable the moment its turn begins."""

ANSWER_IN_PROGRESS: Final = LocalisedText(
    en=(
        "This message still has an answer on the way. "
        "Delete it once that answer has finished or been stopped."
    ),
    ar="لا تزال إجابة هذه الرسالة قيد الإعداد. احذفها بعد اكتمال الإجابة أو إيقافها.",
)
"""§7.4: deleting a student's message hides it with its answers, so it waits for an answer still
being written or queued. Says when it will work, and that Stop is the way to make it work now."""

CONTEXT_TOO_LARGE: Final = LocalisedText(
    en=(
        "That message is too long for me to work with, even on its own. "
        "Try breaking it into smaller pieces."
    ),
    ar=("هذه الرسالة أطول من أن أتعامل معها، حتى وحدها. جرّب تقسيمها إلى أجزاء أصغر."),
)
"""§8.4's explicit refusal, in the student's words.

The turn is refused because region A plus this message will not fit — which means no
amount of clearing history helps, so the copy names the message rather than the
conversation. It never mentions a budget, a token, or a context window: those are
internal mechanics (§26.3, `EULEN_VOICE.md` §2.1), and the actionable fact is that the
message is too long.
"""

CONFIRMATION_REQUIRED: Final = LocalisedText(
    en=(
        "Deep Research is a large, multi-source pass and spends noticeably more than an "
        "ordinary message. Confirm you want to run it before it starts."
    ),
    ar=(
        "البحث المعمّق مسار موسّع يعتمد على مصادر متعددة، ويستهلك أكثر بكثير من رسالة "
        "عادية. أكّد رغبتك بتشغيله قبل أن يبدأ."
    ),
)
"""§12.2's server-enforced `confirmed: true` precondition, named rather than silently
refused — a client bug must not spend a student's quota, and the honest reason is that
the cost is real and was not yet agreed to."""

DEEP_RESEARCH_ALLOWANCE_EXHAUSTED: Final = LocalisedText(
    en=(
        "You've used your Deep Research allowance for now. It refreshes on a rolling "
        "basis, and everyday messages are unaffected."
    ),
    ar=(
        "لقد استهلكت رصيدك من البحث المعمّق في الوقت الحالي. يتجدد الرصيد بشكل دوري، "
        "ولا يتأثر استخدامك للرسائل العادية."
    ),
)
"""Plus's own "limited" allowance (§12.4) — one run per rolling 5 days — refused
distinctly from `window_exhausted`: the general credit pool may well still afford the run,
so this is a *different* ceiling with a different remedy (wait for the rolling count to
clear, or upgrade to Max) and must not be told to a student as though their ordinary
message budget had run out."""

TOO_MANY_ACTIONS: Final = LocalisedText(
    en=("You already have a few things running. This can start as soon as one of them finishes."),
    ar="لديك بالفعل عدة مهام قيد التنفيذ. يمكن أن يبدأ هذا فور انتهاء إحداها.",
)
"""§18.5's concurrency limit, reached. Says what to do and that nothing is lost; says nothing
about budgets, because the student's budget is not what refused them."""

COST_CEILING_REACHED: Final = LocalisedText(
    en="You've used this month's limit for your plan. It opens up again on its own.",
    ar="لقد استخدمت حد خطتك لهذا الشهر. سيُفتح مجدداً من تلقاء نفسه.",
)
"""The rolling 31-day ceiling, reached. Says what happened and that it passes; the response
carries when."""

COST_CEILING_REACHED_WITH_OVERAGE: Final = LocalisedText(
    en=(
        "You've used this month's limit for your plan. It opens up again on its own — "
        "or add credits if you can't wait that long."
    ),
    ar=(
        "لقد استخدمت حد خطتك لهذا الشهر. سيُفتح مجدداً من تلقاء نفسه — "
        "أو يمكنك إضافة رصيد إن لم تستطع الانتظار."
    ),
)
"""The ceiling reached where purchased credits can be bought: they still pay past it (§32.107),
so the remedy is offered at the block and nowhere else (§18.7), in the window block's words."""

FREE_ALLOWANCE_EXHAUSTED: Final = LocalisedText(
    en="You've used all of your free allowance. Upgrade to keep going.",
    ar="لقد استخدمت كامل رصيدك المجاني. قم بالترقية للمتابعة.",
)
"""Idle's one free session used, or its dollar cap reached (§32.110): the paywall."""

ATTACHMENT_REJECTED: Final = LocalisedText(
    en="I can't read that kind of file. Try a document, an image, or a recording.",
    ar="لا أستطيع قراءة هذا النوع من الملفات. جرّب مستنداً أو صورة أو تسجيلاً.",
)
"""§7.6's refusal for a type this deployment cannot process.

**Almost nobody should ever see this**, because `GET /v1/capabilities/attachments` publishes
exactly what may be uploaded and a composer that reads it cannot offer anything else (§7.6's
first property). It exists for the client that did not — so it names what *does* work rather
than what went wrong, which is the useful half.

It never says which check failed. "Not an accepted type", "the bytes are not what you said"
and "no engine here reads that" are three internal facts with one remedy, and distinguishing
them for a student would only be useful to somebody probing the boundary (§21.2, §26.3).

**Neither language names a format**, and the Arabic is why. §22.1's standard is that no
surface is "good enough" in Arabic if it would not be acceptable in English, and a Latin
acronym dropped into an Arabic sentence is the half-translated shape that rule exists to
refuse. Naming formats in one language and not the other would be worse than naming none:
the categories are what a student needs, and the exact list is one request away at
`GET /v1/capabilities/attachments`.
"""

STORAGE_FULL: Final = LocalisedText(
    en=(
        "This file is larger than the storage your account has left. "
        "Removing files from your Library makes room."
    ),
    ar=("هذا الملف أكبر من مساحة التخزين المتبقية في حسابك. إزالة ملفات من مكتبتك تتيح مساحة."),
)
"""The account-wide storage allowance, refused (`eulen.accounts.storage`).

Says what happened, which is as true of a small file at the end of the allowance as of a large
one, and the one remedy there is: a file removed from the Library stops counting (founder,
2026-12-25). The allowance is the same on every tier, so there is nothing to buy. The numbers are
in `details` for a client to render, for the reason `ATTACHMENT_TOO_LARGE` gives."""

PICTURE_REJECTED: Final = LocalisedText(
    en="I can't use that file as a picture. Choose a photo or a screenshot instead.",
    ar="لا أستطيع استخدام هذا الملف صورةً. اختر صورة فوتوغرافية أو لقطة شاشة بدلًا منه.",
)
"""A profile picture upload that is not an image Eulen takes (§16.6): not a JPEG, PNG or WebP, or
one whose bytes do not decode. Names what works in words a student uses rather than format names,
which would put Latin script in the Arabic sentence; the formats themselves are published by
`GET /v1/capabilities/pictures` and shown by the client beside the control. It does not say which
check failed, for `ATTACHMENT_REJECTED`'s reason."""

PICTURE_TOO_LARGE: Final = LocalisedText(
    en="That picture is larger than I can take. Choose a smaller one.",
    ar="هذه الصورة أكبر مما أستطيع استقباله. اختر صورة أصغر.",
)
"""A profile picture over the byte limit or the pixel limit (§16.6). One sentence for both: the
remedy is the same smaller picture. The byte limit is in `details` and published by
`GET /v1/capabilities/pictures`, for `ATTACHMENT_TOO_LARGE`'s reason."""

PASSAGE_NOT_IN_FILE: Final = LocalisedText(
    en="I couldn't match that selection to the text of your file, so I didn't save it.",
    ar="لم أستطع مطابقة النص الذي حددته مع نص ملفك، لذلك لم أحفظه.",
)
"""A passage selected in the student's own file that is not in the file's text on that page or
a page beside it (§16.1). Says what happened and that nothing was saved, and no more: why the
two texts differ is not something the student can act on, and naming how the file is read would
describe Eulen's internals."""

PICTURE_TOO_SMALL: Final = LocalisedText(
    en="That picture is too small to show clearly. Choose a larger one.",
    ar="هذه الصورة أصغر من أن تظهر بوضوح. اختر صورة أكبر.",
)
"""A profile picture shorter than the smallest side Eulen takes (§16.6); the side is in
`details`."""

PICTURE_SUSPENDED: Final = LocalisedText(
    en=(
        "Changing your picture is turned off for this account. "
        "Reach out to support if that's not what you expected."
    ),
    ar="تغيير الصورة متوقف لهذا الحساب. تواصل مع الدعم إن لم يكن هذا ما توقعته.",
)
"""An operator has suspended this account's pictures (§16.6). Says plainly what is off and where
to turn, as `ACCOUNT_RESTRICTED` does, without naming the report or the evidence behind it: those
are the operator's, and the account's export carries the record."""

PICTURES_UNAVAILABLE: Final = LocalisedText(
    en="I can't save pictures right now. Try again in a little while.",
    ar="لا أستطيع حفظ الصور الآن. حاول مرة أخرى بعد قليل.",
)
"""Picture storage is not reachable or not set up (§16.6). Nothing was changed, and trying again
is the honest remedy."""

MEMORY_FULL: Final = LocalisedText(
    en=(
        "I'm holding as much as I can about you. Delete something you no longer need and "
        "I'll make room for this."
    ),
    ar="أحتفظ بأقصى ما أستطيع عنك. احذف ما لم تعد بحاجة إليه وسأفسح المجال لهذا.",
)
"""A fact the student wrote, refused because they already hold as many as memory allows
(`eulen.memory.service.PER_USER_CEILING`, §11.5).

Says what happened and the one remedy the student controls, and nothing about plans: the
ceiling is the same on every tier, so there is nothing to buy. It does not say Eulen would
forget something else instead — it will not: a student's own entry is refused, never paid
for by giving up another (§32.77). The numbers are in `details` for a client to render."""

ATTACHMENT_TOO_LARGE: Final = LocalisedText(
    en="That file is larger than I can take. The size limit is in the upload panel.",
    ar="هذا الملف أكبر مما أستطيع استقباله. الحد الأقصى للحجم موجود في لوحة الرفع.",
)
"""§7.6's per-file cap, refused.

The number lives in `details` rather than in this sentence, and the copy points at where the
client already renders it — because the cap differs by file family (25 MB for documents,
200 MB for audio) and a sentence naming one of them would be wrong for the other half of the
registry.

**Caps are disclosed by the capabilities endpoint, never discovered on rejection** (§7.6). A
student meeting this message is meeting a client that did not check, which is why it reads as
a limit rather than as a failure.
"""

NO_BILLING_ACCOUNT: Final = LocalisedText(
    en="There's nothing to manage yet — you haven't been charged for anything.",
    ar="لا يوجد ما يمكن إدارته بعد — لم يُخصم منك أي مبلغ.",
)
"""A billing-portal request from an account that has never transacted.

Not an error the student caused, and worded so it does not read like one. **It names no plan**:
an account with no Stripe customer is on Idle, or on an institution's seat it never paid for,
and "you're on the free plan" was untrue for the second. That nothing was charged is true of
both.
"""

ALREADY_SUBSCRIBED: Final = LocalisedText(
    en="You're already subscribed. Change your plan from billing settings — nothing was charged.",
    ar="أنت مشترك بالفعل. يمكنك تغيير خطتك من إعدادات الفوترة — لم يُخصم منك أي مبلغ.",
)
"""A checkout started while a subscription is already live (§19.2).

**Two facts, both of which the student needs.** Where the change is actually made — the
billing settings, not a second purchase — and that this refusal cost nothing, because a
student who pressed "subscribe" and saw an error has to know whether their card was
touched before they try again.

It names no tier and no price, for `NOT_ENTITLED`'s reason: what a plan costs belongs on the
pricing surface, not inside a refusal.

**The same refusal answers a second activation key** (founder, 2026-10-22, §32.101): a
student already covered by a seat that is still paid for is subscribed, and the key they
hold is left unredeemed for someone it would cover.
"""

SEAT_FALLBACK_CONSENT_VERSION: Final = "2026-12-03"
"""The version of `SEAT_FALLBACK_CONSENT` a student agrees to, stored on their consent row.

**The approved template is never edited; a change to what a student reads moves this version
forward**, and every past version's rendering is recorded below. A consent row says which
words the student read, and that is only true while what each version showed stays on record.

The versions, and what each showed:

- `2026-10-22` — the template below, with `{price}` written `$10.00` in both languages.
- `2026-11-21` — the same template; the Arabic `{price}` is `price_text`'s Arabic form, in
  Arabic-Indic digits (founder decision, 2026-11-21). The English is unchanged.
- `2026-12-03` — the same template and the same words; only how `{price}` is written moved
  (lead decision under the founder's delegation, 2026-12-03). English groups thousands
  (`$1,234.50`; `$10.00` is unchanged), and Arabic follows the price with a left-to-right mark,
  so its `US$` is no longer drawn as `$US` before the Arabic word after it.

A consent row of either version names the same tier and price (`billing.seats.covers`), so
a version change alone asks nobody to agree again.
"""

SEAT_FALLBACK_CONSENT: Final = LocalisedText(
    en=(
        "If your institution doesn't renew your seat, I'll charge your saved card {price} a "
        "month from the day it ends, so you keep your plan. You can turn this off any time in "
        "billing settings."
    ),
    ar=(
        "إذا لم يُجدَّد اشتراكك عبر مؤسستك، سأخصم {price} شهريًا من بطاقتك المحفوظة ابتداءً "
        "من يوم انتهائه، لتبقى خطتك كما هي. يمكنك إيقاف ذلك في أي وقت من إعدادات الفوترة."
    ),
)
"""§19.6's personal-card fallback, in the words a student agrees to (founder, 2026-10-22).

**Approved wording; change it only as a new version** (`SEAT_FALLBACK_CONSENT_VERSION`).
Three facts and the way out: what triggers the charge, what it is — the monthly price Stripe
reports for the seat's tier, substituted as `{price}` — and that it keeps the plan, then
where to switch it off. It names no date and no institution, so a renewal does not make it
stale; it names the price, so a different price needs a fresh agreement (§32.101). No
urgency, nothing pre-ticked: the student opts in (`EULEN_VOICE.md` §3.6).

The Arabic avoids gendered verb forms addressed to the student — the passive يُجدَّد and the
plan as the subject of لتبقى — so one sentence reads correctly for everyone, and names no
tier, whose Arabic presentation is not authored anywhere yet.
"""

ALREADY_SUBSCRIBED_REDEEM: Final = LocalisedText(
    en=(
        "You're already subscribed, so this key can't be used yet. The key hasn't been "
        "spent — keep it, and contact support if your institution expects you on a seat."
    ),
    ar=(
        "أنت مشترك بالفعل، لذا لا يمكن استخدام هذا المفتاح الآن. المفتاح لم يُستخدم بعد — "
        "احتفظ به، وتواصل مع الدعم إذا كانت مؤسستك تتوقع أن تكون على مقعد."
    ),
)
"""An activation key offered by an account already paying for a subscription (§19.6).

The same code as `ALREADY_SUBSCRIBED` and deliberately different copy, because the remedy
differs even though the state is the same shape. A checkout refused this way points at
billing settings, where the change is made. A *redemption* refused this way has nothing to
change there: the key is not a plan change, so the honest thing to say is that the key is
still theirs and that support is who untangles a student who is paying and also holds a
seat.

**"The key hasn't been spent" is the load-bearing half**, and it is true rather than
reassuring: the refusal happens before the seat is claimed, so the key is still redeemable.
A student told only "already subscribed" would reasonably assume the key was consumed.
"""


# -------------------------------------------------------------------- export (§16.4) ---

EXPORT_REFERENCES: Final = LocalisedText(en="References", ar="المراجع")
"""The heading over an exported document's list of sources (§16.4).

Resolved by the student's preferred language like every other string (§22.1): an Arabic
essay exported with an English heading over its sources is the "English primary, Arabic
afterthought" §22.1 rules out, in the one artifact a student hands in."""

EXPORT_PAGE: Final = LocalisedText(en="p. {0}", ar="ص. {0}")
"""The page a cited passage came from, in a reference line — `{0}` is the page number.

**The page keeps Western digits in Arabic too** (founder ruling, 2026-11-21). Eulen's Arabic
interface writes numbers in Arabic-Indic digits, but a page locator in a reference line is
bibliographic data — it points into the source as printed — and bibliographic data keeps its
own digits (`eulen-frontend` `FRONTEND_TECH_STACK.md` §5.4). It matches the Western-digit
`[n]` markers beside it (`knowledge/passages.py`)."""

EXPORT_NEUTRAL_TITLE: Final = LocalisedText(en="Eulen export", ar="تصدير من Eulen")
"""The title of an exported Deep Research or Council report for a reader who is not its student,
where its thread has no title of its own: the question is that student's alone (§12.3, §13.2),
so the export names the work neutrally, in the exporter's language (§22.1). The product name is
kept as it is."""

SAVED_ANSWER_TITLE: Final = LocalisedText(en="Saved answer", ar="إجابة محفوظة")
"""The title of a Writer document made from a chat answer that has no heading of its own, in a
conversation that has no title (§16.2)."""

EXPORT_SOURCE_REMOVED: Final = LocalisedText(
    en="source removed",
    ar="المصدر محذوف",
)
"""Beside a reference line whose source the student has since deleted (§16.4, §16.2).

A bibliography must not present a quotation as though it were an entry: a quote names nothing
a reader can look up. The citation's own snapshot supplies the title the source had when it was
verified, and this marks that the source itself is gone — plainly, without inventing an author
or a year to fill the gap, and without hiding that something was removed. Where even the title
is unavailable, this is what keeps a bare quotation from reading as a valid entry."""

EXPORT_DIAGRAM_SOURCE: Final = LocalisedText(
    en="Diagram, as its source text:",
    ar="مخطط، بنصه المصدري:",
)
"""The label over a diagram an export carries as its specification rather than a picture
(§16.4.1): a Mermaid diagram where the deployment configured no renderer or the renderer
could not draw it, and any diagram whose specification no longer validates. The
specification itself is what the student gets, labelled as what it is, never a placeholder
that silently drops what they wrote."""

EXPORT_NOTES: Final = LocalisedText(
    en="Speaker notes:",
    ar="ملاحظات المتحدث:",
)
"""The label over a slide's speaker notes in a PDF deck (§16.4).

A `slides` document is titles, bullets *and* speaker notes (`writer_content`), and the deck's
PPTX carries all three. A PDF has no notes pane — nothing to open, nothing to hover — so the
notes are set on the slide's own page, marked as what they are rather than left out of the
one format a student may hand in or present from."""

INSTITUTION_EXPORT_HEADERS: Final[tuple[LocalisedText, ...]] = (
    LocalisedText(en="Email", ar="البريد الإلكتروني"),
    LocalisedText(en="Activated (UTC)", ar="تاريخ التفعيل (UTC)"),
    LocalisedText(en="Actions", ar="الإجراءات"),
    LocalisedText(en="Credits used", ar="الأرصدة المستخدمة"),
)
"""The header row of an institution's student list (`GET /v1/institution/usage/export`, §19.6),
in the column order the rows follow, in the admin's saved language.

**These must be the column names the institution page shows** for the same figures, word for
word in both languages: an admin who downloads the table they were looking at should find the
same four headings in the file, and a heading that differed would read as a different figure.
Change them only together with the frontend page's. `(UTC)` says which day the activation date
is counted in, because the file carries a date and no time zone."""
