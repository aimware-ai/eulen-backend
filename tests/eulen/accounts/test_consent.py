"""What an account agrees to: when it is asked, what is recorded, and what waits for it (§5.7)."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx2
import pytest
from sqlalchemy import insert, select

from eulen.accounts import consent
from eulen.accounts.copy import CONSENT_REQUIRED
from eulen.accounts.models import Consent, Language, User
from eulen.data.engine import Database
from tests.conftest import StubIdentityProvider, bearer

AGREED: dict[str, Any] = {
    "version": consent.VERSION.isoformat(),
    "language": "ar",
    "terms": True,
    "privacy_policy": True,
    "processing_abroad": True,
    "adult": True,
}


async def _records(database: Database) -> list[Consent]:
    async with database.session() as session:
        return list((await session.execute(select(Consent).order_by(Consent.version))).scalars())


async def _accepted_earlier(database: Database, user_id: str, version: date) -> datetime:
    """Leave the account as one that accepted `version` when that was in force."""
    at = datetime.now(UTC) - timedelta(days=30)
    async with database.session() as session:
        await session.execute(
            insert(Consent).values(
                user_id=uuid.UUID(user_id),
                version=version,
                language=Language.EN,
                terms=True,
                privacy_policy=True,
                processing_abroad=True,
                adult=True,
                accepted_at=at,
            )
        )
    return at


async def test_a_new_account_is_asked_and_agreeing_opens_it(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> None:
    identity.issue("new", agreed=False)
    before = datetime.now(UTC)

    asked = (await api.get("/v1/me", headers=bearer("new"))).json()
    assert asked["consent"] == {
        "required": True,
        "reason": "not_given",
        "version": consent.VERSION.isoformat(),
        "accepted_version": None,
        "accepted_at": None,
    }
    refused = await api.post("/v1/threads", headers=bearer("new"), json={})
    assert refused.status_code == 403
    assert refused.json()["error"] == {
        "code": "consent_required",
        "message": CONSENT_REQUIRED.en,
        "details": {"reason": "not_given", "version": consent.VERSION.isoformat()},
    }

    given = await api.post("/v1/me/consent", headers=bearer("new"), json=AGREED)
    assert given.status_code == 200
    assert given.json()["required"] is False
    assert given.json()["accepted_version"] == consent.VERSION.isoformat()
    assert (await api.get("/v1/me", headers=bearer("new"))).json()["consent"] == given.json()
    assert (await api.post("/v1/threads", headers=bearer("new"), json={})).status_code < 300

    (record,) = await _records(database)
    assert (str(record.user_id), record.version) == (asked["id"], consent.VERSION)
    # The language the texts were shown in, not the account's own.
    assert (asked["preferred_language"], record.language) == ("en", Language.AR)
    assert record.terms and record.privacy_policy and record.processing_abroad and record.adult
    assert before <= record.accepted_at <= datetime.now(UTC)


async def test_agreeing_again_leaves_the_first_record(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> None:
    identity.issue("new", agreed=False)
    await api.get("/v1/me", headers=bearer("new"))

    answers = await asyncio.gather(
        *(api.post("/v1/me/consent", headers=bearer("new"), json=AGREED) for _ in range(3))
    )
    later = await api.post(
        "/v1/me/consent", headers=bearer("new"), json=AGREED | {"language": "en"}
    )

    assert {answer.status_code for answer in answers} == {200}
    assert {answer.json()["accepted_at"] for answer in (*answers, later)} == {
        later.json()["accepted_at"]
    }
    (record,) = await _records(database)
    assert record.language is Language.AR


async def test_an_account_that_accepted_an_older_version_is_asked_again(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> None:
    """The older record stays beside the new one: it is what they had agreed to until then."""
    identity.issue("known", agreed=False)
    me = (await api.get("/v1/me", headers=bearer("known"))).json()
    older = consent.VERSION - timedelta(days=1)
    await _accepted_earlier(database, me["id"], older)

    asked = (await api.get("/v1/me", headers=bearer("known"))).json()["consent"]
    assert (asked["required"], asked["reason"]) == (True, "outdated")
    assert asked["accepted_version"] == older.isoformat()
    refused = await api.post("/v1/threads", headers=bearer("known"), json={})
    assert refused.json()["error"]["details"]["reason"] == "outdated"

    given = await api.post("/v1/me/consent", headers=bearer("known"), json=AGREED)
    assert given.json()["required"] is False
    assert [record.version for record in await _records(database)] == [older, consent.VERSION]


async def test_a_version_newer_than_this_release_knows_is_still_consent(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> None:
    """What a rolled-back release finds about somebody who accepted while its successor ran."""
    identity.issue("ahead", agreed=False)
    me = (await api.get("/v1/me", headers=bearer("ahead"))).json()
    await _accepted_earlier(database, me["id"], consent.VERSION + timedelta(days=1))

    assert (await api.get("/v1/me", headers=bearer("ahead"))).json()["consent"]["required"] is False


async def test_a_version_that_is_not_in_force_cannot_be_accepted(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> None:
    identity.issue("new", agreed=False)
    await api.get("/v1/me", headers=bearer("new"))
    stale = AGREED | {"version": (consent.VERSION - timedelta(days=1)).isoformat()}

    refused = await api.post("/v1/me/consent", headers=bearer("new"), json=stale)

    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "consent_version_outdated"
    assert refused.json()["error"]["details"] == {"version": consent.VERSION.isoformat()}
    assert await _records(database) == []


@pytest.mark.parametrize("statement", ["terms", "privacy_policy", "processing_abroad", "adult"])
async def test_every_statement_has_to_be_made(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database, statement: str
) -> None:
    identity.issue("new", agreed=False)
    await api.get("/v1/me", headers=bearer("new"))
    unsaid = {key: value for key, value in AGREED.items() if key != statement}

    for body in (unsaid, AGREED | {statement: False}):
        refused = await api.post("/v1/me/consent", headers=bearer("new"), json=body)
        assert refused.status_code == 422
    assert await _records(database) == []


async def test_a_person_who_does_not_agree_can_read_choose_a_language_and_leave(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    identity.issue("new", agreed=False)

    assert (await api.get("/v1/threads", headers=bearer("new"))).status_code == 200
    chosen = await api.patch(
        "/v1/me/preferences", headers=bearer("new"), json={"preferred_language": "ar"}
    )
    assert chosen.json()["preferred_language"] == "ar"
    refused = await api.post("/v1/threads", headers=bearer("new"), json={})
    assert refused.json()["error"]["message"] == CONSENT_REQUIRED.ar
    assert (await api.delete("/v1/me", headers=bearer("new"))).status_code == 204


@pytest.mark.parametrize(
    "patch",
    [
        {"study_reminder_time": "18:00:00"},
        {"web_search_enabled": True},
        {"web_search_enabled": None},
        {"web_search_enabled": False, "auto_resume": True},
        {"preferred_language": "ar", "auto_resume": True},
    ],
)
async def test_nothing_that_needs_agreement_is_set_before_consent(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    patch: dict[str, Any],
) -> None:
    identity.issue("new", agreed=False)
    allowed = {"preferred_language": "en", "timezone": "Asia/Amman"}
    set_first = await api.patch("/v1/me/preferences", headers=bearer("new"), json=allowed)
    assert set_first.json()["timezone"] == "Asia/Amman"

    refused = await api.patch("/v1/me/preferences", headers=bearer("new"), json=patch)

    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "consent_required"
    assert (await api.get("/v1/me", headers=bearer("new"))).json()["preferred_language"] == "en"
    async with database.session() as session:
        assert await session.scalar(select(User.web_search_chosen)) is False


@pytest.mark.parametrize("beside", [{}, {"preferred_language": "ar", "timezone": "Asia/Amman"}])
async def test_web_search_can_be_kept_off_before_consent(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    beside: dict[str, Any],
) -> None:
    """It only narrows what Eulen does, so it needs no agreement."""
    identity.issue("new", agreed=False)

    kept = await api.patch(
        "/v1/me/preferences", headers=bearer("new"), json={"web_search_enabled": False, **beside}
    )

    assert kept.status_code == 200, kept.text
    assert (kept.json()["consent"]["required"], kept.json()["web_search_enabled"]) == (True, False)
    async with database.session() as session:
        assert await session.scalar(select(User.web_search_chosen)) is True


async def test_a_person_who_does_not_agree_still_sees_diagrams_and_citations(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """The two `POST`s that show existing work rather than change it."""
    identity.issue("new", agreed=False)
    chart = {"type": "bar", "labels": ["a"], "series": [{"name": "n", "values": [1]}]}

    drawn = await api.post(
        "/v1/diagrams/preview",
        headers=bearer("new"),
        json={"format": "chart", "spec": json.dumps(chart)},
    )
    cited = await api.post(
        "/v1/references/citations",
        headers=bearer("new"),
        json={"item_ids": [str(uuid.uuid4())], "style": "apa", "language": "en"},
    )

    assert drawn.status_code == 200, drawn.text
    assert cited.json() == {"citations": []}


async def test_a_deleted_account_is_told_it_is_deleted_not_asked_to_agree(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    identity.issue("gone", agreed=False)
    await api.delete("/v1/me", headers=bearer("gone"))

    refused = await api.post("/v1/me/consent", headers=bearer("gone"), json=AGREED)

    assert refused.json()["error"]["code"] == "account_deleted"
