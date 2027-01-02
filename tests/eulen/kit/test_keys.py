"""The keys of the Eulen Kit (§5.9): who may hold one, what ends it, how often it may be used, and
what its owner is shown about its use.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update

from eulen.accounts import kit_keys
from eulen.accounts.dependencies import STATE_ATTRIBUTE
from eulen.accounts.ledger import Purpose
from eulen.accounts.models import KitKey, User
from eulen.accounts.subscriptions import SubscriptionStatus, Tier
from eulen.analytics import account_export
from eulen.data.engine import Database
from eulen.kit.models import KitRequest
from eulen.observability.redaction import REDACTED
from eulen.worker import ACCOUNT_ROWS
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import answer, signed_in_fresh
from tests.eulen.analytics.test_account_export import entries, rows
from tests.eulen.chat.conftest import InlineQueue
from tests.eulen.kit.conftest import TOKEN, Kit, Subscribe
from tests.eulen.kit.test_answers import QUESTIONS, script_cards, script_draft, through_chat

KitFor = Callable[..., Awaitable[Kit]]
KEYS: Final = "/v1/kit/keys"
OWNER: Final = bearer(TOKEN)


async def created(api: httpx2.AsyncClient, **fields: Any) -> dict[str, Any]:
    response = await api.post(KEYS, json={"name": "Mine", **fields}, headers=OWNER)
    assert response.status_code == 201, response.text
    made: dict[str, Any] = response.json()
    return made


async def models(api: httpx2.AsyncClient, secret: str) -> httpx2.Response:
    """The cheapest thing a key can do."""
    return await api.get("/kit/v1/models", headers={"authorization": f"Bearer {secret}"})


def code_of(response: httpx2.Response) -> str:
    code = response.json()["error"]["code"]
    assert isinstance(code, str)
    return code


@pytest.fixture
async def owner(
    database: Database,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
) -> uuid.UUID:
    user_id = await signed_in_fresh(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)
    return user_id


class TestHoldingOne:
    async def test_the_secret_is_shown_once_and_never_kept(
        self, api: httpx2.AsyncClient, owner: uuid.UUID, database: Database
    ) -> None:
        made = await created(api, name="  Notes app  ")
        secret = made["secret"]
        assert secret.startswith(kit_keys.PREFIX)
        assert made["name"] == "Notes app"
        assert made["knows_me"] is False
        assert made["status"] == "active"
        assert made["last_four"] == secret[-4:]

        listed = await api.get(KEYS, headers=OWNER)
        assert "secret" not in listed.json()[0]
        assert secret not in listed.text
        async with database.session() as session:
            row = (await session.scalars(select(KitKey).where(KitKey.user_id == owner))).one()
        kept = repr({column.key: getattr(row, column.key) for column in KitKey.__table__.columns})
        assert secret not in kept
        assert secret.removeprefix(kit_keys.PREFIX) not in kept

    @pytest.mark.parametrize("header", ["authorization", "x-api-key"])
    async def test_it_works_in_the_header_either_protocol_uses(
        self, api: httpx2.AsyncClient, owner: uuid.UUID, header: str
    ) -> None:
        secret = (await created(api))["secret"]
        value = f"Bearer {secret}" if header == "authorization" else secret
        answered = await api.get("/kit/v1/models", headers={header: value})
        assert answered.status_code == 200, answered.text
        [key] = (await api.get(KEYS, headers=OWNER)).json()
        assert key["last_used_at"] is not None

    async def test_an_idle_account_cannot_make_one(
        self, api: httpx2.AsyncClient, identity: StubIdentityProvider
    ) -> None:
        await signed_in_fresh(api, identity, TOKEN)
        refused = await api.post(KEYS, json={"name": "Mine"}, headers=OWNER)
        assert refused.status_code == 403
        assert code_of(refused) == "not_entitled"
        assert (await api.get(KEYS, headers=OWNER)).json() == []

    @pytest.mark.parametrize(
        "fields",
        [
            {"name": "  "},
            {"name": "x" * (kit_keys.MAX_NAME_CHARACTERS + 1)},
            {"expires_at": "2020-01-01T00:00:00Z"},
            {"expires_at": "2099-01-01T00:00:00"},
            {"secret": "mine"},
        ],
    )
    async def test_a_request_that_makes_no_sense_is_refused(
        self, api: httpx2.AsyncClient, owner: uuid.UUID, fields: dict[str, Any]
    ) -> None:
        refused = await api.post(KEYS, json={"name": "Mine", **fields}, headers=OWNER)
        assert refused.status_code == 422

    async def test_another_accounts_key_is_not_there(
        self, api: httpx2.AsyncClient, owner: uuid.UUID, identity: StubIdentityProvider
    ) -> None:
        made = await created(api)
        await signed_in_fresh(api, identity, "other")
        path = f"{KEYS}/{made['id']}"
        for response in (
            await api.patch(path, json={"name": "Theirs"}, headers=bearer("other")),
            await api.delete(path, headers=bearer("other")),
            await api.get(f"/v1/kit/usage?key_id={made['id']}", headers=bearer("other")),
        ):
            assert response.status_code == 404
        assert (await models(api, made["secret"])).status_code == 200


class TestHowMany:
    async def test_ten_that_work(
        self, api: httpx2.AsyncClient, owner: uuid.UUID, database: Database
    ) -> None:
        made = [await created(api, name=str(n)) for n in range(kit_keys.MAX_ACTIVE_KEYS)]
        refused = await api.post(KEYS, json={"name": "One more"}, headers=OWNER)
        assert refused.status_code == 409
        assert code_of(refused) == "kit_key_limit"

        # One that ended makes room, and does not come back once its place is taken.
        async with database.session() as session:
            await session.execute(
                update(KitKey)
                .where(KitKey.id == uuid.UUID(made[0]["id"]))
                .values(expires_at=datetime.now(UTC) - timedelta(hours=1))
            )
        await created(api, name="One more")
        back = await api.patch(f"{KEYS}/{made[0]['id']}", json={"expires_at": None}, headers=OWNER)
        assert code_of(back) == "kit_key_limit"

        await api.delete(f"{KEYS}/{made[1]['id']}", headers=OWNER)
        back = await api.patch(f"{KEYS}/{made[0]['id']}", json={"expires_at": None}, headers=OWNER)
        assert back.status_code == 200
        assert back.json()["status"] == "active"


class TestEndingOne:
    async def test_revoking_is_at_once_and_for_good(
        self, api: httpx2.AsyncClient, owner: uuid.UUID
    ) -> None:
        made = await created(api)
        path = f"{KEYS}/{made['id']}"
        for _ in range(2):
            revoked = await api.delete(path, headers=OWNER)
            assert revoked.status_code == 200
            assert revoked.json()["status"] == "revoked"
        refused = await models(api, made["secret"])
        assert refused.status_code == 401
        assert code_of(refused) == "kit_key_invalid"
        assert (await api.patch(path, json={"name": "Back"}, headers=OWNER)).status_code == 404
        [key] = (await api.get(KEYS, headers=OWNER)).json()
        assert key["status"] == "revoked"

    async def test_it_stops_at_its_end_and_a_later_one_starts_it_again(
        self, api: httpx2.AsyncClient, owner: uuid.UUID, database: Database
    ) -> None:
        made = await created(api, expires_at="2099-01-01T00:00:00Z")
        async with database.session() as session:
            await session.execute(
                update(KitKey).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
            )
        refused = await models(api, made["secret"])
        assert refused.status_code == 401
        assert code_of(refused) == "kit_key_expired"
        assert (await api.get(KEYS, headers=OWNER)).json()[0]["status"] == "expired"

        await api.patch(f"{KEYS}/{made['id']}", json={"expires_at": None}, headers=OWNER)
        assert (await models(api, made["secret"])).status_code == 200

    async def test_a_plan_without_the_kit_pauses_it_and_a_plan_with_it_brings_it_back(
        self, api: httpx2.AsyncClient, owner: uuid.UUID, subscribe: Subscribe
    ) -> None:
        made = await created(api)
        for tier, status in (
            (Tier.IDLE, SubscriptionStatus.ACTIVE),
            (Tier.PLUS, SubscriptionStatus.PAUSED),
        ):
            await subscribe(owner, tier, status)
            refused = await models(api, made["secret"])
            assert refused.status_code == 403
            assert code_of(refused) == "kit_key_paused"
            [key] = (await api.get(KEYS, headers=OWNER)).json()
            assert key["status"] == "paused"

        await subscribe(owner, Tier.PRO)
        assert (await models(api, made["secret"])).status_code == 200

    async def test_an_idle_account_can_still_revoke_one(
        self, api: httpx2.AsyncClient, owner: uuid.UUID, subscribe: Subscribe
    ) -> None:
        made = await created(api)
        await subscribe(owner, Tier.IDLE)
        revoked = await api.delete(f"{KEYS}/{made['id']}", headers=OWNER)
        assert revoked.json()["status"] == "revoked"

    async def test_deleting_the_account_ends_them_all(
        self, api: httpx2.AsyncClient, owner: uuid.UUID, database: Database
    ) -> None:
        made = await created(api)
        deleted = await api.delete("/v1/me", headers=OWNER)
        assert deleted.status_code < 300, deleted.text
        assert (await models(api, made["secret"])).status_code == 401
        async with database.session() as session:
            row = await session.get_one(KitKey, uuid.UUID(made["id"]))
        assert row.revoked_at is not None

    async def test_an_account_whose_address_is_not_verified_cannot_use_one(
        self, api: httpx2.AsyncClient, owner: uuid.UUID, database: Database
    ) -> None:
        made = await created(api)
        async with database.session() as session:
            await session.execute(
                update(User).where(User.id == owner).values(email_verified_at=None)
            )
        refused = await models(api, made["secret"])
        assert refused.status_code == 403
        assert code_of(refused) == "email_unverified"


@pytest.mark.parametrize(
    "secret",
    [
        "",
        "not-a-key",
        kit_keys.PREFIX,
        kit_keys.PREFIX + "x" * 43,
        kit_keys.PREFIX + "x" * 5000,
        kit_keys.PREFIX + "é" * 43,
    ],
)
async def test_what_is_no_key_is_told_only_that(api: httpx2.AsyncClient, secret: str) -> None:
    refused = await api.get("/kit/v1/models", headers=[(b"x-api-key", secret.encode())])
    assert refused.status_code == 401
    assert code_of(refused) == "kit_key_invalid"


class TestHowOften:
    async def test_each_key_and_then_the_account(
        self, api: httpx2.AsyncClient, api_app: FastAPI, owner: uuid.UUID
    ) -> None:
        runtime = getattr(api_app.state, STATE_ATTRIBUTE)
        settings = runtime.settings.model_copy(
            update={
                "kit_rate_limit_per_key_per_minute": 3,
                "kit_rate_limit_per_account_per_minute": 5,
            }
        )
        setattr(api_app.state, STATE_ATTRIBUTE, replace(runtime, settings=settings))
        first, second = [(await created(api, name=name))["secret"] for name in "ab"]

        assert [(await models(api, first)).status_code for _ in range(4)] == [200, 200, 200, 429]
        refused = await models(api, first)
        assert code_of(refused) == "rate_limited"
        assert int(refused.headers["retry-after"]) > 0
        # What the first key was refused was not counted against the account.
        assert [(await models(api, second)).status_code for _ in range(3)] == [200, 200, 429]
        # The app is not slowed by it.
        assert (await api.get("/v1/me", headers=OWNER)).status_code == 200


class TestUsage:
    async def test_it_counts_shares_and_failures_and_holds_no_words(
        self, kit: Kit, api: httpx2.AsyncClient
    ) -> None:
        await through_chat(kit, "eulen", QUESTIONS["en"])
        script_draft(kit, "Cells", "They divide.")
        await through_chat(kit, "eulen-writer", "Write about cells")
        kit.model.answers.clear()
        script_cards(kit, "quiz")
        await through_chat(kit, "eulen-quiz", "Notes: one cell becomes two when it divides.")
        kit.model.refuses = True
        failed = await kit.http.post(
            "/kit/v1/chat/completions",
            json={"model": "eulen", "messages": [{"role": "user", "content": "Secretword?"}]},
            headers=kit.headers,
        )
        assert failed.status_code == 503

        response = await api.get("/v1/kit/usage?days=30", headers=OWNER)
        assert response.status_code == 200, response.text
        used = response.json()
        assert used["total"]["requests"] == 4
        assert used["total"]["failures"] == 1
        assert used["total"]["share"] > 0
        by_experience = {each["experience"]: each for each in used["experiences"]}
        assert by_experience["eulen"]["requests"] == 2
        for name in ("eulen", "eulen-writer", "eulen-quiz"):
            assert by_experience[name]["share"] > 0, name
        [key] = used["keys"]
        assert key["key_id"] == str(kit.key_id)
        assert len(used["by_day"]) == 30
        assert sum(day["requests"] for day in used["by_day"]) == 4
        [failure] = used["latest_failures"]
        assert failure["code"] == "provider_unavailable"
        assert failure["reference"]
        assert "Secretword" not in response.text

    async def test_what_was_refused_before_it_began_is_no_failure(
        self, kit: Kit, api: httpx2.AsyncClient
    ) -> None:
        async def refused(model: str, **extra: Any) -> httpx2.Response:
            asked = [{"role": "user", "content": QUESTIONS["en"]}]
            return await kit.http.post(
                "/kit/v1/chat/completions",
                json={"model": model, "messages": asked, **extra},
                headers=kit.headers,
            )

        kit.model.gate = asyncio.Event()
        for _ in range(3):
            await kit.openai.responses.create(model="eulen", input=QUESTIONS["en"], background=True)
        for model in ("eulen", "eulen-writer"):
            waits = await refused(model)
            assert waits.status_code == 429
            assert waits.json()["error"]["code"] == "too_many_actions"
            assert 0 < int(waits.headers["retry-after"]) <= 60
            assert "x-should-retry" not in waits.headers
        assert (await refused("eulen", reasoning_effort="medium")).status_code == 400
        kit.model.gate.set()
        await InlineQueue.settle()
        kit.model.answers.clear()
        kit.model.say(Purpose.AGENT_TASK.value, *[answer("not json")] * 9)
        assert (await refused("eulen-quiz")).status_code >= 400

        used = (await api.get("/v1/kit/usage", headers=OWNER)).json()
        assert used["total"]["requests"] == 7
        assert used["total"]["failures"] == len(used["latest_failures"]) == 1
        assert used["latest_failures"][0]["experience"] == "eulen-quiz"

    async def test_one_key_at_a_time(self, kit: Kit, api: httpx2.AsyncClient) -> None:
        other = await created(api, name="Other")
        await through_chat(kit, "eulen", QUESTIONS["ar"])
        mine = (await api.get(f"/v1/kit/usage?key_id={kit.key_id}", headers=OWNER)).json()
        theirs = (await api.get(f"/v1/kit/usage?key_id={other['id']}", headers=OWNER)).json()
        assert mine["total"]["requests"] == 1
        assert theirs["total"]["requests"] == 0
        assert len(theirs["by_day"]) == 7

    async def test_only_the_two_periods(self, kit: Kit, api: httpx2.AsyncClient) -> None:
        assert (await api.get("/v1/kit/usage?days=8", headers=OWNER)).status_code == 422

    async def test_a_request_holds_no_words(self, kit: Kit) -> None:
        await through_chat(kit, "eulen", "Secretword?")
        async with kit.runtime.database.session() as session:
            row = (await session.scalars(select(KitRequest))).one()
        kept = repr({c.key: getattr(row, c.key) for c in KitRequest.__table__.columns})
        assert "Secretword" not in kept


class TestTurnedOff:
    @pytest.fixture
    def api_settings(self, api_settings: Any) -> Any:
        return api_settings.model_copy(update={"kit_enabled": False})

    async def test_there_is_no_kit(
        self,
        api: httpx2.AsyncClient,
        owner: uuid.UUID,
    ) -> None:
        assert (await api.get(KEYS, headers=OWNER)).status_code == 404
        assert (await api.post(KEYS, json={"name": "Mine"}, headers=OWNER)).status_code == 404
        assert (await api.get("/v1/kit/usage", headers=OWNER)).status_code == 404
        assert (await models(api, kit_keys.PREFIX + "x" * 43)).status_code == 404
        mine = (await api.get("/v1/capabilities", headers=OWNER)).json()
        assert mine["capabilities"]["kit"] is False
        plans = (await api.get("/v1/plans")).json()
        assert {row["kit"] for row in plans["tiers"].values()} == {False}


async def test_an_export_holds_the_keys_and_their_use_and_no_secret(kit: Kit) -> None:
    await through_chat(kit, "eulen", QUESTIONS["en"])

    async with kit.runtime.database.session() as session:
        archive = await account_export.assemble(session, kit.user_id, ACCOUNT_ROWS)
    files = entries(archive.as_zip())

    [key] = rows(files["kit_keys.jsonl"])
    assert key["name"] == "Tests"
    assert key["secret_hash"] == REDACTED
    [asked] = rows(files["kit_requests.jsonl"])
    assert asked["experience"] == "eulen"
    assert asked["kit_key_id"] == str(kit.key_id), "which key it was is no secret"
    assert "request_seal" not in asked
    # What was asked is the person's own, and is in their archive with every other conversation.
    assert QUESTIONS["en"] in files["messages.jsonl"].decode()
    assert kit.secret not in "".join(each.decode("utf-8", "replace") for each in files.values())
