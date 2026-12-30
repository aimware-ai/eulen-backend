"""§26.2's Session routes, against the real application (§5.3–§5.6, §4.6, §22.1).

Four Phase 3 verification items land here:

- **Profile fields are independently optional** — a PATCH of any single field succeeds
  with all others absent. Asserted for every field, parametrised, because "optional" that
  holds for four fields and not the fifth is exactly the failure §5.4 is guarding
  against.
- **An unverified account is blocked from credit consumption with the correct distinct
  error** — with the distinctness itself asserted, not just the code.
- **`profile.context_changed` fires on a university or major change**, with fixed copy
  and in the student's language.
- **Account soft delete behaves as §4.6 specifies** — hidden, retained, idempotent.

Plus the standing rule §5.1 attaches to `institutional_email_detected`: it is stored and
it is never surfaced. That one is asserted against the whole response body rather than
against a named field, so a future serializer that widens what it returns cannot leak it.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import countries
from eulen.accounts.copy import (
    CONTEXT_CHANGED_BOTH,
    CONTEXT_CHANGED_SIGNAL,
    EMAIL_UNVERIFIED,
    UNAUTHENTICATED,
)
from eulen.accounts.dependencies import ConsumingPrincipalDep
from eulen.accounts.errors import ErrorCode
from eulen.accounts.models import Language, Major, Programme, University, User
from eulen.accounts.reference import normalise
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.data.engine import Database
from eulen.memory.models import MemoryCategory, MemoryStatus, UserMemory
from tests.conftest import StubIdentityProvider, bearer, until_waiting_on_a_lock


async def _signed_in(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    *,
    token: str = "token",
    email: str = "student@example.com",
    email_verified: bool = True,
) -> dict[str, Any]:
    """Create an account through the ordinary first-request path and return it.

    The first sign-in of a token in a test gives it a subject of the test's own, as
    `tests/eulen/agent/conftest.py`'s `signed_in_fresh` does and for its reason: the database
    forgets a principal between tests, but §6.4's per-principal limiter counts in a fixed
    one-minute Redis window, so one shared subject would pour every test of this module into a
    single window and be refused `rate_limited` partway through a serial run. Signing the same
    token in again within a test reuses its identity, so it names the same account.
    """
    if token not in identity.identities:
        identity.issue(
            token,
            email=email,
            email_verified=email_verified,
            subject=f"{token}-{uuid.uuid4().hex}",
        )
    response = await api.get("/v1/me", headers=bearer(token))
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


# ------------------------------------------------------------------- GET /v1/me ---


async def test_the_first_authenticated_request_creates_the_account(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """§5.3's lazy creation. An OAuth signup that never returns leaves no product state,
    so the row appears on the first request rather than at the provider's."""
    before = (await session.execute(select(User))).scalars().all()
    assert before == []

    me = await _signed_in(api, identity)

    after = (await session.execute(select(User))).scalars().all()
    assert len(after) == 1
    assert str(after[0].id) == me["id"]


async def test_the_second_request_reuses_the_same_account(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """Lazy creation must be *creation*, not creation-per-request."""
    first = await _signed_in(api, identity)
    second = await _signed_in(api, identity)

    assert first["id"] == second["id"]
    assert len((await session.execute(select(User))).scalars().all()) == 1


async def test_two_identities_are_two_accounts(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """Different subjects are different people. There is no linking by email address:
    the provider owns account identity, and inferring a link here would merge two
    students who happen to share an address at two providers."""
    first = await _signed_in(api, identity, token="a", email="one@example.com")
    second = await _signed_in(api, identity, token="b", email="two@example.com")

    assert first["id"] != second["id"]


async def test_the_response_never_carries_the_institutional_flag(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """§5.1: detection unlocks nothing and is **never surfaced** as a badge or a gate.

    Asserted against the serialized body rather than against a named field, so a
    serializer that later widens what it returns still fails this rather than quietly
    exposing it. The column is checked to be genuinely set, so this is not passing
    because nothing was detected.
    """
    identity.issue("t", email="student@just.edu.jo", email_verified=True)
    response = await api.get("/v1/me", headers=bearer("t"))

    stored = (await session.execute(select(User))).scalars().one()
    assert stored.institutional_email_detected is True
    assert "institutional" not in response.text


async def test_the_response_carries_no_internal_mechanics(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """§26.3: no endpoint discloses internal mechanics, and that applies to the account
    surface as much as to a generated answer. The identity provider's name is an
    internal fact — nothing outside the `accounts` package knows one exists (§5.2)."""
    await _signed_in(api, identity)
    response = await api.get("/v1/me", headers=bearer("token"))

    body = response.text.lower()
    assert "supabase" not in body
    assert "provider" not in body


# --------------------------------------------------------- PATCH /v1/me/profile ---


RESEARCHER: Final = {"country": "JO", "role": "researcher"}
"""What a profile edit that moves a university or a major carries here: the one role that needs
neither (§5.4), so each test changes only what it is about."""


@pytest.mark.parametrize(("field", "value"), [("display_name", "Layla"), ("residence", "Amman")])
async def test_a_field_that_is_not_a_study_can_be_set_on_its_own(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, field: str, value: str
) -> None:
    """A name or a residence is never refused for what setup has not asked yet (§5.4)."""
    await _signed_in(api, identity)

    response = await api.patch("/v1/me/profile", headers=bearer("token"), json={field: value})

    assert response.status_code == 200, response.text
    assert response.json()["me"][field] == value


async def test_a_new_account_is_told_what_setup_still_asks(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """The country and the role first: the role decides what follows, so nothing past it is
    named until it is known."""
    me = await _signed_in(api, identity)

    assert me["profile_missing"] == ["country", "role"]
    assert (me["country"], me["role"], me["academic_year"]) == (None, None, None)


async def test_each_role_needs_what_it_needs_and_no_more(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """A student needs a university, a major and a year; a lecturer a university; a researcher
    none of them. An edit that leaves one out is refused with its name and changes nothing."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)
    just = str(picked.just)

    for body, missing in (
        ({"role": "student"}, ["country", "university", "major", "academic_year"]),
        ({"country": "JO", "role": "student", "university_id": just}, ["major", "academic_year"]),
        ({"country": "JO", "role": "lecturer"}, ["university"]),
        ({"role": "researcher"}, ["country"]),
        ({"country": "JO"}, ["role"]),
    ):
        refused = await api.patch("/v1/me/profile", headers=bearer("token"), json=body)
        assert refused.status_code == 422, body
        details = refused.json()["error"]["details"]
        assert details["code"] == "profile_incomplete"
        assert details["reason"] == f"The profile still needs: {', '.join(missing)}.", body
    assert (await api.get("/v1/me", headers=bearer("token"))).json()["role"] is None

    complete: tuple[dict[str, Any], ...] = (
        {"country": "JO", "role": "researcher"},
        {"role": "lecturer", "university_id": just},
        {"role": "student", "major_id": str(picked.physics), "academic_year": 3},
    )
    for edit in complete:
        accepted = await api.patch("/v1/me/profile", headers=bearer("token"), json=edit)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["me"]["profile_missing"] == []


async def test_what_a_new_role_does_not_have_is_cleared(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """A student who becomes a lecturer keeps the university and holds no major or year."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)
    await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={
            "country": "JO",
            "role": "student",
            "university_id": str(picked.just),
            "major_id": str(picked.physics),
            "academic_year": 3,
        },
    )

    response = await api.patch("/v1/me/profile", headers=bearer("token"), json={"role": "lecturer"})

    me = response.json()["me"]
    assert me["university"]["id"] == str(picked.just)
    assert (me["major"], me["academic_year"]) == (None, None)


@pytest.mark.parametrize(
    "body",
    [
        {"role": "lecturer", "major": True},
        {"role": "lecturer", "academic_year": 2},
        {"role": "researcher", "academic_year": 2},
        {"role": "researcher", "major": True, "university": False},
        {"role": "researcher", "country": "ZZ"},
        {"role": "teacher"},
        {"role": "student", "major": True, "academic_year": 7},
    ],
)
async def test_what_a_role_cannot_hold_is_refused(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    session: AsyncSession,
    body: dict[str, Any],
) -> None:
    """A lecturer's major, a year for anyone but a student, a major with no university (§32.24),
    a country Eulen is not in, a role that no longer exists and a year past the sixth."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)
    sent = {"country": "JO", **body}
    if sent.pop("university", True):
        sent["university_id"] = str(picked.just)
    if sent.pop("major", False):
        sent["major_id"] = str(picked.physics)

    response = await api.patch("/v1/me/profile", headers=bearer("token"), json=sent)

    assert response.status_code == 422, response.text
    me = (await api.get("/v1/me", headers=bearer("token"))).json()
    assert (me["role"], me["university"], me["major"]) == (None, None, None)


async def test_a_university_the_catalogue_does_not_hold_still_finishes_setup(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """A student or lecturer whose university is not listed says so, and then owes neither the
    university nor a major (founder decision of 2026-12-22); a student still owes the year."""
    await _signed_in(api, identity)
    unlisted = {"country": "JO", "role": "student", "university_unlisted": True}

    refused = await api.patch("/v1/me/profile", headers=bearer("token"), json=unlisted)
    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["details"]["reason"] == "The profile still needs: academic_year."

    student = await api.patch(
        "/v1/me/profile", headers=bearer("token"), json={**unlisted, "academic_year": 2}
    )
    assert student.status_code == 200, student.text
    me = student.json()["me"]
    assert (me["university"], me["major"], me["academic_year"]) == (None, None, 2)
    assert (me["university_unlisted"], me["profile_missing"]) == (True, [])

    lecturer = await api.patch("/v1/me/profile", headers=bearer("token"), json={"role": "lecturer"})
    assert lecturer.status_code == 200, lecturer.text
    me = lecturer.json()["me"]
    assert (me["university_unlisted"], me["academic_year"], me["profile_missing"]) == (
        True,
        None,
        [],
    )


@pytest.mark.parametrize(
    "body",
    [
        {"role": "student", "academic_year": 2, "university": True},
        {"role": "lecturer", "university": True},
        {"role": "student", "academic_year": 2, "university": True, "major": True},
        {"role": "researcher"},
    ],
)
async def test_an_unlisted_university_beside_a_pick_or_for_a_researcher_is_refused(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    session: AsyncSession,
    body: dict[str, Any],
) -> None:
    """Not listed and picked from the list at once says two opposite things, and a researcher owes
    no university to be missing from it."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)
    sent = {"country": "JO", "university_unlisted": True, **body}
    if sent.pop("university", False):
        sent["university_id"] = str(picked.just)
    if sent.pop("major", False):
        sent["major_id"] = str(picked.physics)

    response = await api.patch("/v1/me/profile", headers=bearer("token"), json=sent)

    assert response.status_code == 422, response.text
    me = (await api.get("/v1/me", headers=bearer("token"))).json()
    assert (me["role"], me["university"], me["university_unlisted"]) == (None, None, False)


async def test_saying_the_university_is_unlisted_clears_the_one_held(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """The university and the major go with it, and that is a change of context (§11.7)."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)
    await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={
            "country": "JO",
            "role": "student",
            "university_id": str(picked.just),
            "major_id": str(picked.physics),
            "academic_year": 3,
        },
    )

    response = await api.patch(
        "/v1/me/profile", headers=bearer("token"), json={"university_unlisted": True}
    )

    assert response.status_code == 200, response.text
    me = response.json()["me"]
    assert (me["university"], me["major"], me["academic_year"]) == (None, None, 3)
    assert (me["university_unlisted"], me["profile_missing"]) == (True, [])
    stored = (await session.execute(select(User))).scalars().one()
    await session.refresh(stored)
    assert stored.context_changed_at is not None


async def test_a_pick_a_new_role_or_a_new_country_takes_an_unlisted_university_back(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Picking the university, becoming a researcher (who owes none) or moving to a country with its
    own list each end "not listed": in that country, the list is asked again."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)
    unlisted = {"country": "JO", "role": "student", "university_unlisted": True, "academic_year": 1}

    await api.patch("/v1/me/profile", headers=bearer("token"), json=unlisted)
    chosen = await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={"university_id": str(picked.just), "major_id": str(picked.physics)},
    )
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["me"]["university_unlisted"] is False

    await api.patch("/v1/me/profile", headers=bearer("token"), json=unlisted)
    researcher = await api.patch(
        "/v1/me/profile", headers=bearer("token"), json={"role": "researcher"}
    )
    assert researcher.status_code == 200, researcher.text
    me = researcher.json()["me"]
    assert (me["university_unlisted"], me["profile_missing"]) == (False, [])

    monkeypatch.setitem(
        countries.BY_CODE,
        "XN",
        countries.Country(code="XN", name_en="Northland", name_ar="نورثلاند"),
    )
    await api.patch("/v1/me/profile", headers=bearer("token"), json=unlisted)
    moved = await api.patch("/v1/me/profile", headers=bearer("token"), json={"country": "XN"})
    assert moved.status_code == 422, moved.text
    assert moved.json()["error"]["details"]["reason"] == (
        "The profile still needs: university, major."
    )


async def test_an_empty_patch_succeeds_and_changes_nothing(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """The degenerate case of "every field optional", and the one a client hits when a
    student opens the inline form and closes it again."""
    before = await _signed_in(api, identity)

    response = await api.patch("/v1/me/profile", headers=bearer("token"), json={})

    assert response.status_code == 200
    assert response.json()["me"] == before


async def test_setting_one_field_leaves_the_others_alone(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """Absence means "leave it", which is the half of PATCH semantics a body-replacing
    handler gets wrong."""
    await _signed_in(api, identity)
    await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={"display_name": "Layla", "residence": "Amman"},
    )

    response = await api.patch(
        "/v1/me/profile", headers=bearer("token"), json={"residence": "Irbid"}
    )

    me = response.json()["me"]
    assert me["display_name"] == "Layla"
    assert me["residence"] == "Irbid"


async def test_an_explicit_null_clears_a_field(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """The other half. Without it a field would be write-once, and a student who set a
    major could never remove it."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)
    await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={**RESEARCHER, "university_id": str(picked.just), "major_id": str(picked.physics)},
    )

    response = await api.patch(
        "/v1/me/profile", headers=bearer("token"), json={**RESEARCHER, "major_id": None}
    )

    assert response.json()["me"]["major"] is None


async def test_a_blank_string_is_rejected_rather_than_stored(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """`""` is neither "leave it" nor "clear it", and storing it would produce a display
    name that renders as nothing."""
    await _signed_in(api, identity)

    response = await api.patch(
        "/v1/me/profile", headers=bearer("token"), json={"display_name": "   "}
    )

    assert response.status_code == 422


async def test_an_unknown_field_is_rejected(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """A misspelled key must not be a silent no-op: a profile edit that appears to
    succeed and changes nothing is the worst outcome for a student who has just told
    Eulen what they study."""
    await _signed_in(api, identity)

    response = await api.patch(
        "/v1/me/profile", headers=bearer("token"), json={"universty": "JUST"}
    )

    assert response.status_code == 422


async def test_only_what_the_catalogue_offers_can_be_picked(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """The profile names only what the catalogue holds: an id it does not hold, an uncurated row
    nobody picked, and a major the university does not teach are refused and change nothing."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)
    stray = University(match_key="a college nobody curated", canonical_name_en="A College")
    session.add(stray)
    await session.commit()

    for body in (
        {"university_id": str(uuid.uuid4())},
        {"university_id": str(stray.id)},
        {"major_id": str(uuid.uuid4())},
        {"university_id": str(picked.yarmouk), "major_id": str(picked.law)},
    ):
        response = await api.patch(
            "/v1/me/profile", headers=bearer("token"), json={**RESEARCHER, **body}
        )
        assert response.status_code == 422, body

    me = (await api.get("/v1/me", headers=bearer("token"))).json()
    assert (me["university"], me["major"]) == (None, None)


async def test_moving_to_a_university_without_the_major_clears_it(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """The student could not have picked Law at Yarmouk, so moving there leaves no major."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)
    await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={**RESEARCHER, "university_id": str(picked.just), "major_id": str(picked.law)},
    )

    response = await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={**RESEARCHER, "university_id": str(picked.yarmouk)},
    )

    me = response.json()["me"]
    assert me["university"]["id"] == str(picked.yarmouk)
    assert me["major"] is None


async def test_an_overlong_display_name_or_residence_is_rejected(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """The profile's free-text fields carry the same 200-character ceiling as a university or
    major name (`ProfileName`), so the whole body is uniformly bounded — one number for
    everything the student types about themselves, rather than a bound the reference fields
    happen to have and the name fields happen not to."""
    await _signed_in(api, identity)

    for field in ("display_name", "residence"):
        response = await api.patch(
            "/v1/me/profile", headers=bearer("token"), json={field: "x" * 201}
        )
        assert response.status_code == 422, field


@dataclass(frozen=True)
class Catalogue:
    """The curated rows a profile test picks from, by name."""

    just: uuid.UUID
    yarmouk: uuid.UUID
    physics: uuid.UUID
    mechanical: uuid.UUID
    law: uuid.UUID


async def _catalogue(session: AsyncSession) -> Catalogue:
    """Two universities and three majors, as an import leaves them (`accounts.catalogue`):
    JUST teaches all three, Yarmouk teaches Physics and Mechanical Engineering. Committed, because
    the application reads through its own connection."""

    def university(name_en: str, name_ar: str, *aliases: str) -> University:
        return University(
            match_key=normalise(name_en),
            canonical_name_en=name_en,
            canonical_name_ar=name_ar,
            aliases=[normalise(name_ar), *aliases],
            country="JO",
            curated=True,
        )

    def major(name_en: str, name_ar: str) -> Major:
        return Major(
            match_key=normalise(name_en),
            canonical_name_en=name_en,
            canonical_name_ar=name_ar,
            aliases=[normalise(name_ar)],
            curated=True,
        )

    just = university(
        "Jordan University of Science and Technology", "جامعة العلوم والتكنولوجيا الأردنية", "just"
    )
    yarmouk = university("Yarmouk University", "جامعة اليرموك")
    physics = major("Physics", "الفيزياء")
    mechanical = major("Mechanical Engineering", "الهندسة الميكانيكية")
    law = major("Law", "القانون")
    session.add_all([just, yarmouk, physics, mechanical, law])
    await session.flush()
    session.add_all(
        [
            Programme(university_id=just.id, major_id=physics.id),
            Programme(university_id=just.id, major_id=mechanical.id),
            Programme(university_id=just.id, major_id=law.id),
            Programme(university_id=yarmouk.id, major_id=physics.id),
            Programme(university_id=yarmouk.id, major_id=mechanical.id),
        ]
    )
    await session.commit()
    return Catalogue(just.id, yarmouk.id, physics.id, mechanical.id, law.id)


async def _typed_before_the_catalogue(
    session: AsyncSession, *, university: str | None = None, major: str | None = None
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """Put the one student on uncurated rows, as a profile typed before the catalogue existed
    left them, and return those rows' ids."""
    ids: list[uuid.UUID | None] = []
    for entity, name in ((University, university), (Major, major)):
        if name is None:
            ids.append(None)
            continue
        row = entity(match_key=normalise(name), canonical_name_en=name, curated=False)
        session.add(row)
        await session.flush()
        ids.append(row.id)
    await session.execute(update(User).values(university_id=ids[0], major_id=ids[1]))
    await session.commit()
    return ids[0], ids[1]


# -------------------------------------------------- §5.6's context-changed signal ---


async def test_changing_the_university_emits_the_context_signal(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """§5.6: Eulen acknowledges the change conversationally, and the client renders it
    in-thread. Fixed copy, never a model call — generating it would spend a student's
    credits on a settings edit (§32.25)."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)

    response = await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={**RESEARCHER, "university_id": str(picked.yarmouk)},
    )

    signals = response.json()["signals"]
    assert len(signals) == 1
    assert signals[0]["name"] == CONTEXT_CHANGED_SIGNAL
    assert signals[0]["message"] == "Got it — Yarmouk University now. I'll adjust."


async def test_changing_both_fields_emits_one_combined_signal(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """One edit is one moment, so it gets one acknowledgement rather than two."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)

    response = await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={
            **RESEARCHER,
            "university_id": str(picked.yarmouk),
            "major_id": str(picked.mechanical),
        },
    )

    signals = response.json()["signals"]
    assert len(signals) == 1
    assert signals[0]["message"] == CONTEXT_CHANGED_BOTH.en.format(
        university="Yarmouk University", major="Mechanical Engineering"
    )


async def test_an_unrelated_edit_emits_no_signal(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """Nothing about the student's retrieval context moved, so Eulen says nothing."""
    await _signed_in(api, identity)

    response = await api.patch(
        "/v1/me/profile", headers=bearer("token"), json={"display_name": "Layla"}
    )

    assert response.json()["signals"] == []


async def test_resubmitting_the_same_university_emits_no_signal(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """A client that resends the whole form on every edit must not make Eulen announce a
    change that did not happen — which would be the same dishonesty as a fabricated
    insight, one surface over."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)
    just = {**RESEARCHER, "university_id": str(picked.just)}
    await api.patch("/v1/me/profile", headers=bearer("token"), json=just)

    response = await api.patch("/v1/me/profile", headers=bearer("token"), json=just)

    assert response.json()["signals"] == []


async def _placement(session: AsyncSession) -> tuple[Any, Any]:
    """The student's `(university_id, context_changed_at)`, read fresh."""
    row = (await session.execute(select(User.university_id, User.context_changed_at))).one()
    return row.university_id, row.context_changed_at


async def test_a_change_of_university_or_major_is_stamped(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """§11.7: the memory extraction job compares this instant with a message's own, to tell
    a turn written before the move from one written after it. Set by the database's clock,
    the one `messages.created_at` is stamped by."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)
    assert (await _placement(session))[1] is None, "a student who never moved has no instant"

    await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={**RESEARCHER, "university_id": str(picked.just)},
    )
    first = (await _placement(session))[1]
    assert first is not None

    await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={**RESEARCHER, "major_id": str(picked.mechanical)},
    )
    second = (await _placement(session))[1]
    assert second is not None
    assert second > first, "each move is its own instant"


async def test_clearing_the_university_is_a_change_too(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """A student who removes their university is no longer at it, and facts that depend on
    it stop applying — so the extraction job must know the profile moved."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)
    await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={**RESEARCHER, "university_id": str(picked.just)},
    )
    set_at = (await _placement(session))[1]

    await api.patch(
        "/v1/me/profile", headers=bearer("token"), json={**RESEARCHER, "university_id": None}
    )

    university_id, cleared_at = await _placement(session)
    assert university_id is None
    assert cleared_at is not None
    assert set_at is not None
    assert cleared_at > set_at


async def test_an_edit_that_moves_nothing_leaves_the_instant_alone(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """Otherwise every unrelated edit, or a client resending the whole form, would make the
    extraction job decline turns that were written under the context still in force."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)
    await api.patch("/v1/me/profile", headers=bearer("token"), json={"display_name": "Layla"})
    assert (await _placement(session))[1] is None

    await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={**RESEARCHER, "university_id": str(picked.just)},
    )
    stamped = (await _placement(session))[1]

    await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={**RESEARCHER, "university_id": str(picked.just), "display_name": "Layla K."},
    )

    assert (await _placement(session))[1] == stamped


async def test_the_same_institution_under_another_name_is_not_a_change(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """A student who typed "JUST" before the catalogue existed, and picks it from the catalogue
    now, has not moved: no acknowledgement and no new instant (§11.7). They end on the curated
    id, which is the one their university's books are filed under, with the facts tied to the
    old one moved beside them (`reference.fold`)."""
    await _signed_in(api, identity)
    held, _ = await _typed_before_the_catalogue(session, university="JUST")
    user_id = (await session.execute(select(User.id))).scalar_one()
    fact = UserMemory(
        user_id=user_id,
        content="Their physics labs are on Tuesdays",
        category=MemoryCategory.PREFERENCE,
        status=MemoryStatus.ACTIVE,
        university_id=held,
    )
    session.add(fact)
    await session.commit()
    picked = await _catalogue(session)

    response = await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={**RESEARCHER, "university_id": str(picked.just)},
    )

    assert response.json()["signals"] == []
    assert await _placement(session) == (picked.just, None)
    tied_to = await session.scalar(select(UserMemory.university_id).where(UserMemory.id == fact.id))
    assert tied_to == picked.just


async def test_a_real_move_beside_a_folded_row_is_still_announced(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """Moving a student onto the curated row for their university must not swallow the change of
    major the same edit makes."""
    await _signed_in(api, identity)
    await _typed_before_the_catalogue(session, university="JUST", major="Law School")
    picked = await _catalogue(session)

    response = await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={**RESEARCHER, "university_id": str(picked.just), "major_id": str(picked.physics)},
    )

    assert "Physics" in response.json()["signals"][0]["message"]
    held, moved = await _placement(session)
    assert held == picked.just
    assert moved is not None


async def test_resaving_a_university_typed_before_the_catalogue_is_accepted(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """A client resending the whole profile must not be refused for what the profile already
    says, even though the catalogue would not offer it."""
    await _signed_in(api, identity)
    held, _ = await _typed_before_the_catalogue(session, university="A College Nobody Curated")

    response = await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={**RESEARCHER, "university_id": str(held), "display_name": "Layla"},
    )

    assert response.status_code == 200
    assert response.json()["signals"] == []


@pytest.mark.parametrize(
    ("sent", "saved"), [("ar", "ar"), ("ar-JO,ar;q=0.9", "ar"), ("en", "en"), (None, "en")]
)
async def test_an_account_with_no_sign_up_language_starts_in_its_first_requests(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, sent: str | None, saved: str
) -> None:
    """A Google or Facebook sign-up names no language of Eulen's, so the interface language the
    client sends with its first request is the one kept — and a later request in another
    language does not change it."""
    identity.issue("token")
    headers = bearer("token") if sent is None else {**bearer("token"), "Accept-Language": sent}

    first = await api.get("/v1/me", headers=headers)
    later = await api.get("/v1/me", headers={**bearer("token"), "Accept-Language": "en"})

    assert first.json()["preferred_language"] == saved
    assert later.json()["preferred_language"] == saved


async def test_the_signal_is_emitted_in_the_students_language(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """§22.1: every user-visible string this backend emits is resolved by
    `users.preferred_language`. There is no English-only path, including this one."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)
    await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={**RESEARCHER, "university_id": str(picked.just)},
    )
    await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"preferred_language": "ar"}
    )

    response = await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={**RESEARCHER, "major_id": str(picked.mechanical)},
    )

    message = response.json()["signals"][0]["message"]
    assert message == "حسنًا — الهندسة الميكانيكية الآن. سأعدّل إجاباتي وفق ذلك."


# ----------------------------------------------------- PATCH /v1/me/preferences ---


async def test_the_language_preference_round_trips(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    await _signed_in(api, identity)

    response = await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"preferred_language": "ar"}
    )

    assert response.json()["preferred_language"] == "ar"
    stored = (await session.execute(select(User))).scalars().one()
    assert stored.preferred_language is Language.AR


async def test_councils_dial_is_stored_where_a_council_session_reads_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    session: AsyncSession,
    subscribe: Callable[..., Awaitable[Subscription]],
) -> None:
    """§13.4's separate stored preference, written to the column `agent.council.start` sizes
    and runs a session from — and to that column alone, so the Chat dial is untouched.

    Each preference arrives with the phase that owns what enforces it: the reasoning dial with
    Phase 5 (§9.5), `web_search_enabled` with Phase 8 (§10.9), and this one with Phase 10's
    Council, which reads it.
    """
    body = await _signed_in(api, identity)
    await subscribe(uuid.UUID(body["id"]), Tier.MAX)

    response = await api.patch(
        "/v1/me/preferences",
        headers=bearer("token"),
        json={"preferred_language": "en", "council_reasoning_default": "low"},
    )

    assert response.status_code == 200, response.text
    stored = (await session.execute(select(User))).scalars().one()
    assert stored.council_reasoning_default == "low"
    assert stored.reasoning_default is None


async def test_the_web_search_toggle_round_trips(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """§4.10.1's one user-toggleable retrieval source (§10.9).

    Settable on every tier: web search is included everywhere (`EULEN_UX_BLUEPRINT.md` §10.2) and
    what differs is §18.2's separate quota, enforced where the call is made rather than where the
    switch is flipped. What it is until a person sets it is `test_web_search.py`'s.
    """
    await _signed_in(api, identity)

    for wanted in (True, False):
        response = await api.patch(
            "/v1/me/preferences", headers=bearer("token"), json={"web_search_enabled": wanted}
        )

        assert response.json()["web_search_enabled"] is wanted
        stored = (await session.execute(select(User))).scalars().one()
        await session.refresh(stored)
        assert (stored.web_search_enabled, stored.web_search_chosen) == (wanted, True)


async def test_the_web_search_toggle_is_not_tier_gated(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """**Checked against nothing, and that is the decision.**

    An account with no paid subscription resolves to Idle (§32.58), and Idle includes web
    search — capped rather than absent. Refusing the toggle here would deny a capability their
    plan carries, and refusing it because their quota is spent would make a preference expire:
    a setting that silently reverts is the same lie as one that is silently downgraded.
    """
    await _signed_in(api, identity)

    response = await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"web_search_enabled": True}
    )

    assert response.status_code == 200


async def test_interface_sounds_are_on_by_default_and_round_trip(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """Founder decision D4: interface sound is on by default and stored per account.

    Settable both ways on an account with no paid subscription — no plan gates a presentation
    preference — and returned on the body every preference edit returns.
    """
    body = await _signed_in(api, identity)
    assert body["sounds_enabled"] is True

    off = await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"sounds_enabled": False}
    )
    assert off.status_code == 200
    assert off.json()["sounds_enabled"] is False
    stored = (await session.execute(select(User))).scalars().one()
    assert stored.sounds_enabled is False
    me = await api.get("/v1/me", headers=bearer("token"))
    assert me.json()["sounds_enabled"] is False

    on = await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"sounds_enabled": True}
    )
    assert on.status_code == 200
    assert on.json()["sounds_enabled"] is True
    await session.refresh(stored)
    assert stored.sounds_enabled is True


async def test_a_body_without_sounds_enabled_leaves_it_unchanged(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """Absence is not a request to reset: a student changing their language does not restate
    whether sounds play, and an explicit `null` means the same as absence, exactly as it does
    for `web_search_enabled` — neither has an unset state for a null to return to."""
    await _signed_in(api, identity)
    await api.patch("/v1/me/preferences", headers=bearer("token"), json={"sounds_enabled": False})

    for body in ({"preferred_language": "ar"}, {"sounds_enabled": None}):
        response = await api.patch("/v1/me/preferences", headers=bearer("token"), json=body)
        assert response.status_code == 200, body
        assert response.json()["sounds_enabled"] is False, body


@pytest.mark.parametrize("value", [None, "maybe", [], {}, "false", 0])
async def test_sounds_enabled_validates_exactly_as_web_search_enabled_does(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, value: object
) -> None:
    """The two booleans of `PreferencesPatch` share one declaration, `bool | None`, so a value
    one accepts the other accepts and a value one refuses the other refuses: `null` is absence,
    a value that is not a boolean is a `422`, and the lenient forms Pydantic reads as a
    boolean (`"false"`, `0`) are read the same way for both."""
    await _signed_in(api, identity)

    sounds = await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"sounds_enabled": value}
    )
    web_search = await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"web_search_enabled": value}
    )

    assert sounds.status_code == web_search.status_code
    assert sounds.status_code == (422 if value in ("maybe", [], {}) else 200)


async def test_reduce_motion_is_off_by_default_and_round_trips(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """Founder decision D10: Eulen's own "Reduce motion" is off by default — off meaning
    "follow the device" — and stored per account.

    Settable both ways on an account with no paid subscription — no plan gates a presentation
    preference — and returned on the body every preference edit returns. Setting it leaves the
    other presentation preference, `sounds_enabled`, where it was.
    """
    body = await _signed_in(api, identity)
    assert body["reduce_motion"] is False

    on = await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"reduce_motion": True}
    )
    assert on.status_code == 200
    assert on.json()["reduce_motion"] is True
    assert on.json()["sounds_enabled"] is True
    stored = (await session.execute(select(User))).scalars().one()
    assert stored.reduce_motion is True
    me = await api.get("/v1/me", headers=bearer("token"))
    assert me.json()["reduce_motion"] is True

    off = await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"reduce_motion": False}
    )
    assert off.status_code == 200
    assert off.json()["reduce_motion"] is False
    await session.refresh(stored)
    assert stored.reduce_motion is False


async def test_the_study_reminder_is_set_kept_and_turned_off(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """§32.142: none until they choose a time; `null` turns it off and absence leaves it. On an
    account with no paid plan, because no plan gates it."""
    body = await _signed_in(api, identity)
    assert body["study_reminder_time"] is None

    async def patched(json: dict[str, object]) -> httpx2.Response:
        return await api.patch("/v1/me/preferences", headers=bearer("token"), json=json)

    homeless = await patched({"study_reminder_time": "18:30"})
    assert homeless.status_code == 422
    assert homeless.json()["error"]["code"] == "invalid_scope"

    chosen = await patched({"study_reminder_time": "18:30:45", "timezone": "Asia/Amman"})
    assert chosen.json()["study_reminder_time"] == "18:30:00"
    assert (await patched({"sounds_enabled": False})).json()["study_reminder_time"] == "18:30:00"
    assert (await patched({"study_reminder_time": "19:00"})).json()[
        "study_reminder_time"
    ] == "19:00:00"
    assert (await patched({"study_reminder_time": "19:00+03:00"})).status_code == 422
    assert (await patched({"study_reminder_time": None})).json()["study_reminder_time"] is None


async def test_a_body_without_reduce_motion_leaves_it_unchanged(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """Absence is not a request to reset, and an explicit `null` means the same as absence,
    exactly as for `sounds_enabled`: a student turning sounds off does not restate whether
    motion is reduced."""
    await _signed_in(api, identity)
    await api.patch("/v1/me/preferences", headers=bearer("token"), json={"reduce_motion": True})

    for body in ({"sounds_enabled": False}, {"preferred_language": "ar"}, {"reduce_motion": None}):
        response = await api.patch("/v1/me/preferences", headers=bearer("token"), json=body)
        assert response.status_code == 200, body
        assert response.json()["reduce_motion"] is True, body


@pytest.mark.parametrize("value", [None, "maybe", [], {}, "true", 1])
async def test_reduce_motion_validates_exactly_as_sounds_enabled_does(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, value: object
) -> None:
    """`reduce_motion` shares `sounds_enabled`'s declaration, `bool | None`: `null` is absence,
    a value that is not a boolean is a `422`, and the lenient forms Pydantic reads as a boolean
    (`"true"`, `1`) are read the same way for both."""
    await _signed_in(api, identity)

    motion = await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"reduce_motion": value}
    )
    sounds = await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"sounds_enabled": value}
    )

    assert motion.status_code == sounds.status_code
    assert motion.status_code == (422 if value in ("maybe", [], {}) else 200)


# ------------------------------------------------------- reference-entity display ---


async def test_a_curated_entity_displays_its_arabic_name_to_an_arabic_reader(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """§22.1: equal polish in both languages, resolved from the reader's own preference."""
    picked = await _catalogue(session)
    await _signed_in(api, identity)
    await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"preferred_language": "ar"}
    )
    response = await api.patch(
        "/v1/me/profile",
        headers=bearer("token"),
        json={**RESEARCHER, "university_id": str(picked.just)},
    )

    assert response.json()["me"]["university"]["name"] == "جامعة العلوم والتكنولوجيا الأردنية"
    # The name and the acknowledgement that names it are both Arabic.
    assert response.headers["content-language"] == "ar"


async def test_an_uncurated_entity_falls_back_to_its_english_name(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """A major typed before the catalogue existed has only the English its student typed, and
    showing it is the honest fallback: a blank loses the fact and a machine translation invents
    one."""
    await _signed_in(api, identity)
    await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"preferred_language": "ar"}
    )
    await _typed_before_the_catalogue(
        session, university="A College Nobody Curated", major="Underwater Basket Weaving"
    )

    me = await api.get("/v1/me", headers=bearer("token"))

    assert me.json()["major"]["name"] == "Underwater Basket Weaving"
    # The account names only the English fallback, so that is all it says.
    assert me.headers["content-language"] == "en"


async def test_an_account_naming_nothing_carries_no_content_language(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """`Content-Language` names the language of text the backend resolved. An account with no
    university or major holds none — ids, flags and the student's own words — so it names none,
    whatever the account's language."""
    await _signed_in(api, identity)
    preferences = await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"preferred_language": "ar"}
    )
    me = await api.get("/v1/me", headers=bearer("token"))

    assert "content-language" not in preferences.headers
    assert "content-language" not in me.headers


# --------------------------------------------------------------- DELETE /v1/me ---


async def test_deleting_the_account_hides_it_without_removing_it(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """§4.6's account soft delete, both halves.

    **Hidden**: the next request with the same token is refused with its own code, not
    silently re-provisioned into a second account. **Retained**: the row is still there,
    on the indefinite-retention posture the rest of the product already sets. There is
    no purge job anywhere in this backend.
    """
    await _signed_in(api, identity)

    deleted = await api.delete("/v1/me", headers=bearer("token"))
    assert deleted.status_code == 204

    after = await api.get("/v1/me", headers=bearer("token"))
    assert after.status_code == 403
    assert after.json()["error"]["code"] == ErrorCode.ACCOUNT_DELETED.value

    stored = (await session.execute(select(User))).scalars().one()
    assert stored.deleted_at is not None


async def test_deleting_twice_answers_204_and_does_not_move_the_instant(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """A retry is the same request, not a second decision. A client that lost the first
    answer to a timeout or a `5xx` sends the `DELETE` again; that retry is told the account
    is deleted — `204`, as the first was — rather than refused as a deleted account, and
    `deleted_at` still records when the student first asked. Every other route still
    refuses the account."""
    await _signed_in(api, identity)
    first_answer = await api.delete("/v1/me", headers=bearer("token"))
    assert first_answer.status_code == 204

    first = (await session.execute(select(User))).scalars().one().deleted_at
    again = await api.delete("/v1/me", headers=bearer("token"))
    await session.commit()
    second = (await session.execute(select(User))).scalars().one().deleted_at

    assert again.status_code == 204
    assert again.content == b""
    assert first is not None
    assert first == second

    refused = await api.get("/v1/me", headers=bearer("token"))
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == ErrorCode.ACCOUNT_DELETED.value


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/me/profile", {"display_name": "Lina"}),
        ("/v1/me/preferences", {"sounds_enabled": False}),
    ],
)
async def test_an_edit_that_waited_for_the_account_to_be_deleted_is_refused(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    path: str,
    body: dict[str, object],
) -> None:
    """The request read its account before the deletion committed; the edit is made on the row as
    it is once the lock is free."""
    student = uuid.UUID((await _signed_in(api, identity))["id"])

    async with database.session() as deletion:
        departing = await deletion.get(User, student, with_for_update={"key_share": True})
        assert departing is not None
        departing.deleted_at = datetime.now(UTC)
        editing = asyncio.create_task(api.patch(path, json=body, headers=bearer("token")))
        await until_waiting_on_a_lock(database)

    refused = await editing
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == ErrorCode.ACCOUNT_DELETED


async def test_a_deleted_account_is_not_re_provisioned(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> None:
    """The reason `find_by_identity` includes soft-deleted rows: resolving one to `None`
    would make the next authenticated request create a *second* account for the same
    identity, which is the opposite of hiding one."""
    await _signed_in(api, identity)
    await api.delete("/v1/me", headers=bearer("token"))

    await api.get("/v1/me", headers=bearer("token"))

    assert len((await session.execute(select(User))).scalars().all()) == 1


# --------------------------------------------- §6.2's gate, and its distinctness ---


async def test_an_unverified_account_may_sign_in(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """§6.2 is explicit: an unverified account may sign in and see the product shell.

    Folding the gate into the resolver would lock an unverified student out of their own
    settings — both wrong, and the opposite of what a verification nudge is for.
    """
    me = await _signed_in(api, identity, email_verified=False)

    assert me["email_verified"] is False


async def test_an_unverified_account_cannot_consume_credits(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """The Phase 3 verification item, exercised through the real dependency.

    No route consumes credits at this phase — the first is Phase 5's generation — so the
    gate is driven through a route mounted for this test on the same application. That
    is deliberately the *real* `require_credit_consumption`, resolved through the *real*
    principal: a unit call would prove the function raises, not that the dependency
    graph reaches it.
    """

    @api_app.post("/v1/test-only/consume")
    async def consume(principal: ConsumingPrincipalDep) -> dict[str, str]:
        return {"user_id": str(principal.user_id)}

    identity.issue("unverified", email="student@example.com", email_verified=False)
    identity.issue("verified", subject="other", email="other@example.com", email_verified=True)

    blocked = await api.post("/v1/test-only/consume", headers=bearer("unverified"))
    allowed = await api.post("/v1/test-only/consume", headers=bearer("verified"))

    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == ErrorCode.EMAIL_UNVERIFIED.value
    assert allowed.status_code == 200


def test_the_unverified_message_is_distinct_from_every_other_refusal() -> None:
    """§6.2: "with its own distinct, honest copy, separate from a usage-limit block".

    Asserted as a property of the copy rather than trusted to review: the whole point of
    the gate having its own code is that a student is not sent to the billing page to
    fix an unread email.
    """
    assert EMAIL_UNVERIFIED.en != UNAUTHENTICATED.en
    assert EMAIL_UNVERIFIED.ar != UNAUTHENTICATED.ar
    for text in (EMAIL_UNVERIFIED.en, EMAIL_UNVERIFIED.ar):
        assert "credit" not in text.lower()
        assert "upgrade" not in text.lower()


async def test_a_refusal_is_rendered_in_the_students_language(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """§22.1 applies to error paths too. The language is stashed the moment the user is
    resolved, so a refusal raised after that point reads in Arabic rather than falling
    back to `Accept-Language`."""
    await _signed_in(api, identity)
    await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"preferred_language": "ar"}
    )
    await api.delete("/v1/me", headers=bearer("token"))

    # The device asks for English; the account reads Arabic, and the response says which it got.
    response = await api.get("/v1/me", headers={**bearer("token"), "Accept-Language": "en"})

    assert response.json()["error"]["message"] == "تم حذف هذا الحساب."
    assert response.headers["content-language"] == "ar"


async def test_a_refusal_with_no_message_names_no_language(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """A refusal whose body has no `message` (`invalid_scope`) carries no text in any language,
    so it names none."""
    await _signed_in(api, identity)

    response = await api.patch(
        "/v1/me/preferences", headers=bearer("token"), json={"timezone": "Nowhere/Never"}
    )

    assert response.status_code == 422
    assert response.json()["error"]["message"] is None
    assert "content-language" not in response.headers


async def test_an_unauthenticated_refusal_falls_back_to_accept_language(
    api: httpx2.AsyncClient,
) -> None:
    """There is no account to read a preference from, so the header is the only signal
    there is — and English is the documented default when it says nothing usable."""
    arabic = await api.get("/v1/me", headers={"Accept-Language": "ar-JO,ar;q=0.9"})
    english = await api.get("/v1/me", headers={"Accept-Language": "en-GB"})

    assert arabic.json()["error"]["message"] == UNAUTHENTICATED.ar
    assert english.json()["error"]["message"] == UNAUTHENTICATED.en
    assert arabic.headers["content-language"] == "ar"
    assert english.headers["content-language"] == "en"
