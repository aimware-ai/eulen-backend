"""Every notification email §17 sends, in both languages (§22.1, §22.3, `EULEN_VOICE.md`).

**Only the email half is authored here.** An in-app notification is a durable row carrying
*facts* — a streak length, a task id, a reset instant — and the client renders it in the
student's language from `GET /v1/notifications`. Email has no client, so the words have to
exist server-side, and they exist in both languages or not at all (§22.1's first binding
consequence).

**Eulen's one email design** (founder decision D22). Each notification is written as an `Email`
— subject, heading, body, the one action, and a footer that says why it arrived — and rendered by
the same layout as the account emails (`eulen/accounts/email_layout.py`, the frontend's
`docs/design/components/AuthEmail.md`): designed HTML beside a plain-text part with the same words,
in the student's saved language (D23). The action is the client itself, `<client_origin>/` —
or, for billing, its plan page, `<client_origin>/plan` — from configuration and never from a
notification's payload; a deployment with no client origin sends the same words without a button
rather than a button that goes nowhere.

**Voice** (`EULEN_VOICE.md` §4.4–§4.6, §5): plain, honest, humor-free, never blaming the student.
First person singular for Eulen, second person for the student, never an institutional "we"
inside the product. No exclamation marks reached for, no emoji.

**Nothing here manufactures a feeling about a number.** §17.2's streak milestone states the count
and stops; there is no "don't lose it" clause anywhere, because a broken streak is never pushed as
a loss (§17.2) and copy that pre-emptively warns about one is the same pressure applied earlier.
The usage-window email discloses a real depletion ahead of the block (§18.8) and names no plan and
no price.

**Count-bearing strings are written per plural category** (`CountedText`). The streak's count is
the student's own, and Arabic agrees the counted noun with the number, so each form the ladder
reaches is authored rather than one form interpolated. Every number this module writes is in the
reader's digits — Arabic-Indic in Arabic (`FRONTEND_TECH_STACK.md` §5.4) — and every date and
price is formatted for the reader's locale. Content a person typed — a task's name, an
institution's name — keeps its own digits and its own direction (`Isolated`).

**Billing copy is deliberately the plainest here** (§17.4: "always humor-free"). A student
reading about money is not an audience for personality.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Final, cast

from babel.dates import format_date

from eulen.accounts.copy import (
    CountedText,
    LocalisedText,
    count_text,
    in_arabic_digits,
    price_text,
)
from eulen.accounts.email_layout import Action, Email, Isolated, Sentence
from eulen.accounts.metering import Pool
from eulen.accounts.models import Language
from eulen.services.models import NotificationCategory

CLIENT_HOME_PATH: Final = "/"
"""Where a notification email's button leads: the client itself. The client's own routes
decide what a signed-in student sees first, and a deep link into a route the client does not
serve would be a button that goes nowhere."""

CLIENT_PLAN_PATH: Final = "/plan"
"""Where a billing email's button leads instead: the client's page for the student's own plan,
which holds the billing settings the seat notice points to (eulen-frontend
`docs/design/21-plans-usage-billing-architecture.md` §3, D3)."""

ACTION_PATHS: Final[Mapping[NotificationCategory, str]] = {
    NotificationCategory.BILLING: CLIENT_PLAN_PATH,
}
"""The categories whose button leads somewhere other than `CLIENT_HOME_PATH`."""

OPEN_EULEN: Final = LocalisedText(en="Open Eulen", ar="فتح Eulen")
"""The one action every notification email offers (`EULEN_VOICE.md` §5: a verb describing what
happens). A verbal noun in Arabic, as the account emails' buttons are."""


@dataclass(frozen=True, slots=True)
class _Content:
    """One notification's words in one language, before the shared footer and action."""

    subject: str
    heading: Sentence
    paragraphs: tuple[Sentence, ...]


type _Writer = Callable[[Language, Mapping[str, object]], _Content]
"""How one category turns a notification's facts into its words."""


# ---------------------------------------------------------------------- streak (§17.2) ---

STREAK_HEADING: Final = CountedText(
    en={"other": "{days} days in a row"},
    ar={
        "few": "{days} أيام على التوالي",
        "many": "{days} يومًا على التوالي",
        "other": "{days} يوم على التوالي",
    },
)
"""§17.2's milestone, as its subject and its heading: the count, and nothing more.

**One Arabic form per category the ladder reaches, because the counted noun's shape is the
number's.** `MILESTONES` (`eulen/retention/streak.py`) lands on three of the six categories CLDR
defines for `ar`, as `babel` reports them — `few: n mod 100 in 3..10`, `many: n mod 100 in
11..99`, and everything else `other` — and the traditional agreement rules are categorical: 3–10
take the plural (أيام), 11–99 the singular accusative (يومًا), and 100 with its multiples the
singular genitive (يوم).

**English is authored the same way, and reaches one category here.** Every rung is at least
three, so every rung is `other`.

**100 and 200 are both `other`, and that is the honest rendering — verified, not assumed.** The
numeral 200 is itself a dual (مئتان, مئتا in construct), but what follows it is a counted noun in
the singular genitive exactly as after مئة (مئتا يومٍ, مئة يومٍ): the dual lives in the numeral,
and the numeral here is the `{days}` digit — it is never spelled as a word in either form.
"""

STREAK_MILESTONE: Final = CountedText(
    en={"other": "You've studied with me every day for the last {days} days."},
    ar={
        "few": "درست معي كل يوم طوال آخر {days} أيام.",
        "many": "درست معي كل يوم طوال آخر {days} يومًا.",
        "other": "درست معي كل يوم طوال آخر {days} يوم.",
    },
)
"""The milestone's one sentence: what the count means, as a fact about the student's own days.

The count is the student's own, taken from the roll, and the milestone is raised on the day it is
reached, so "every day for the last N days" is true when it is sent. There is no encouragement to
keep it going and no warning about losing it — see this module's docstring. The noun after the
count takes the same three forms as `STREAK_HEADING`, for the same reasons."""


def _days(values: Mapping[str, object]) -> int:
    """The count the streak strings carry, typed as the plural-rule lookup needs it.

    `eulen/retention/jobs.py` records `payload={"days": milestone}` and the number stays a Python
    integer through the JSONB round-trip, so this states the payload's contract rather than
    converting anything. A value that is not a number makes `babel`'s rule arithmetic raise, which
    is the loud failure this path wants: there is no second-best noun form to fall back to.
    """
    return cast(int, values["days"])


def _counted(text: CountedText, language: Language, days: int) -> Sentence:
    return Sentence(text.select(language, days), {"days": count_text(days, language)})


def _streak(language: Language, values: Mapping[str, object]) -> _Content:
    days = _days(values)
    heading = _counted(STREAK_HEADING, language, days)
    return _Content(
        subject=heading.plain(),
        heading=heading,
        paragraphs=(_counted(STREAK_MILESTONE, language, days),),
    )


# --------------------------------------------------------------- agent tasks (§14.3) ---

AGENT_TASK_RESULT_SUBJECT: Final = LocalisedText(
    en="Your task has a new result", ar="لمهمتك نتيجة جديدة"
)
AGENT_TASK_RESULT: Final = LocalisedText(
    en="Your task “{task}” has finished and has something for you.",
    ar="انتهت مهمتك “{task}” ولديها ما تعرضه عليك.",
)
"""§14.1's recurring monitoring, deadline prep or multi-part research produced a result."""

AGENT_TASK_INCOMPLETE_SUBJECT: Final = LocalisedText(
    en="Your task couldn't finish its latest run",
    ar="لم تتمكن مهمتك من إكمال آخر تشغيل لها",
)
AGENT_TASK_INCOMPLETE: Final = LocalisedText(
    en=(
        "Your task “{task}” couldn't finish its latest run, so I can't tell you whether "
        "anything has changed."
    ),
    ar=(
        "لم تتمكن مهمتك “{task}” من إكمال آخر تشغيل لها، لذلك لا أستطيع أن أخبرك إن كان "
        "قد تغيّر شيء."
    ),
)
"""§14.3's honest failure state, in the student's words.

**The distinction is the whole message.** §14.3 requires a task that cannot do its work to
surface a degraded state and "never 'nothing new'", because the two are opposite facts: one means
the world did not change, the other means Eulen could not look. This sentence says the second and
only the second.

**Worded for every cause the payload's `degraded` covers**, because the payload does not say
which it was: a target the task could not reach, a research run that failed, or Eulen's own
error. "Couldn't finish its latest run" is true of all three; blaming the target would be untrue
of the last two."""

AGENT_TASK_PAUSED_SUBJECT: Final = LocalisedText(en="Your task is paused", ar="مهمتك متوقفة مؤقتًا")
AGENT_TASK_PAUSED: Final = LocalisedText(
    en="Your task “{task}” is paused, so it won't run again until you resume it.",
    ar="مهمتك “{task}” متوقفة مؤقتًا، ولن تعمل مجددًا حتى تستأنفها.",
)
"""A task that stopped without a result and without a failed run to report: the pause is the
news (§14.1 forbids a task quietly stopping)."""

AGENT_TASK_NOW_PAUSED: Final = LocalisedText(
    en="I've paused it, so it won't run again until you resume it.",
    ar="أوقفتُها مؤقتًا، فلن تعمل مجددًا حتى تستأنفها.",
)
"""Added after a result or a failed run when the same occurrence paused the task — §14.3's
self-pause, or a schedule that can no longer continue safely — so a student who wants it running
knows it has stopped."""


def _task(language: Language, values: Mapping[str, object]) -> _Content:
    """§14.3's outcomes, chosen by the payload's facts.

    A result is the news when there is one; otherwise a run that could not finish; otherwise the
    pause. A pause that came with either of the first two is said after it.

    `degraded` is a fact on the notification's payload rather than a second category, because a
    student's *preference* is about hearing from their tasks at all — splitting the category would
    let someone silence the failure while keeping the successes, which is the one configuration
    §14.3 exists to prevent.
    """
    task = {"task": Isolated(str(values["task"]), "auto")}
    paused = bool(values.get("paused"))
    if values.get("result_ref") is not None:
        subject, first = AGENT_TASK_RESULT_SUBJECT, AGENT_TASK_RESULT
    elif values.get("degraded"):
        subject, first = AGENT_TASK_INCOMPLETE_SUBJECT, AGENT_TASK_INCOMPLETE
    else:
        subject, first, paused = AGENT_TASK_PAUSED_SUBJECT, AGENT_TASK_PAUSED, False
    paragraphs = [Sentence(first.resolve(language), task)]
    if paused:
        paragraphs.append(Sentence(AGENT_TASK_NOW_PAUSED.resolve(language)))
    return _Content(
        subject=subject.resolve(language),
        heading=Sentence(subject.resolve(language)),
        paragraphs=tuple(paragraphs),
    )


# ------------------------------------------------------------------------ Council (§13) ---

COUNCIL_READY_SUBJECT: Final = LocalisedText(
    en="Your Council session is ready", ar="جلسة المجلس الخاصة بك جاهزة"
)
COUNCIL_READY: Final = LocalisedText(
    en="Your Council session has finished, and its answer is ready for you to read.",
    ar="انتهت جلسة المجلس الخاصة بك، وإجابتها جاهزة لتقرأها.",
)
"""§13's deliberation finished its synthesis."""


def _council(language: Language, _values: Mapping[str, object]) -> _Content:
    return _Content(
        subject=COUNCIL_READY_SUBJECT.resolve(language),
        heading=Sentence(COUNCIL_READY_SUBJECT.resolve(language)),
        paragraphs=(Sentence(COUNCIL_READY.resolve(language)),),
    )


# ------------------------------------------------------------- study reminder (§32.142) ---

STUDY_REMINDER_SUBJECT: Final = LocalisedText(en="Time to study", ar="حان وقت الدراسة")
STUDY_REMINDER: Final = LocalisedText(
    en="This is the study time you asked me to remind you of.",
    ar="هذا وقت الدراسة الذي طلبت مني تذكيرك به.",
)
STUDY_REMINDER_CARDS: Final = CountedText(
    en={
        "one": "You have {cards} card due for review.",
        "other": "You have {cards} cards due for review.",
    },
    ar={
        "one": "لديك بطاقة واحدة حان وقت مراجعتها.",
        "two": "لديك بطاقتان حان وقت مراجعتهما.",
        "few": "لديك {cards} بطاقات حان وقت مراجعتها.",
        "many": "لديك {cards} بطاقة حان وقت مراجعتها.",
        "other": "لديك {cards} بطاقة حان وقت مراجعتها.",
    },
)
"""The reminder a student set for themselves: that it is their time, and what is waiting if anything
is. It mentions no streak and nothing to lose; they asked for a time, not for pressure."""


def _reminder(language: Language, values: Mapping[str, object]) -> _Content:
    cards = cast(int, values["cards_due"])
    paragraphs = [Sentence(STUDY_REMINDER.resolve(language))]
    if cards:
        authored = STUDY_REMINDER_CARDS.select(language, cards)
        # The Arabic singular and dual are the noun itself and carry no digit.
        named = {"cards": count_text(cards, language)} if "{cards}" in authored else {}
        paragraphs.append(Sentence(authored, named))
    return _Content(
        subject=STUDY_REMINDER_SUBJECT.resolve(language),
        heading=Sentence(STUDY_REMINDER_SUBJECT.resolve(language)),
        paragraphs=tuple(paragraphs),
    )


# --------------------------------------------------------------- weekly recap (§17.3) ---

WEEKLY_RECAP_SUBJECT: Final = LocalisedText(en="Your week, summed up", ar="ملخّص أسبوعك")
WEEKLY_RECAP: Final = LocalisedText(
    en="Your recap for the week of {date} is ready.",
    ar="ملخّص أسبوعك الذي بدأ في {date} جاهز.",
)
"""§17.3's recap, which only exists in a week that had something real in it.

It names the week, and it points at the **full** recap, because that is what the student already
has: §17.3 requires the complete recap to be available first, never a teaser requiring a share to
unlock.
"""


def _date_text(day: date, language: Language) -> str:
    """A date as the reader's locale writes it, in the reader's digits."""
    written = format_date(day, format="d MMMM y", locale=language.value)
    return in_arabic_digits(written) if language is Language.AR else written


def _recap(language: Language, values: Mapping[str, object]) -> _Content:
    week = date.fromisoformat(str(values["week_start"]))
    return _Content(
        subject=WEEKLY_RECAP_SUBJECT.resolve(language),
        heading=Sentence(WEEKLY_RECAP_SUBJECT.resolve(language)),
        paragraphs=(
            Sentence(WEEKLY_RECAP.resolve(language), {"date": _date_text(week, language)}),
        ),
    )


# ---------------------------------------------------------------- usage window (§18.8) ---

USAGE_APPROACHING: Final[Mapping[Pool, tuple[LocalisedText, LocalisedText]]] = {
    Pool.GENERAL: (
        LocalisedText(
            en="You're close to the end of your messages",
            ar="أوشكت رسائلك على النفاد",
        ),
        LocalisedText(
            en=(
                "You've used most of the messages in your current window. "
                "I'll let you know when it's full again."
            ),
            ar="استخدمت معظم الرسائل المتاحة في رصيدك الحالي. سأخبرك حين يمتلئ من جديد.",
        ),
    ),
    Pool.WEB_SEARCH: (
        LocalisedText(
            en="You're close to the end of your web searches",
            ar="أوشكت عمليات البحث في الويب على النفاد",
        ),
        LocalisedText(
            en=(
                "You've used most of the web searches in your current window. Everything else "
                "still works, and I'll let you know when they're back."
            ),
            ar=(
                "استخدمت معظم عمليات البحث في الويب المتاحة في رصيدك الحالي. كل شيء آخر ما زال "
                "يعمل، وسأخبرك حين تتجدد."
            ),
        ),
    ),
}
"""§18.8's disclosure **ahead of** the block, per pool, as `(subject, body)`.

The single sharpest complaint in this product category is an undisclosed mid-task cliff
(`EULEN_COMPETITIVE_LANDSCAPE.md`), and this is the message that exists so there is not one. It
names the pool, because §18.2 keeps the two apart and a student out of web searches is not out of
messages. It names no plan and no price: §18.7 presents overage at the moment of the block and
never pre-sells it. It promises the refill notice and no time for it: the notice is sent when the
sweep finds the window full (`analytics/jobs.py`), which is a fact it can keep."""

USAGE_REFILLED: Final[Mapping[Pool, tuple[LocalisedText, LocalisedText]]] = {
    Pool.GENERAL: (
        LocalisedText(en="Your messages have refilled", ar="تجددت رسائلك"),
        LocalisedText(
            en="Your window for messages is full again, so you can pick up where you left off.",
            ar="امتلأ رصيد رسائلك من جديد، ويمكنك المتابعة من حيث توقفت.",
        ),
    ),
    Pool.WEB_SEARCH: (
        LocalisedText(en="Your web searches have refilled", ar="تجددت عمليات البحث في الويب"),
        LocalisedText(
            en="Your window for web searches is full again, so I can search the web for you.",
            ar="امتلأ رصيد البحث في الويب من جديد، ويمكنني البحث في الويب من أجلك.",
        ),
    ),
}
"""The other half of §17.4's usage-window category: the refill the warning promised, per pool."""


def _usage(language: Language, values: Mapping[str, object]) -> _Content:
    pool = Pool(str(values["pool"]))
    subject, body = (USAGE_REFILLED if values.get("reset") else USAGE_APPROACHING)[pool]
    return _Content(
        subject=subject.resolve(language),
        heading=Sentence(subject.resolve(language)),
        paragraphs=(Sentence(body.resolve(language)),),
    )


# ---------------------------------------------------------------------- billing (§19.5) ---

SEAT_ENDING_SUBJECT: Final = LocalisedText(
    en="Your seat through {institution} ends on {date}",
    ar="ينتهي اشتراكك عبر {institution} في {date}",
)
SEAT_ENDING_HEADING: Final = LocalisedText(
    en="Your seat ends on {date}", ar="ينتهي اشتراكك في {date}"
)

SEAT_ENDING_CHARGE: Final = LocalisedText(
    en=(
        "Your seat through {institution} ends on {date}. If it isn't renewed, I'll charge your "
        "saved card {price} a month from then, so you keep your plan."
    ),
    ar=(
        "ينتهي اشتراكك عبر {institution} في {date}. إن لم يُجدَّد، سأخصم {price} شهريًا من "
        "بطاقتك المحفوظة ابتداءً من ذلك اليوم، لتبقى خطتك كما هي."
    ),
)
"""The seven-day notice for a holder whose consented card will carry the plan on (founder,
2026-10-22, §32.101). Names the price Stripe reports at the moment of the notice: a
disclosure ahead of a charge, which CLAUDE.md §6 requires, not a record of one."""

SEAT_ENDING_PAUSE: Final = LocalisedText(
    en=(
        "Your seat through {institution} ends on {date}. If it isn't renewed, your plan pauses "
        "then. Nothing is lost, and you can keep it going from billing settings."
    ),
    ar=(
        "ينتهي اشتراكك عبر {institution} في {date}. إن لم يُجدَّد، تتوقف خطتك مؤقتًا في ذلك "
        "اليوم ويبقى كل ما لديك محفوظًا، ويمكنك مواصلتها من إعدادات الفوترة."
    ),
)
"""The seven-day notice for every other holder: §19.5's pause, stated ahead of it, with the
real alternative and no sales push (founder, 2026-10-22, `EULEN_VOICE.md` §4.5)."""


def _billing(language: Language, values: Mapping[str, object]) -> _Content:
    """The seven-day notice before a seat ends (`eulen/billing/seats.py`, the category's one
    sender), in the variant its `charge` fact selects."""
    ends_on = _date_text(date.fromisoformat(str(values["seat_ends_on"])), language)
    institution = Isolated(str(values["institution"]), "auto")
    if values.get("charge"):
        price = price_text(Decimal(str(values["amount"])), str(values["currency"]), language)
        body = Sentence(
            SEAT_ENDING_CHARGE.resolve(language),
            {"institution": institution, "date": ends_on, "price": price},
        )
    else:
        body = Sentence(
            SEAT_ENDING_PAUSE.resolve(language), {"institution": institution, "date": ends_on}
        )
    return _Content(
        subject=Sentence(
            SEAT_ENDING_SUBJECT.resolve(language), {"institution": institution, "date": ends_on}
        ).plain(),
        heading=Sentence(SEAT_ENDING_HEADING.resolve(language), {"date": ends_on}),
        paragraphs=(body,),
    )


# ------------------------------------------------------------------------- the footers ---

CATEGORY_NAMES: Final[Mapping[NotificationCategory, LocalisedText]] = {
    NotificationCategory.STREAK_MILESTONE: LocalisedText(
        en="Streak milestones", ar="محطات أيام الدراسة المتتالية"
    ),
    NotificationCategory.AGENT_TASK_RESULT: LocalisedText(en="Task results", ar="نتائج المهام"),
    NotificationCategory.COUNCIL_READY: LocalisedText(en="Council sessions", ar="جلسات المجلس"),
    NotificationCategory.WEEKLY_RECAP: LocalisedText(en="Weekly recap", ar="الملخّص الأسبوعي"),
    NotificationCategory.STUDY_REMINDER: LocalisedText(en="Study reminder", ar="تذكير الدراسة"),
    NotificationCategory.USAGE_WINDOW: LocalisedText(en="Usage window", ar="رصيد الاستخدام"),
    NotificationCategory.BILLING: LocalisedText(en="Billing", ar="الفوترة"),
}
"""What each `notification_preferences` category is called wherever a student meets it by name:
an email's footer, the unsubscribe page, and the notification settings screen, which must use
these same words (`AuthEmail.md` §7.2) so a footer points at a switch the student can find.

One name per member of `NotificationCategory`, read from the category itself rather than from
what an email in it happens to say: "Task results" covers the results, the runs that could not
finish and the pauses, because they are one switch (`_task`)."""

FOOTERS: Final[Mapping[NotificationCategory, LocalisedText]] = {
    NotificationCategory.STREAK_MILESTONE: LocalisedText(
        en=(
            "You're getting this email because email for Streak milestones is on in Eulen's "
            "notification settings."
        ),
        ar=(
            "وصلتك هذه الرسالة لأن رسائل محطات أيام الدراسة المتتالية مفعّلة في إعدادات "
            "الإشعارات في Eulen."
        ),
    ),
    NotificationCategory.AGENT_TASK_RESULT: LocalisedText(
        en=(
            "You're getting this email because email for Task results is on in Eulen's "
            "notification settings."
        ),
        ar="وصلتك هذه الرسالة لأن رسائل نتائج المهام مفعّلة في إعدادات الإشعارات في Eulen.",
    ),
    NotificationCategory.COUNCIL_READY: LocalisedText(
        en=(
            "You're getting this email because email for Council sessions is on in Eulen's "
            "notification settings."
        ),
        ar="وصلتك هذه الرسالة لأن رسائل جلسات المجلس مفعّلة في إعدادات الإشعارات في Eulen.",
    ),
    NotificationCategory.WEEKLY_RECAP: LocalisedText(
        en=(
            "You're getting this email because email for Weekly recap is on in Eulen's "
            "notification settings."
        ),
        ar="وصلتك هذه الرسالة لأن رسائل الملخّص الأسبوعي مفعّلة في إعدادات الإشعارات في Eulen.",
    ),
    NotificationCategory.STUDY_REMINDER: LocalisedText(
        en=(
            "You're getting this email because email for Study reminder is on in Eulen's "
            "notification settings."
        ),
        ar="وصلتك هذه الرسالة لأن رسائل تذكير الدراسة مفعّلة في إعدادات الإشعارات في Eulen.",
    ),
    NotificationCategory.USAGE_WINDOW: LocalisedText(
        en=(
            "You're getting this email because email for Usage window is on in Eulen's "
            "notification settings."
        ),
        ar="وصلتك هذه الرسالة لأن رسائل رصيد الاستخدام مفعّلة في إعدادات الإشعارات في Eulen.",
    ),
    NotificationCategory.BILLING: LocalisedText(
        en=(
            "You're getting this email because email for Billing is on in Eulen's "
            "notification settings."
        ),
        ar="وصلتك هذه الرسالة لأن رسائل الفوترة مفعّلة في إعدادات الإشعارات في Eulen.",
    ),
}
"""Why each email arrived, and where its switch is (`AuthEmail.md` §3, item 6, §7.2).

Each names its category by `CATEGORY_NAMES`' word for it — the settings screen's label — in one
whole authored sentence per category, never a name dropped into a shared frame. Beneath it, every
email with an unsubscribe link carries `TURN_OFF_THESE_EMAILS` (§32.117)."""

TURN_OFF_THESE_EMAILS: Final = LocalisedText(en="Turn off these emails", ar="إيقاف هذه الرسائل")
"""The footer's direct link to the unsubscribe page for this email's category (§32.117). It opens
a page that asks; nothing is turned off by following it, so a mail scanner that prefetches every
link turns nothing off."""


# --------------------------------------------------------- the unsubscribe page (§32.117) ---


@dataclass(frozen=True, slots=True)
class UnsubscribePageWords:
    """One state of the unsubscribe page, in one language."""

    title: str
    heading: Sentence
    paragraphs: tuple[Sentence, ...]


UNSUBSCRIBE_CONFIRM_HEADING: Final = LocalisedText(
    en="Turn off emails for {category}?", ar="إيقاف رسائل {category}؟"
)
UNSUBSCRIBE_CONFIRM_BODY: Final = LocalisedText(
    en=(
        "You'll stop getting emails for {category}. Notifications inside Eulen don't change, "
        "and you can turn these emails back on in Eulen's notification settings."
    ),
    ar=(
        "لن تصلك بعد الآن رسائل {category}. لن تتغيّر الإشعارات داخل Eulen، ويمكنك إعادة "
        "تفعيل هذه الرسائل من إعدادات الإشعارات في Eulen."
    ),
)
UNSUBSCRIBE_CONFIRM_BUTTON: Final = LocalisedText(en="Turn off emails", ar="إيقاف الرسائل")
"""The page a footer link opens: it names what would stop and what would not, and asks. One
primary action; nothing happens until it is pressed."""

UNSUBSCRIBE_DONE_HEADING: Final = LocalisedText(
    en="Emails for {category} are off", ar="أُوقفت رسائل {category}"
)
UNSUBSCRIBE_DONE_BODY: Final = LocalisedText(
    en="You won't get these emails anymore. You can turn them back on in Eulen's notification "
    "settings.",
    ar="لن تصلك هذه الرسائل بعد الآن. يمكنك إعادة تفعيلها من إعدادات الإشعارات في Eulen.",
)
"""After the switch is off — from the page's button or a mail provider's one-click request. The
same answer for a second press: the switch is off either way."""

UNSUBSCRIBE_INVALID_HEADING: Final = LocalisedText(
    en="This link doesn't work anymore", ar="لم يعد هذا الرابط يعمل"
)
UNSUBSCRIBE_INVALID_BODY: Final = LocalisedText(
    en="You can turn off any of Eulen's emails in its notification settings.",
    ar="يمكنك إيقاف أي من رسائل Eulen من إعدادات الإشعارات.",
)
"""A link that was altered, or is older than a year (`UNSUBSCRIBE_TOKEN_LIFETIME`). It does not
say which: neither is the reader's doing, and the way forward is the same."""

UNSUBSCRIBE_BUSY_HEADING: Final = LocalisedText(en="Too many tries", ar="محاولات كثيرة")
UNSUBSCRIBE_BUSY_BODY: Final = LocalisedText(
    en="Please try again in a minute.", ar="يُرجى المحاولة مرة أخرى بعد دقيقة."
)
"""The per-address limit on this public page, reached."""


def _page(
    heading: LocalisedText,
    body: LocalisedText,
    language: Language,
    category: NotificationCategory | None,
) -> UnsubscribePageWords:
    name = {} if category is None else {"category": CATEGORY_NAMES[category].resolve(language)}

    def written(text: LocalisedText) -> Sentence:
        authored = text.resolve(language)
        return Sentence(
            authored, {key: value for key, value in name.items() if f"{{{key}}}" in authored}
        )

    title = written(heading)
    return UnsubscribePageWords(title=title.plain(), heading=title, paragraphs=(written(body),))


def unsubscribe_confirm(category: NotificationCategory, language: Language) -> UnsubscribePageWords:
    return _page(UNSUBSCRIBE_CONFIRM_HEADING, UNSUBSCRIBE_CONFIRM_BODY, language, category)


def unsubscribe_done(category: NotificationCategory, language: Language) -> UnsubscribePageWords:
    return _page(UNSUBSCRIBE_DONE_HEADING, UNSUBSCRIBE_DONE_BODY, language, category)


def unsubscribe_invalid(language: Language) -> UnsubscribePageWords:
    return _page(UNSUBSCRIBE_INVALID_HEADING, UNSUBSCRIBE_INVALID_BODY, language, None)


def unsubscribe_busy(language: Language) -> UnsubscribePageWords:
    return _page(UNSUBSCRIBE_BUSY_HEADING, UNSUBSCRIBE_BUSY_BODY, language, None)


_WRITERS: Final[Mapping[NotificationCategory, _Writer]] = {
    NotificationCategory.STREAK_MILESTONE: _streak,
    NotificationCategory.AGENT_TASK_RESULT: _task,
    NotificationCategory.COUNCIL_READY: _council,
    NotificationCategory.WEEKLY_RECAP: _recap,
    NotificationCategory.STUDY_REMINDER: _reminder,
    NotificationCategory.USAGE_WINDOW: _usage,
    NotificationCategory.BILLING: _billing,
}
"""One writer per category, exhaustively.

A mapping rather than a chain of `if`s, so a category added to the enum without words is a
`KeyError` in a test rather than an email that silently sends an empty message.
"""


def email(
    category: NotificationCategory,
    language: Language,
    payload: Mapping[str, object],
    *,
    client_origin: str | None,
    unsubscribe_link: str | None = None,
) -> Email:
    """The email for one recorded notification, in the student's language.

    Built from the notification's own facts, the configured client origin and — where the
    deployment can sign one — this email's unsubscribe link (§32.117). There is no template
    a caller can extend at runtime and no way to assemble one from parts: a string that can be
    built by a caller is a string nobody reviewed (`accounts/copy.py` records the same rule).
    """
    content = _WRITERS[category](language, payload)
    return Email(
        subject=content.subject,
        heading=content.heading,
        paragraphs=content.paragraphs,
        footer=Sentence(FOOTERS[category].resolve(language)),
        action=(
            Action(
                OPEN_EULEN.resolve(language),
                f"{client_origin}{ACTION_PATHS.get(category, CLIENT_HOME_PATH)}",
            )
            if client_origin is not None
            else None
        ),
        footer_link=(
            Action(TURN_OFF_THESE_EMAILS.resolve(language), unsubscribe_link)
            if unsubscribe_link is not None
            else None
        ),
    )


__all__ = [
    "ACTION_PATHS",
    "AGENT_TASK_INCOMPLETE",
    "AGENT_TASK_INCOMPLETE_SUBJECT",
    "AGENT_TASK_NOW_PAUSED",
    "AGENT_TASK_PAUSED",
    "AGENT_TASK_PAUSED_SUBJECT",
    "AGENT_TASK_RESULT",
    "AGENT_TASK_RESULT_SUBJECT",
    "CATEGORY_NAMES",
    "CLIENT_HOME_PATH",
    "CLIENT_PLAN_PATH",
    "COUNCIL_READY",
    "COUNCIL_READY_SUBJECT",
    "FOOTERS",
    "OPEN_EULEN",
    "SEAT_ENDING_CHARGE",
    "SEAT_ENDING_HEADING",
    "SEAT_ENDING_PAUSE",
    "SEAT_ENDING_SUBJECT",
    "STREAK_HEADING",
    "STREAK_MILESTONE",
    "STUDY_REMINDER",
    "STUDY_REMINDER_CARDS",
    "STUDY_REMINDER_SUBJECT",
    "TURN_OFF_THESE_EMAILS",
    "USAGE_APPROACHING",
    "USAGE_REFILLED",
    "WEEKLY_RECAP",
    "WEEKLY_RECAP_SUBJECT",
    "UnsubscribePageWords",
    "email",
    "unsubscribe_busy",
    "unsubscribe_confirm",
    "unsubscribe_done",
    "unsubscribe_invalid",
]
