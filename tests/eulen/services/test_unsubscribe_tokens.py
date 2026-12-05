"""§32.117's unsubscribe tokens: single-purpose, signed, bounded in time, rotatable.

A token grants exactly one thing — switching one email category off for one account — so these
tests hold that nothing else verifies: an altered account, category, day or signature, a token
from another key, one from the future or older than its lifetime, and anything malformed.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest

from eulen.services.models import NotificationCategory
from eulen.services.notifications import (
    UNSUBSCRIBE_PATH,
    UNSUBSCRIBE_TOKEN_LIFETIME,
    UnsubscribeLinks,
    UnsubscribeTokens,
    Unsubscription,
)

KEY = bytes(range(32))
OTHER_KEY = bytes(range(32, 64))
TODAY = date(2026, 12, 3)
STUDENT = uuid.UUID("8e3f6b0c-2d1a-4c5e-9f70-1b2c3d4e5f60")


def _issue(category: NotificationCategory = NotificationCategory.WEEKLY_RECAP) -> str:
    return UnsubscribeTokens([KEY]).issue(STUDENT, category, today=TODAY)


@pytest.mark.parametrize("category", list(NotificationCategory))
def test_a_token_verifies_to_its_account_and_its_category(category: NotificationCategory) -> None:
    assert UnsubscribeTokens([KEY]).verify(_issue(category), today=TODAY) == Unsubscription(
        user_id=STUDENT, category=category
    )


def test_a_token_carries_no_address_and_no_key() -> None:
    token = _issue()

    assert "@" not in token and KEY.hex() not in token
    assert token.startswith(f"{STUDENT.hex}.weekly_recap.{TODAY.toordinal()}.")


@pytest.mark.parametrize(
    "alter",
    [
        lambda parts: [uuid.uuid4().hex, *parts[1:]],
        lambda parts: [parts[0], "billing", *parts[2:]],
        lambda parts: [parts[0], parts[1], str(int(parts[2]) - 1), parts[3]],
        lambda parts: [*parts[:3], parts[3][:-1] + ("A" if parts[3][-1] != "A" else "B")],
    ],
    ids=["account", "category", "day", "signature"],
)
def test_an_altered_token_verifies_to_nothing(alter: object) -> None:
    altered = ".".join(alter(_issue().split(".")))  # type: ignore[operator]

    assert UnsubscribeTokens([KEY]).verify(altered, today=TODAY) is None


@pytest.mark.parametrize(
    "token",
    ["", "x", "a.b.c", "a.b.c.d.e", f"{STUDENT.hex}.weekly_recap.notaday.sig", "....", "😀.a.b.c"],
)
def test_a_malformed_token_verifies_to_nothing_and_never_raises(token: str) -> None:
    assert UnsubscribeTokens([KEY]).verify(token, today=TODAY) is None


def test_a_token_signed_for_a_category_that_does_not_exist_verifies_to_nothing() -> None:
    """Even a correctly signed token is refused if its category is not one of §17.4's six."""
    signer = UnsubscribeTokens([KEY])
    payload = f"{STUDENT.hex}.broken_streak.{TODAY.toordinal()}"
    forged = f"{payload}.{signer._sign(KEY, payload)}"

    assert signer.verify(forged, today=TODAY) is None


def test_a_token_from_another_key_verifies_to_nothing() -> None:
    assert UnsubscribeTokens([OTHER_KEY]).verify(_issue(), today=TODAY) is None


def test_a_rotation_verifies_with_either_key_and_signs_with_the_first() -> None:
    """`OPERATIONS.md` §6: during a rotation both keys verify, so links already sent keep
    working; new links are signed with the new key."""
    rotating = UnsubscribeTokens([OTHER_KEY, KEY])

    assert rotating.verify(_issue(), today=TODAY) is not None
    fresh = rotating.issue(STUDENT, NotificationCategory.BILLING, today=TODAY)
    assert UnsubscribeTokens([OTHER_KEY]).verify(fresh, today=TODAY) is not None
    assert UnsubscribeTokens([KEY]).verify(fresh, today=TODAY) is None


def test_a_token_works_for_its_lifetime_and_not_a_day_longer() -> None:
    signer = UnsubscribeTokens([KEY])
    token = _issue()

    assert signer.verify(token, today=TODAY + UNSUBSCRIBE_TOKEN_LIFETIME) is not None
    assert (
        signer.verify(token, today=TODAY + UNSUBSCRIBE_TOKEN_LIFETIME + timedelta(days=1)) is None
    )


def test_a_token_dated_in_the_future_verifies_to_nothing() -> None:
    assert UnsubscribeTokens([KEY]).verify(_issue(), today=TODAY - timedelta(days=2)) is None


def test_a_signer_needs_a_key() -> None:
    with pytest.raises(ValueError, match="at least one key"):
        UnsubscribeTokens([])


def test_the_link_is_the_api_origin_the_path_and_the_token_only() -> None:
    links = UnsubscribeLinks(api_origin="https://api.eulen.test", tokens=UnsubscribeTokens([KEY]))

    link = links.link(STUDENT, NotificationCategory.USAGE_WINDOW, today=TODAY)

    token = UnsubscribeTokens([KEY]).issue(STUDENT, NotificationCategory.USAGE_WINDOW, today=TODAY)
    assert link == f"https://api.eulen.test{UNSUBSCRIBE_PATH}?token={token}"


@pytest.mark.parametrize("segment", [0, 1, 2, 3])
def test_a_non_ascii_character_anywhere_verifies_to_nothing_and_never_raises(segment: int) -> None:
    """`hmac.compare_digest` raises on non-ASCII text; a crafted signature must not turn the
    public page into a server error."""
    parts = _issue().split(".")
    parts[segment] = parts[segment][:-1] + "é"

    assert UnsubscribeTokens([KEY]).verify(".".join(parts), today=TODAY) is None


def test_a_token_issued_by_a_clock_a_day_ahead_still_verifies() -> None:
    """A worker that signs just after midnight by a clock slightly ahead of the API's."""
    signer = UnsubscribeTokens([KEY])
    token = signer.issue(STUDENT, NotificationCategory.BILLING, today=TODAY + timedelta(days=1))

    assert signer.verify(token, today=TODAY) is not None
    assert (
        signer.verify(
            signer.issue(STUDENT, NotificationCategory.BILLING, today=TODAY + timedelta(days=2)),
            today=TODAY,
        )
        is None
    )
