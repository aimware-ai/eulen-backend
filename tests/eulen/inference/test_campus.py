"""Which messages are about the university, and what each is told (`eulen/inference/campus.py`).

Two promises. A question about how the university works is told the rule that answers it, in the
university's own terms and with the page it is on. Everything else is told nothing, so coursework
that shares a word with a regulation is not read against it. `eval/campus/README.md` measures both
over questions written without sight of the rules; these hold the behaviour itself.
"""

from __future__ import annotations

from datetime import date

import pytest

from eulen.accounts import catalogue
from eulen.accounts.handbook import DateKind, Handbook, Topic
from eulen.inference import campus
from eulen.inference.tokens import count_text
from tools import campus_eval
from tools.paths import REPOSITORY_ROOT

TODAY = date(2026, 12, 22)


@pytest.fixture(scope="module")
def bundled() -> tuple[catalogue.CatalogueUniversity, ...]:
    return catalogue.load(catalogue.BUNDLED).universities


@pytest.fixture(scope="module")
def known(bundled: tuple[catalogue.CatalogueUniversity, ...]) -> dict[str, tuple[str, ...]]:
    """Every bundled university by its abbreviation, with all it is called."""
    return {one.aliases[0]: (one.name_en, one.name_ar, *one.aliases) for one in bundled}


def _fact(topic: str, says: str, quote: str, applies_to: str = "all") -> dict[str, str]:
    return {
        "topic": topic,
        "says": says,
        "source": "rules",
        "quote": quote,
        "applies_to": applies_to,
    }


def _date(what: str, kind: str, starts: str, ends: str | None = None) -> dict[str, str | None]:
    return {
        "what": what,
        "kind": kind,
        "term": "First semester 2026/2027",
        "starts": starts,
        "ends": ends,
        "source": "calendar",
        "quote": what,
    }


BOOK = Handbook.model_validate(
    {
        "site": "https://northfield.example",
        "sources": [
            {
                "id": "rules",
                "title": "Regulations",
                "url": "https://northfield.example/rules",
                "opened_on": "2026-12-01",
                "issued": "2024",
            },
            {
                "id": "calendar",
                "title": "Calendar",
                "url": "https://northfield.example/calendar",
                "opened_on": "2026-12-01",
            },
        ],
        "facts": [
            _fact("attendance", "Missing over 15% bars you from the final.", "الغياب 15% يحرم"),
            _fact("marks", "A course is passed at 50.", "علامة النجاح 50", "bachelor"),
            _fact("marks", "A master's course is passed at 70.", "علامة النجاح 70", "graduate"),
            _fact("library", "Undergraduates borrow 4 books for 14 days.", "استعارة 4 كتب"),
        ],
        "dates": [
            _date("Last day to withdraw from a course", "withdrawal", "2027-01-14"),
            _date("Final exams", "exams", "2027-01-17", "2027-01-28"),
            _date("Midterm exams", "exams", "2026-11-29", "2026-12-10"),
            _date("New Year", "holiday", "2027-01-01"),
        ],
        "pages": [
            {
                "kind": "calendar",
                "title": "Academic calendar",
                "url": "https://northfield.example/calendar",
            }
        ],
    }
)


def _told(message: str, previous: str | None = None, *, today: date = TODAY) -> str | None:
    if not campus.may_ask(message, previous):
        return None
    ask = campus.asked(message, previous)
    return None if ask is None else campus.told(BOOK, "Northfield", ask, today)


@pytest.mark.parametrize(
    "message", ["How many classes can I miss before I'm barred?", "كم غياب مسموحلي قبل ما انحرم؟"]
)
def test_a_rule_reaches_the_model_with_its_page_and_never_its_quote(message: str) -> None:
    told = _told(message)
    assert told is not None
    assert "Missing over 15% bars you from the final." in told
    assert (
        "Regulations (https://northfield.example/rules, issued 2024, read 1 December 2026)" in told
    )
    assert "الغياب 15% يحرم" not in told
    assert "4 books" not in told
    assert told.startswith(campus.OPEN.format(university="Northfield"))
    assert told.endswith(campus.CLOSE.format(university="Northfield"))


@pytest.mark.parametrize(
    "message",
    [
        "Which Python library should I use for plotting?",
        "What is the average of 3, 5 and 10?",
        "Explain withdrawal symptoms of opioids",
        "شو أعراض انسحاب المخدرات؟",
        "اشرح قانون نيوتن الثاني",
        # Words that begin or end as an exam's do: comedies, social media, the final battle.
        "متى كتب شكسبير مسرحيات تراجيدية وكوميدية؟",
        "متى بدأت السوشال ميديا؟",
        "متى كانت المعركة النهائية؟",
        "هل في دراسات عن نتائج التعليم عن بعد؟",
        "hello",
    ],
)
def test_coursework_is_told_nothing(message: str) -> None:
    assert _told(message) is None


@pytest.mark.parametrize(
    "message",
    [
        "where is the gym",
        "I got a C, can I retake the course to raise my GPA?",
        "ما بعرف كم غياب مسموح",
        "مين بحل مشكلة التسجيل",
        "هل الرسوب بأثر على المعدل التراكمي؟",
        "كيف بطلب كشف علامات",
        "وين اقدم طلب التخرج",
        "متى بفتح طلب السكن",
    ],
)
def test_an_everyday_word_is_not_taken_for_coursework(message: str) -> None:
    """A grade of C is not the language, and an Arabic verb is not the exercise it looks like."""
    assert campus.asked(message) is not None


def test_a_pasted_document_is_not_a_question_about_the_university() -> None:
    document = "Students absent from more than 15% of credit hours are barred. " * 200
    assert (
        _told(f"Summarise this text.\n{'x ' * 300}{document}{'x ' * 300}\nin five points") is None
    )


def test_dates_say_how_far_off_they_are_and_only_those_that_bear_on_it() -> None:
    told = _told("When is the last day to withdraw from a course this semester?")
    assert told is not None
    assert "14 January 2027 (in 23 days)" in told
    assert "Final exams" not in told
    assert "New Year" not in told


@pytest.mark.parametrize(
    ("today", "expected"),
    [
        (date(2027, 1, 16), "17 January 2027 to 28 January 2027 (in 1 day)"),
        (date(2027, 1, 20), "(under way, 8 days left)"),
        (date(2027, 1, 28), "(under way, last day today)"),
        (date(2027, 3, 1), "(over, 32 days ago)"),
    ],
)
def test_a_date_is_told_against_today(today: date, expected: str) -> None:
    told = _told("When are the final exams?", today=today)
    assert told is not None
    assert expected in told


@pytest.mark.parametrize(
    ("message", "kind"),
    [
        ("when are the finals?", DateKind.EXAMS),
        ("متى الامتحان النهائي؟", DateKind.EXAMS),
        ("ضل أسبوع عالنهائي كيف أرتب وقتي", DateKind.EXAMS),
        ("when will the results be out?", DateKind.RESULTS),
        ("متى بتطلع النتائج؟", DateKind.RESULTS),
        ("when does this term end?", DateKind.TEACHING),
        ("متى بخلص هالفصل؟", DateKind.TEACHING),
    ],
)
def test_the_calendar_is_asked_about_in_either_language(message: str, kind: DateKind) -> None:
    ask = campus.asked(message)
    assert ask is not None
    assert kind in ask.dates


def test_a_masters_student_is_not_told_the_bachelors_rule() -> None:
    bachelor, masters = _told("what's the pass mark"), _told("what's the pass mark in the master's")
    assert bachelor is not None and masters is not None
    assert "at 50" in bachelor and "at 70" not in bachelor
    assert "at 70" in masters and "at 50" not in masters


def test_a_subject_nothing_held_answers_is_said_to_be_missing() -> None:
    told = _told("when is the next student housing registration deadline")
    assert told is None or "4 books" not in told
    ask = campus.asked("does my university have student housing for girls?")
    assert ask is not None
    assert Topic.HOUSING in ask.topics
    assert campus.chosen(BOOK, ask) == ()


def test_a_short_follow_up_continues_the_question_before_it() -> None:
    before = "when is the last day to withdraw from a course?"
    ask = campus.asked("and for the second semester?", before)
    assert ask is not None
    assert DateKind.WITHDRAWAL in ask.dates
    # "And for registration" asks for itself.
    ask = campus.asked("وللتسجيل متى آخر موعد؟", before)
    assert ask is not None
    assert ask.topics == {Topic.REGISTRATION}


@pytest.mark.parametrize(
    ("message", "names"),
    [
        ("what is the pass mark at JUST", True),
        ("JUST students absence limit", True),
        ("شو علامة النجاح ب JUST", True),
        ("I just want to pass", False),
        ("I JUST want to know how many absences are allowed", False),
        ("شو علامة النجاح بجامعة العلوم والتكنولوجيا الأردنية", True),
        ("just the JUSTICE module", False),
    ],
)
def test_a_university_is_named_by_name_or_abbreviation(message: str, names: bool) -> None:
    full = ("Jordan University of Science and Technology", "جامعة العلوم والتكنولوجيا الأردنية")
    assert campus.named_in(message, None, {1: (*full, "JUST")}) == [1] * names
    # As the catalogue stores an abbreviation.
    assert campus.named_in(message, None, {1: (*full, "just")}) == [1] * names


_REPORT = "The patient was seen twice a day and slept well. " * 15


@pytest.mark.parametrize(
    ("message", "named"),
    [
        ("can I transfer my credits from bau to mutah?", {"BAU", "MUTAH"}),
        ("when do philadelphia uni finals start", {"PHILADELPHIA"}),
        ("بقدر احول من BAU على JU", {"BAU", "JU"}),
        ("هل في سكن لطلاب HU", {"HU"}),
        ("can I resit an exam at AHU", {"AHU"}),
        ("How do I get an AHU transcript?", {"AHU"}),
        ("When is the final exam for Math 101 HU?", {"HU"}),
        ("معدلي 3.2 HU بقدر احول؟", {"HU"}),
        ("What is the average IU GPA?", {"IU"}),
        ("what BAU level test do I need", {"BAU"}),
        ("explain the absence rules at BAU", {"BAU"}),
        ("I broke a bone, can I postpone my final at HU?", {"HU"}),
        ("HU clinic vaccine appointment", {"HU"}),
        ("Dose BAU have dorms?", {"BAU"}),
        ("What are the fees at JU for air traffic management?", {"JU"}),
        ("BAU fees for climate change?", {"BAU"}),
        ("رسوم HU لتخصص الأشعة، صور CT", {"HU"}),
        (f"When is the final exam at HU? {_REPORT} A lesion in the liver. {_REPORT}", {"HU"}),
        ("Does JUST need TOEFL for the master's?", {"JUST"}),
        ("Is JUST a public university?", {"JUST"}),
        ("My first choice would be JUST, what are the fees?", {"JUST"}),
        ("JUST to BAU transfer, how many credits count?", {"JUST", "BAU"}),
        ("At JUST the pass mark is 50 or 60?", {"JUST"}),
        ("شو رسوم الJU للهندسة؟", {"JU"}),
        ("When are the ju jitsu classes at the gym?", set()),
        ("JUST tell me the pass mark", set()),
        ("I'm JUST worried about my absences", set()),
        ("I failed by JUST one mark, can I appeal my grade?", set()),
        ("Is it WISE to drop a course this semester?", set()),
        ("How many IU of vitamin D should an infant get daily? It is on my final exam", set()),
        ("كم IU فيتامين د بحتاج الطفل؟ عندي امتحان نهائي", set()),
        ("Explain insulin dosing in IU in the absence of a pump", set()),
        ("The clinic gave my son 400 IU of vitamin D, how often does he take it?", set()),
        ("How do I calculate the pressure drop across the AHU coil?", set()),
        ("How many air changes does this AHU give a clinic of 200 m3?", set()),
        ("What does a Philadelphia chromosome test look for, and when is it repeated?", set()),
        ("When did the battle of Mutah happen and how long did it last?", set()),
        ("What fees do hedge funds charge on AUM?", set()),
        ("What is the average HU of a kidney stone?", set()),
        ("What HU range is bone on CT? It comes in the midterm", set()),
        ("AHU exam tomorrow, explain chilled water coils", set()),
        ("BAU emissions scenario, explain it for my economics exam", set()),
        ("summarize the battle of Mutah for my midterm", set()),
        ("Quiz me on the Philadelphia chromosome for the final exam", set()),
        (
            "Explain this for my final exam: "
            + "Sunlight makes most of what a body needs. " * 20
            + "Adults take 2000 IU of vitamin D daily. "
            + "The passage goes on about the seasons. " * 20,
            set(),
        ),
    ],
)
def test_an_abbreviation_is_a_university_unless_the_message_uses_it_for_something_else(
    message: str, named: set[str], known: dict[str, tuple[str, ...]]
) -> None:
    """A unit, a machine, a battle and two English words share theirs with a bundled university."""
    assert set(campus.named_in(message, None, known)) == named


def test_a_university_is_named_by_every_name_the_catalogue_gives_it(
    known: dict[str, tuple[str, ...]],
) -> None:
    for one, names in known.items():
        for name in names:
            assert campus.named_in(f"What are the fees at {name}?", None, known) == [one]


@pytest.mark.parametrize(
    ("message", "named"),
    [
        ("بدي أحول من الجامعة الهاشمية للجامعة الأردنية", ["HU", "JU"]),
        ("رسوم جامعة الهاشمية", ["HU"]),
        ("بدي أحول عالجامعة الأردنية", ["JU"]),
        ("شو علامة النجاح بالتكنو؟", ["JUST"]),
        # A telephone, and the old university of Tunis.
        ("مودل ما بفتح معي على تكنو سبارك", []),
        ("من هو ابن عاشور شيخ جامعة الزيتونة؟", []),
        ("شروط القبول بجامعة الزرقاء وبجامعة جرش", ["JPU", "ZU"]),
        ("University of Jordan or Al-Zaytoonah University of Jordan?", ["JU", "ZUJ"]),
        ("fees at Jordan University of Science & Technology", ["JUST"]),
        ("Yarmouk University of Jordan fees", ["YU"]),
        ("In Jordan, university students pay by the hour", []),
        ("Is the University of Jordanstown public?", []),
        # Among what was pasted, not in what is asked.
        (f"Summarise this: {_REPORT} The University of Jordan approved it. {_REPORT}", []),
    ],
)
def test_a_full_name_is_read_whole_and_as_arabic_joins_it(
    message: str, named: list[str], known: dict[str, tuple[str, ...]]
) -> None:
    assert campus.named_in(message, None, known) == named


@pytest.mark.parametrize(
    ("previous", "message", "named"),
    [
        ("What are the tuition fees?", "and at BAU for climate science?", ["BAU"]),
        ("Is JU any good?", "and at BAU for climate science?", ["BAU"]),
        ("explain carbon scenarios", "and at BAU for climate science?", []),
        # The university the follow-up names, not the one before it.
        ("What are the fees at JU for radiology?", "and the fees at HU for CT and MRI?", ["HU"]),
        ("رسوم JU", "طيب رسوم HU لتخصص العظم؟", ["HU"]),
        ("What are the fees at JU?", "and for a master's?", ["JU"]),
        ("What are the fees at JU?", "and at my university?", []),
        ("HU fees for the CT and MRI programme", "How many absences are allowed there?", ["HU"]),
        ("When is my final exam?", "how many IU of vitamin D per day?", []),
        ("كم غياب مسموح؟", "كم IU فيتامين د باليوم؟", []),
        ("متى الفاينل؟", "ما معنى وحدة IU في الانسولين", []),
        # Too long to be the end of another question.
        ("What are the fees at JU?", f"Summarise this for me: {_REPORT}", []),
    ],
)
def test_a_short_follow_up_is_about_a_university_for_the_question_before_it(
    previous: str, message: str, named: list[str], known: dict[str, tuple[str, ...]]
) -> None:
    assert campus.named_in(message, previous, known) == named


def test_no_bundled_university_can_be_told_past_the_bound(
    bundled: tuple[catalogue.CatalogueUniversity, ...],
) -> None:
    """Every topic at once, of every university: the block stays small (§8.3.2)."""
    ask = campus.Asked(frozenset(Topic), frozenset(DateKind), graduate=False, text="")
    for one in bundled:
        assert one.handbook is not None
        told = campus.told(one.handbook, one.name_en or "", ask, TODAY)
        assert told is not None
        assert sum(len(fact.says) for fact in campus.chosen(one.handbook, ask)) <= 1_800
        assert count_text(told) <= 2_200, one.name_en


def test_attention_holds_at_its_measured_level() -> None:
    """The floor under the probe sets (`eval/campus/README.md`): no rule regresses quietly."""
    for name, read, wrong in (("probes-v1", 0.95, 0), ("heldout-v3", 0.90, 5)):
        found = campus_eval.measure(REPOSITORY_ROOT / f"eval/campus/{name}.jsonl")
        assert found["read_as_one"] >= read * found["about_the_university"]
        assert len(found["wrongly_read_as_one"]) <= wrong
        assert len(found["real_wrongly_read"]) <= 6
