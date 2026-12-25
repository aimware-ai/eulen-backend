"""What a person's university publishes, on the message it bears on (§8.3.2).

## Model Experience

**Model-visible text:** one block per university, placed after the retrieved passages and in front
of the guidance and the question: `OPEN`, the facts `chosen` for the message under the title and
address of the page each came from, the academic dates that bear on it with how far off each is,
up to `MAX_PAGES` official pages, `USE`, and `CLOSE`. Where nothing held answers the message but
its subject is plainly the university, the block is the pages and `NOTHING_HELD`.

**Token effect:** nothing on a message that is not about the university, which is nearly all of
them. On one that is: about 110 tokens of framing and at most `FACT_CHARACTERS` characters of
facts, `MAX_DATES` dates and `MAX_PAGES` pages, so about 300 to 900 tokens
(`eval/campus/README.md` has the measured distribution).

**KV cache effect:** none. It is chosen for the message, so it sits behind the history with
everything else that changes each turn.

---

**A student's question about their university has one right answer, and it is not general
knowledge.** How many absences bar you from a final, the last day to withdraw, what a repeated
course does to an average: each differs between universities a street apart. A model asked without
the rule gives the usual one, confidently. So the rule is put in front of it, with the page it came
from, and where it is not held the model is told that instead of being left to fill the gap.

**Attention is decided twice, by rules** (§32.30). `asked` decides whether the message is about the
university at all. Some words settle it alone (`credit hours`, `الحرمان`). Some are a campus's in a
practical question and a subject's in an exercise: "where can i park", "which Python library". The
most ordinary (`average`, `number`) need the university mentioned. Then `chosen`
ranks the facts by the words they share with the message, rarer words counting for more, and a
fact's subject counting for more again. An Arabic message is compared with the Arabic of the
regulation itself (`Fact.quote`), which is never shown.

**A named university is the one meant.** A student at one who asks about another is told of the
other; where two are named, of both.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from typing import Final

from eulen.accounts.handbook import (
    AcademicDate,
    DateKind,
    Fact,
    Handbook,
    PageKind,
    Topic,
)
from eulen.accounts.reference import JOINED, names_in, normalise

FACT_CHARACTERS: Final = 1_800
MAX_FACTS: Final = 8
MAX_DATES: Final = 6
MAX_PAGES: Final = 3

_HAMZA: Final = str.maketrans("ؤئ", "وي")


def _folded(text: str) -> str:
    """`normalise`d, with a hamza read as the letter it sits on: people type اوجل for أؤجل."""
    return normalise(text).translate(_HAMZA)


def _words(english: str, arabic: str) -> re.Pattern[str]:
    arabic = arabic.translate(_HAMZA)
    return re.compile(rf"\b(?:{english})\b|\b{JOINED}(?:{arabic})\b")


# Matched against `_folded` text: case folded, punctuation gone, أ إ آ to ا, ى ئ to ي,
# ة to ه, ؤ to و.
_PLAIN: Final[Mapping[Topic, re.Pattern[str]]] = {
    Topic.MARKS: _words(
        r"gpa|cgpa|cumulative average|semester average|pass(?:ing)? (?:mark|grade)|letter grades?"
        r"|grad(?:e|ing) (?:scale|system|points?)|what (?:mark|grade) (?:do i need )?to pass",
        r"معدل(?:ي|ه|ك)? ?(?:ال)?(?:تراكمي|فصلي)|معدلي|تراكمي|علامه (?:ال)?(?:نجاح|نجاحي|رسوب)"
        r"|حد (?:ال)?نجاح|نظام (?:ال)?علامات|سلم (?:ال)?علامات",
    ),
    Topic.ATTENDANCE: _words(
        r"absences?|attendance (?:policy|rules?|limit|percentage|warning)"
        r"|skip(?:ped|ping)? class(?:es)?"
        r"|miss(?:ed|ing)? (?:\w+ ){0,2}(?:classes|lectures)"
        r"|(?:classes|lectures) (?:can|may) i (?:miss|skip)|barred(?: from the (?:final|exam))?",
        r"غياب\w*|حرمان\w*|محروم\w*|انحرم\w*|نسبه (?:ال)?(?:حضور|غياب)|اغيب|غبت|تغيبت|انذار غياب",
    ),
    Topic.EXAMS: _words(
        r"make ?up (?:exam|midterm|final|test)"
        r"|miss(?:ed|ing)? (?:\w+ ){0,3}(?:exam|midterm|final|quiz)"
        r"|incomplete (?:exam|grade|mark)|exams? (?:schedule|timetable|dates?|period|rules?|hall)"
        r"|(?:final|midterm)s? (?:schedule|timetable|dates?|period)",
        r"(?:امتحان|امتحانات) (?:ال)?(?:تكميلي\w*|تعويضي\w*|غير مكتمل)|غير مكتمل|تكميلي|ميك ?اب"
        r"|(?:فاتني|فات|غبت عن|ما قدمت) \w*(?:امتحان|ميد|فاينل|اختبار)\w*"
        r"|(?:جدول|موعد|مواعيد|تاريخ|جداول) (?:ال)?(?:امتحان\w*|فاينل\w*|ميد\w*|اختبار\w*|نهائي)",
    ),
    Topic.APPEALS: _words(
        r"(?:appeal|review|contest|dispute|object to|recheck|remark) (?:\w+ ){0,3}"
        r"(?:mark|grade|result|exam)s?"
        r"|grade (?:appeal|review)|mark review",
        r"(?:مراجعه|اعتراض|اعترض|تظلم) (?:\w+ ){0,2}(?:ال)?(?:علام\w*|نتيج\w*|امتحان\w*)"
        r"|مراجعه علام\w*",
    ),
    Topic.LOAD: _words(
        r"credit hours?|course load|overload"
        r"|how many (?:credits?|hours|courses) (?:can|may|should|do) i"
        r"|(?:max(?:imum)?|min(?:imum)?) (?:credits?|hours|courses)",
        r"ساع\w* (?:ال)?معتمده|عبء (?:ال)?دراسي"
        r"|(?:كم|اكثر|اقل|حد) (?:\w+ ){0,3}(?:ساعه|ساعات|ماده|مواد)"
        r"(?: \w+){0,3} (?:اسجل|انزل|اخذ|بقدر)"
        r"|(?:اسجل|انزل|اخذ|بقدر)(?: \w+){0,3} (?:كم|\d+) (?:ساعه|ساعات|مواد)",
    ),
    Topic.REGISTRATION: _words(
        r"add(?: |/)?(?:and |or )?drop|course registration"
        r"|regist(?:er|ering|ration) (?:\w+ ){0,3}"
        r"(?:courses?|class(?:es)?|semester|term)|registrar|academic calendar",
        r"سحب و\s?(?:ال)?اضافه|(?:تسجيل|سجل|اسجل|انزل|تنزيل) (?:ال)?(?:مواد|ماده|مساق\w*|فصل)"
        r"|تقويم (?:ال)?(?:جامعي|اكاديمي)|قبول و\s?(?:ال)?تسجيل",
    ),
    Topic.WITHDRAWAL: _words(
        r"withdraw(?:ing|al|n)? (?:\w+ ){0,3}(?:course|class|semester|term|university|subject)"
        r"|drop(?:ping)? (?:\w+ ){0,2}(?:course|class|semester|subject)"
        r"|(?:defer|postpone|freeze) (?:\w+ ){0,2}"
        r"(?:semester|term|year|studies)|leave of absence|last day to (?:withdraw|drop)"
        r"|withdrawal deadline",
        r"(?:انسحاب|انسحب|اخر (?:يوم|موعد) لل?انسحاب)(?: \w+){0,2} (?:ال)?"
        r"(?:ماده|مواد|مساق|فصل|جامعه)"
        r"|موعد (?:ال)?انسحاب|لل?انسحاب من|(?:اسحب|سحب) (?:ال)?(?:ماده|مواد|مساق|فصل)"
        r"|(?:تاجيل|اجل|ااجل|اوجل) (?:ال)?"
        r"(?:فصل|دراسه|سنه)|فقد\w* (?:ال)?مقعد\w*|منقطع عن (?:ال)?دراسه",
    ),
    Topic.STANDING: _words(
        r"academic (?:probation|warning|dismissal|standing)|on probation"
        r"|(?:kicked|dismissed|expelled) (?:out )?"
        r"(?:of|from) (?:\w+ ){0,2}(?:university|uni|college|major|program(?:me)?)",
        r"انذار\w*|تحت (?:ال)?مراقبه|مراقبه (?:ال)?اكاديميه|فصل (?:ال)?اكاديمي"
        r"|(?:انفصل|يفصلوني|مفصول)\w*"
        r"|فصل من (?:ال)?(?:جامعه|تخصص)",
    ),
    Topic.REPEAT: _words(
        r"(?:repeat|retak(?:e|ing)|redo|repeating) (?:\w+ ){0,3}(?:course|class|subject)s?"
        r"|if i fail (?:\w+ ){0,3}(?:course|class|subject)",
        r"(?:اعاده|اعيد|عيد|عدت) (?:ال)?(?:ماده|مواد|مساق)"
        r"|(?:رسبت|ارسب|حملت) (?:\w+ ){0,2}(?:ال)?(?:ماده|مواد|مساق)",
    ),
    Topic.GRADUATION: _words(
        r"graduation requirements?|requirements? (?:to|for) graduat\w+"
        r"|(?:deans?(?: s)?|honou?rs?) list"
        r"|graduate with honou?rs|maximum (?:\w+ ){0,3}(?:years|duration)",
        r"(?:متطلبات|شروط) (?:ال)?تخرج|لوحه (?:ال)?شرف|مرتبه (?:ال)?شرف|اتخرج",
    ),
    Topic.TRANSFER: _words(
        r"(?:change|switch|transfer)(?:ing)? (?:\w+ ){0,2}"
        r"(?:major|specialisation|specialization|faculty|department)"
        r"|(?:transfer|equivalence)(?: of)? credits?|credit transfer"
        r"|transfer to (?:\w+ ){0,3}university",
        r"(?:تحويل|احول|انتقال|تغيير|اغير) (?:من |الي |بين )?(?:ال)?(?:تخصص\w*|كليه|جامعه)"
        r"|معادله (?:ال)?(?:مواد|ساعات|مساقات)",
    ),
    Topic.CONDUCT: _words(
        r"(?:caught|penalty for|punishment for|penalties for|accused of) (?:\w+ ){0,3}"
        r"(?:cheating|plagiari\w+)"
        r"|(?:cheating|plagiarism|disciplinary) (?:penalt\w+|polic\w+|rules?|committee|hearing)",
        r"عقوب\w* (?:ال)?غش|(?:انمسكت|مسكوني|ضبط) (?:\w+ ){0,2}(?:غش|اغش)"
        r"|لجنه (?:ال)?تحقيق|عقوب\w* (?:ال)?تاديبيه|نظام (?:ال)?تاديب",
    ),
    Topic.PLACEMENT: _words(
        r"placement (?:test|exam)s?|level (?:test|exam)s?"
        r"|remedial (?:course|english|arabic|maths?)\w*|military science",
        r"امتحان\w* (?:ال)?مستوي|استدراكي\w*|علوم (?:ال)?عسكريه",
    ),
    Topic.TRAINING: _words(
        r"field training|(?:mandatory|required) internship|community service hours"
        r"|co ?op (?:term|semester|program)",
        r"تدريب (?:ال)?(?:ميداني|عملي)|خدمه (?:ال)?مجتمع",
    ),
    Topic.SYSTEMS: _words(
        r"student portal|(?:university|uni|student) (?:e ?mail|account|wi ?fi|password)"
        r"|e ?learning (?:site|portal|platform)|moodle",
        r"بوابه (?:ال)?(?:طالب|طلبه|الكترونيه)|ايميل (?:ال)?جامع\w*"
        r"|موقع (?:ال)?(?:تعلم الالكتروني|تسجيل)|مودل",
    ),
    Topic.SUPPORT: _words(
        r"academic advis[oe]rs?|dean(?:ship)? of student affairs|student affairs"
        r"|disability (?:services|support|accommodations?)",
        r"مرشد\w* (?:ال)?اكاديمي\w*|(?:عماده )?شوون (?:ال)?طلبه|ارشاد (?:ال)?(?:اكاديمي|نفسي)",
    ),
    Topic.FINANCE: _words(
        r"tuition(?: fees?)?|university fees|student (?:loan|fund)|fee (?:refund|instal\w+)",
        r"رسوم (?:ال)?(?:جامع\w*|ساعه|ساعات|فصل\w*|دراس\w*|تسجيل)|سعر (?:ال)?ساعه"
        r"|صندوق (?:ال)?(?:طالب|ملك عبد ?الله)|قرض (?:ال)?(?:جامعي|طالب)",
    ),
}
"""Words that are about a university whoever says them."""

_BESIDE_A_CUE: Final[Mapping[Topic, re.Pattern[str]]] = {
    Topic.MARKS: _words(
        r"average|marks?|grades?|grading|fail(?:ed|ing)?", r"معدل\w*|علام\w*|رسوب|راسب|ارسب"
    ),
    Topic.ATTENDANCE: _words(r"attend(?:ance)?|absent|late", r"حضور|دوام|احضر"),
    Topic.EXAMS: _words(
        r"exams?|midterms?|finals", r"امتحان\w*|فاينل\w*|ميد\w*|نهائي\w*|اختبار\w*"
    ),
    Topic.LOAD: _words(r"credits?|courses|hours", r"ساعات|مواد"),
    Topic.REGISTRATION: _words(r"regist\w+|enrol\w*|add|sections?", r"تسجيل|اسجل|سجل\w*|شعب\w*"),
    Topic.WITHDRAWAL: _words(
        r"withdraw\w*|drop\w*|defer\w*|postpone|leave", r"سحب|اسحب|انسحب\w*|انسحاب|تاجيل|ااجل|اوجل"
    ),
    Topic.STANDING: _words(r"warning|probation|dismissed|expelled", r"فصل(?:وني|ني)|مراقبه"),
    Topic.REPEAT: _words(r"repeat\w*|retak\w+", r"اعيد\w*|اعاده"),
    Topic.GRADUATION: _words(r"graduat\w+|honou?rs|how long|years", r"تخرج|خريج\w*|امتياز|مده"),
    Topic.TRANSFER: _words(
        r"transfer\w*|switch\w*|change (?:my )?(?:major|faculty)", r"تحويل|احول|انتقال|انقل"
    ),
    Topic.CONDUCT: _words(
        r"cheat\w*|plagiari\w+|punish\w*|penalt\w+|chat ?gpt|ai",
        r"غش\w*|عقوب\w*|سرقه ادبيه|انتحال|ذكاء (?:ال)?اصطناعي",
    ),
    Topic.TRAINING: _words(
        r"internships?|training|graduation project",
        r"تدريب|مشروع (?:ال)?تخرج",
    ),
    Topic.SYSTEMS: _words(
        r"portal|e ?mail|wi ?fi|password|website|app|log ?in",
        r"بوابه|ايميل|بريد|واي ?فاي|موقع|تطبيق|كلمه (?:ال)?(?:سر|مرور)",
    ),
    Topic.LIBRARY: _words(
        r"librar(?:y|ies)|borrow\w*|databases?", r"مكتبه|استعير|استعاره|اعاره|قواعد (?:ال)?بيانات"
    ),
    Topic.HEALTH: _words(
        r"clinic|health|doctor|medical|insurance", r"عياده|مركز (?:ال)?صحي|تامين|طبيب|دكتور عام|صحي"
    ),
    Topic.SUPPORT: _words(
        r"counsell?\w*|advis\w+|disabilit\w+|career|support",
        r"ارشاد|مرشد\w*|اعاقه|ذوي|توظيف|دعم نفسي",
    ),
    Topic.HOUSING: _words(r"dorms?|dormitor\w+|housing|accommodation", r"سكن\w*|سكنات"),
    Topic.TRANSPORT: _words(
        r"bus(?:es)?|transport\w*|parking|shuttle", r"باص\w*|حافلات|مواصلات|نقل|موقف\w*|كراج"
    ),
    Topic.FINANCE: _words(
        r"fees?|pay(?:ment|ing)?|scholarships?|refund|instal\w+|discounts?",
        r"رسوم|ادفع|دفع|منحه|منح|تقسيط|خصم|قسط",
    ),
    Topic.CAMPUS: _words(
        r"clubs?|gym|cafeteria|facilit\w+|open(?:ing)?|location|gate|labs?|sports?",
        r"نادي|انديه|ملعب|جيم|كافتيريا|مرافق|يفتح|فاتح|بفتح|بوابات|مختبرات|رياضه|انشطه",
    ),
    Topic.CONTACT: _words(
        r"contact|phone|number|call|office hours|who do i (?:ask|talk to|see)",
        r"رقم|تلفون|اتواصل|تواصل|احكي مع|اراجع",
    ),
}
"""Ordinary words, about the university only where something says so (`_CUE`, or its name)."""

_WHEN_PRACTICAL: Final[Mapping[Topic, re.Pattern[str]]] = {
    Topic.MARKS: _words(
        r"(?:final|my) grades?|transcript|round(?:ed)? up|pass(?:ed)? with"
        r"|fail(?:ed)? (?:the|a|this) course|zeros?|half the grade|out of how much"
        r"|round it|marks from|a fail|(?:exam|midterm|semester) results"
        r"|results (?:(?:come|are|be|get) )?(?:out|announced|released|posted)",
        r"كشف علامات|علامت\w*|علاماتي|تنجبر|بتنجبر|جبر علام\w*|ناجح|راسب|من كم|تنحسب"
        r"|بتنحسب|انجح|نتائج (?:ال)?(?:امتحان\w*|فاينل\w*|ميد|نهائي|فصل|مواد)"
        r"|(?:متي|ب?ت?(?:طلع|نزل)\w*) (?:ال)?نتائج",
    ),
    Topic.ATTENDANCE: _words(
        r"(?:skip|miss)(?:ped|ing|ed)? (?:\w+ ){0,3}(?:class(?:es)?|lectures?)"
        r"|bar(?:red)? (?:me|from)|absen\w+|sick note|medical excuse"
        r"|miss(?:ed|ing)? (?:\w+ ){0,3}(?:week|days?|classes)|count(?:s|ed)? against me"
        r"|attendance sheet|signed (?:\w+ )?attendance",
        r"اغيب|غبت|تغيبت|حضور|عذر طبي|تقرير طبي|بغيب|غياب|غيابي|طنشت",
    ),
    Topic.EXAMS: _words(
        r"miss(?:ed)? (?:\w+ ){0,3}(?:exam|midterm|final|quiz)"
        r"|(?:two|2|three|3) (?:exams|finals)|same (?:day|time)|exam conflict"
        r"|(?:walk into|late (?:to|for)|allowed in) (?:\w+ ){0,3}(?:final|exam|exams|midterm)"
        r"|calculators? allowed|midterm is|final (?:is|carry|really)|calculator into"
        r"|exam (?:hall|questions)|final hall|before the exam",
        r"راح علي \w+|فاتني|تعارض|امتحانين|ميك اب|اتاخرت عن (?:ال)?امتحان|اله حاسبه"
        r"|طنشت امتحان|وقت اضافي",
    ),
    Topic.APPEALS: _words(
        r"appeal|recheck|(?:grade|mark) is wrong|unfair(?:ly)? (?:grade|mark)\w*"
        r"|see my (?:paper|exam)|who do i (?:take|complain|go)|complain\w*|unfair"
        r"|marked me|above him|above her",
        r"ظلمني|مراجعه (?:ال)?(?:دفتر\w*|ورق\w*|علام\w*)|اعترض|اعتراض|اشوف ورقتي|اشتكي"
        r"|شكوي|مش عادل",
    ),
    Topic.REGISTRATION: _words(
        r"registration|register|section|class is full|time ?table|prerequisite waiver"
        r"|prerequisites?|enrol\w*|waiting list|seat|offered",
        r"تسجيل|اسجل|شعب\w*|شعبه|مسكره|متطلب سابق|متطلب|مطروحه|يطرحو\w*|تنزيل مواد|مش طالعه",
    ),
    Topic.WITHDRAWAL: _words(
        r"drop(?:ping)?|withdraw(?:ing)?|defer|postpone|freeze|(?:year|semester|term) off"
        r"|lose my seat|leave of absence",
        r"اسحب|انسحب|ااجل|اوجل|مقعدي|اوقف (?:ال)?دراسه",
    ),
    Topic.LOAD: _words(
        r"credits|extra course|(?:one|1) more course|summer course"
        r"|how many (?:courses|subjects)|only \w+ hours|\d+ hours in",
        r"ساعات|ماده زياده|مواد اكثر|كم ماده|ضايلي \w+ ساعات",
    ),
    Topic.STANDING: _words(
        r"warning|probation|dismissed|kicked out|dismissal|kick (?:you|me) out|longest you can",
        r"انذار\w*|يفصلوني|انفصل|فصل نهايي|ينفصل",
    ),
    Topic.REPEAT: _words(
        r"retak\w+|repeat (?:it|(?:the|a|my)(?: \w+)? course)"
        r"|fail(?:ed)? \w+(?: \w+)? twice|(?:take|taking) (?:\w+ ){0,3}again"
        r"|repeated courses?|fail(?:ed)? (?:an|a|one) \w+|another one in its place"
        r"|i failed",
        r"اعيد\w*|رسبت|اعدت|عدت|بعيد",
    ),
    Topic.GRADUATION: _words(
        r"graduat(?:e|ing|ion)|honou?rs|certificate|diploma|degree attested|ceremony",
        r"اتخرج|تخرجي|شهاده (?:ال)?تخرج|كشف علامات|تخرج|شهادتي|شهاده|مصدقه|حفل|بتخرج"
        r"|طلب (?:ال)?تخرج",
    ),
    Topic.TRANSFER: _words(
        r"(?:move|switch|transfer|change) (?:\w+ ){0,2}(?:to|into|from) \w+|change major"
        r"|tawjihi|(?:counted|count|transfer) here|somewhere else|equivalen\w+",
        r"احول|انقل|تحويل|تجسير|توجيهي|محول|يعادلولي|معادله|تعادل|انتقال بين",
    ),
    Topic.CONDUCT: _words(
        r"(?:copied|copying|cheat(?:ed|ing)?|plagiari\w+)|turnitin"
        r"|similarity (?:score|report)|chatgpt|identical (?:projects?|reports?)"
        r"|dress code|disciplin\w+",
        r"غش\w*|مسكوني|منسوخ|ناسخ|نسخ|انتحال|برشام\w*|عقوبه|لباس|مخالفه|تحقيق",
    ),
    Topic.PLACEMENT: _words(
        r"placement|level test|toefl|ielts"
        r"|(?:computer|english|arabic) (?:skills )?(?:test|exam)|freshm[ae]n",
        r"امتحان (?:ال)?(?:كفاءه|مستوي)|توفل|ايلتس|استدراكي",
    ),
    Topic.TRAINING: _words(
        r"internships?|field training|co op|logbook|trainee",
        r"اتدرب|تدريب\w*|تدريبي",
    ),
    Topic.SYSTEMS: _words(
        r"portal|it help ?desk|help ?desk|wi ?fi|reset|unpaid|log ?in|student email"
        r"|moodle|platform says|student id|lost my id",
        r"بوابه|واي ?فاي|كلمه (?:ال)?(?:سر|مرور)|باسوورد|باسورد|موقع (?:ال)?تسجيل|مودل"
        r"|ايميلي|موديل|رابط (?:ال)?محاضرات|هويه (?:ال)?طالب|بدل فاقد",
    ),
    Topic.LIBRARY: _words(
        r"library|borrow|study rooms?|scopus|ieee|overdue|late fine"
        r"|return(?:ed|ing)? (?:a|the|my) book",
        r"مكتبه|استعير|اعاره|ارجاع كتاب|كتاب|غرامه",
    ),
    Topic.HEALTH: _words(
        r"clinic|student insurance|health insurance|doctor on campus|nurse",
        r"عياده|تامين (?:ال)?(?:صحي|طلاب\w*)|طبيب|ممرض\w*|طوارئء?",
    ),
    Topic.SUPPORT: _words(
        r"dyslexi\w+|adhd|extra time|anxiety|counsell?or|therapist|wheelchair"
        r"|someone (?:i can|to) talk to|career (?:office|cent\w+)|harass\w*|tutoring"
        r"|thesis supervisor|student jobs?|supervisor|advis[oe]r|totally lost"
        r"|helps? first year",
        r"ضعف (?:ال)?(?:سمع|نظر)|اعاقه|تسهيلات|مرشد|دعم نفسي|قلق|ساعات (?:ال)?مكتبيه"
        r"|يتحرش|تحرش|مشرف\w*|دروس تقويه|ضعف (?:ال)?بصر|يلاقوا شغل|وقت اضافي",
    ),
    Topic.HOUSING: _words(
        r"dorms?|dormitory|housing|roommate|apartments?|off campus|landlord",
        r"سكن|شقه|شقق",
    ),
    Topic.TRANSPORT: _words(
        r"park(?:ing)?|permit|bus(?:es)?|shuttle|gates?",
        r"باص\w*|مواصلات|كراج|مواقف|تصريح|سيارتي|اصف",
    ),
    Topic.FINANCE: _words(
        r"fees|tuition|scholarships?|support fund|student loan|instal\w+"
        r"|(?:hour|credit) price|price per (?:hour|credit)|receipt|refund|paid|per hour"
        r"|discount",
        r"رسوم|منحه|قسط\w*|اقسط|تقسيط|قرض|صندوق|سعر (?:ال)?ساعه|خصم|استرد|ترجعلي|وصل|منح|قروض",
    ),
    Topic.CAMPUS: _words(
        r"clubs?|gym|swimming pool|cafeteria|prayer room|canteen|student council|elections"
        r"|where is (?:the )?(?:building|hall|lab|faculty)|building \w",
        r"نادي|انديه|جيم|مسبح|كافتيريا|مصلي|اتحاد (?:ال)?طلبه|وين (?:ال)?(?:مبني|قاعه|كليه)",
    ),
    Topic.CONTACT: _words(
        r"(?:phone )?number (?:for|of)|e ?mail (?:for|of)"
        r"|(?:registration|registrar s?|dean s?|finance) office|who do i email"
        r"|who handles|office hours|dr \w+ s (?:office|email)|get hold of",
        r"رقم (?:ال)?(?:قسم|كليه|عماده|تسجيل|ماليه|دائره)|مكتب (?:ال)?(?:عميد|تسجيل)"
        r"|مين بحل|لمين|مع مين احكي|رئيس (?:ال)?قسم|بوصل ل\w+",
    ),
}
"""Campus words that need only a practical question of the person's own (`_PRACTICAL`): "where can
i park", which says neither whose car park nor that a university is meant."""

_PRACTICAL: Final = _words(
    r"(?:can|could|do|may|must|am|will|did|if|would) i"
    r"|i (?:have|ve|got|get|need|want|missed|failed|was|m|am|think)"
    r"|my|me|where|how (?:to|do i|can i|many|much)|when|keeps|which grade|alumni"
    r"|(?:is|are) there|any|pls|please|students?|which days|open"
    r"|(?:does|do|what s|whats|is) (?:the|my)",
    r"بقدر|اقدر|بصير|لازم|وين|اين|كيف|عندي|معي|راح علي|بدي|ممكن|(?<=^)في|شو|متي|كم|قديش"
    r"|انا|كنت|مين|بدفع|بدون|لو|ولا|هل|ما طلع\w*|بطلع|مجاني|بتسكر|بتفتح",
)
_COURSEWORK: Final = _words(
    r"explain|define|definition|summari[sz]e|translate|solve|prove|derive|calculate"
    r"|compute|compare|discuss|essay|article"
    r"|(?:write|code|implement) (?:\w+ ){0,3}(?:in|a|an|program|function|script)|python"
    r"|java(?:script)?|in c|sql|algorithm|theor(?:y|em)"
    r"|(?:micro|macro)?economics|psychology|physics|chemistry|biology"
    r"|in (?:the )?(?:context|case|theory) of|quiz me|simulation|code|queue\w*|model"
    r"|econ|patient|trademark|notes|module|template|draft|chi square|test on|sunk cost"
    r"|walk me through|cite|citation|spss|variables|schema|database|assignment requires"
    r"|structure my|flask|plan my week|review for|history",
    r"اشرح\w*|(?<!ب)(?:عرف|حل|اثر)|لخص\w*|ترجم\w*|اثبت|احسب|قارن|ناقش|مقال\w*|بحث|اكتب\w*"
    r"|كود|برنامج|نظريه|علم (?:ال)?\w+|قانون|بايثون|اسئله علي|دراسه (?:حاله|ميدانيه|تحليليه)|فاعليه"
    r"|مساله|مريض|جافا|قواعد (?:ال)?بيانات|محاسبه|منحني|عرض وطلب|(?<=ال)طلب|بالميزانيه|سرعه"
    r"|سرعته|حكومه|سوال من|تشرحلي|لخصلي|لخصي|شو يعني|بنظام apa|apa|اعراض|افكار|محاسبي"
    r"|راجع|اراجع",
)
"""Words of a subject or an exercise. Beside them a university's word is taken as the subject's,
unless the message says outright that a university is meant.

With ب before them, عرف, حل and اثر are everyday verbs ("I know", "sorts out", "affects"), and
without its article طلب is a form to hand in, not demand."""

_CUE: Final = _words(
    r"(?:my|our|the|at) (?:uni|university|college|campus|faculty)|on campus|registrar"
    r"|dean(?:s|ship)?"
    r"|(?:this|next|summer|first|second) (?:semester|term)|semesters?|undergrad(?:uate)?s?",
    r"جامعتي|جامعتنا|جامعه|حرم (?:ال)?جامعي|كليتي|كليتنا|عماده|عميد"
    r"|فصل (?:ال)?(?:جاي|قادم|اول|ثاني|صيفي|دراسي)"
    r"|(?:هاد|هذا) (?:ال)?فصل|سمستر",
)

_WHEN: Final = _words(
    r"when|what (?:date|day|time)|which (?:date|day|week)"
    r"|how (?:long|many (?:days|weeks)) (?:until|till|left|before|do i have)"
    r"|deadlines?|last day|start(?:s|ing)?|begins?|dates?|calendar|schedule|too late",
    r"متي|ايمتي|امتي|ايمت|وقتيش|وقت ايش|موعد|مواعيد|اخر (?:يوم|موعد)|تاريخ"
    r"|كم (?:باقي|ضايل|يوم|اسبوع)|يبدا|ببدا|بتبدا|بتبلش|ببلش|تقويم|لسا (?:في|بقدر)",
)
_TERM: Final = _words(
    r"semester|(?:this|next|new|summer) term|term (?:start|begin|end)\w*|classes"
    r"|lectures|holidays?|vacation|(?:spring|winter|semester|mid ?year|eid) break"
    r"|academic calendar|summer (?:course|semester|term)",
    r"فصل|دوام|عطله|اجازه|محاضرات|تقويم|سمستر|صيفي",
)
_HOLIDAY: Final = _words(
    r"(?:is (?:there|it)|do we have|are) (?:\w+ ){0,3}(?:holidays?|classes|off)|(?:day|days) off",
    r"عطله|في دوام|دوام ولا",
)
_PLANNING: Final = _words(
    r"(?:study|revision) (?:plan|schedule|timetable)"
    r"|(?:plan|prepare|schedule|organi[sz]e|revise|get ready)\w*",
    r"خطه (?:ال)?(?:دراسه|مراجعه|دراسيه)|(?:احضر|ارتب|انظم|اجهز|ابدا ادرس|جدول دراسه)\w*",
)
_EXAM_PERIOD: Final = _words(
    r"finals|final exams?|midterms?|mid terms?|exam (?:period|season)",
    r"فاينل\w*|نهائي(?:ات)?|ميد(?:ترم\w*|ات)?|امتحانات|اختبارات (?:ال)?نهائيه",
)
_GRADUATE: Final = _words(
    r"masters?(?: s)?|msc|mba|ph ?d|doctora(?:l|te)|postgraduate"
    r"|graduate (?:studies|program(?:me)?|student|school)",
    r"ماجستير|ماستر|دكتوراه|دراسات (?:ال)?عليا",
)

_DATES_OF: Final[Mapping[Topic, tuple[DateKind, ...]]] = {
    Topic.EXAMS: (DateKind.EXAMS, DateKind.RESULTS),
    Topic.MARKS: (DateKind.RESULTS,),
    Topic.APPEALS: (DateKind.RESULTS,),
    Topic.REGISTRATION: (DateKind.REGISTRATION, DateKind.ADD_DROP),
    Topic.LOAD: (DateKind.REGISTRATION, DateKind.ADD_DROP),
    Topic.WITHDRAWAL: (DateKind.WITHDRAWAL, DateKind.ADD_DROP, DateKind.DEFERRAL),
    Topic.FINANCE: (DateKind.PAYMENT, DateKind.REGISTRATION),
}
_ALWAYS_DATED: Final = frozenset({Topic.WITHDRAWAL, Topic.REGISTRATION})
"""Subjects where the answer turns on the date whether or not the message asks for one."""

_PAGES_OF: Final[Mapping[Topic, tuple[PageKind, ...]]] = {
    Topic.MARKS: (PageKind.REGULATIONS,),
    Topic.ATTENDANCE: (PageKind.REGULATIONS,),
    Topic.EXAMS: (PageKind.EXAMS, PageKind.CALENDAR),
    Topic.APPEALS: (PageKind.REGISTRATION, PageKind.REGULATIONS),
    Topic.LOAD: (PageKind.REGULATIONS, PageKind.PLANS),
    Topic.REGISTRATION: (PageKind.CALENDAR, PageKind.REGISTRATION, PageKind.PORTAL),
    Topic.WITHDRAWAL: (PageKind.CALENDAR, PageKind.REGISTRATION),
    Topic.STANDING: (PageKind.REGULATIONS, PageKind.REGISTRATION),
    Topic.REPEAT: (PageKind.REGULATIONS,),
    Topic.GRADUATION: (PageKind.PLANS, PageKind.REGULATIONS),
    Topic.TRANSFER: (PageKind.REGISTRATION, PageKind.REGULATIONS),
    Topic.CONDUCT: (PageKind.REGULATIONS,),
    Topic.PLACEMENT: (PageKind.REGISTRATION, PageKind.FAQ),
    Topic.TRAINING: (PageKind.CAREER, PageKind.REGULATIONS),
    Topic.SYSTEMS: (PageKind.PORTAL, PageKind.ELEARNING, PageKind.IT),
    Topic.LIBRARY: (PageKind.LIBRARY,),
    Topic.HEALTH: (PageKind.HEALTH,),
    Topic.SUPPORT: (PageKind.SUPPORT, PageKind.CAREER),
    Topic.HOUSING: (PageKind.HOUSING,),
    Topic.TRANSPORT: (PageKind.TRANSPORT,),
    Topic.FINANCE: (PageKind.FINANCE, PageKind.REGISTRATION),
    Topic.CAMPUS: (PageKind.CONTACT,),
    Topic.CONTACT: (PageKind.CONTACT, PageKind.REGISTRATION),
}


@dataclass(frozen=True, slots=True)
class Asked:
    """What a message asks of the university."""

    topics: frozenset[Topic]
    dates: frozenset[DateKind]
    """The kinds of academic date that bear on it; every kind for "when does the term start"."""

    graduate: bool
    """Whether it is about a master's or a doctorate, whose rules are their own."""

    text: str
    """The message, and the one before it where it only continues that, normalised."""


FOLLOW_UP_CHARACTERS: Final = 80
"""As `audience.FOLLOW_UP_CHARACTERS`: "and for the second one?" continues the last question."""


_END: Final = 500
"""How much of each end of a long message is read. What someone asks is at the start or the end; a
document pasted between says nothing about their university, however many of its words it uses."""


def _ends(message: str) -> str:
    return message if len(message) <= 2 * _END else f"{message[:_END]} {message[-_END:]}"


def _asking(message: str) -> str:
    return _folded(_ends(message))


def may_ask(message: str, previous: str | None = None) -> bool:
    """Whether the message could be about a university, before anything is read to find out."""
    texts = [_asking(message)]
    if previous is not None and len(message) <= FOLLOW_UP_CHARACTERS:
        texts.append(_asking(previous))
    return any(
        _CUE.search(text)
        or _TERM.search(text)
        or _EXAM_PERIOD.search(text)
        or _HOLIDAY.search(text)
        or _subjects(text, cued=True)
        or any(words.search(text) for words in _WHEN_PRACTICAL.values())
        for text in texts
    )


def asked(message: str, previous: str | None = None, *, named: bool = False) -> Asked | None:
    """What `message` asks of the university, or `None` where it is about something else.

    `named` says the message names a university, which is a cue like any other.
    """
    text = _asking(message)
    found = _read(text, named=named)
    if found is None and previous is not None and len(message) <= FOLLOW_UP_CHARACTERS:
        before = _asking(previous)
        if _read(before, named=named) is not None:
            return _read(f"{before} {text}", named=named)
    return found


def _read(text: str, *, named: bool) -> Asked | None:
    cued = named or _CUE.search(text) is not None
    if not cued and _COURSEWORK.search(text) is not None:
        return None
    topics = _subjects(text, cued=cued)
    if _PRACTICAL.search(text) is not None:
        topics |= {topic for topic, words in _WHEN_PRACTICAL.items() if words.search(text)}
    when = _WHEN.search(text) is not None
    dates = {
        kind
        for topic in topics
        if when or topic in _ALWAYS_DATED
        for kind in _DATES_OF.get(topic, ())
    }
    if when and not topics and _TERM.search(text) is not None:
        dates |= {DateKind.TEACHING, DateKind.HOLIDAY, DateKind.EXAMS, DateKind.REGISTRATION}
    if not topics and _HOLIDAY.search(text) is not None:
        dates |= {DateKind.HOLIDAY}
    if _EXAM_PERIOD.search(text) is not None and (when or _PLANNING.search(text) is not None):
        dates.add(DateKind.EXAMS)
    if not topics and not dates and not (named or _OWN.search(text)):
        return None
    return Asked(
        topics=frozenset(topics),
        dates=frozenset(dates),
        graduate=_GRADUATE.search(text) is not None,
        text=text,
    )


_OWN: Final = _words(r"(?:my|our) (?:uni|university|college|campus)", r"جامعتي|جامعتنا")
"""Their own university, said outright: enough to look for facts no subject above names."""


def _subjects(text: str, *, cued: bool) -> set[Topic]:
    found = {topic for topic, words in _PLAIN.items() if words.search(text)}
    if cued:
        found |= {topic for topic, words in _BESIDE_A_CUE.items() if words.search(text)}
    return found


# ------------------------------------------------------------------------ which facts ---


_STOP: Final = frozenset(
    _folded(
        "a an and are at be by can do does for from get have how i if in is it many may "
        "me much must my need no not of on or our should student students that the their "
        "them then there they this to university uni was what when where which who will "
        "with would you your course courses في من على الى إلى عن هل ما ماذا شو ايش كم كيف "
        "متى اذا إذا أن ان لا او أو مع هذا هذه التي الذي كل يتم الطالب طالب الطلبة "
        "الجامعة جامعة انا أنا عندي بدي لو يعني قبل بعد بس اني المادة مادة "
    ).split()
)
_AFFIXES: Final = re.compile(
    r"^(?:وال|بال|فال|كال|لل|ال|و(?=\w{4})|ب(?=\w{4})|ل(?=\w{4}))|(?:ات|ون|ين|ها|هم|ه|ي|ك)$"
)
_ENDINGS: Final = re.compile(r"(?:ations?|ings?|als?|ed|es|s)$")
_SUBJECT_WEIGHT: Final = 4.0
"""What being about the subject asked is worth beside shared words (a rare word is worth 3 to 5)."""

_UNRELATED: Final = 6.0
"""How much a fact of another subject must share with the message to be told all the same."""


@lru_cache(maxsize=4_096)
def _stems(text: str) -> frozenset[str]:
    """The words of `text`, without endings. Kept, because the same facts are ranked every time."""
    stems = set()
    for word in _folded(text).split():
        if word in _STOP or len(word) < 2:
            continue
        stem = _ENDINGS.sub("", word) if word.isascii() else _AFFIXES.sub("", word)
        stems.add(stem if len(stem) >= 3 else word)
    return frozenset(stems)


def chosen(book: Handbook, ask: Asked) -> tuple[Fact, ...]:
    """The facts that bear most on the message, best first, inside `FACT_CHARACTERS`.

    The best fact of every subject asked is taken before a second of any, so a question about two
    things is not answered about one.
    """
    facts = [
        fact
        for fact in book.facts
        if fact.applies_to == "all" or (fact.applies_to == "graduate") == ask.graduate
    ]
    held = [_stems(f"{fact.says} {fact.quote}") for fact in facts]
    common = Counter(stem for stems in held for stem in stems)
    said = _stems(ask.text)

    def score(position: int) -> float:
        shared = sum(math.log(1 + len(facts) / common[stem]) for stem in said & held[position])
        return shared + (_SUBJECT_WEIGHT if facts[position].topic in ask.topics else 0.0)

    ranked = sorted(((score(position), -position) for position in range(len(facts))), reverse=True)
    kept = [
        facts[-place]
        for value, place in ranked
        if facts[-place].topic in ask.topics or value >= _UNRELATED
    ]
    first = {topic: next((f for f in kept if f.topic is topic), None) for topic in ask.topics}
    leading = [fact for fact in kept if fact is first.get(fact.topic)]
    ordered = leading + [fact for fact in kept if fact not in leading]
    told: list[Fact] = []
    spent = 0
    for fact in ordered:
        if len(told) == MAX_FACTS or spent + len(fact.says) > FACT_CHARACTERS:
            break
        told.append(fact)
        spent += len(fact.says)
    return tuple(told)


def coming(book: Handbook, ask: Asked, today: date) -> tuple[AcademicDate, ...]:
    """The academic dates that bear on the message: those not over yet, soonest first, or where
    every one has passed, the latest, which is what tells someone they are too late."""
    bearing = [
        entry
        for entry in book.dates
        if entry.kind in ask.dates
        or (
            entry.kind is DateKind.OTHER
            and ask.topics & _subjects(_folded(f"{entry.what} {entry.quote}"), cued=True)
        )
    ]
    ahead = sorted((e for e in bearing if e.last >= today), key=lambda e: (e.starts, e.last))
    if ahead:
        latest = max((e for e in bearing if e.last < today), key=lambda e: e.last, default=None)
        recent = latest is not None and (today - latest.last).days <= RECENT_DAYS
        return (latest, *ahead[: MAX_DATES - 1]) if latest and recent else tuple(ahead[:MAX_DATES])
    return tuple(sorted(bearing, key=lambda e: e.last)[-2:])


RECENT_DAYS: Final = 30
"""How lately a date must have passed to be told beside those ahead: a deadline missed last week
changes the answer, one missed last term does not."""


# ------------------------------------------------------------------------------ telling ---


OPEN: Final = "[what {university} publishes that bears on this message]"
CLOSE: Final = "[end of what {university} publishes]"
USE: Final = (
    "Where their question is about the university, answer it from this: give each rule and date as "
    "it is stated here, and link the page it came from by its title. What this does not settle, "
    "say plainly that you do not have, and name the page or office that would; never fill it in "
    "from what universities usually do or from another one. Where a decision hangs on a rule or a "
    "deadline, tell them once to confirm it on that page."
)
NOTHING_HELD: Final = (
    "None of the rules or dates you have for {university} answers this message. If their question "
    "is about how it works there, say so rather than giving the usual rule as theirs, and point "
    "them to the official page."
)

_MONTHS: Final = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]


def _day(day: date) -> str:
    return f"{day.day} {_MONTHS[day.month - 1]} {day.year}"


def _distance(entry: AcademicDate, today: date) -> str:
    if entry.starts > today:
        return f"in {_days((entry.starts - today).days)}"
    if entry.last < today:
        return f"over, {_days((today - entry.last).days)} ago"
    if entry.last == today:
        return "today" if entry.starts == today else "under way, last day today"
    return f"under way, {_days((entry.last - today).days)} left"


def _days(count: int) -> str:
    return "1 day" if count == 1 else f"{count} days"


def told(book: Handbook, university: str, ask: Asked, today: date) -> str | None:
    """What the model is told of `university` for this message, or `None` for nothing."""
    facts = chosen(book, ask)
    dates = coming(book, ask, today)
    wanted = [kind for topic in Topic if topic in ask.topics for kind in _PAGES_OF[topic]]
    if ask.dates:
        wanted.insert(0, PageKind.CALENDAR)
    pages = [page for kind in dict.fromkeys(wanted) for page in book.pages if page.kind is kind][
        :MAX_PAGES
    ]
    if not facts and not dates and not pages:
        return None
    lines = [OPEN.format(university=university)]
    for key in dict.fromkeys(fact.source for fact in facts):
        lines.append(f"From {_cited(book, key)}:")
        lines.extend(_stated(fact) for fact in facts if fact.source == key)
    for key in dict.fromkeys(entry.source for entry in dates):
        lines.append(f"Dates, from {_cited(book, key)}:")
        lines.extend(
            f"- {entry.what} ({entry.term}): {_day(entry.starts)}"
            f"{f' to {_day(entry.ends)}' if entry.ends and entry.ends != entry.starts else ''}"
            f" ({_distance(entry, today)})"
            for entry in dates
            if entry.source == key
        )
    if pages:
        lines.append("Its official pages: " + "; ".join(f"{p.title} ({p.url})" for p in pages))
    if facts or dates:
        lines.append(USE)
    else:
        lines.append(NOTHING_HELD.format(university=university))
    lines.append(CLOSE.format(university=university))
    return "\n".join(lines)


def _stated(fact: Fact) -> str:
    level = {"bachelor": " (bachelor's)", "graduate": " (graduate studies)"}.get(
        fact.applies_to, ""
    )
    return f"- {fact.says}{level}"


def _cited(book: Handbook, key: str) -> str:
    source = book.source(key)
    issued = f", issued {source.issued}" if source.issued else ""
    return f"{source.title} ({source.url}{issued}, read {_day(source.opened_on)})"


# ------------------------------------------------------------------------ which university ---


_ORDINARY: Final = frozenset({"just", "wise"})
"""Abbreviations that are also English words, which name a university only in capitals."""

_THE_WORD: Final = re.compile(
    r"\b(?:i|we|you|he|she|it|they)(?:['’]\w+)? (?:just|wise)\b"
    r"|(?<!\bis )(?<!\bat )\b(?:just|wise) (?:an?|the|one|tell me|give me|want to|need to|asking"
    r"|wondering|checking)\b",
    re.IGNORECASE,
)
"""The two as words, in capitals for weight: "I JUST want to know", "in JUST one week"."""

_ELSEWHERE: Final[Mapping[str, re.Pattern[str]]] = {
    "iu": _words(
        r"vitamins?|insulin|heparin|vaccines?|dos(?:es|ing|age)|mc?g|liver",
        r"فيتامين|انسولين|جرعه|حقنه",
    ),
    "hu": _words(r"ct|bones?|tissues?|liver|kidney|hydroxyurea|dos(?:es|ing|age)", r"كبد|عظم"),
    "htu": _words(r"ntu|absorption", r"امتصاص"),
    "ahu": _words(r"hvac|coils?|air|airflow", r"تكييف"),
    "bau": _words(r"emissions?|climate|carbon|mitigation|scenarios?", r"مناخ|انبعاثات"),
    "aum": _words(r"hedge|assets?", r"صناديق"),
    "mutah": _words(r"battle|marriage", r"معركه"),
    "philadelphia": _words(r"chromosome", r"كروموسوم"),
    "جامعه الزيتونه": _words(r"tunis(?:ia)?", r"تونس\w*|عاشور|قرويين|ازهر|مالكي"),
}
"""The names that mean something else in a field of study, each with that field's words: a unit
(IU, HU, HTU), a machine (AHU), a forecast (BAU), money under management (AUM), a battle (Mutah),
the old university of Tunis. "dose" is not one of them, because many write "does" that way."""

_AS_A_MEASURE: Final = r"(?:\d|\b(?:the|an?|this|of|in|on|many|average|كم|وحده))"
"""What stands before one of them used so: "5000 IU", "the AHU", "average HU"."""


_STOPS: Final = re.compile(r"[,.;:!?،؛؟()\n]+")
"""What no name crosses: "in Jordan, university students pay by the hour"."""


def named_in[University](
    message: str, previous: str | None, known: Mapping[University, Iterable[str]]
) -> list[University]:
    """The universities `message` is about by name, of those `known` with all they are called.

    An abbreviation counts in capitals, or in small letters where it is three or more and not a
    word of its own. Beside a word of the field that uses a name for something else (`_ELSEWHERE`),
    it counts only where the message also speaks of a campus and does not write it as a measure.
    Exams are no sign of one there: the field has its own. A message that only continues the
    question before it (`previous`) speaks of a campus where that did, and is about the
    universities that named where it names none, nor their own.
    """
    before: list[University] = []
    cued = False
    if previous is not None and len(message) <= FOLLOW_UP_CHARACTERS:
        before = named_in(previous, None, known)
        cued = asked(previous, named=bool(before)) is not None
    ends = _ends(message)
    text = _folded(_STOPS.sub(" _ ", ends))
    typed = set(re.findall(r"[A-Za-z0-9]+", _THE_WORD.sub(" ", ends)))

    def meant(name: str) -> bool:
        needs_capitals = name.isascii() and (len(name) < 3 or name in _ORDINARY)
        if needs_capitals and name.upper() not in typed:
            return False
        field = _ELSEWHERE.get(name)
        if field is None or field.search(text) is None:
            return True
        of_a_campus = cued or bool(_subjects(text, cued=True) - {Topic.EXAMS})
        return of_a_campus and re.search(rf"{_AS_A_MEASURE} {name}\b", text) is None

    called = {_folded(name): one for one, names in known.items() for name in names}
    named = {called[name] for name in names_in(text, called) if meant(name)}
    if not named and _OWN.search(text) is None:
        return before
    return [one for one in known if one in named]


__all__: Sequence[str] = ["Asked", "asked", "chosen", "coming", "may_ask", "named_in", "told"]
