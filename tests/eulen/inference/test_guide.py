"""Which messages are told how Eulen is used, and what each is told (§8.3.3).

`tests/eulen/chat/test_turn_guide.py` holds that a turn delivers it.
"""

from __future__ import annotations

import json

import pytest

from eulen.accounts.models import Language
from eulen.inference import guide
from tools.paths import REPOSITORY_ROOT


@pytest.mark.parametrize(
    ("message", "place"),
    [
        ("how do i delete my account?", "Settings > Account > Delete account"),
        ("How can I cancel my subscription", "Plan and usage"),
        ("i want a refund", "that period is not refunded"),
        ("how many messages do I have left?", "You cannot see their figures"),
        ("how do I change my password", "Settings > Account > Email and password"),
        ("sign me out, I mean log out of all other devices", "signing out other devices"),
        ("change the app language to arabic", "Settings > Look and sound > Language"),
        ("Is there a dark mode?", "Settings > Look and sound > Display"),
        ("turn off the sounds", "Settings > Look and sound > Sounds and motion"),
        ("can you stop sending me emails", "Settings > Notifications"),
        ("Can you remind me to study every evening?", "daily study reminder"),
        ("What do you remember about me?", "Settings > Eulen > Memory"),
        ("how do I change my profile picture in eulen", "Settings > Profile"),
        ("can I get my old conversations back", "Archived conversations"),
        ("can i export my data", "There is no button that downloads a whole account"),
        ("can i export my data", guide.PRIVACY),
        ("how do I delete all my personal data in eulen", guide.PRIVACY),
        ("how do I contact support", guide.SUPPORT),
        ("what can you do?", "Flashcards"),
        ("كيف أحذف حسابي؟", "الإعدادات > الحساب > حذف الحساب"),
        ("كيف ألغي اشتراكي", "الخطة والاستخدام"),
        ("كم باقي رسائل", "الخطة والاستخدام"),
        ("كيف أغيّر كلمة السر", "الإعدادات > الحساب > البريد الإلكتروني وكلمة المرور"),
        ("كيف أغير لغة التطبيق", "الإعدادات > الشكل والصوت > اللغة"),
        ("وين الوضع الداكن", "الإعدادات > الشكل والصوت > العرض"),
        ("كيف أوقف الإشعارات", "الإعدادات > الإشعارات"),
        ("شو بتعرف عني؟", "الإعدادات > Eulen > الذاكرة"),
        ("كيف أحذف محادثة", "المحادثات المؤرشفة"),
        ("كيف أحذف كل بياناتي", guide.PRIVACY),
        ("كيف أتواصل مع الدعم", guide.SUPPORT),
        ("شو بتقدر تعمل", "البطاقات"),
    ],
)
def test_a_question_about_using_eulen_is_told_the_place(message: str, place: str) -> None:
    language = Language.AR if any("؀" <= letter <= "ۿ" for letter in message) else Language.EN
    told = guide.told(message, language)
    assert told is not None
    assert place in told
    assert guide.USE in told


@pytest.mark.parametrize(
    ("message", "plan", "emails"),
    [
        ("How do I unsubscribe?", True, False),
        ("unsubscribe from Eulen Plus", True, False),
        ("كيف ألغي الاشتراك من Plus", True, False),
        ("How do I unsubscribe from these emails", False, True),
        ("please unsubscribe me from the study reminders", False, True),
        ("How do I unsubscribe from the mailing list?", False, True),
        ("كيف ألغي الاشتراك من هاي الإيميلات", False, True),
        ("الغي الاشتراك من رسائلكم", False, True),
        ("هل في طريقة لإلغاء الاشتراك من النشرة البريدية؟", False, True),
        ("I keep getting emails. How do I unsubscribe?", True, True),
        ("How do I unsubscribe from Pro? I never got the confirmation emails.", True, True),
        ("How do I unsubscribe from the plan, my reminders stopped", True, True),
        ("I want to unsubscribe. My email is sara@example.com", True, True),
        ("بدي إلغاء اشتراكي بالنشرة البريدية", True, True),
        ("الغي الاشتراك. رسائلي خلصت", True, True),
    ],
)
def test_unsubscribing_from_emails_is_told_apart_from_ending_a_plan(
    message: str, plan: bool, emails: bool
) -> None:
    """The plan's line is left out only where the emails are named as what to unsubscribe from."""
    told = guide.told(message, Language.EN)
    assert told is not None
    assert ("Plan and usage" in told) is plan
    assert ("Settings > Notifications" in told) is emails


@pytest.mark.parametrize(
    "message",
    [
        "Explain how memory works in the brain",
        "What is the language of the Hittites?",
        "How do I delete a node from a linked list?",
        "Write an email to my professor about a late essay",
        "What does a bank account statement show?",
        "How does the government raise the price of bread?",
        "نسيت كلمة السر تبعت البوابة، كيف بسترجعها؟",
        "اشرح لي الذاكرة قصيرة المدى",
        "كيف أحذف عنصر من القائمة المترابطة؟",
        "كيف تعمل حسابات التوفير؟",
    ],
)
def test_a_question_about_a_subject_is_told_nothing(message: str) -> None:
    assert guide.told(message, Language.EN) is None


def test_no_question_kept_for_measuring_other_things_is_taken_for_one_about_eulen() -> None:
    """A thousand messages written for other measurements, none of them about using Eulen."""
    files = [
        *sorted((REPOSITORY_ROOT / "eval/campus").glob("*.jsonl")),
        REPOSITORY_ROOT / "eval/gold/v2/pairs.jsonl",
    ]
    messages = [
        row.get("text") or row.get("question") or row.get("query")
        for path in files
        for row in map(json.loads, path.read_text(encoding="utf-8").splitlines())
    ]
    read = [message for message in messages if message]
    assert len(read) > 800
    assert [message for message in read if guide.told(message, Language.EN)] == []


def test_eulen_named_with_nothing_held_says_not_to_invent() -> None:
    told = guide.told("Is there a Eulen app for iPhone?", Language.EN)
    assert told is not None
    assert guide.NOTHING_HELD in told
    assert guide.USE not in told


def test_a_page_of_work_is_never_a_question_about_eulen() -> None:
    essay = "The novel asks what it means to delete my account of the past. " * 10
    assert guide.told(essay, Language.EN) is None


def test_a_message_that_asks_everything_is_told_the_first_few() -> None:
    told = guide.told(
        "delete my account, cancel my plan, change my password, dark mode, turn off notifications",
        Language.EN,
    )
    assert told is not None
    assert told.count("\n- ") == guide.MAX_LINES
    assert "Settings > Account > Delete account" in told


def test_every_line_names_places_that_exist_in_both_languages() -> None:
    for language in Language:
        places = guide._PLACES[language]
        assert set(places) == set(guide._PLACES[Language.EN])
        for line in guide._GUIDE:
            assert "{" not in line.says.format(**places)
