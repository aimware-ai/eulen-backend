"""Notification emails in Eulen's one design: every category, every variant, both languages
(founder decision D22, `docs/design/components/AuthEmail.md`, §17.4, §22.1).

Each email is rendered from the facts its real sender records, and held to what the account
emails are held to: both parts present and saying the same words, the document and every layout
table in the reader's language and direction, nothing remote, the one link the configured client,
every value a person typed escaped and isolated, numbers, dates and prices in the reader's locale
and digits, and the streak's count agreeing with its noun at every rung.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from html.parser import HTMLParser
from typing import Final

import pytest
from babel import Locale

from eulen.accounts.email_layout import (
    APP_ICON,
    FALLBACK_LINE,
    FIRST_STRONG_ISOLATE,
    LEFT_TO_RIGHT_ISOLATE,
    POP_DIRECTIONAL_ISOLATE,
    PRODUCT_NAME,
    Email,
    Rendered,
    render,
)
from eulen.accounts.models import Language
from eulen.retention.streak import MILESTONES
from eulen.services import copy
from eulen.services.models import NotificationCategory

ORIGIN: Final = "https://eulen.test"
TASK: Final = "Watch the syllabus page for MATH 101"
INSTITUTION: Final = "Jordan University of Science and Technology"

VARIANTS: Final[dict[str, tuple[NotificationCategory, dict[str, object]]]] = {
    "streak": (NotificationCategory.STREAK_MILESTONE, {"days": 14}),
    "task-result": (
        NotificationCategory.AGENT_TASK_RESULT,
        {"task_id": "t", "task": TASK, "result_ref": "m", "degraded": False, "paused": False},
    ),
    "task-incomplete": (
        NotificationCategory.AGENT_TASK_RESULT,
        {"task_id": "t", "task": TASK, "result_ref": None, "degraded": True, "paused": False},
    ),
    "task-incomplete-paused": (
        NotificationCategory.AGENT_TASK_RESULT,
        {"task_id": "t", "task": TASK, "result_ref": None, "degraded": True, "paused": True},
    ),
    "task-paused": (
        NotificationCategory.AGENT_TASK_RESULT,
        {"task_id": "t", "task": TASK, "result_ref": None, "degraded": False, "paused": True},
    ),
    "research-failed": (
        NotificationCategory.AGENT_TASK_RESULT,
        {"task_id": "t", "task": TASK, "result_ref": None, "degraded": True},
    ),
    "council": (NotificationCategory.COUNCIL_READY, {"council_session_id": "c"}),
    "recap": (NotificationCategory.WEEKLY_RECAP, {"recap_id": "r", "week_start": "2026-11-23"}),
    "reminder": (NotificationCategory.STUDY_REMINDER, {"cards_due": 0}),
    "reminder-one-card": (NotificationCategory.STUDY_REMINDER, {"cards_due": 1}),
    "reminder-two-cards": (NotificationCategory.STUDY_REMINDER, {"cards_due": 2}),
    "reminder-cards": (NotificationCategory.STUDY_REMINDER, {"cards_due": 12}),
    "usage-low-messages": (
        NotificationCategory.USAGE_WINDOW,
        {"pool": "general", "window": "5h", "reset": False, "windows": ["5h"]},
    ),
    "usage-low-web-search": (
        NotificationCategory.USAGE_WINDOW,
        {"pool": "web_search", "window": "5h", "reset": False, "windows": ["5d"]},
    ),
    "usage-refilled-messages": (
        NotificationCategory.USAGE_WINDOW,
        {"pool": "general", "window": "5h", "reset": True, "windows": ["5h"]},
    ),
    "usage-refilled-web-search": (
        NotificationCategory.USAGE_WINDOW,
        {"pool": "web_search", "window": "5d", "reset": True, "windows": ["5h", "5d"]},
    ),
    "seat-ends-charge": (
        NotificationCategory.BILLING,
        {
            "seat_ends_on": "2026-12-10",
            "institution": INSTITUTION,
            "charge": True,
            "amount": "1234.50",
            "currency": "USD",
        },
    ),
    "seat-ends-pause": (
        NotificationCategory.BILLING,
        {"seat_ends_on": "2026-12-10", "institution": INSTITUTION, "charge": False},
    ),
}
"""Every email a notification can send: each category, and within it every variant its sender's
facts select, as the sender records them (`retention/jobs.py`, `agent/tasks.py`,
`agent/deep_research.py`, `agent/council.py`, `analytics/jobs.py`, `billing/seats.py`)."""

ISOLATES: Final = (LEFT_TO_RIGHT_ISOLATE, FIRST_STRONG_ISOLATE, POP_DIRECTIONAL_ISOLATE)


def _email(name: str, language: Language, origin: str | None = ORIGIN) -> Email:
    category, payload = VARIANTS[name]
    return copy.email(category, language, payload, client_origin=origin)


def _rendered(name: str, language: Language) -> Rendered:
    return render(_email(name, language), language)


class _Structure(HTMLParser):
    """Every start tag with its attributes, every block's text, and whether tags balance."""

    VOID = frozenset({"meta", "img", "br", "hr", "link"})
    BLOCKS = frozenset({"h1", "p", "a", "title", "div"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.open: list[str] = []
        self.balanced = True
        self.blocks: list[tuple[str, dict[str, str | None], list[str]]] = []
        self.inside: list[int] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        if tag in self.BLOCKS:
            self.inside.append(len(self.blocks))
            self.blocks.append((tag, dict(attrs), []))
        if tag not in self.VOID:
            self.open.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self.open or self.open.pop() != tag:
            self.balanced = False
        if tag in self.BLOCKS and self.inside:
            self.inside.pop()

    def handle_data(self, data: str) -> None:
        if self.inside:
            self.blocks[self.inside[-1]][2].append(data)


def _structure(markup: str) -> _Structure:
    parser = _Structure()
    parser.feed(markup)
    parser.close()
    return parser


def _plain(text: str) -> str:
    for isolate in ISOLATES:
        text = text.replace(isolate, "")
    return text


every_email = pytest.mark.parametrize("name", sorted(VARIANTS))
both_languages = pytest.mark.parametrize("language", list(Language))


# ------------------------------------------------------------------------------ coverage ---


def test_every_category_has_an_email_in_the_inventory() -> None:
    """A category added to the enum without an email here is a missing row in this table."""
    assert {category for category, _payload in VARIANTS.values()} == set(NotificationCategory)


# -------------------------------------------------------------------------- the two parts ---


@every_email
@pytest.mark.parametrize(
    ("language", "direction", "align", "opposite"),
    [(Language.EN, "ltr", "left", "right"), (Language.AR, "rtl", "right", "left")],
)
def test_the_document_and_every_layout_table_carry_the_language_and_direction(
    name: str, language: Language, direction: str, align: str, opposite: str
) -> None:
    markup = _rendered(name, language).html
    structure = _structure(markup)

    assert markup.startswith(f'<!DOCTYPE html><html lang="{language.value}" dir="{direction}">')
    tables = [attributes for tag, attributes in structure.tags if tag == "table"]
    assert len(tables) >= 3, "the page, the column and the button"
    for attributes in tables:
        assert attributes.get("role") == "presentation"
        assert attributes.get("lang") == language.value
        assert attributes.get("dir") == direction
    assert f"text-align:{align}" in markup
    assert f"text-align:{opposite}" not in markup
    assert structure.balanced


@every_email
@both_languages
def test_both_parts_say_the_same_words(name: str, language: Language) -> None:
    """The plain-text part is the HTML part's words, in the same order, for clients that show
    only text: heading, every paragraph, the action and its link, the footer."""
    email = _email(name, language)
    rendered = render(email, language)
    structure = _structure(rendered.html)
    assert email.action is not None

    shown = [
        "".join(text)
        for tag, attributes, text in structure.blocks
        if tag in {"h1", "p", "a"}
        and attributes.get("dir") != "ltr"
        and "".join(text) != FALLBACK_LINE.resolve(language)
    ]
    expected_html = [email.heading.as_html(), *(p.as_html() for p in email.paragraphs)]
    for fragment in expected_html:
        assert fragment in rendered.html

    lines = [_plain(line) for line in rendered.text.splitlines() if line]
    assert lines == [
        _plain(email.heading.as_text()),
        *(_plain(paragraph.as_text()) for paragraph in email.paragraphs),
        f"{email.action.label}:",
        email.action.link,
        _plain(email.footer.as_text()),
    ]
    assert [_plain(text) for text in shown] == [
        lines[0],
        *lines[1 : 1 + len(email.paragraphs)],
        email.action.label,
        lines[-1],
    ]
    assert "<" not in rendered.text, "no markup in the plain-text part"


@every_email
@both_languages
def test_the_subject_is_plain_and_is_the_documents_title(name: str, language: Language) -> None:
    rendered = _rendered(name, language)

    assert rendered.subject.strip() == rendered.subject and rendered.subject
    assert not any(isolate in rendered.subject for isolate in ISOLATES)
    assert "<" not in rendered.subject and "\n" not in rendered.subject
    title = _structure(rendered.html).blocks[0]
    assert title[0] == "title" and "".join(title[2]) == rendered.subject


@every_email
@both_languages
def test_the_heading_is_one_heading_and_the_preview_repeats_the_first_paragraph(
    name: str, language: Language
) -> None:
    email = _email(name, language)
    markup = render(email, language).html

    assert [tag for tag, _attributes in _structure(markup).tags].count("h1") == 1
    preview = re.search(r'<div style="display:none;[^"]*"[^>]*>(.*?)</div>', markup)
    assert preview is not None and preview.group(1) == email.paragraphs[0].as_html()


# ---------------------------------------------------------------------------- the action ---


@every_email
@both_languages
def test_the_one_link_is_the_configured_client_and_nothing_is_remote(
    name: str, language: Language
) -> None:
    rendered = _rendered(name, language)
    structure = _structure(rendered.html)
    # A billing email leads to the student's own plan page, where its billing settings are;
    # every other email leads to the client itself.
    link = f"{ORIGIN}/plan" if VARIANTS[name][0] is NotificationCategory.BILLING else f"{ORIGIN}/"

    anchors = [attributes["href"] for tag, attributes in structure.tags if tag == "a"]
    assert anchors == [link, link], "the button and the link written out"
    images = [attributes for tag, attributes in structure.tags if tag == "img"]
    assert [image["src"] for image in images] == [f"cid:{APP_ICON.content_id}"]
    assert images[0]["alt"] == PRODUCT_NAME
    assert re.findall(r"https?://[^\s\"<]+", rendered.html) == [link] * 3, (
        "the button's link, the written-out link's, and its text"
    )
    assert re.findall(r"https?://\S+", rendered.text) == [link]
    for forbidden in ("@import", "@font-face", "url(", "<link", "<script", "<iframe", "<form"):
        assert forbidden not in rendered.html


@every_email
@both_languages
def test_the_button_is_open_eulen_and_the_fallback_line_is_shown(
    name: str, language: Language
) -> None:
    markup = _rendered(name, language).html

    assert (
        copy.OPEN_EULEN.resolve(language).replace(
            PRODUCT_NAME, f'<bdi dir="ltr">{PRODUCT_NAME}</bdi>'
        )
        in markup
    )
    assert FALLBACK_LINE.resolve(language).replace("'", "&#x27;") in markup
    assert 'bgcolor="#1F1E1B"' in markup and 'height="48"' in markup


@every_email
@both_languages
def test_without_a_client_origin_there_is_no_link_at_all(name: str, language: Language) -> None:
    email = _email(name, language, origin=None)
    rendered = render(email, language)

    assert email.action is None
    assert "<a " not in rendered.html and "http" not in rendered.html
    assert "http" not in rendered.text
    assert FALLBACK_LINE.resolve(language) not in rendered.text
    assert "\n\n\n" not in rendered.text


# ------------------------------------------------------------------------------ the footer ---


@pytest.mark.parametrize("category", list(NotificationCategory))
@both_languages
def test_every_footer_says_why_it_arrived_and_where_to_turn_it_off(
    category: NotificationCategory, language: Language
) -> None:
    footer = copy.FOOTERS[category].resolve(language)

    assert PRODUCT_NAME in footer
    if language is Language.EN:
        assert footer.startswith("You're getting this email because")
        assert "notification settings" in footer
    else:
        assert footer.startswith("وصلتك هذه الرسالة لأن")
        assert "إعدادات الإشعارات" in footer
    others = [copy.FOOTERS[c].resolve(language) for c in NotificationCategory if c != category]
    assert footer not in others, "each category names itself"


# ---------------------------------------------------------------------- the design itself ---


@every_email
@both_languages
def test_no_letter_spacing_synthetic_italics_or_case_transforms(
    name: str, language: Language
) -> None:
    markup = _rendered(name, language).html.lower()

    for forbidden in ("letter-spacing", "font-style:italic", "text-transform", "<i>", "<em>"):
        assert forbidden not in markup


@pytest.mark.parametrize(
    ("language", "fonts", "heading", "body"),
    [
        (Language.EN, "font-family:'Inter',-apple-system,", (24, 32), (16, 26)),
        (Language.AR, "font-family:'Rubik','Segoe UI',Tahoma,", (26, 40), (17, 30)),
    ],
)
def test_the_sizes_fonts_and_colors_are_the_account_emails_own(
    language: Language, fonts: str, heading: tuple[int, int], body: tuple[int, int]
) -> None:
    """One design: the same sizes per language, the same tokens, light inline and dark in the
    `prefers-color-scheme` block, and no Royal Blue outside the icon."""
    markup = _rendered("seat-ends-charge", language).html

    assert fonts in markup
    assert f"font-size:{heading[0]}px;line-height:{heading[1]}px;font-weight:600" in markup
    assert f"font-size:{body[0]}px;line-height:{body[1]}px;color:#1F1E1B" in markup
    assert '<meta name="color-scheme" content="light dark">' in markup
    assert "@media (prefers-color-scheme: dark)" in markup
    for value in ("#FAF9F7", "#1F1E1B", "#5D5A56", "#DEDCD8", "#171613", "#BAB7B2", "#302F2C"):
        assert value in markup
    assert "#0035d0" not in markup.lower()
    assert "max-width:560px" in markup and "padding:32px 24px" in markup


@every_email
@both_languages
def test_the_product_name_is_always_isolated(name: str, language: Language) -> None:
    markup = _rendered(name, language).html
    visible = re.sub(r"<title>.*?</title>", "", markup).replace(f'alt="{PRODUCT_NAME}"', "")

    assert visible.count(PRODUCT_NAME) == visible.count(f'<bdi dir="ltr">{PRODUCT_NAME}</bdi>')


# ------------------------------------------------------------ values a person typed ---

HOSTILE: Final = 'x"><script>alert(1)</script><img src="https://tracker.test/p.gif">&amp;'


@both_languages
def test_a_tasks_name_cannot_add_markup_and_keeps_its_own_direction(language: Language) -> None:
    payload = {"task": HOSTILE, "result_ref": "m", "degraded": False, "paused": False}
    rendered = render(
        copy.email(NotificationCategory.AGENT_TASK_RESULT, language, payload, client_origin=ORIGIN),
        language,
    )

    assert "<script>" not in rendered.html and 'tracker.test/p.gif">' not in rendered.html
    assert [
        attributes["src"] for tag, attributes in _structure(rendered.html).tags if tag == "img"
    ] == [f"cid:{APP_ICON.content_id}"]
    assert '<bdi dir="auto">x&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt;' in rendered.html
    assert "&amp;amp;" in rendered.html, "an ampersand a person typed is shown, not interpreted"
    assert f"{FIRST_STRONG_ISOLATE}{HOSTILE}{POP_DIRECTIONAL_ISOLATE}" in rendered.text


@both_languages
def test_an_institutions_name_cannot_add_markup_and_keeps_its_own_direction(
    language: Language,
) -> None:
    payload = {"seat_ends_on": "2026-12-10", "institution": HOSTILE, "charge": False}
    rendered = render(
        copy.email(NotificationCategory.BILLING, language, payload, client_origin=ORIGIN),
        language,
    )

    assert "<script>" not in rendered.html
    assert '<bdi dir="auto">x&quot;&gt;&lt;script&gt;' in rendered.html
    assert f"{FIRST_STRONG_ISOLATE}{HOSTILE}{POP_DIRECTIONAL_ISOLATE}" in rendered.text
    assert HOSTILE in rendered.subject, "a subject is a header, shown as the text it is"
    assert "&lt;script&gt;" in rendered.html.split("</title>")[0], "and escaped as the title"


def test_an_arabic_name_inside_english_and_an_english_name_inside_arabic_are_isolated() -> None:
    arabic_task = "راقب صفحة المقرر ١٠١"
    english = render(
        copy.email(
            NotificationCategory.AGENT_TASK_RESULT,
            Language.EN,
            {"task": arabic_task, "result_ref": "m"},
            client_origin=ORIGIN,
        ),
        Language.EN,
    )
    arabic = _rendered("task-result", Language.AR)

    assert f'“<bdi dir="auto">{arabic_task}</bdi>”' in english.html
    assert f'“<bdi dir="auto">{TASK}</bdi>”' in arabic.html
    assert "101" in arabic.html, "a person's own digits are kept as typed"


# -------------------------------------------------------------- numbers, dates, prices ---


@pytest.mark.parametrize("name", ["streak", "recap", "seat-ends-charge", "seat-ends-pause"])
def test_arabic_writes_every_number_it_formats_in_arabic_indic_digits(name: str) -> None:
    rendered = _rendered(name, Language.AR)
    words = rendered.text.replace(f"{ORIGIN}/", "")

    assert not re.search(r"[0-9]", words), "no Western digit outside the link"
    assert not re.search(r"[0-9]", rendered.subject)
    assert re.search(r"[٠-٩]", words)


@pytest.mark.parametrize(
    ("name", "english", "arabic"),
    [
        ("recap", "23 November 2026", "٢٣ نوفمبر ٢٠٢٦"),
        ("seat-ends-pause", "10 December 2026", "١٠ ديسمبر ٢٠٢٦"),
    ],
)
def test_dates_are_written_for_the_readers_locale(name: str, english: str, arabic: str) -> None:
    assert english in _rendered(name, Language.EN).text
    assert arabic in _rendered(name, Language.AR).text


def test_a_price_is_written_for_the_readers_locale() -> None:
    english = _plain(_rendered("seat-ends-charge", Language.EN).text)
    arabic = _plain(_rendered("seat-ends-charge", Language.AR).text)

    assert "$1,234.50 a month" in english
    assert "١٬٢٣٤٫٥٠" in arabic and "US$" in arabic


def test_the_arabic_price_keeps_its_dollar_sign_with_its_letters_and_its_number_first() -> None:
    """CLDR's Arabic form ends in the Latin `US$`. Followed by an Arabic word inside an Arabic
    sentence, the `$` sits between a Latin letter and an Arabic one, takes the paragraph's
    direction, and is drawn before the letters — `$US` (seen in a browser). A left-to-right mark
    after it keeps it with its letters, and the number stays in the sentence's own flow, read
    first, as CLDR orders it."""
    for part in (
        _rendered("seat-ends-charge", Language.AR).html,
        _rendered("seat-ends-charge", Language.AR).text,
    ):
        assert "\u200f١٬٢٣٤٫٥٠\xa0US$\u200e شهريًا" in part
    assert "\u200e" not in _rendered("seat-ends-charge", Language.EN).text


# ------------------------------------------------------------- the streak's count (§17.2) ---

ARABIC_NOUN: Final[dict[str, str]] = {"few": "أيام", "many": "يومًا", "other": "يوم"}
"""The counted-noun form each Arabic category selects, per MSA agreement: 3–10 take the
plural, 11–99 the singular accusative, and 100 with its multiples the singular genitive —
after مئتان the noun is that same singular genitive; only the numeral is a dual."""

_ARABIC_INDIC: Final = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")


def _streak(language: Language, days: int) -> Email:
    return copy.email(
        NotificationCategory.STREAK_MILESTONE, language, {"days": days}, client_origin=ORIGIN
    )


@pytest.mark.parametrize("days", MILESTONES)
def test_every_rung_agrees_in_arabic_with_the_category_babel_files_it_under(days: int) -> None:
    """The grammar is the category's, asked of `babel` at run time, so a CLDR rule change fails
    here rather than rendering a form whose category moved under it."""
    noun = ARABIC_NOUN[Locale("ar").plural_form(days)]
    digits = str(days).translate(_ARABIC_INDIC)
    email = _streak(Language.AR, days)

    assert email.subject == f"{digits} {noun} على التوالي"
    assert email.heading.as_text() == email.subject
    assert email.paragraphs[0].as_text() == f"درست معي كل يوم طوال آخر {digits} {noun}."


@pytest.mark.parametrize("days", MILESTONES)
def test_every_rung_in_english(days: int) -> None:
    email = _streak(Language.EN, days)

    assert email.subject == f"{days} days in a row"
    assert email.paragraphs[0].as_text() == (
        f"You've studied with me every day for the last {days} days."
    )


def test_the_ladder_reaches_exactly_the_categories_the_streak_copy_authors() -> None:
    reached = {Locale("ar").plural_form(days) for days in MILESTONES}

    assert reached == set(copy.STREAK_HEADING.ar) == set(copy.STREAK_MILESTONE.ar)


@pytest.mark.parametrize("days", [1, 2])
def test_a_count_outside_the_ladder_raises_rather_than_borrowing_a_form(days: int) -> None:
    """CLDR's `one` and `two` are deliberately unauthored — the ladder starts at three — and the
    failure is loud rather than a neighbouring category's noun."""
    with pytest.raises(KeyError):
        _streak(Language.AR, days)


@both_languages
def test_the_streak_states_the_count_and_nothing_about_losing_it(language: Language) -> None:
    text = render(_streak(language, 7), language).text.lower()

    for forbidden in ("don't lose", "keep it", "streak alive", "!", "لا تفقد", "حافظ"):
        assert forbidden not in text


# ----------------------------------------------------------------- what each one says ---


@pytest.mark.parametrize(
    ("name", "subject", "sentence"),
    [
        ("task-result", copy.AGENT_TASK_RESULT_SUBJECT, copy.AGENT_TASK_RESULT),
        ("task-incomplete", copy.AGENT_TASK_INCOMPLETE_SUBJECT, copy.AGENT_TASK_INCOMPLETE),
        ("research-failed", copy.AGENT_TASK_INCOMPLETE_SUBJECT, copy.AGENT_TASK_INCOMPLETE),
        ("task-paused", copy.AGENT_TASK_PAUSED_SUBJECT, copy.AGENT_TASK_PAUSED),
    ],
)
@both_languages
def test_a_task_says_which_of_its_outcomes_happened(
    name: str, subject: object, sentence: object, language: Language
) -> None:
    """§14.3: a run that could not finish is never told as one that found nothing, and is never
    blamed on the target the payload does not name as the cause."""
    email = _email(name, language)

    assert email.subject == subject.resolve(language)  # type: ignore[attr-defined]
    authored = sentence.resolve(language)  # type: ignore[attr-defined]
    assert email.paragraphs[0].authored == authored
    assert "couldn't reach" not in authored and "nothing new" not in authored


@both_languages
def test_a_task_paused_by_its_run_says_so_after_what_happened(language: Language) -> None:
    email = _email("task-incomplete-paused", language)

    assert [paragraph.authored for paragraph in email.paragraphs] == [
        copy.AGENT_TASK_INCOMPLETE.resolve(language),
        copy.AGENT_TASK_NOW_PAUSED.resolve(language),
    ]
    assert len(_email("task-paused", language).paragraphs) == 1, "the pause is said once"


@pytest.mark.parametrize(
    "name",
    [
        "usage-low-messages",
        "usage-low-web-search",
        "usage-refilled-messages",
        "usage-refilled-web-search",
    ],
)
@both_languages
def test_usage_emails_name_the_pool_and_no_plan_price_or_time(
    name: str, language: Language
) -> None:
    """§18.8 and §18.7: a disclosure ahead of the block, never an upsell, and no promise of a
    moment the sweep cannot keep."""
    text = render(_email(name, language), language).text
    pool_word = {
        (Language.EN, "messages"): "messages",
        (Language.EN, "web-search"): "web searches",
        (Language.AR, "messages"): "رسائل",
        (Language.AR, "web-search"): "البحث في الويب",
    }[(language, "messages" if name.endswith("messages") else "web-search")]

    assert pool_word in text
    # «رصيد» is the allowance itself in Arabic, as the app calls it; bought credits are
    # «أرصدة إضافية», and those are what a disclosure must never offer.
    for forbidden in ("Idle", "Plus", "Pro", "Max", "$", "credit", "أرصدة", "exactly", "تحديدًا"):
        assert forbidden not in text
    assert not re.search(r"[0-9٠-٩]", text.replace(f"{ORIGIN}/", ""))


@both_languages
def test_the_two_seat_notices_say_different_things_and_only_the_charge_names_a_price(
    language: Language,
) -> None:
    charge = _rendered("seat-ends-charge", language).text
    pause = _rendered("seat-ends-pause", language).text

    assert charge != pause
    assert ("$" in charge) if language is Language.EN else ("US$" in charge)
    assert "$" not in pause


@pytest.mark.parametrize(
    "payload",
    [
        {"pool": "everything", "reset": False},
        {"reset": False},
    ],
)
def test_a_usage_payload_without_a_known_pool_is_a_loud_failure(
    payload: Mapping[str, object],
) -> None:
    with pytest.raises((KeyError, ValueError)):
        copy.email(NotificationCategory.USAGE_WINDOW, Language.EN, payload, client_origin=ORIGIN)


def test_a_line_break_a_person_typed_cannot_reach_the_subject_header() -> None:
    payload = {
        "seat_ends_on": "2026-12-10",
        "institution": "Some\r\nBcc: x@y.z College",
        "charge": False,
    }

    subject = copy.email(
        NotificationCategory.BILLING, Language.EN, payload, client_origin=ORIGIN
    ).subject

    assert subject == "Your seat through Some Bcc: x@y.z College ends on 10 December 2026"


# --------------------------------------------------------- the unsubscribe link (§32.117) ---

UNSUBSCRIBE_LINK: Final = "https://api.eulen.test/v1/notifications/unsubscribe?token=a.b.c&x=<y>"


@every_email
@both_languages
def test_the_footer_carries_a_direct_link_to_turn_these_emails_off(
    name: str, language: Language
) -> None:
    """Beneath the footer's settings pointer, in its quieter style: one link to the page that
    turns this category's email off, escaped like every other value, in both parts."""
    category, payload = VARIANTS[name]
    email = copy.email(
        category, language, payload, client_origin=ORIGIN, unsubscribe_link=UNSUBSCRIBE_LINK
    )
    rendered = render(email, language)

    escaped = UNSUBSCRIBE_LINK.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    label = copy.TURN_OFF_THESE_EMAILS.resolve(language)
    assert f'<a href="{escaped}" style="color:#5D5A56;text-decoration:underline;">{label}</a>' in (
        rendered.html
    )
    assert rendered.html.index(escaped) > rendered.html.index("eulen-rule"), "beneath the rule"
    lines = rendered.text.splitlines()
    assert lines.index(UNSUBSCRIBE_LINK) == lines.index(f"{label}:") + 1
    assert lines.index(f"{label}:") > lines.index(email.footer.as_text())


@pytest.mark.parametrize("category", list(NotificationCategory))
@both_languages
def test_every_footer_names_its_category_as_the_settings_screen_does(
    category: NotificationCategory, language: Language
) -> None:
    """`AuthEmail.md` §7.2: the footer's name for the category is `CATEGORY_NAMES`', which the
    settings screen uses too, so the footer points at a switch the student can find."""
    assert copy.CATEGORY_NAMES[category].resolve(language) in copy.FOOTERS[category].resolve(
        language
    )
    assert set(copy.CATEGORY_NAMES) == set(NotificationCategory)


def test_an_email_with_no_unsubscribe_link_has_no_footer_link() -> None:
    rendered = _rendered("council", Language.EN)

    assert copy.TURN_OFF_THESE_EMAILS.en not in rendered.html + rendered.text


@both_languages
def test_the_button_keeps_an_edge_where_a_client_repaints_its_background(
    language: Language,
) -> None:
    """Forced colors (Windows high contrast) drop the button's background; a border in the
    text color stays, so the button is still a button. Invisible otherwise: it is the
    background's own color, in light and in dark."""
    markup = _rendered("council", language).html

    assert "text-decoration:none;border-radius:12px;border:1px solid #1F1E1B;" in markup
    assert ".eulen-button a{color:#171613 !important;border-color:#FAF9F7 !important;}" in markup
