"""Who has web search on (§10.9, §32.160): a person's own choice, else what they agreed to.

Each case is run through `GET /v1/me`, which is where a person sees it. That the search itself asks
the same question is `tests/eulen/knowledge/external/test_websearch_rung.py`'s to show.

Every test says which texts are in force, so none depends on whether the day has come.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Any

import httpx2
import pytest
from sqlalchemy import select, update

from eulen.accounts import consent, web_search
from eulen.accounts.models import Language, User
from eulen.data.engine import Database
from tests.conftest import StubIdentityProvider, bearer

OLD_TEXTS = date(2026, 12, 26)
"""The version that says the web is searched only if the person turns that on."""

NEW_TEXTS = consent.WEB_SEARCH_DEFAULT_VERSION
BEFORE = NEW_TEXTS - timedelta(days=1)
AFTER = NEW_TEXTS + timedelta(days=1)


@pytest.mark.parametrize(
    ("enabled", "chosen", "accepted", "expected"),
    [
        # Never chose: what the texts they agreed to say.
        (False, False, None, False),
        (False, False, BEFORE, False),
        (False, False, NEW_TEXTS, True),
        (False, False, AFTER, True),
        # Chose: the choice, whatever they agreed to.
        (False, True, NEW_TEXTS, False),
        (False, True, AFTER, False),
        (True, True, None, True),
        (True, True, BEFORE, True),
        # On and unmarked: turned on while a release that does not know the mark was running.
        (True, False, BEFORE, True),
    ],
)
def test_a_choice_wins_and_the_default_follows_the_texts(
    enabled: bool, chosen: bool, accepted: date | None, expected: bool
) -> None:
    user = User(email="a@example.edu.jo", web_search_enabled=enabled, web_search_chosen=chosen)
    standing = consent.Standing(accepted_version=accepted, accepted_at=None)

    assert web_search.is_on(user, standing) is expected


@pytest.fixture(autouse=True)
def before_the_day(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(consent, "VERSION", OLD_TEXTS)


async def _me(api: httpx2.AsyncClient, token: str = "token") -> dict[str, Any]:
    body: dict[str, Any] = (await api.get("/v1/me", headers=bearer(token))).json()
    return body


async def _set(api: httpx2.AsyncClient, **preferences: Any) -> dict[str, Any]:
    response = await api.patch("/v1/me/preferences", headers=bearer("token"), json=preferences)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def _accept(api: httpx2.AsyncClient, token: str = "token") -> None:
    response = await api.post(
        "/v1/me/consent",
        headers=bearer(token),
        json={
            "version": consent.VERSION.isoformat(),
            "language": "ar",
            "terms": True,
            "privacy_policy": True,
            "processing_abroad": True,
            "adult": True,
        },
    )
    assert response.status_code == 200, response.text


async def test_the_day_comes_for_an_account_that_never_chose(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only `VERSION` moves. The account is asked again, and has web search once it accepts."""
    identity.issue("token")
    assert (await _me(api))["web_search_enabled"] is False

    monkeypatch.setattr(consent, "VERSION", NEW_TEXTS)
    asked = await _me(api)
    assert asked["consent"]["reason"] == "outdated"
    assert asked["web_search_enabled"] is False

    await _accept(api)
    agreed = await _me(api)
    assert agreed["consent"]["required"] is False
    assert agreed["web_search_enabled"] is True


async def test_an_account_made_after_the_day_has_it_once_it_agrees(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(consent, "VERSION", NEW_TEXTS)
    identity.issue("token", agreed=False)
    assert (await _me(api))["web_search_enabled"] is False

    await _accept(api)

    assert (await _me(api))["web_search_enabled"] is True


async def test_off_said_before_the_day_is_kept_even_where_it_was_off_already(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody who read the notice and does not want it: the switch shows off, and saying off
    again changes nothing they can see. It is still what they chose."""
    identity.issue("token")
    assert (await _me(api))["web_search_enabled"] is False
    assert (await _set(api, web_search_enabled=False))["web_search_enabled"] is False

    monkeypatch.setattr(consent, "VERSION", NEW_TEXTS)
    await _accept(api)

    assert (await _me(api))["web_search_enabled"] is False


async def test_off_said_after_the_day_is_kept_and_on_can_be_said_again(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(consent, "VERSION", NEW_TEXTS)
    identity.issue("token", agreed=False)
    await _me(api)
    await _accept(api)

    assert (await _set(api, web_search_enabled=False))["web_search_enabled"] is False
    assert (await _me(api))["web_search_enabled"] is False
    assert (await _set(api, web_search_enabled=True))["web_search_enabled"] is True


@pytest.mark.parametrize("patch", [{"preferred_language": "ar"}, {"web_search_enabled": None}])
async def test_another_preference_is_not_a_choice_about_this_one(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    monkeypatch: pytest.MonkeyPatch,
    patch: dict[str, Any],
) -> None:
    identity.issue("token")
    await _me(api)
    await _set(api, **patch)

    monkeypatch.setattr(consent, "VERSION", NEW_TEXTS)
    await _accept(api)

    assert (await _me(api))["web_search_enabled"] is True


async def test_a_release_rolled_back_past_the_day_goes_by_what_the_account_accepted(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> None:
    """`VERSION` is the older one again. Who accepted the newer texts agreed to what they say; who
    did not is still where they were."""
    for token in ("accepted", "did-not"):
        identity.issue(token, email=f"{token}@example.edu.jo")
    ahead = uuid.UUID((await _me(api, "accepted"))["id"])
    async with database.session() as session:
        with pytest.MonkeyPatch.context() as successor:
            successor.setattr(consent, "VERSION", NEW_TEXTS)
            await consent.accept(session, ahead, language=Language.EN)

    accepted, did_not = await _me(api, "accepted"), await _me(api, "did-not")

    assert (accepted["consent"]["required"], accepted["web_search_enabled"]) == (False, True)
    assert (did_not["consent"]["required"], did_not["web_search_enabled"]) == (False, False)


async def test_what_an_older_release_wrote_beside_this_one_is_still_the_persons_choice(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It writes `web_search_enabled` alone: on is a choice, and off after a marked on is too."""
    identity.issue("token")
    user_id = uuid.UUID((await _me(api))["id"])
    write = update(User).where(User.id == user_id)

    async with database.session() as session:
        await session.execute(write.values(web_search_enabled=True))
    assert (await _me(api))["web_search_enabled"] is True

    await _set(api, web_search_enabled=True)
    async with database.session() as session:
        await session.execute(write.values(web_search_enabled=False))
        marked = await session.scalar(select(User.web_search_chosen).where(User.id == user_id))
    assert marked is True

    monkeypatch.setattr(consent, "VERSION", NEW_TEXTS)
    await _accept(api)
    assert (await _me(api))["web_search_enabled"] is False


@pytest.mark.parametrize(
    ("enabled", "chosen", "accepted", "in_force", "expected"),
    [
        # Never chose, and the default is still to come.
        (False, False, None, OLD_TEXTS, NEW_TEXTS),
        (False, False, OLD_TEXTS, OLD_TEXTS, NEW_TEXTS),
        # Chose, off or on: nothing will change by itself.
        (False, True, OLD_TEXTS, OLD_TEXTS, None),
        (True, True, OLD_TEXTS, OLD_TEXTS, None),
        (True, False, OLD_TEXTS, OLD_TEXTS, None),
        # The new texts are in force and not accepted: the consent step says what they change.
        (False, False, OLD_TEXTS, NEW_TEXTS, None),
        (False, False, None, NEW_TEXTS, None),
        # Accepted, so it is on: also where a release rolled back asks for the older texts again.
        (False, False, NEW_TEXTS, NEW_TEXTS, None),
        (False, False, NEW_TEXTS, OLD_TEXTS, None),
    ],
)
def test_the_day_it_turns_on_is_told_only_to_whom_it_will(
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    chosen: bool,
    accepted: date | None,
    in_force: date,
    expected: date | None,
) -> None:
    monkeypatch.setattr(consent, "VERSION", in_force)
    user = User(email="a@example.edu.jo", web_search_enabled=enabled, web_search_chosen=chosen)
    standing = consent.Standing(accepted_version=accepted, accepted_at=None)

    assert web_search.on_from(user, standing) == expected


async def test_keeping_it_off_is_one_request_and_then_there_is_nothing_to_tell(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity.issue("token")
    before = await _me(api)
    assert (before["web_search_enabled"], before["web_search_on_from"]) == (False, "2027-02-08")

    kept = await _set(api, web_search_enabled=False)
    assert (kept["web_search_enabled"], kept["web_search_on_from"]) == (False, None)
    assert (await _me(api))["web_search_on_from"] is None

    monkeypatch.setattr(consent, "VERSION", NEW_TEXTS)
    await _accept(api)
    assert (await _me(api))["web_search_enabled"] is False


async def test_on_the_day_the_consent_step_speaks_instead(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity.issue("token")
    assert (await _me(api))["web_search_on_from"] == "2027-02-08"

    monkeypatch.setattr(consent, "VERSION", NEW_TEXTS)
    asked = await _me(api)

    assert (asked["consent"]["required"], asked["web_search_on_from"]) == (True, None)
