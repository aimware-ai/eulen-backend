"""The seven-day notice before a seat ends, and the consent it can name, in both languages
(§17.4, §19.6, §22.1, §32.101, `EULEN_VOICE.md`).

The words were approved by the founder on 2026-10-22, so they are asserted **exactly**, as
approved, rather than for containing a phrase: a reworded consent is a consent nobody
approved, and a reworded notice is a disclosure ahead of a charge that says something the
founder did not sign off. Arabic is compared after NFC normalisation, which fixes the order
of a letter's combining marks without changing a single visible character — the approval
was of the text as read, and two orderings of the same shadda and fatha are that same text.

What `body` renders is asserted beside the constants, because the email is the one place
the server itself turns the notice's facts into a sentence: the institution, the date in
the student's own language, and the price.
"""

from __future__ import annotations

import unicodedata

import pytest

from eulen.accounts.copy import SEAT_FALLBACK_CONSENT, SEAT_FALLBACK_CONSENT_VERSION
from eulen.accounts.models import Language
from eulen.services.copy import (
    BILLING_UPDATE,
    SEAT_ENDING_CHARGE,
    SEAT_ENDING_PAUSE,
    body,
)
from eulen.services.models import NotificationCategory

APPROVED_CONSENT_EN = (
    "If your institution doesn't renew your seat, I'll charge your saved card {price} a month "
    "from the day it ends, so you keep your plan. You can turn this off any time in billing "
    "settings."
)
APPROVED_CONSENT_AR = (
    "إذا لم يُجدَّد اشتراكك عبر مؤسستك، سأخصم {price} شهريًا من بطاقتك المحفوظة ابتداءً من "
    "يوم انتهائه، لتبقى خطتك كما هي. يمكنك إيقاف ذلك في أي وقت من إعدادات الفوترة."
)
APPROVED_CHARGE_EN = (
    "Your seat through {institution} ends on {date}. If it isn't renewed, I'll charge your "
    "saved card {price} a month from then, so you keep your plan."
)
APPROVED_CHARGE_AR = (
    "ينتهي اشتراكك عبر {institution} في {date}. إن لم يُجدَّد، سأخصم {price} شهريًا من "
    "بطاقتك المحفوظة ابتداءً من ذلك اليوم، لتبقى خطتك كما هي."
)
APPROVED_PAUSE_EN = (
    "Your seat through {institution} ends on {date}. If it isn't renewed, your plan pauses "
    "then. Nothing is lost, and you can keep it going from billing settings."
)
APPROVED_PAUSE_AR = (
    "ينتهي اشتراكك عبر {institution} في {date}. إن لم يُجدَّد، تتوقف خطتك مؤقتًا في ذلك "
    "اليوم ويبقى كل ما لديك محفوظًا، ويمكنك مواصلتها من إعدادات الفوترة."
)


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


# ------------------------------------------------------------- approved wording ---


def test_the_consent_is_the_wording_the_founder_approved() -> None:
    """§19.6's consent, in the words approved on 2026-10-22 and under the version a consent
    row stores — a new wording is a new version, never an edit to this one. 2026-11-21 is
    the same template with its Arabic price written in Arabic-Indic digits (founder decision,
    2026-11-21), so what an Arabic reader agrees to reads differently and is versioned anew."""
    assert SEAT_FALLBACK_CONSENT_VERSION == "2026-11-21"
    assert SEAT_FALLBACK_CONSENT.en == APPROVED_CONSENT_EN
    assert _nfc(SEAT_FALLBACK_CONSENT.ar) == _nfc(APPROVED_CONSENT_AR)


def test_both_notice_variants_are_the_wording_the_founder_approved() -> None:
    assert SEAT_ENDING_CHARGE.en == APPROVED_CHARGE_EN
    assert _nfc(SEAT_ENDING_CHARGE.ar) == _nfc(APPROVED_CHARGE_AR)
    assert SEAT_ENDING_PAUSE.en == APPROVED_PAUSE_EN
    assert _nfc(SEAT_ENDING_PAUSE.ar) == _nfc(APPROVED_PAUSE_AR)


# ------------------------------------------------------------------ what renders ---

NOTICE = {
    "seat_ends_on": "2027-09-01",
    "institution": "University of Jordan",
}


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        (
            Language.EN,
            "Your seat through University of Jordan ends on 1 September 2027. If it isn't "
            "renewed, I'll charge your saved card $10.00 a month from then, so you keep your "
            "plan.",
        ),
        (
            Language.AR,
            "ينتهي اشتراكك عبر University of Jordan في ١ سبتمبر ٢٠٢٧. إن لم يُجدَّد، سأخصم "
            "‏١٠٫٠٠\xa0US$ شهريًا من بطاقتك المحفوظة ابتداءً من ذلك اليوم، لتبقى خطتك كما "
            "هي.",
        ),
    ],
)
def test_the_charge_notice_names_the_institution_the_date_and_the_price(
    language: Language, expected: str
) -> None:
    """The variant for a holder whose consented card will carry the plan on: the date in the
    student's own language — Arabic month names and Arabic-Indic digits, as Eulen's Arabic
    interface writes them (founder decision, 2026-11-21) — and the price the sweep read from
    Stripe, in CLDR's Arabic currency form."""
    rendered = body(
        NotificationCategory.BILLING,
        language,
        **NOTICE,
        charge=True,
        amount="10.00",
        currency="USD",
    )

    assert _nfc(rendered) == _nfc(expected)


def test_a_notice_recorded_before_the_amount_was_stored_still_names_its_price() -> None:
    """Rows written before the payload carried `amount` and `currency` hold the price as the
    text `$10.00`; one of them rendered again names that price as it was recorded."""
    rendered = body(
        NotificationCategory.BILLING, Language.AR, **NOTICE, charge=True, price="$10.00"
    )

    assert "$10.00" in rendered
    assert "١ سبتمبر ٢٠٢٧" in rendered


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        (
            Language.EN,
            "Your seat through University of Jordan ends on 1 September 2027. If it isn't "
            "renewed, your plan pauses then. Nothing is lost, and you can keep it going from "
            "billing settings.",
        ),
        (
            Language.AR,
            "ينتهي اشتراكك عبر University of Jordan في ١ سبتمبر ٢٠٢٧. إن لم يُجدَّد، تتوقف "
            "خطتك مؤقتًا في ذلك اليوم ويبقى كل ما لديك محفوظًا، ويمكنك مواصلتها من إعدادات "
            "الفوترة.",
        ),
    ],
)
def test_the_pause_notice_names_no_price(language: Language, expected: str) -> None:
    """Every other holder is told of §19.5's pause, ahead of it, with the real alternative and
    no amount — nothing will be charged, so no figure appears."""
    rendered = body(NotificationCategory.BILLING, language, **NOTICE, charge=False)

    assert _nfc(rendered) == _nfc(expected)
    assert "$" not in rendered


@pytest.mark.parametrize("language", [Language.EN, Language.AR])
def test_a_billing_notification_without_a_seat_end_is_the_generic_update(
    language: Language,
) -> None:
    """The category's other use stays what it was: a notification that carries no seat's end
    says only that something changed, and nothing about an amount."""
    assert body(NotificationCategory.BILLING, language) == BILLING_UPDATE.resolve(language)
