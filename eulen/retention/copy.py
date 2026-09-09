"""Every user-visible string §17 emits, in both languages (§22.1, §22.3, `EULEN_VOICE.md`).

**Only the email half is authored here.** An in-app notification is a durable row carrying
*facts* — a streak length, a task id, a reset instant — and the client renders it in the
student's language from `GET /v1/notifications`. Email has no client, so the words have to
exist server-side, and they exist in both languages or not at all (§22.1's first binding
consequence).

**Voice** (`EULEN_VOICE.md` §4.4, §5): plain, honest, humor-free, never blaming the
student. First person singular for Eulen, second person for the student, never an
institutional "we" inside the product. No exclamation marks reached for, no emoji.

**Nothing here manufactures a feeling about a number.** §17.2's streak milestone states
the count and stops; there is no "don't lose it" clause anywhere, because a broken streak
is never pushed as a loss (§17.2) and copy that pre-emptively warns about one is the same
pressure applied earlier. The same rule governs the usage-window line: it discloses a real
depletion ahead of the block (§18.8) and names no plan and no price.

**Billing copy is deliberately the plainest here** (§17.4: "always humor-free"). A student
reading about money is not an audience for personality.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

from eulen.accounts.copy import LocalisedText
from eulen.accounts.models import Language
from eulen.retention.models import NotificationCategory

type BodyWriter = Callable[[Language, dict[str, object]], str]
"""How one category turns a notification's facts into its one authored sentence."""

STREAK_MILESTONE: Final = LocalisedText(
    en="You've studied {days} days in a row.",
    ar="لقد درست {days} أيام متتالية.",
)
"""§17.2's milestone, as a statement of what happened and nothing more.

The count is the student's own, taken from the roll. There is no encouragement to keep it
going and no warning about losing it — see this module's docstring.
"""

AGENT_TASK_RESULT: Final = LocalisedText(
    en="Your task “{task}” finished and has something for you.",
    ar="انتهت مهمتك “{task}” ولديها ما تعرضه عليك.",
)
"""§14.1's recurring monitoring, deadline prep or multi-part research produced a result."""

AGENT_TASK_DEGRADED: Final = LocalisedText(
    en=(
        "Your task “{task}” couldn't reach what it watches, so it has nothing "
        "to report rather than nothing to say."
    ),
    ar=(
        "لم تتمكن مهمتك “{task}” من الوصول إلى ما تراقبه، لذلك ليس لديها ما "
        "تُبلغ عنه — وهذا يختلف عن عدم وجود جديد."
    ),
)
"""§14.3's honest failure state, in the student's words.

**The distinction is the whole message.** §14.3 requires a task that cannot locate its
target to surface a degraded state and "never 'nothing new'", because the two are opposite
facts: one means the world did not change, the other means Eulen could not look. A single
sentence that blurred them would undo the requirement at the last step.
"""

COUNCIL_READY: Final = LocalisedText(
    en="Your Council session is ready.",
    ar="جلسة المجلس الخاصة بك جاهزة.",
)
"""§13's deliberation finished its synthesis."""

WEEKLY_RECAP: Final = LocalisedText(
    en="Your week is summed up — it's waiting in your dashboard.",
    ar="تم تلخيص أسبوعك، وهو بانتظارك في لوحتك.",
)
"""§17.3's recap, which only exists in a week that had something real in it.

It points at the **full** recap, because that is what the student already has: §17.3
requires the complete recap to be available first, never a teaser requiring a share to
unlock.
"""

USAGE_WINDOW_APPROACHING: Final = LocalisedText(
    en="You're close to the end of your current window. I'll tell you exactly when it refills.",
    ar="أوشكت حصتك الحالية على الانتهاء. سأخبرك تحديدًا بموعد تجددها.",
)
"""§18.8's disclosure **ahead of** the block.

The single sharpest complaint in this product category is an undisclosed mid-task cliff
(`EULEN_COMPETITIVE_LANDSCAPE.md`), and this is the message that exists so there is not
one. It names no plan and no price: §18.7 presents overage at the moment of the block and
never pre-sells it, and a warning that arrived carrying an upsell would be doing exactly
that.
"""

USAGE_WINDOW_RESET: Final = LocalisedText(
    en="Your window has refilled.",
    ar="تجددت حصتك.",
)
"""The other half of §17.4's usage-window category. Four words, because there is nothing
else true to say."""

BILLING_UPDATE: Final = LocalisedText(
    en="There's an update on your billing.",
    ar="هناك تحديث يخص الفوترة الخاصة بك.",
)
"""§17.4's billing category, humor-free by requirement.

Deliberately says nothing about *what* changed. The authoritative record of money is
Stripe's (§19.1), and a notification that summarised an amount would be a second source of
truth for it — one that could disagree, in an email, about somebody's card.
"""

_SUBJECTS: Final[dict[NotificationCategory, LocalisedText]] = {
    NotificationCategory.STREAK_MILESTONE: LocalisedText(
        en="{days} days in a row", ar="{days} أيام متتالية"
    ),
    NotificationCategory.AGENT_TASK_RESULT: LocalisedText(
        en="Your task has a result", ar="مهمتك أنجزت نتيجة"
    ),
    NotificationCategory.COUNCIL_READY: LocalisedText(
        en="Your Council session is ready", ar="جلسة المجلس جاهزة"
    ),
    NotificationCategory.WEEKLY_RECAP: LocalisedText(en="Your week, summed up", ar="ملخّص أسبوعك"),
    NotificationCategory.USAGE_WINDOW: LocalisedText(en="About your usage window", ar="بخصوص حصتك"),
    NotificationCategory.BILLING: LocalisedText(en="A billing update", ar="تحديث بخصوص الفوترة"),
}
"""Email subject lines, one per category (§17.4).

Short and declarative. A subject line is the one string a student reads before deciding
whether Eulen is worth an inbox slot, and a subject that oversold a factual notification
would spend that credibility once.
"""


def subject(category: NotificationCategory, language: Language, **values: object) -> str:
    """The email subject for one category, in the student's language."""
    return _SUBJECTS[category].resolve(language).format(**values)


def body(category: NotificationCategory, language: Language, **values: object) -> str:
    """The email body for one category, in the student's language.

    A single sentence per category, resolved from the constants above. There is no
    template a caller can extend at runtime and no way to assemble one from parts: a
    string that can be built by a caller is a string nobody reviewed (`accounts/copy.py`
    records the same rule for the same reason).
    """
    return _BODIES[category](language, dict(values))


def _streak(language: Language, values: dict[str, object]) -> str:
    return STREAK_MILESTONE.resolve(language).format(**values)


def _task(language: Language, values: dict[str, object]) -> str:
    """§14.3's two outcomes are two different sentences, chosen by a fact.

    `degraded` is a boolean on the notification's payload rather than a second category,
    because a student's *preference* is about hearing from their tasks at all — splitting
    the category would let someone silence the failure while keeping the successes, which
    is the one configuration §14.3 exists to prevent.
    """
    text = AGENT_TASK_DEGRADED if values.get("degraded") else AGENT_TASK_RESULT
    return text.resolve(language).format(task=values.get("task", ""))


def _council(language: Language, _values: dict[str, object]) -> str:
    return COUNCIL_READY.resolve(language)


def _recap(language: Language, _values: dict[str, object]) -> str:
    return WEEKLY_RECAP.resolve(language)


def _usage(language: Language, values: dict[str, object]) -> str:
    text = USAGE_WINDOW_RESET if values.get("reset") else USAGE_WINDOW_APPROACHING
    return text.resolve(language)


def _billing(language: Language, _values: dict[str, object]) -> str:
    return BILLING_UPDATE.resolve(language)


_BODIES: Final[dict[NotificationCategory, BodyWriter]] = {
    NotificationCategory.STREAK_MILESTONE: _streak,
    NotificationCategory.AGENT_TASK_RESULT: _task,
    NotificationCategory.COUNCIL_READY: _council,
    NotificationCategory.WEEKLY_RECAP: _recap,
    NotificationCategory.USAGE_WINDOW: _usage,
    NotificationCategory.BILLING: _billing,
}
"""One body writer per category, exhaustively.

A mapping rather than a chain of `if`s, so a category added to the enum without a body is
a `KeyError` in a test rather than an email that silently sends an empty message. It is
also what `test_every_category_has_copy_in_both_languages` walks.
"""


__all__ = [
    "AGENT_TASK_DEGRADED",
    "AGENT_TASK_RESULT",
    "BILLING_UPDATE",
    "COUNCIL_READY",
    "STREAK_MILESTONE",
    "USAGE_WINDOW_APPROACHING",
    "USAGE_WINDOW_RESET",
    "WEEKLY_RECAP",
    "body",
    "subject",
]
