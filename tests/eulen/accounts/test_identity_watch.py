"""The scheduled watch on the identity provider's published keys (§5.2, §24.4).

The provider rotates its signing keys inside its own container, from state this deployment cannot
see, so what the backend can hold to account is the document the provider publishes — the same
one the verifier fetches. These tests pin the shapes the watch refuses, and that a failure leaves
the schedule intact.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from sqlalchemy import select

from config.base import AppSettings
from eulen.accounts.jobs import (
    MAX_PUBLISHED_KEYS,
    WATCH_IDENTITY,
    WATCH_INTERVAL,
    IdentityWatchError,
    ensure_accounts_schedules,
    inspect_key_set,
    watch_identity_provider,
)
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork
from eulen.security.jobs import CONTEXT_DATABASE, CONTEXT_HTTP, CONTEXT_SETTINGS

JWKS_URL = "https://auth.test/.well-known/jwks.json"


def _rsa_key(kid: str | None) -> dict[str, Any]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk: dict[str, Any] = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    jwk.update(use="sig", alg="RS256")
    if kid is not None:
        jwk["kid"] = kid
    return jwk


def _ec_key(kid: str) -> dict[str, Any]:
    key = ec.generate_private_key(ec.SECP256R1())
    jwk: dict[str, Any] = jwt.algorithms.ECAlgorithm.to_jwk(key.public_key(), as_dict=True)
    return {**jwk, "kid": kid, "use": "sig", "alg": "ES256"}


def test_a_healthy_key_set_is_fit_to_verify_with() -> None:
    assert inspect_key_set({"keys": [_ec_key("active"), _ec_key("pending")]}) == []
    assert inspect_key_set({"keys": [_rsa_key("one")]}) == []


@pytest.mark.parametrize(
    "document",
    [None, [], {}, {"keys": []}, {"keys": "nope"}],
    ids=["none", "list", "empty-object", "empty-keys", "keys-not-a-list"],
)
def test_a_key_set_with_nothing_in_it_is_refused(document: object) -> None:
    assert inspect_key_set(document) == [
        "the key set is empty or malformed: no token can be verified"
    ]


def test_a_key_set_of_only_symmetric_keys_leaves_nothing_the_verifier_accepts() -> None:
    """GoTrue's default signs HS256 and publishes no usable key; the watch names that outcome."""
    problems = inspect_key_set({"keys": [{"kty": "oct", "alg": "HS256", "kid": "legacy"}]})

    assert any("no key in the set is one the verifier accepts" in item for item in problems)


def test_a_key_the_verifier_would_not_use_does_not_count() -> None:
    encryption_only = {**_rsa_key("enc"), "alg": "RSA-OAEP", "use": "enc"}

    assert inspect_key_set({"keys": [encryption_only, _ec_key("sig")]}) == []


def test_a_key_with_no_kid_cannot_be_named_by_a_token() -> None:
    problems = inspect_key_set({"keys": [_rsa_key(None), _ec_key("fine")]})

    assert problems == ["a RS256 key has no kid, so no token can name it"]


def test_a_kid_published_twice_is_reported() -> None:
    problems = inspect_key_set({"keys": [_ec_key("same"), _ec_key("same")]})

    assert problems == ["kids published more than once: ['same']"]


def test_a_key_set_that_stopped_retiring_keys_is_reported() -> None:
    keys = [_ec_key(f"k{index}") for index in range(MAX_PUBLISHED_KEYS + 1)]

    problems = inspect_key_set({"keys": keys})

    assert len(problems) == 1
    assert "retirement has stopped" in problems[0]


def test_a_key_set_at_the_rotations_ceiling_is_healthy() -> None:
    assert inspect_key_set({"keys": [_ec_key(f"k{i}") for i in range(MAX_PUBLISHED_KEYS)]}) == []


@pytest.mark.parametrize("member", ["d", "p", "q", "dp", "dq", "qi", "k"])
def test_private_key_material_in_a_public_document_is_reported_as_a_compromise(member: str) -> None:
    leaking = {**_ec_key("leaky"), member: "c2VjcmV0"}

    problems = inspect_key_set({"keys": [leaking, _ec_key("clean")]})

    assert len(problems) == 1
    assert "publishes private members" in problems[0]
    assert "treat the key as compromised" in problems[0]
    assert "c2VjcmV0" not in problems[0], "the finding must not repeat the secret it found"


# --------------------------------------------------------------------------- the job ---


def _context(
    database: Database,
    settings: AppSettings,
    respond: Any,
) -> dict[str, Any]:
    return {
        CONTEXT_DATABASE: database,
        CONTEXT_SETTINGS: settings,
        CONTEXT_HTTP: httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    }


async def _scheduled(database: Database) -> list[DueWork]:
    async with database.session() as session:
        return list(
            (await session.execute(select(DueWork).where(DueWork.kind == WATCH_IDENTITY)))
            .scalars()
            .all()
        )


@pytest.fixture
def configured(database_settings: AppSettings) -> AppSettings:
    return database_settings.model_copy(update={"identity_jwks_url": JWKS_URL})


async def test_a_healthy_provider_is_inspected_and_the_next_look_is_scheduled(
    database: Database, configured: AppSettings
) -> None:
    requested: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requested.append(str(request.url))
        return httpx2.Response(200, json={"keys": [_ec_key("active"), _ec_key("pending")]})

    started = datetime.now(UTC)
    outcome = await watch_identity_provider(_context(database, configured, respond))

    assert outcome == "2 keys published"
    assert requested == [JWKS_URL]
    rows = await _scheduled(database)
    assert len(rows) == 1
    assert rows[0].next_run_at >= started + WATCH_INTERVAL


async def test_an_unreachable_provider_fails_the_job_and_keeps_the_schedule(
    database: Database, configured: AppSettings
) -> None:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503)

    with pytest.raises(IdentityWatchError, match="could not be fetched: HTTPStatusError"):
        await watch_identity_provider(_context(database, configured, respond))

    assert len(await _scheduled(database)) == 1


async def test_a_body_that_is_not_json_fails_the_job(
    database: Database, configured: AppSettings
) -> None:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text="<html>maintenance</html>")

    with pytest.raises(IdentityWatchError, match="could not be fetched"):
        await watch_identity_provider(_context(database, configured, respond))


async def test_a_leaking_key_set_fails_the_job_without_repeating_the_secret(
    database: Database, configured: AppSettings
) -> None:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"keys": [{**_ec_key("leaky"), "d": "c2VjcmV0"}]})

    with pytest.raises(IdentityWatchError) as raised:
        await watch_identity_provider(_context(database, configured, respond))

    assert "private members" in str(raised.value)
    assert "c2VjcmV0" not in str(raised.value)


async def test_a_deployment_with_no_provider_is_not_a_failure(
    database: Database, database_settings: AppSettings
) -> None:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("nothing may be fetched when no provider is configured")

    outcome = await watch_identity_provider(_context(database, database_settings, respond))

    assert outcome == "no identity provider configured"
    assert len(await _scheduled(database)) == 1


async def test_the_dispatcher_seeds_the_watch_once(database: Database) -> None:
    now = datetime.now(UTC)
    await ensure_accounts_schedules(database, now)
    await ensure_accounts_schedules(database, now)

    rows = await _scheduled(database)
    assert len(rows) == 1
    assert rows[0].reference == WATCH_IDENTITY
    assert rows[0].owner_user_id is None, "a system-owned row (§24.4)"
