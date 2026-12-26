"""How Eulen itself is used, on the message that asks (§8.3.3).

## Model Experience

**Model-visible text:** one block, placed with the guidance directly before the question: `OPEN`,
the lines of `_GUIDE` the message asks for, `USE`, and `CLOSE`. Where the message asks how Eulen
works and no line answers it, the block is `NOTHING_HELD` in place of them.

**Token effect:** nothing on a message that is not about using Eulen, which is nearly all of them.
On one that is: about 100 tokens of framing and 30 to 100 for each of at most `MAX_LINES` lines.

**KV cache effect:** none. It is chosen for the message, so it sits behind the history with
everything else that changes each turn.

---

**A model knows nothing of the product it speaks for.** Asked how to delete an account or turn on
dark mode, it answered from what other apps have, and named buttons that do not exist. So the
answer is put in front of it, with the place named exactly as the person's own screen names it.

**Chosen by rules** (§32.30), and narrowly: a phrase has to be about an account or an app ("my
password", "dark mode"), never a subject's own word ("memory", "language"). A message missed is
answered as before; a wrong match costs a few lines the model is told to set aside. Nothing here
is about the person, so a shared thread is told it too.

**The names are the client's** (`eulen-frontend`, `src/lib/i18n/messages.ts`). A place that is
renamed or moved there is changed here.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from eulen.accounts.models import Language
from eulen.accounts.reference import normalise

SUPPORT: Final = "support@eulen.ai"
PRIVACY: Final = "privacy@eulen.ai"
"""Where the Privacy Policy has a person ask for their data: a copy, a correction or an erasure."""
MAX_LINES: Final = 3
MAX_CHARACTERS: Final = 400
"""A longer message is work, whatever words it holds: no one asks where a button is in a page."""


@dataclass(frozen=True, slots=True)
class _Line:
    asked: re.Pattern[str]
    """Matched against `normalise`d text."""

    says: str
    """What is true, naming places by their keys in `_PLACES`."""


_PLACES: Final[Mapping[Language, Mapping[str, str]]] = {
    Language.EN: {
        "settings": "Settings",
        "profile": "Settings > Profile",
        "answers": "Settings > Eulen > Answers",
        "memory": "Settings > Eulen > Memory",
        "language": "Settings > Look and sound > Language",
        "display": "Settings > Look and sound > Display",
        "sounds": "Settings > Look and sound > Sounds and motion",
        "notifications": "Settings > Notifications",
        "sign_in": "Settings > Account > Email and password",
        "delete": "Settings > Account > Delete account",
        "plan": "Plan and usage",
        "billing": "Open billing settings",
        "search": "Search",
        "archived": "Archived conversations",
        "archive": "Archive",
        "library": "Library",
        "writer": "Writer",
        "cards": "Flashcards",
    },
    Language.AR: {
        "settings": "الإعدادات",
        "profile": "الإعدادات > الملف الشخصي",
        "answers": "الإعدادات > Eulen > الإجابات",
        "memory": "الإعدادات > Eulen > الذاكرة",
        "language": "الإعدادات > الشكل والصوت > اللغة",
        "display": "الإعدادات > الشكل والصوت > العرض",
        "sounds": "الإعدادات > الشكل والصوت > الأصوات والحركة",
        "notifications": "الإعدادات > الإشعارات",
        "sign_in": "الإعدادات > الحساب > البريد الإلكتروني وكلمة المرور",
        "delete": "الإعدادات > الحساب > حذف الحساب",
        "plan": "الخطة والاستخدام",
        "billing": "فتح إعدادات الفوترة",
        "search": "البحث",
        "archived": "المحادثات المؤرشفة",
        "archive": "أرشفة",
        "library": "المكتبة",
        "writer": "الكتابة",
        "cards": "البطاقات",
    },
}
"""Every place, as the person's own screen names it."""

_CHANGE: Final = r"(?:change|switch|set|update|edit|reset|turn (?:on|off)|enable|disable|use)"
_CHANGE_AR: Final = r"(?:اغير|غير|تغيير|ابدل|احول|اعدل|تعديل|اشغل|تشغيل|اطفي|ايقاف|افعل|تفعيل)"
_EMAILS: Final = r"(?:e ?mails?|newsletters?|notifications?|reminders?|mailing list)\b"
_EMAILS_AR: Final = r"\b[وب]?(?:ال)?(?:ايميل|رسا(?:ي|ئ)ل|اشعار|نشره|تذكير)"
_FROM_EMAILS: Final = (
    r" (?:me )?from (?:(?:all|any|of|the|these|those|this|your|my|eulen|s|study|daily|weekly) )*"
    rf"{_EMAILS}"
)
"""What is unsubscribed from without ending a plan. Whoever says so is told of the emails alone;
where a message only speaks of emails as well, it is told of both, as either may be meant."""


def _words(english: str, arabic: str) -> re.Pattern[str]:
    return re.compile(rf"\b(?:{english})\b|\b[وفبل]?(?:{arabic})\b")


_GUIDE: Final[tuple[_Line, ...]] = (
    _Line(
        _words(
            r"(?:delete|remove|close|deactivate|cancel) (?:my|the|your|this) (?:eulen )?account"
            r"|(?:delete|close) (?:eulen )?account (?:permanently|forever)",
            r"(?:احذف|حذف|الغي|الغاء|اسكر|اغلاق) (?:ال)?حساب(?:ي)?"
            r"(?! (?:ال)?(?:بنك|توفير|جاري)\w*)",
        ),
        "An account is deleted at {delete}. It and everything in it disappear from view at once, "
        "a paid plan on their card ends with the period already paid for, without a refund, and "
        "it cannot be undone.",
    ),
    _Line(
        _words(
            r"(?:cancel|stop|end) (?:my|the) (?:eulen )?(?:plan|subscription|membership)"
            rf"|unsubscribe(?!{_FROM_EMAILS})"
            r"|(?:change|upgrade|downgrade|switch) (?:my|the) (?:eulen )?(?:plan|subscription)"
            r"|upgrade (?:to (?:plus|pro|max)|eulen)"
            r"|(?:update|change|replace) my (?:card|payment(?: method)?|billing)"
            r"|(?:get|want) (?:a|my) refund|my (?:invoices?|receipts?|billing)",
            rf"(?:الغي|الغاء|اوقف|ايقاف) (?:ال)?(?:اشتراك\w*(?! من (?:\w+ )?{_EMAILS_AR})|خطه|خطتي)"
            r"|(?:اغير|تغيير|ارقي|ترقيه|ارفع) (?:ال)?(?:اشتراك\w*|خطه|خطتي)"
            r"|(?:اغير|تغيير|تحديث|احدث) (?:ال)?(?:بطاقه (?:ال)?(?:دفع|بنكيه|ائتمان)|بطاقتي)"
            r"|(?:فاتورتي|فواتيري)|استرداد (?:ال)?(?:مبلغ|فلوس|اشتراك)",
        ),
        "Changing plan, updating a card and cancelling are done in {plan}, in the account menu, "
        "with {billing}. A cancelled plan stays until the end of the period already paid for, and "
        "that period is not refunded. A plan that comes through an institution is managed by the "
        "institution.",
    ),
    _Line(
        _words(
            r"(?:my|the) (?:eulen )?(?:usage|allowance|usage limits?|message limits?|credits left)"
            r"|how (?:many|much) (?:messages?|questions?|usage|credits?) (?:do i have|are|is|have i"
            r"|can i (?:send|ask))(?: \w+){0,2} (?:left|remaining|you|eulen|a day|per day)"
            r"|(?:when does|when will) my (?:limit|usage|allowance) (?:reset|renew|come back)",
            r"(?:كم|قديش) (?:باقي|ضايل|بقي)(?: \w+){0,2} (?:رسا(?:ي|ئ)ل|رساله|اسئله|رصيد|استخدام)"
            r"|حد (?:ال)?استخدام|حصه (?:ال)?استخدام|استخدامي",
        ),
        "What is left of their allowance, and when it returns, is shown in {plan}, in the account "
        "menu. You cannot see their figures.",
    ),
    _Line(
        _words(
            rf"{_CHANGE} my (?:eulen )?(?:password|e ?mail(?: address)?|login)"
            r"|forgot my (?:eulen )?password|sign(?:ed)? out (?:of |on |from )?(?:my |all |the )?"
            r"other (?:devices?|computers?|phones?)|log(?:ged)? out (?:of |on |from )?(?:my |all |"
            r"the )?other (?:devices?|computers?|phones?)"
            r"|(?:someone|somebody) (?:is )?(?:using|used|got into|in) my (?:eulen )?account",
            rf"{_CHANGE_AR} (?:كلمه (?:ال)?(?:سر|مرور)|كلمه مروري|(?:ال)?باسوورد|ايميلي|بريدي)"
            r"|نسيت كلمه (?:ال)?(?:سر|مرور)"
            r"(?!(?: \w+){0,2} (?:ل|ب)?(?:ال)?(?:بوابه|موديل|جامعه|ايميل))"
            r"|(?:اطلع|اخرج|تسجيل (?:ال)?خروج) من (?:كل |باقي )?(?:ال)?اجهزه(?: \w+)?",
        ),
        "The email, the password and signing out other devices are at {sign_in}. An email change "
        "is confirmed from both the old address and the new. Someone who has forgotten the "
        "password asks for a reset link on the sign-in page.",
    ),
    _Line(
        _words(
            rf"{_CHANGE} (?:the |your |eulen s )?(?:app|interface|website|site|display|eulen)"
            r"(?: s)? language|(?:put|turn|switch) (?:eulen|the app|the site) (?:in|into|to) "
            r"(?:arabic|english)",
            rf"{_CHANGE_AR} (?:ال)?لغه (?:ال)?(?:موقع|تطبيق|واجهه|برنامج|eulen)"
            rf"|{_CHANGE_AR} (?:ال)?(?:موقع|تطبيق|واجهه) (?:لل|الي ال)(?:عربي|انجليزي|انكليزي)\w*",
        ),
        "The language of the app and of its emails, English or Arabic, is chosen at {language}. "
        "You answer in whichever language they write in, whatever is chosen there.",
    ),
    _Line(
        _words(
            r"(?:dark|light|night) (?:mode|theme)|high contrast mode"
            rf"|{_CHANGE} (?:the |your )?(?:app s |app )?(?:appearance|theme)",
            r"(?:ال)?وضع (?:ال)?(?:ليلي|داكن|مظلم|غامق|فاتح)|دارك مود|(?:ال)?مظهر (?:ال)?(?:داكن"
            r"|فاتح)",
        ),
        "Light, dark and contrast are chosen at {display}, for this browser.",
    ),
    _Line(
        _words(
            r"(?:turn off|mute|stop|disable|turn on) (?:the |your |all |eulen s )?"
            r"(?:app )?(?:sounds?|animations?)",
            r"(?:اطفي|ايقاف|اوقف|كتم|اكتم) (?:ال)?(?:اصوات|صوت|حركات)",
        ),
        "Sounds and motion are turned on and off at {sounds}.",
    ),
    _Line(
        _words(
            r"(?:turn off|stop|mute|disable|turn on|change|manage) (?:the |your |my |all |these |"
            r"getting |sending me |eulen )*(?:e ?mails?|notifications?|reminders?)"
            r"|stop e ?mailing me|remind me (?:to study|(?:every|each) day)|study reminders?"
            rf"|\A(?=.*\b{_EMAILS}).*\bunsubscribe",
            r"(?:اطفي|ايقاف|اوقف|وقف|الغي) (?:ال)?(?:اشعارات|ايميلات"
            r"|رسا(?:ي|ئ)ل (?:ال)?بريد|تذكير\w*)"
            rf"|\A(?=.*{_EMAILS_AR}).*(?:الغي|الغاء|اوقف|ايقاف) (?:ال)?اشتراك\w*",
        ),
        "Each kind of notification is turned on or off, in Eulen and by email, at "
        "{notifications}, and so is a daily study reminder at a time they choose. Emails the "
        "account itself needs, such as confirmation links, are always sent.",
    ),
    _Line(
        _words(
            r"what (?:do|have) you (?:know|remember|remembered|saved|stored) about me"
            r"|(?:do you|can you|will you) (?:remember|store|keep) (?:me|my|what i|our|things)"
            r"|(?:clear|delete|erase|wipe|edit|see|turn off) (?:your|eulen s) memory"
            r"|forget (?:what|everything) (?:you know|i told you|about me)",
            r"(?:شو|ماذا|ايش|ما الذي) (?:ب?تعرف|ب?تتذكر|متذكر|حافظ) (?:عني|عنا)"
            r"|(?:امسح|احذف|مسح|حذف) (?:ال)?ذاكرتك|(?:انسي|انس) (?:كل )?(?:شي|شيء|اللي|ما) \w+"
            r" ?(?:عني)?",
        ),
        "Everything you remember about them is listed at {memory}, where they can add to it, "
        "correct it or have it forgotten for good. What is in this conversation's context is not "
        "necessarily all of it.",
    ),
    _Line(
        _words(
            r"(?:change|update|edit|set|fix) my (?:university|major|name|profile|year of study|role"
            r"|profile picture|photo|avatar)(?: (?:on|in) (?:eulen|here|my (?:account|profile)))",
            rf"{_CHANGE_AR} (?:صورتي|ملفي (?:ال)?شخصي|اسمي|(?:ال)?صوره (?:ال)?شخصيه)"
            r"(?: (?:في|علي|ب) ?\w+)?",
        ),
        "Their name, picture, role, university, major and year are changed at {profile}.",
    ),
    _Line(
        _words(
            r"(?:find|search|open|see|get(?: back)?|restore|recover) (?:for |to )?(?:my |an |a )?"
            r"(?:old|past|previous|earlier|archived|deleted|lost) (?:chats?|conversations?)"
            r"|(?:delete|archive|remove|clear) (?:my |a |this |all (?:my )?|the )?"
            r"(?:chats?|conversations?|chat history)",
            r"(?:احذف|حذف|امسح|مسح|ارشف|ارشفه) (?:ال|هاي ال|هذه ال)?(?:محادث\w+|شات\w*)"
            r"|(?:الاقي|القي|ارجع|استرجع|استرجاع|ابحث عن) (?:ال)?(?:محادث\w+|شات\w*)",
        ),
        "{search} finds any conversation by its title or by what was said in it. A conversation "
        "leaves the list with {archive}, in the menu at its row, and is brought back from "
        "{archived}, reached from {search}. Archiving keeps it; one message can be deleted on its "
        "own from the conversation, and there is no button that deletes a whole one.",
    ),
    _Line(
        _words(
            r"(?:download|export|get|delete|erase|remove|correct) (?:a copy of )?(?:all )?(?:of )?"
            r"my (?:eulen |account |personal )?data",
            r"(?:احمل|تحميل|تنزيل|تصدير|اصدر|احذف|حذف|امسح|مسح|محو|تصحيح) (?:كل |جميع )?"
            r"بيانات(?:ي| حسابي)",
        ),
        "There is no button that downloads a whole account. A single answer, document or card set "
        "can be exported from where it is. For a copy of everything, or to have their data "
        f"corrected or erased, they write to {PRIVACY}.",
    ),
    _Line(
        _words(
            r"(?:contact|email|reach|talk to|write to|speak to) (?:eulen |the eulen |your )?"
            r"(?:support|team|customer service|a human|developers?)"
            r"|(?:report|found) a (?:bug|problem (?:with|in) (?:eulen|the app|the site))"
            r"|(?:eulen|the app|the site|the website) (?:is(?: not|n t)? (?:working|broken|down)"
            r"|keeps (?:crashing|failing))|customer support",
            r"(?:اتواصل|تواصل|احكي|اراسل) (?:مع |ل)?(?:ال)?(?:دعم|فريق (?:ال)?(?:دعم|eulen)|خدمه "
            r"(?:ال)?عملاء)|(?:ال)?دعم (?:ال)?فني|ابلغ عن (?:مشكله|خطا)"
            r"|(?:ال)?(?:موقع|تطبيق) (?:مش شغال|معلق|لا يعمل|ما بشتغل|خربان)",
        ),
        f"A person is reached by email at {SUPPORT}. If the app showed them a reference with an "
        "error, it helps to include it.",
    ),
    _Line(
        _words(
            r"what (?:else )?(?:can|do) (?:you|eulen) (?:do|help(?: me)? with|offer)"
            r"|how (?:do|can|should) i use (?:you|eulen|this app)|what (?:is|s) eulen"
            r"|(?:your|eulen s) features",
            r"(?:شو|ماذا|ايش) (?:ب?تقدر|ب?تستطيع|ممكن|بتعرف) (?:تعمل|تفعل|تساعد\w*|تسوي)(?: \w+)?"
            r"|(?:شو|ما) (?:هو )?eulen|كيف (?:استخدم|بستخدم|استعمل)(?:ك| eulen| (?:ال)?(?:موقع|"
            r"تطبيق))",
        ),
        "Beside answering, with sources, Eulen keeps their files and references in {library} and "
        "answers from them; writes documents, sheets and slides with them in {writer}, with "
        "feedback on a draft; and makes flashcards and quizzes to study in {cards}. How deeply it "
        "thinks, and whether it searches the web, is set at {answers}. What each plan includes is "
        "in {plan}. Name what would help this person, not the whole list.",
    ),
)
"""What a person asks of an app, in the order it matters where a message asks several."""

_NAMED: Final = re.compile(r"\b[وفبل]?(?:eulen|اويلن|يولن|اولن)\b")
_HOW: Final = _words(
    r"how (?:do|can|to)|where (?:do|can|is|are)|can (?:i|eulen)|does eulen|is there|do you have"
    r"|settings?|button|app|account|plan|price|cost",
    r"كيف|وين|اين|هل|بقدر|في عندكم|اعدادات|زر|تطبيق|حساب\w*|اشتراك|سعر",
)

OPEN: Final = "[how Eulen itself is used, for this message]"
CLOSE: Final = "[end of how Eulen is used]"
USE: Final = (
    "If they are asking about using Eulen, answer from this in a sentence or two, naming each "
    "place exactly as it is written here. You cannot do any of it for them from a conversation. "
    f"What this does not say, say you are not sure of and give {SUPPORT}; never describe a button "
    "or a setting that is not named here. If their message is about something else, set this aside "
    "and do not mention it."
)
NOTHING_HELD: Final = (
    "Their message names Eulen, and nothing you have been given says how that part of it works. "
    "If that is what they are asking, say you are not sure rather than describing a button, a "
    f"setting or a price, and give {SUPPORT}, where a person answers."
)


def told(message: str, language: Language) -> str | None:
    """What the model is told of using Eulen for this message, or `None` for nothing.

    `language` is the interface's, not the message's: a place is named as their screen shows it.
    """
    if len(message) > MAX_CHARACTERS:
        return None
    text = normalise(message)
    places = _PLACES[language]
    lines = [line.says.format(**places) for line in _GUIDE if line.asked.search(text)]
    if lines:
        return "\n".join((OPEN, *(f"- {line}" for line in lines[:MAX_LINES]), USE, CLOSE))
    if _NAMED.search(text) and _HOW.search(text):
        return "\n".join((OPEN, NOTHING_HELD, CLOSE))
    return None
