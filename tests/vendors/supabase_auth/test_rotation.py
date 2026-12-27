"""What the rotation must be true of, proved on the pure logic rather than argued in a comment.

Each test here names the property it holds: the claims Apple requires, the overlap that keeps tokens
already issued verifiable, the private material that must not outlive a key's signing life, the
audit trail that must not carry material, the rollback that must leave a deployment as it was, and
the alarms that make a missed rotation a failing check rather than a discovery at sign-in time.
"""

from __future__ import annotations

import asyncio
import base64
import json
import platform
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import httpx2
import jwt
import pytest
import sentry_sdk
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from vendors.supabase_auth.rotation import apple, keys, rotate
from vendors.supabase_auth.rotation.store import Store

NOW = 1_800_000_000
DAY = 86_400
ROOT = Path(__file__).resolve().parents[3]
"""The repository root: this file is `tests/vendors/supabase_auth/`, three directories down."""


def generate_team_key() -> bytes:
    return ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


@pytest.fixture
def team_key(tmp_path: Path) -> Path:
    path = tmp_path / "apple_team_key.p8"
    path.write_bytes(generate_team_key())
    return path


@pytest.fixture
def policy(team_key: Path) -> rotate.Policy:
    return rotate.Policy(
        jwks_url="http://identity.test/.well-known/jwks.json",
        apple_team_id="TEAM123456",
        apple_key_id="KEY1234567",
        apple_client_id="eulen.web",
        apple_team_key_file=str(team_key),
        legacy_hmac_file="",
        key_lifetime_seconds=90 * DAY,
        propagation_seconds=600,
        overlap_seconds=keys.overlap_seconds(
            access_token_lifetime=3600, jwks_cache_ttl=600, clock_skew=60
        ),
        apple_lifetime_seconds=30 * DAY,
        apple_renew_before_seconds=7 * DAY,
        apple_alarm_before_seconds=2 * DAY,
    )


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(base=tmp_path / "identity")


@pytest.fixture(autouse=True)
def _asked_again_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rotate, "PROBE_INTERVAL", 0.0)


class DocumentProbe:
    """Answers as GoTrue would after a reload: the JWKS is the document the tool wrote."""

    def __init__(self, store: Store, extra: list[dict[str, Any]] | None = None) -> None:
        self._store = store
        self._extra = extra or []

    async def jwks(self) -> list[dict[str, Any]]:
        raw = self._store.read_config().get(rotate.JWT_KEYS_VARIABLE)
        published = json.loads(raw) if raw is not None else []
        return [*published, *self._extra]


class BlindProbe:
    """Never sees the new key, which is what a deployment that did not reload looks like."""

    async def jwks(self) -> list[dict[str, Any]]:
        return []


def published_kids(store: Store, extra: list[dict[str, Any]] | None = None) -> set[str]:
    """The key ids the provider would be publishing, for a test that is not in a running loop."""
    raw = store.read_config().get(rotate.JWT_KEYS_VARIABLE)
    published = json.loads(raw) if raw is not None else []
    return rotate.published_kids([*published, *(extra or [])])


def state_keys(store: Store) -> list[keys.SigningKey]:
    return [keys.from_state(entry) for entry in store.load_state()["keys"]]


def keys_only(outcome: rotate.Outcome) -> list[str]:
    """The steps that concern the signing keys, since an expired Apple secret renews on any run."""
    return [step.action for step in outcome.steps if step.action != "apple-renewed"]


# ------------------------------------------------------------------------------------ Apple secret


def test_the_client_secret_carries_exactly_what_apple_documents(team_key: Path) -> None:
    secret = apple.mint(
        team_key.read_bytes(),
        team_id="TEAM123456",
        key_id="KEY1234567",
        client_id="eulen.web",
        lifetime_seconds=30 * DAY,
        issued_at=NOW,
    )
    header = jwt.get_unverified_header(secret.token)
    claims = jwt.decode(secret.token, options={"verify_signature": False})
    assert header["alg"] == "ES256"
    assert header["kid"] == "KEY1234567"
    assert claims["iss"] == "TEAM123456"
    assert claims["sub"] == "eulen.web"
    assert claims["aud"] == apple.AUDIENCE
    assert claims["iat"] == NOW
    assert claims["exp"] - claims["iat"] == 30 * DAY
    assert secret.expires_at == NOW + 30 * DAY
    # The same check Apple makes: the team key's public half must verify the signature.
    public = (
        serialization.load_pem_private_key(team_key.read_bytes(), password=None)
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    assert (
        jwt.decode(
            secret.token,
            public,
            algorithms=["ES256"],
            audience=apple.AUDIENCE,
            # The mint is pinned to a fixed moment, which the clock on the wall passes.
            options={"verify_iat": False, "verify_exp": False},
        )["sub"]
        == "eulen.web"
    )


def test_a_client_secret_is_checked_the_way_apple_checks_it(team_key: Path) -> None:
    """Apple cannot be asked in advance, so the mint is checked here, before it is written.

    Each of these is a way a mint could be wrong that would stop sign-ins the moment the provider
    reloaded: another key, another team, another client, or a life that has already run out.
    """
    secret = apple.mint(
        team_key.read_bytes(),
        team_id="TEAM123456",
        key_id="KEY1234567",
        client_id="eulen.web",
        lifetime_seconds=30 * DAY,
        issued_at=NOW,
    )
    assert (
        apple.verify(
            secret,
            team_key.read_bytes(),
            team_id="TEAM123456",
            client_id="eulen.web",
            now=NOW,
        )
        == []
    )
    assert apple.verify(
        secret, generate_team_key(), team_id="TEAM123456", client_id="eulen.web", now=NOW
    ), "another key must be refused"
    assert apple.verify(
        secret, team_key.read_bytes(), team_id="OTHER", client_id="eulen.web", now=NOW
    ), "another team must be refused"
    assert apple.verify(
        secret, team_key.read_bytes(), team_id="TEAM123456", client_id="other.web", now=NOW
    ), "another client must be refused"
    assert apple.verify(
        secret,
        team_key.read_bytes(),
        team_id="TEAM123456",
        client_id="eulen.web",
        now=NOW + 31 * DAY,
    ), "an expired secret must be refused"


def test_a_client_secret_is_judged_by_the_clock_it_is_given(team_key: Path) -> None:
    """Minted in 2001 and asked about in 2001: good, whatever year the machine says it is."""
    long_ago = 1_000_000_000
    secret = apple.mint(
        team_key.read_bytes(),
        team_id="TEAM123456",
        key_id="KEY1234567",
        client_id="eulen.web",
        lifetime_seconds=30 * DAY,
        issued_at=long_ago,
    )
    assert (
        apple.verify(
            secret,
            team_key.read_bytes(),
            team_id="TEAM123456",
            client_id="eulen.web",
            now=long_ago,
        )
        == []
    )


def test_a_lifetime_past_six_months_is_refused_rather_than_minted(team_key: Path) -> None:
    """Apple refuses such a secret at token exchange; failing here fails at deploy time instead."""
    with pytest.raises(ValueError, match="six months"):
        apple.mint(
            team_key.read_bytes(),
            team_id="T",
            key_id="K",
            client_id="c",
            lifetime_seconds=apple.MAX_LIFETIME_SECONDS + 1,
        )
    with pytest.raises(ValueError, match="positive"):
        apple.mint(
            team_key.read_bytes(), team_id="T", key_id="K", client_id="c", lifetime_seconds=0
        )


def test_the_renewal_margin_and_the_alarm_are_different_moments(team_key: Path) -> None:
    secret = apple.mint(
        team_key.read_bytes(),
        team_id="T",
        key_id="K",
        client_id="c",
        lifetime_seconds=30 * DAY,
        issued_at=NOW,
    )
    assert not apple.renew_due(secret, now=NOW + 1 * DAY, renew_before_seconds=7 * DAY)
    assert apple.renew_due(secret, now=NOW + 24 * DAY, renew_before_seconds=7 * DAY)
    assert not apple.alarm(secret, now=NOW + 24 * DAY, alarm_before_seconds=2 * DAY)
    assert apple.alarm(secret, now=NOW + 29 * DAY, alarm_before_seconds=2 * DAY)


def test_the_fingerprint_identifies_the_key_without_being_the_key(team_key: Path) -> None:
    material = team_key.read_bytes()
    first = apple.fingerprint(material)
    assert first == apple.fingerprint(material)
    assert first != apple.fingerprint(generate_team_key())
    assert material.decode().strip() not in first


# ----------------------------------------------------------------------------------------- keys


def test_a_generated_key_is_es256_with_a_signing_private_half() -> None:
    key = keys.generate("k1", created_at=NOW)
    assert key.emitted()["alg"] == "ES256"
    assert key.emitted()["key_ops"] == ["sign", "verify"]
    assert "d" in key.emitted()
    assert key.public_jwk["key_ops"] == ["verify"]
    assert "d" not in key.public_jwk


def test_the_document_holds_exactly_one_signing_key() -> None:
    first = keys.generate("k1", created_at=NOW)
    published = keys.publish([first], now=NOW, promote_at=NOW + 600)
    document = json.loads(keys.keyset_json(published))
    signing = [entry for entry in document if "sign" in entry["key_ops"]]
    assert len(signing) == 1
    assert signing[0]["kid"] == "k1"
    # The pending key is in the document so a client can fetch it, but it has no private half.
    pending = next(entry for entry in document if entry["kid"] != "k1")
    assert "d" not in pending
    assert pending["key_ops"] == ["verify"]


def test_a_key_that_has_stopped_signing_keeps_no_private_material() -> None:
    """A private half nothing signs with is material the identity provider has no reason to hold."""
    first = keys.generate("k1", created_at=NOW)
    published = keys.publish([first], now=NOW, promote_at=NOW + 600)
    promoted = keys.promote(published, now=NOW + 600, overlap_seconds=4260)
    active = keys.active(promoted)
    retiring = next(key for key in promoted if key.state == keys.RETIRING)
    assert active.kid != retiring.kid
    assert retiring.private_jwk is None
    assert "d" not in retiring.emitted()
    assert "d" in active.emitted()
    assert keys.keyset_json(promoted).count('"sign"') == 1


def test_a_key_set_with_two_signers_is_refused() -> None:
    with pytest.raises(ValueError, match="exactly one signing key"):
        keys.assert_single_signing_key(
            [keys.generate("k1", created_at=NOW), keys.generate("k2", created_at=NOW)]
        )


def test_a_promotion_carries_a_previous_overlap_through() -> None:
    """Two keys can be inside their overlaps at once, and both must stay published.

    A retiree *is* a promise to the tokens its key signed, so a second retirement cannot
    cancel it. An earlier version refused to promote while any key was inside its overlap,
    which meant a deployment whose overlap outlasts its key lifetime failed every promotion
    for as long as the overlap lasted: the proof's own timings hit it.
    """
    first = keys.generate("k1", created_at=NOW)
    second = keys.publish([first], now=NOW, promote_at=NOW)
    promoted = keys.promote(second, now=NOW, overlap_seconds=4260)
    third = keys.publish(promoted, now=NOW + 10, promote_at=NOW + 10)
    again = keys.promote(third, now=NOW + 10, overlap_seconds=4260)
    assert keys.active(again).kid != "k1"
    retiring = sorted(key.kid for key in again if key.state == keys.RETIRING)
    assert len(retiring) == 2, f"both old keys stay published: {retiring}"
    keys.assert_single_signing_key(again)
    assert keys.keyset_json(again).count('"sign"') == 1


def test_the_overlap_covers_every_window_a_live_token_has() -> None:
    overlap = keys.overlap_seconds(access_token_lifetime=3600, jwks_cache_ttl=600, clock_skew=60)
    assert overlap == 4260
    assert overlap > 3600 + 600


def test_a_full_cycle_over_simulated_time(policy: rotate.Policy) -> None:
    live = [keys.generate("k1", created_at=NOW)]
    _, steps = rotate.plan_keys(live, now=NOW, policy=policy)
    assert steps == []

    # Old enough to replace: the next key goes into the document but does not sign yet.
    live, steps = rotate.plan_keys(live, now=NOW + policy.key_lifetime_seconds, policy=policy)
    assert [step.action for step in steps] == ["published"]
    pending = next(key for key in live if key.state == keys.PENDING)
    assert pending.promote_at == NOW + policy.key_lifetime_seconds + policy.propagation_seconds

    # The propagation delay has passed: the pending key signs and the old one starts its overlap.
    live, steps = rotate.plan_keys(
        live, now=NOW + policy.key_lifetime_seconds + policy.propagation_seconds, policy=policy
    )
    assert [step.action for step in steps] == ["promoted"]
    assert keys.active(live).kid == pending.kid
    retiring = next(key for key in live if key.state == keys.RETIRING)
    assert retiring.retire_after == (
        NOW + policy.key_lifetime_seconds + policy.propagation_seconds + policy.overlap_seconds
    )

    # Nothing happens before the overlap elapses, and the key is dropped once it has.
    live, steps = rotate.plan_keys(live, now=NOW + policy.key_lifetime_seconds + 100, policy=policy)
    assert steps == []
    live, steps = rotate.plan_keys(live, now=retiring.retire_after or 0, policy=policy)
    assert [step.action for step in steps] == ["dropped"]
    assert [key.kid for key in live] == [pending.kid]


def test_a_key_round_trips_through_the_state_file() -> None:
    key = keys.generate("k1", created_at=NOW)
    assert keys.from_state(keys.as_state(key)) == key
    with pytest.raises(ValueError, match="is not one of"):
        keys.from_state({**keys.as_state(key), "state": "invented"})


# ---------------------------------------------------------------------------------------- store


def test_the_store_owns_its_layout_from_construction(tmp_path: Path) -> None:
    """The tool must create its directories before anything can be started against them.

    Docker creates a missing bind-mount target itself, owned by root, and the next write then fails
    on a path the tool believed it owned. That is precisely what the proof's first run hit, so the
    layout is now part of constructing a store rather than a side effect of the first write.
    """
    store = Store(base=tmp_path / "identity")
    assert store.config_directory.is_dir()
    assert store.keys_directory.is_dir()
    assert store.previous.parent.is_dir()
    assert store.state.parent.is_dir()
    if platform.system() != "Windows":
        assert store.config_directory.stat().st_mode & 0o077 == 0


def test_a_due_drop_is_taken_before_a_due_promotion(policy: rotate.Policy, store: Store) -> None:
    """A key whose overlap has elapsed must leave the document even when a promotion is also due.

    A document carries what is still useful: a finished key stays published for exactly as long as
    the tokens it signed can live, and no longer. Leaving that to another transition's timing would
    leave the identity provider publishing keys that nothing needs.
    """
    store.save_state(
        {
            "keys": [
                keys.as_state(keys.generate("signing", created_at=NOW)),
                keys.as_state(
                    replace(
                        keys.generate("finishing", created_at=NOW),
                        state=keys.RETIRING,
                        retire_after=NOW,
                        private_jwk=None,
                    )
                ),
                keys.as_state(
                    replace(
                        keys.generate("next", created_at=NOW),
                        state=keys.PENDING,
                        promote_at=NOW,
                    )
                ),
            ]
        }
    )
    planned, steps = rotate.plan_keys(state_keys(store), now=NOW, policy=policy)
    assert [step.action for step in steps] == ["dropped", "promoted"]
    assert keys.active(planned).kid == "next"
    assert [key.kid for key in planned] == ["next", "signing"]


def test_a_write_keeps_the_previous_document_and_no_partial_one(store: Store) -> None:
    store.write_config({"GOTRUE_A": "1"})
    store.write_config({"GOTRUE_A": "2"})
    assert store.read_config() == {"GOTRUE_A": "2"}
    # The watch directory holds GoTrue configuration and nothing else: a partial write would be a
    # document the reloader might read, and a second `.json` would be configuration it never
    # expected.
    assert [path.name for path in store.config_directory.iterdir()] == [store.config_name]
    assert json.loads(store.previous.read_text(encoding="utf-8")) == {"GOTRUE_A": "1"}


def test_rollback_leaves_the_deployment_as_it_was(store: Store) -> None:
    store.write_config({"GOTRUE_A": "1"})
    assert store.rollback() is False
    store.write_config({"GOTRUE_A": "2"})
    assert store.rollback() is True
    assert store.read_config() == {"GOTRUE_A": "1"}


def test_the_audit_trail_is_append_only_and_carries_no_material(store: Store) -> None:
    store.write_config({"GOTRUE_JWT_KEYS": json.dumps([{"kid": "k1", "d": "PRIVATE-VALUE"}])})
    store.save_state({"keys": [{"kid": "k1", "d": "PRIVATE-VALUE"}]})
    store.append_audit({"at": NOW, "action": "published", "kid": "k1"})
    store.append_audit({"at": NOW + 1, "action": "promoted", "kid": "k1"})
    records = store.read_audit()
    assert [record["action"] for record in records] == ["published", "promoted"]
    trail = store.audit.read_text(encoding="utf-8")
    assert "PRIVATE-VALUE" not in trail
    assert store.state.read_text(encoding="utf-8").count("PRIVATE-VALUE") == 1


@pytest.mark.skipif(platform.system() == "Windows", reason="Windows has no POSIX file modes")
def test_material_is_readable_only_by_its_owner(store: Store) -> None:
    store.write_config({"GOTRUE_JWT_KEYS": "[]"})
    assert store.config.stat().st_mode & 0o077 == 0
    assert store.state.parent.stat().st_mode & 0o077 == 0


# ----------------------------------------------------------------------------------- the rotation


async def test_a_first_run_installs_one_key(policy: rotate.Policy, store: Store) -> None:
    outcome = await rotate.apply(
        rotate.Deployment(store=store, policy=policy),
        probe=DocumentProbe(store),
        now=NOW,
        timeout=1.0,
    )
    assert outcome.ok
    assert [step.action for step in outcome.steps] == ["bootstrapped", "apple-renewed"]
    live = state_keys(store)
    assert len(live) == 1
    assert live[0].state == keys.ACTIVE


async def test_verification_failure_rolls_back_to_the_previous_document(
    policy: rotate.Policy, store: Store
) -> None:
    deployment = rotate.Deployment(store=store, policy=policy)
    await rotate.apply(deployment, probe=DocumentProbe(store), now=NOW, timeout=1.0)
    good = store.read_config()
    good_state = store.load_state()

    # A key old enough to replace, and a provider that never serves the new document.
    later = NOW + policy.key_lifetime_seconds
    outcome = await rotate.apply(deployment, probe=BlindProbe(), now=later, timeout=0.01)

    assert not outcome.ok
    assert outcome.rolled_back
    assert any("never listed" in failure for failure in outcome.failures)
    assert store.read_config() == good
    assert store.load_state() == good_state
    record = store.read_audit()[-1]
    assert record["rolled_back"] is True
    assert record["failures"]


async def test_a_pass_with_nothing_due_still_asks_what_the_service_publishes(
    policy: rotate.Policy, store: Store
) -> None:
    """A service watching the wrong directory looks healthy and is reached by no rotation. The pass
    after the start is what finds it, and on almost every start nothing is due."""
    deployment = rotate.Deployment(store=store, policy=policy)
    await rotate.apply(deployment, probe=DocumentProbe(store), now=NOW, timeout=1.0)
    written, recorded = store.read_config(), store.read_audit()

    serving = await rotate.apply(deployment, probe=DocumentProbe(store), now=NOW + 1, timeout=1.0)
    assert serving.ok
    assert serving.steps == []
    assert "lists exactly the managed keys" in serving.verified[0]

    blind = await rotate.apply(deployment, probe=BlindProbe(), now=NOW + 1, timeout=0.01)
    assert not blind.ok
    assert "never listed" in blind.failures[0]
    assert not blind.rolled_back
    assert store.read_config() == written, "nothing was written, so nothing is put back"
    assert store.read_audit() == recorded


async def test_a_first_document_that_fails_its_check_is_not_said_to_be_rolled_back(
    policy: rotate.Policy, store: Store
) -> None:
    """Nothing came before it, so it stays, and the state keeps describing the key it carries."""
    deployment = rotate.Deployment(store=store, policy=policy)
    outcome = await rotate.apply(deployment, probe=BlindProbe(), now=NOW, timeout=0.01)

    assert not outcome.ok
    assert not outcome.rolled_back
    assert store.read_audit()[-1]["rolled_back"] is False
    assert published_kids(store) == {key.kid for key in state_keys(store)}


async def test_a_service_that_is_reloading_is_asked_again() -> None:
    """It swaps its handler while the check waits, and one refused connection is not a verdict."""

    class Reloading:
        answers = iter(
            (
                httpx2.ConnectError("refused"),
                ValueError("not a JWKS"),
                [{"kid": "old"}, {"kid": "new"}],
                [{"kid": "new"}],
            )
        )

        async def jwks(self) -> list[dict[str, Any]]:
            answer = next(self.answers)
            if isinstance(answer, Exception):
                raise answer
            return answer

    assert await rotate.wait_for_kids(Reloading(), {"new"}, timeout=5.0) == {"new"}


async def test_a_rotation_is_verifiable_between_publish_and_promote(
    policy: rotate.Policy, store: Store
) -> None:
    deployment = rotate.Deployment(store=store, policy=policy)
    await rotate.apply(deployment, probe=DocumentProbe(store), now=NOW, timeout=1.0)
    first = keys.active(state_keys(store)).kid

    published = await rotate.apply(
        deployment,
        probe=DocumentProbe(store),
        now=NOW + policy.key_lifetime_seconds,
        timeout=1.0,
    )
    # Apple's secret is long expired by this point, so it renews in the same run; the keys side of
    # the step list is what this test is about.
    assert keys_only(published) == ["published"]
    assert first in published_kids(store)
    assert len(published_kids(store)) == 2

    promoted_at = NOW + policy.key_lifetime_seconds + policy.propagation_seconds
    promoted = await rotate.apply(
        deployment, probe=DocumentProbe(store), now=promoted_at, timeout=1.0
    )
    assert keys_only(promoted) == ["promoted"]
    # The key that signed before the rotation is still published, which is what keeps tokens it
    # signed verifiable for as long as they can live.
    assert first in published_kids(store)
    assert keys.active(state_keys(store)).kid != first


async def test_a_key_the_provider_already_publishes_is_adopted_rather_than_dropped(
    policy: rotate.Policy, store: Store
) -> None:
    """The first write replaces the whole key set, so it must not revoke keys it never minted.

    A deployment whose provider was already signing with a key this tool had never seen would, on
    the tool's first write, stop publishing that key — and every token already issued under it would
    be refused as an unknown key for as long as it lived. That is an outage caused by the tool that
    exists to prevent one, and the proof's first run hit it for real, through Eulen's own verifier.
    """
    foreign = keys.generate("foreign-key", created_at=NOW)
    published = [foreign.emitted()]
    deployment = rotate.Deployment(store=store, policy=policy)
    outcome = await rotate.apply(
        deployment, probe=DocumentProbe(store, extra=published), now=NOW, timeout=1.0
    )
    assert keys_only(outcome) == ["adopted", "bootstrapped"]
    adopted = keys.find(state_keys(store), "foreign-key")
    assert adopted.state == keys.RETIRING
    assert adopted.retire_after == NOW + policy.overlap_seconds
    assert adopted.private_jwk is None, "adoption must not take custody of a private half"
    assert "foreign-key" in published_kids(store, published)


def test_an_adopted_key_cannot_arrive_still_carrying_sign() -> None:
    """GoTrue refuses a set with two signing keys, so adoption must not be able to create one.

    A provider that publishes the private JWK of the key it signs with is exactly the case: adopted
    verbatim, it would be a second signing key and the reload would be refused, leaving the rotation
    stuck. It is re-emitted as a public, verify-only key whatever it arrived as.
    """
    signing = keys.generate("provider-key", created_at=NOW)
    adopted, kids = keys.adopt(
        [keys.generate("mine", created_at=NOW)],
        [signing.emitted()],
        now=NOW,
        overlap_seconds=10,
    )
    assert kids == ["provider-key"]
    keys.assert_single_signing_key(adopted)
    assert [key.kid for key in adopted if key.state == keys.ACTIVE] == ["mine"]
    re_emitted = keys.find(adopted, "provider-key").emitted()
    assert re_emitted["key_ops"] == ["verify"]
    assert "d" not in re_emitted


async def test_the_apple_secret_is_installed_and_audited_without_its_token(
    policy: rotate.Policy, store: Store
) -> None:
    deployment = rotate.Deployment(store=store, policy=policy)
    await rotate.apply(deployment, probe=DocumentProbe(store), now=NOW, timeout=1.0)
    document = store.read_config()
    assert rotate.APPLE_SECRET_VARIABLE in document
    token = document[rotate.APPLE_SECRET_VARIABLE]
    assert jwt.decode(token, options={"verify_signature": False})["sub"] == policy.apple_client_id
    trail = store.audit.read_text(encoding="utf-8")
    assert token not in trail
    assert policy.apple_key_id in trail


async def test_a_renewed_secret_replaces_the_previous_one(
    policy: rotate.Policy, store: Store
) -> None:
    deployment = rotate.Deployment(store=store, policy=policy)
    await rotate.apply(deployment, probe=DocumentProbe(store), now=NOW, timeout=1.0)
    first = store.read_config()[rotate.APPLE_SECRET_VARIABLE]
    renewed = await rotate.apply(
        deployment, probe=DocumentProbe(store), now=NOW + 24 * DAY, timeout=1.0
    )
    assert [step.action for step in renewed.steps] == ["apple-renewed"]
    assert store.read_config()[rotate.APPLE_SECRET_VARIABLE] != first


@pytest.mark.parametrize("replaced", ["key", "key id", "team", "client"])
async def test_a_deployment_whose_apple_identity_changed_mints_at_once(
    policy: rotate.Policy, store: Store, tmp_path: Path, replaced: str
) -> None:
    """Apple refuses the secret a revoked key signed, however long that secret still had."""
    await rotate.apply(
        rotate.Deployment(store=store, policy=policy),
        probe=DocumentProbe(store),
        now=NOW,
        timeout=1.0,
    )
    first = store.read_config()[rotate.APPLE_SECRET_VARIABLE]
    replacement = tmp_path / "replacement.p8"
    replacement.write_bytes(generate_team_key())
    changed = {
        "key": replace(policy, apple_team_key_file=str(replacement)),
        "key id": replace(policy, apple_key_id="KEY7654321"),
        "team": replace(policy, apple_team_id="TEAM654321"),
        "client": replace(policy, apple_client_id="eulen.other"),
    }[replaced]
    deployment = rotate.Deployment(store=store, policy=changed)

    assert rotate.status(deployment, now=NOW + 1).due == ["apple-renewed"]
    outcome = await rotate.apply(deployment, probe=DocumentProbe(store), now=NOW + 1, timeout=1.0)

    assert [step.action for step in outcome.steps] == ["apple-renewed"]
    assert store.read_config()[rotate.APPLE_SECRET_VARIABLE] != first
    assert rotate.status(deployment, now=NOW + 2).due == []


async def test_a_mint_that_does_not_verify_is_never_written(
    policy: rotate.Policy, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apple has no endpoint to ask, so the check before the write is the whole safety net.

    A mint that fails its own check must leave the document exactly as it was: the running provider
    keeps the secret Apple would still accept, and the failure is reported rather than installed.
    """
    deployment = rotate.Deployment(store=store, policy=policy)
    await rotate.apply(deployment, probe=DocumentProbe(store), now=NOW, timeout=1.0)
    installed = store.read_config()[rotate.APPLE_SECRET_VARIABLE]
    monkeypatch.setattr(apple, "verify", lambda *_, **__: ["refused by the checker"])
    refused = await rotate.apply(
        deployment, probe=DocumentProbe(store), now=NOW + 24 * DAY, timeout=1.0
    )
    assert not refused.ok
    assert refused.failures == ["refused by the checker"]
    assert [step.action for step in refused.steps] == []
    assert store.read_config()[rotate.APPLE_SECRET_VARIABLE] == installed


def without_apple(policy: rotate.Policy) -> rotate.Policy:
    """The policy a deployment that does not offer Apple sign-in composes, with no key to read."""
    return replace(
        policy,
        apple_team_id="",
        apple_key_id="",
        apple_client_id="",
        apple_team_key_file="/nowhere/apple_team_key.pem",
    )


async def test_with_apple_off_only_the_signing_keys_are_managed(
    policy: rotate.Policy, store: Store
) -> None:
    off = without_apple(policy)
    off.validate()
    deployment = rotate.Deployment(store=store, policy=off)
    assert rotate.status(deployment, now=NOW).due == ["bootstrapped"]

    first = await rotate.apply(deployment, probe=DocumentProbe(store), now=NOW, timeout=1.0)
    assert [step.action for step in first.steps] == ["bootstrapped"]
    assert set(store.read_config()) == {rotate.JWT_KEYS_VARIABLE}

    # Past every margin Apple's secret has, and at the keys' own deadline.
    later = NOW + policy.key_lifetime_seconds
    assert rotate.status(deployment, now=later).due == ["published"]
    assert rotate.status(deployment, now=later).alarms == []
    rotated = await rotate.apply(deployment, probe=DocumentProbe(store), now=later, timeout=1.0)
    assert rotated.ok
    assert [step.action for step in rotated.steps] == ["published"]
    assert set(store.read_config()) == {rotate.JWT_KEYS_VARIABLE}


async def test_turning_apple_off_drops_its_secret_and_turning_it_on_mints_one(
    policy: rotate.Policy, store: Store
) -> None:
    on = rotate.Deployment(store=store, policy=policy)
    off = rotate.Deployment(store=store, policy=without_apple(policy))
    await rotate.apply(on, probe=DocumentProbe(store), now=NOW, timeout=1.0)
    minted = store.read_config()[rotate.APPLE_SECRET_VARIABLE]

    # Inside the secret's alarm margin: nobody is alarmed about a credential nothing uses.
    moment = NOW + 29 * DAY
    assert rotate.status(on, now=moment).alarms
    assert rotate.status(off, now=moment).alarms == []
    assert rotate.status(off, now=moment).due == ["apple-dropped"]
    dropped = await rotate.apply(off, probe=DocumentProbe(store), now=moment, timeout=1.0)
    assert [step.action for step in dropped.steps] == ["apple-dropped"]
    assert set(store.read_config()) == {rotate.JWT_KEYS_VARIABLE}
    for copy in (store.state, store.previous):
        assert minted not in copy.read_text(encoding="utf-8")
    settled = rotate.status(off, now=moment + 1)
    assert (settled.due, settled.apple) == ([], None)

    again = await rotate.apply(on, probe=DocumentProbe(store), now=moment + 2, timeout=1.0)
    assert [step.action for step in again.steps] == ["apple-renewed"]
    assert rotate.APPLE_SECRET_VARIABLE in store.read_config()


async def test_a_rollback_restores_the_signing_keys_and_not_a_dropped_apple_secret(
    policy: rotate.Policy, store: Store
) -> None:
    on = rotate.Deployment(store=store, policy=policy)
    await rotate.apply(on, probe=DocumentProbe(store), now=NOW, timeout=1.0)
    signing = store.read_config()[rotate.JWT_KEYS_VARIABLE]

    # The drop and a publish in one pass, on a service that never serves the result.
    refused = await rotate.apply(
        rotate.Deployment(store=store, policy=without_apple(policy)),
        probe=BlindProbe(),
        now=NOW + policy.key_lifetime_seconds,
        timeout=0.01,
    )

    assert refused.rolled_back
    assert store.read_config() == {rotate.JWT_KEYS_VARIABLE: signing}
    assert [key.state for key in state_keys(store)] == [keys.ACTIVE]
    assert store.load_state()["apple"] is None


# ---------------------------------------------------------------------------------------- alarms


@pytest.mark.parametrize("fault", ["the volume refuses the write", "the team key is damaged"])
def test_a_crash_reports_no_key_material(
    policy: rotate.Policy, store: Store, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """A crashed pass is an event of its own, and its frames hold both private keys."""
    signing = keys.generate("signing", created_at=0)
    assert signing.private_jwk is not None
    store.save_state({"keys": [keys.as_state(signing)]})
    team_key = Path(policy.apple_team_key_file)
    if fault == "the team key is damaged":
        lines = team_key.read_text(encoding="utf-8").splitlines()
        team_key.write_text("\n".join([*lines[:2], lines[-1]]), encoding="utf-8")
    else:
        store.config.with_name(store.config.name + ".tmp").mkdir()
    (store.base / "rotation.json").write_text(json.dumps(asdict(policy)), encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            *("rotate", "--base", str(store.base), "--sentry-dsn", "http://key@sentry.test/1"),
            *("apply", "--offline"),
        ],
    )
    sent: list[str] = []
    configure = rotate._configure_alarms

    def configured(dsn: str | None) -> bool:
        wired = configure(dsn)
        transport = sentry_sdk.get_client().transport
        assert transport is not None
        monkeypatch.setattr(
            transport,
            "capture_envelope",
            lambda envelope: sent.append(envelope.serialize().decode()),
        )
        return wired

    monkeypatch.setattr(rotate, "_configure_alarms", configured)
    try:
        with pytest.raises(Exception) as crash:  # whatever it is, `sys.excepthook` sends it
            rotate.main()
        sentry_sdk.capture_exception(crash.value)
    finally:
        sentry_sdk.get_client().close(timeout=0)
        sentry_sdk.get_global_scope().set_client(None)

    assert any('"exception"' in event for event in sent), "the crash itself is reported"
    for material in (signing.private_jwk["d"], team_key.read_text(encoding="utf-8").split("\n")[1]):
        assert not [event for event in sent if material in event]


# ---------------------------------------------------------------------------------------- status


def test_status_reports_what_is_due_and_what_is_overdue(
    policy: rotate.Policy, store: Store
) -> None:
    deployment = rotate.Deployment(store=store, policy=policy)
    fresh = rotate.status(deployment, now=NOW)
    assert fresh.alarms == []
    assert fresh.due == ["bootstrapped", "apple-renewed"]

    asyncio.run(rotate.apply(deployment, probe=DocumentProbe(store), now=NOW, timeout=1.0))
    healthy = rotate.status(deployment, now=NOW + 1 * DAY)
    assert healthy.alarms == []
    assert healthy.due == []

    overdue = rotate.status(
        deployment,
        now=NOW + policy.key_lifetime_seconds + policy.propagation_seconds + 1,
    )
    assert any("did not happen" in alarm for alarm in overdue.alarms)

    expiring = rotate.status(deployment, now=NOW + 29 * DAY)
    assert any("Apple client secret" in alarm for alarm in expiring.alarms)
    assert "apple-renewed" in expiring.due


# ---------------------------------------------------------------------------------------- policy


def test_a_policy_refuses_settings_it_cannot_honour(tmp_path: Path) -> None:
    def write(**over: Any) -> Path:
        settings: dict[str, Any] = {
            "jwks_url": "http://identity.test/jwks",
            "apple_team_id": "T",
            "apple_key_id": "K",
            "apple_client_id": "c",
            "apple_team_key_file": "/run/secrets/apple.p8",
            "legacy_hmac_file": "",
            "key_lifetime_seconds": 100,
            "propagation_seconds": 10,
            "overlap_seconds": 10,
            "apple_lifetime_seconds": 100,
            "apple_renew_before_seconds": 10,
            "apple_alarm_before_seconds": 5,
        }
        path = tmp_path / "rotation.json"
        path.write_text(json.dumps({**settings, **over}), encoding="utf-8")
        return path

    with pytest.raises(rotate.ConfigError, match="unknown settings"):
        rotate.Policy.load(write(invented=1))
    incomplete = tmp_path / "incomplete.json"
    incomplete.write_text(json.dumps({"jwks_url": "http://identity.test/jwks"}), encoding="utf-8")
    with pytest.raises(rotate.ConfigError, match="missing settings"):
        rotate.Policy.load(incomplete)
    with pytest.raises(rotate.ConfigError, match="must not be empty"):
        rotate.Policy.load(write(jwks_url=""))
    for name in ("apple_team_id", "apple_key_id", "apple_client_id"):
        with pytest.raises(rotate.ConfigError, match=name):
            rotate.Policy.load(write(**{name: ""}))
    with pytest.raises(rotate.ConfigError, match="exceed"):
        rotate.Policy.load(write(apple_lifetime_seconds=apple.MAX_LIFETIME_SECONDS + 1))
    with pytest.raises(rotate.ConfigError, match="not renewed"):
        rotate.Policy.load(write(apple_renew_before_seconds=100))
    with pytest.raises(rotate.ConfigError, match="leave time"):
        rotate.Policy.load(write(apple_alarm_before_seconds=10))
    with pytest.raises(rotate.ConfigError, match="positive"):
        rotate.Policy.load(write(propagation_seconds=0))
    assert rotate.Policy.load(write()).key_lifetime_seconds == 100


# --------------------------------------------------------------------------------- the operations


def test_composing_a_policy_keeps_the_shipped_intervals_and_takes_the_deployment_identifiers(
    tmp_path: Path, team_key: Path
) -> None:
    """The effective policy is the package's intervals plus this deployment's names.

    Read from the file the package ships rather than restated here, so a template that stops
    parsing or loses a value fails in this test rather than in a container at boot.
    """
    shipped = ROOT / "vendors" / "supabase_auth" / "config" / "rotation.json.example"
    out = tmp_path / "rotation.json"

    composed = rotate.compose_policy(
        template=shipped,
        out=out,
        overrides={
            "apple_team_id": "TEAM123456",
            "apple_key_id": "KEY1234567",
            "apple_client_id": "eulen.web",
            "apple_team_key_file": str(team_key),
            "jwks_url": "http://127.0.0.1:9999/.well-known/jwks.json",
        },
    )

    assert composed.key_lifetime_seconds == 90 * DAY
    assert composed.apple_lifetime_seconds == 30 * DAY
    assert composed.overlap_seconds == keys.overlap_seconds(
        access_token_lifetime=3600, jwks_cache_ttl=600, clock_skew=60
    )
    assert composed.apple_team_id == "TEAM123456"
    assert composed.apple_client_id == "eulen.web"
    assert composed.manages_apple


def test_a_policy_composed_without_an_apple_identity_has_apple_off(tmp_path: Path) -> None:
    shipped = ROOT / "vendors" / "supabase_auth" / "config" / "rotation.json.example"

    composed = rotate.compose_policy(
        template=shipped, out=tmp_path / "rotation.json", overrides={"apple_team_id": ""}
    )

    assert not composed.manages_apple


@pytest.mark.skipif(platform.system() == "Windows", reason="Windows has no POSIX file modes")
def test_the_composed_policy_is_private(tmp_path: Path, team_key: Path) -> None:
    """It is not a secret, but it sits beside the state directory, so it is not readable either."""
    shipped = ROOT / "vendors" / "supabase_auth" / "config" / "rotation.json.example"
    out = tmp_path / "rotation.json"

    rotate.compose_policy(
        template=shipped,
        out=out,
        overrides={"apple_team_key_file": str(team_key)},
    )

    assert out.stat().st_mode & 0o077 == 0


def test_composing_a_policy_refuses_a_template_that_is_not_an_object(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text('["not", "a", "policy"]', encoding="utf-8")

    with pytest.raises(rotate.ConfigError, match="not a JSON object"):
        rotate.compose_policy(template=broken, out=tmp_path / "out.json", overrides={})


def test_a_forced_rotation_publishes_without_waiting_for_the_lifetime(
    policy: rotate.Policy,
) -> None:
    """`--force` is "rotate now": the publish becomes due whatever the signer's age is."""
    active = keys.generate("k1", created_at=NOW)

    planned, steps = rotate.plan_keys([active], now=NOW, policy=policy, force=True)

    assert [step.action for step in steps] == ["published"]
    pending = next(key for key in planned if key.state == keys.PENDING)
    assert pending.promote_at == NOW + policy.propagation_seconds
    assert keys.active(planned).kid == "k1", "forcing publishes; it does not skip the propagation"


def test_forcing_a_rotation_twice_does_not_publish_a_second_key(policy: rotate.Policy) -> None:
    """A forced run with a key already waiting is a no-op, not two candidates for one turn."""
    active = keys.generate("k1", created_at=NOW)
    published, _ = rotate.plan_keys([active], now=NOW, policy=policy, force=True)

    planned, steps = rotate.plan_keys(published, now=NOW, policy=policy, force=True)

    assert steps == []
    assert planned == published


def test_retiring_a_key_now_drops_it_in_the_same_pass(policy: rotate.Policy) -> None:
    """The compromise case: the overlap is a promise, and this is the one time it is not."""
    first = keys.generate("k1", created_at=NOW)
    promoted = keys.promote(
        keys.publish([first], now=NOW, promote_at=NOW), now=NOW, overlap_seconds=4260
    )
    assert next(key for key in promoted if key.state == keys.RETIRING).retire_after == NOW + 4260

    current, retired = keys.retire_now(promoted, kids=["k1"], now=NOW)
    planned, steps = rotate.plan_keys(current, now=NOW, policy=policy)

    assert retired == ["k1"]
    assert [step.action for step in steps] == ["dropped"]
    assert all(key.kid != "k1" for key in planned)


def test_retiring_the_key_that_signs_is_refused() -> None:
    """Half a rotation is worse than no rotation: there would be nothing to sign with."""
    active = keys.generate("k1", created_at=NOW)

    with pytest.raises(ValueError, match="is the key that signs"):
        keys.retire_now([active], kids=["k1"], now=NOW)


def test_retiring_a_key_that_has_not_signed_yet_is_refused() -> None:
    active = keys.generate("k1", created_at=NOW)
    pending = keys.publish([active], now=NOW, promote_at=NOW + 600)
    kid = next(key.kid for key in pending if key.state == keys.PENDING)

    with pytest.raises(ValueError, match="waiting to be promoted"):
        keys.retire_now(pending, kids=[kid], now=NOW)


def test_retiring_a_key_nobody_has_is_refused() -> None:
    active = keys.generate("k1", created_at=NOW)

    with pytest.raises(ValueError, match="no such key"):
        keys.retire_now([active], kids=["k9"], now=NOW)


async def test_a_forced_rotation_and_an_immediate_retirement_can_both_be_asked_for(
    policy: rotate.Policy, store: Store
) -> None:
    """The compromise sequence, in the operator's own words: `--force`, then `--retire <kid>`.

    The adopted key stands in for "a key the deployment was publishing and this tool then took
    over", which is the key an operator retiring a compromise would be pointing at.
    """
    foreign = keys.generate("foreign", created_at=NOW)
    probe = DocumentProbe(store)
    deployment = rotate.Deployment(store=store, policy=policy)

    first = await rotate.apply(
        deployment,
        probe=DocumentProbe(store, [foreign.emitted()]),
        now=NOW,
        timeout=1.0,
    )
    assert keys_only(first) == ["adopted", "bootstrapped"]
    assert "foreign" in published_kids(store)

    forced = await rotate.apply(deployment, probe=probe, now=NOW + 1, timeout=1.0, force=True)
    assert "published" in keys_only(forced)

    retired = await rotate.apply(
        deployment, probe=probe, now=NOW + 2, timeout=1.0, retire=["foreign"]
    )

    assert "dropped" in keys_only(retired)
    assert "foreign" not in published_kids(store), "a retired kid leaves the document"
    assert any("foreign" in step.detail for step in retired.steps)


async def test_a_withdrawn_key_is_never_put_back(policy: rotate.Policy, store: Store) -> None:
    """A key somebody believes is stolen is not gone because a file no longer names it: every pass
    fails until the service lets go of it. None of them may give it back meanwhile, by restoring
    the last document or by adopting what the service still publishes."""
    foreign = keys.generate("foreign", created_at=NOW)
    unmoved = DocumentProbe(store, [foreign.emitted()])
    deployment = rotate.Deployment(store=store, policy=policy)
    await rotate.apply(deployment, probe=unmoved, now=NOW, timeout=1.0)

    retired = await rotate.apply(
        deployment, probe=unmoved, now=NOW + 1, timeout=0.01, retire=["foreign"]
    )

    assert not retired.ok
    assert not retired.rolled_back
    assert "foreign" not in published_kids(store)

    published = [foreign.emitted()]
    assert "adopted" not in rotate.status(deployment, now=NOW + 2, published=published).due
    for moment, again in ((NOW + 2, []), (NOW + 3, ["foreign"])):
        waiting = await rotate.apply(
            deployment, probe=unmoved, now=moment, timeout=0.01, retire=again
        )
        assert waiting.steps == []
        assert not waiting.ok
        assert "foreign" not in published_kids(store)

    reloaded = await rotate.apply(deployment, probe=DocumentProbe(store), now=NOW + 4, timeout=1.0)
    assert reloaded.ok


@pytest.mark.skipif(platform.system() == "Windows", reason="the lock is POSIX, like the service")
def test_a_pass_waits_for_the_one_under_way(policy: rotate.Policy, store: Store) -> None:
    """The hourly pass and an operator's `--retire` are two processes over one set of files."""
    here = replace(policy, jwks_url="http://127.0.0.1:9/jwks.json")
    (store.base / "rotation.json").write_text(json.dumps(asdict(here)), encoding="utf-8")
    command = [
        sys.executable,
        "-m",
        rotate.__name__,
        "--base",
        str(store.base),
        "apply",
        "--offline",
    ]

    with store.alone():
        second = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE, text=True)
        assert second.stdout is not None
        assert "another pass is under way" in second.stdout.readline()
        assert not store.config.exists()

    report, _ = second.communicate(timeout=60)
    assert second.returncode == 0, report
    assert store.config.exists()


async def test_an_offline_pass_writes_without_asking_the_service(
    policy: rotate.Policy, store: Store
) -> None:
    """The bootstrap: the server does not exist yet, so there is nothing to adopt from or verify.

    This is the pass a container runs before it starts GoTrue, and the reason it exists is that a
    key set has to be in the watched directory before the server reads one.
    """

    class Unreachable:
        async def jwks(self) -> list[dict[str, Any]]:
            raise AssertionError("an offline pass must not ask the service for anything")

    deployment = rotate.Deployment(store=store, policy=policy)

    outcome = await rotate.apply(
        deployment, probe=Unreachable(), now=NOW, timeout=0.01, offline=True
    )

    assert outcome.ok
    assert [step.action for step in outcome.steps] == ["bootstrapped", "apple-renewed"]
    assert outcome.verified, "an offline pass says so rather than reporting nothing"
    assert "not checked" in outcome.verified[0]
    assert rotate.JWT_KEYS_VARIABLE in store.read_config()
    assert store.audit.read_text(encoding="utf-8"), "an offline pass is still an audited pass"


# ------------------------------------------------------------------------- the legacy HS256 entry


LEGACY_SECRET = b"0123456789abcdef0123456789abcdef"


def test_a_legacy_secret_is_appended_as_a_symmetric_entry_that_cannot_sign() -> None:
    first = keys.generate("k1", created_at=NOW)
    published = keys.publish([first], now=NOW, promote_at=NOW + 600)

    document = json.loads(keys.keyset_json(published, legacy_hmac=LEGACY_SECRET))

    assert document[-1] == {
        "kty": "oct",
        "alg": "HS256",
        "k": base64.urlsafe_b64encode(LEGACY_SECRET).rstrip(b"=").decode(),
    }
    # GoTrue refuses two signing keys; a symmetric entry with no `key_ops` is not a second one.
    assert [entry["kid"] for entry in document if "sign" in entry.get("key_ops", [])] == ["k1"]
    assert "key_ops" not in document[-1]


def test_no_legacy_secret_means_no_symmetric_entry() -> None:
    published = keys.publish([keys.generate("k1", created_at=NOW)], now=NOW, promote_at=NOW + 600)

    assert all(entry["kty"] != "oct" for entry in json.loads(keys.keyset_json(published)))
    assert all(
        entry["kty"] != "oct" for entry in json.loads(keys.keyset_json(published, legacy_hmac=b""))
    )


async def test_the_document_carries_the_secret_the_policy_names_and_the_trail_does_not(
    policy: rotate.Policy, store: Store, tmp_path: Path
) -> None:
    secret_file = tmp_path / "jwt_secret"
    secret_file.write_bytes(LEGACY_SECRET)
    named = replace(policy, legacy_hmac_file=str(secret_file))

    outcome = await rotate.apply(
        rotate.Deployment(store=store, policy=named),
        probe=DocumentProbe(store),
        now=NOW,
        timeout=1.0,
        offline=True,
    )

    assert outcome.ok
    written = json.loads(store.read_config()[rotate.JWT_KEYS_VARIABLE])
    assert [entry["kty"] for entry in written].count("oct") == 1
    encoded = base64.urlsafe_b64encode(LEGACY_SECRET).rstrip(b"=").decode()
    assert encoded in store.config.read_text(encoding="utf-8")
    assert encoded not in store.audit.read_text(encoding="utf-8")
    assert LEGACY_SECRET.decode() not in store.audit.read_text(encoding="utf-8")


@pytest.mark.parametrize("content", [None, b""], ids=["missing", "empty"])
async def test_a_policy_that_names_a_legacy_secret_it_cannot_read_is_refused(
    policy: rotate.Policy, store: Store, tmp_path: Path, content: bytes | None
) -> None:
    secret_file = tmp_path / "jwt_secret"
    if content is not None:
        secret_file.write_bytes(content)
    named = replace(policy, legacy_hmac_file=str(secret_file))

    with pytest.raises(rotate.ConfigError, match="legacy HMAC secret"):
        await rotate.apply(
            rotate.Deployment(store=store, policy=named),
            probe=DocumentProbe(store),
            now=NOW,
            timeout=1.0,
            offline=True,
        )

    assert not store.config.exists(), "nothing is written for a configuration that cannot be met"
