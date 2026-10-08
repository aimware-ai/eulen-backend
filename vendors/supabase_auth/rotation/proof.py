"""Prove the rotation against a running GoTrue.

Run it with `python -m vendors.supabase_auth.rotation.proof --out out`.

The unit tests prove the arithmetic. This proves the mechanism end to end, in the configuration the
deployment actually has: a GoTrue started with `--config-dir`, a rotation applied only by writing
files into that directory, and an identity provider that keeps serving while it happens. What it
asserts, and why each one is worth an assertion:

* **A rotation is invisible to traffic.** A continuous load of sign-ins and refreshes runs
  across the publish and the promote; not one request may fail. If a rotation can be noticed
  by a student, the design is wrong however correct the key material is.
* **A key the tool never minted is adopted, not dropped.** The first write replaces the whole key
  set, so a token signed by the provider's pre-existing key is checked after that write: this is the
  outage the first version of this tool would have caused, and the run that found it was this proof.
* **A token minted before the rotation still verifies after it.** That is the overlap's
  whole purpose, and it is checked through Eulen's own verifier
  (`eulen/accounts/identity.py`, loaded from the repository) rather than by a signature
  check of the harness's own devising.
* **The new key signs, and the old key is still published**, observed from the live JWKS — and
  after the overlap elapses, the old one is gone.
* **Apple's client secret is picked up without a restart**: a mock Apple sign-in that validates the
  secret exactly as Apple documents completes *after* the secret is replaced. That proves the
  provider still holds a secret Apple would accept; it cannot tell the new secret from the
  old one, because both are valid by design. What makes the replacement safe is the check
  in `apple.verify` before the secret is written at all.
* **A document GoTrue refuses cannot take authentication down.** A deliberately invalid key
  set — two signing keys, which `JwtKeysDecoder.Validate` rejects — is written into the
  watch directory; GoTrue must keep serving the configuration it already had, and the load
  must see no failures. This is the property that makes an unattended rotation safe to run:
  the worst case of a bad document is that the rotation does not happen.

Run it where a Docker daemon is available; it starts Postgres, GoTrue and the provider mock itself.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import httpx2
import jwt

from tools.identity_bakeoff import eulen_verifier as eulen
from tools.identity_bakeoff import pki
from tools.identity_bakeoff.candidates.base import PASSWORD, Environment, Tokens
from tools.identity_bakeoff.candidates.supabase import (
    _HOOK_SQL,
    _ROLES_SQL,
    APPLE_CLIENT_ID,
    BASE,
    DATABASE_IMAGE,
    IMAGE,
    PORT,
    SupabaseAuth,
)
from tools.identity_bakeoff.dockerx import (
    Container,
    adocker,
    create_network,
    pull,
    remove_network,
    wait_http,
)
from tools.identity_bakeoff.flows import Browser, Mailpit, MockControl
from tools.identity_bakeoff.mock_providers import ALL_HOSTS
from tools.identity_bakeoff.suite import identity_for
from vendors.supabase_auth.rotation import keys, rotate
from vendors.supabase_auth.rotation.store import Store

logger = logging.getLogger("vendors.supabase_auth.rotation.proof")

NETWORK: Final = "rotation-proof"
CONFIG_MOUNT: Final = "/etc/auth/conf"
MOCK_IMAGE: Final = "python:3.13-slim"
MOCK_COMMAND: Final = (
    "pip install -q --disable-pip-version-check 'pyjwt[crypto]' && "
    "exec python -m tools.identity_bakeoff.mock_providers --certs /certs"
)
TLS_PORT: Final = 8443
CONTROL_PORT: Final = 8081
REPOSITORY: Final = Path(__file__).resolve().parents[3]
LOAD_USERS: Final = 3
RELOAD_WAIT: Final = 40.0
"""GoTrue's reloader debounces for five seconds by default, so an observation made sooner than this
would be a race rather than a measurement."""


@dataclass
class Evidence:
    """Every claim this proof makes, with what it saw."""

    claims: list[tuple[str, bool, str]] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str) -> None:
        self.claims.append((name, ok, detail))
        logger.info("%s %s: %s", "PASS" if ok else "FAIL", name, detail)

    @property
    def ok(self) -> bool:
        return all(ok for _, ok, _ in self.claims)

    def render(self) -> str:
        lines = [
            "# Rotation proof against a running GoTrue",
            "",
            "| Claim | Result | What was observed |",
            "|---|---|---|",
        ]
        for name, ok, detail in self.claims:
            lines.append(f"| {name} | {'pass' if ok else '**fail**'} | {detail} |")
        lines.append("")
        return "\n".join(lines)


class ProofAuth(SupabaseAuth):
    """The bake-off's driver, started with the watched configuration directory a rotation needs."""

    def __init__(self, env: Environment, config_directory: Path) -> None:
        super().__init__(env)
        self.config_directory = config_directory

    async def start(self) -> dict[str, Any]:
        boot: dict[str, Any] = {}
        # Pulled first, as the bake-off's own run does: a `docker run` that has to pull on a cold
        # runner leaves Postgres unready for longer than the readiness window, which is how one
        # run of this proof failed before it reached its first check.
        for image in (IMAGE, DATABASE_IMAGE, MOCK_IMAGE):
            boot[f"pull_{image}"] = round(await pull(image), 1)
        await self._db.start(
            network=self.env.network,
            aliases=["db"],
            env={"POSTGRES_PASSWORD": "postgres", "POSTGRES_DB": "postgres"},
            cpus=2.0,
            memory="2g",
        )
        self.containers.append(self._db)
        for _ in range(180):
            if "accepting" in await adocker(
                "exec", self._db.name, "pg_isready", "-U", "postgres", check=False
            ):
                break
            await asyncio.sleep(1.0)
        await self._psql(_ROLES_SQL)
        await self._psql(_HOOK_SQL)
        started = time.monotonic()
        await self._idp.start(
            network=self.env.network,
            env=self._environment(),
            volumes={str(self.env.certs): "/ca", str(self.config_directory): CONFIG_MOUNT},
            ports={PORT: PORT},
            cpus=2.0,
            memory="2g",
            command=["auth", "--config-dir", CONFIG_MOUNT],
            # The document the rotation manages carries the private half of the signing key,
            # and is therefore 0600: the provider must run as the user that owns it. That is
            # a deployment requirement, not an accident of this proof.
            user=_host_user(),
        )
        self.containers.append(self._idp)
        await wait_http(f"{BASE}/health", timeout=180.0)
        boot["seconds_to_ready"] = round(time.monotonic() - started, 2)
        return boot


def _host_user() -> str | None:
    getuid = getattr(os, "getuid", None)
    getgid = getattr(os, "getgid", None)
    if getuid is None or getgid is None:  # not a POSIX host; the default user stands
        return None
    return f"{getuid()}:{getgid()}"


@dataclass
class Load:
    """Sign-ins and refreshes in a loop, counting every refusal, until it is stopped."""

    cand: SupabaseAuth
    users: list[tuple[str, str]]
    interval: float = 0.05
    failures: list[str] = field(default_factory=list)
    refreshes: int = 0
    sign_ins: int = 0
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    _task: asyncio.Task[None] | None = None

    async def _loop(self) -> None:
        sessions: dict[int, Tokens] = {}
        for index, user in enumerate(self.users):
            try:
                sessions[index] = await self.cand.sign_in(*user)
                self.sign_ins += 1
            except Exception as error:
                self.failures.append(f"sign-in: {type(error).__name__}: {error}"[:160])
        self.ready.set()
        while True:
            for index in range(len(self.users)):
                if index not in sessions:
                    continue
                try:
                    sessions[index] = await self.cand.refresh(sessions[index])
                    self.refreshes += 1
                except Exception as error:
                    self.failures.append(f"refresh: {type(error).__name__}: {error}"[:160])
            await asyncio.sleep(self.interval)

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


async def live_jwks(url: str) -> list[dict[str, Any]]:
    async with httpx2.AsyncClient(timeout=10.0) as client:
        response = await client.get(url)
    response.raise_for_status()
    document: Any = response.json()
    keys_found: list[dict[str, Any]] = document["keys"]
    return keys_found


async def wait_for_kids(url: str, expected: set[str], *, timeout: float) -> set[str]:
    deadline = time.monotonic() + timeout
    seen: set[str] = set()
    while time.monotonic() < deadline:
        seen = {str(key["kid"]) for key in await live_jwks(url)}
        if expected <= seen:
            return seen
        await asyncio.sleep(1.0)
    return seen


async def wait_until_absent(url: str, kid: str, *, timeout: float) -> set[str]:
    """Poll until a key leaves the JWKS: the retirement's effect, not the document asking for it."""
    deadline = time.monotonic() + timeout
    seen: set[str] = set()
    while time.monotonic() < deadline:
        seen = {str(key["kid"]) for key in await live_jwks(url)}
        if kid not in seen:
            return seen
        await asyncio.sleep(1.0)
    return seen


async def wait_for_signer(
    cand: SupabaseAuth, user: tuple[str, str], expected: str, *, timeout: float
) -> tuple[str, Tokens]:
    """Poll until a freshly minted token is signed by `expected`.

    A key is published before it signs — that is the whole point of publishing first — so the JWKS
    cannot say whether a promotion has taken effect. Which key signs a new token can.
    """
    deadline = time.monotonic() + timeout
    tokens = await cand.sign_in(*user)
    while time.monotonic() < deadline:
        tokens = await cand.sign_in(*user)
        kid = str(jwt.get_unverified_header(tokens.access_token).get("kid"))
        if kid == expected:
            return kid, tokens
        await asyncio.sleep(1.0)
    return str(jwt.get_unverified_header(tokens.access_token).get("kid")), tokens


def write(policy: rotate.Policy, path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "jwks_url": policy.jwks_url,
                "apple_team_id": policy.apple_team_id,
                "apple_key_id": policy.apple_key_id,
                "apple_client_id": policy.apple_client_id,
                "apple_team_key_file": policy.apple_team_key_file,
                "legacy_hmac_file": policy.legacy_hmac_file,
                "key_lifetime_seconds": policy.key_lifetime_seconds,
                "propagation_seconds": policy.propagation_seconds,
                "overlap_seconds": policy.overlap_seconds,
                "apple_lifetime_seconds": policy.apple_lifetime_seconds,
                "apple_renew_before_seconds": policy.apple_renew_before_seconds,
                "apple_alarm_before_seconds": policy.apple_alarm_before_seconds,
            }
        ),
        encoding="utf-8",
    )


async def run(out: Path) -> int:
    out.mkdir(parents=True, exist_ok=True)
    evidence = Evidence()
    certs = out / "certs"
    pki.write_authority_and_server(certs, list(ALL_HOSTS))
    pki.write_apple_team_key(certs)

    base = out / "identity"
    store = Store(base=base)
    store.keys_directory.mkdir(parents=True, exist_ok=True)
    policy = rotate.Policy(
        jwks_url=f"{BASE}/.well-known/jwks.json",
        apple_team_id=pki.APPLE_TEAM_ID,
        apple_key_id=pki.APPLE_KEY_ID,
        apple_client_id=APPLE_CLIENT_ID,
        apple_team_key_file=str(certs / pki.APPLE_PRIVATE_KEY_FILE),
        legacy_hmac_file="",
        # Short intervals and the real clock. Every apply is a real write and a real
        # reload, so the proof observes the provider's own timing instead of racing it.
        # The overlap must outlast every gap between two applies here, or a key would be retired
        # between the write that publishes it and the check that needs it.
        key_lifetime_seconds=10,
        propagation_seconds=6,
        overlap_seconds=25,
        # Real-time intervals here too: a secret that lives twenty seconds is due for renewal five
        # seconds after it is minted, so the proof does not need a synthetic clock to reach it.
        apple_lifetime_seconds=20,
        apple_renew_before_seconds=15,
        apple_alarm_before_seconds=5,
    )
    write(policy, base / "rotation.json")

    http = httpx2.AsyncClient(timeout=60.0)
    browser = Browser(certs / pki.CA_FILE, TLS_PORT)
    mock = Container("mock-providers", MOCK_IMAGE)
    environment = Environment(
        work=out,
        certs=certs,
        network=NETWORK,
        mock_tls_port=TLS_PORT,
        browser=browser,
        mail=Mailpit("http://127.0.0.1:8025"),
        mock=MockControl(f"http://127.0.0.1:{CONTROL_PORT}"),
        http=http,
    )
    await create_network(NETWORK)
    cand = ProofAuth(environment, store.config_directory)
    load: Load | None = None
    try:
        await mock.start(
            network=NETWORK,
            aliases=list(ALL_HOSTS),
            env={"PYTHONPATH": "/repo", "PYTHONDONTWRITEBYTECODE": "1"},
            volumes={str(REPOSITORY / "tools"): "/repo/tools", str(certs): "/certs"},
            ports={TLS_PORT: 443, CONTROL_PORT: 8080},
            command=["sh", "-c", MOCK_COMMAND],
        )
        await wait_http(f"http://127.0.0.1:{CONTROL_PORT}/_ctl/health", timeout=240.0)
        logger.info("boot: %s", await cand.start())

        users = [(f"rotation{i}@students.test", PASSWORD) for i in range(LOAD_USERS + 1)]
        for email, password in users:
            await cand.create_user(email, password)
        # Signed before the tool has written anything, so this token came from a key the tool has
        # never seen. It is the token adoption has to keep verifiable.
        foreign = await cand.sign_in(*users[0])

        deployment = rotate.Deployment(store=store, policy=policy)
        probe = rotate.HttpProbe(policy.jwks_url)
        first = await rotate.apply(
            deployment, probe=probe, now=int(time.time()), timeout=RELOAD_WAIT
        )
        evidence.check(
            "bootstrap writes a key the provider serves",
            first.ok and bool(store.read_config()),
            f"steps {[step.action for step in first.steps]}, failures {first.failures}",
        )
        first_kid = keys.active(
            [keys.from_state(entry) for entry in store.load_state()["keys"]]
        ).kid
        foreign_kid = str(jwt.get_unverified_header(foreign.access_token).get("kid"))
        served = await wait_for_kids(policy.jwks_url, {first_kid, foreign_kid}, timeout=RELOAD_WAIT)
        evidence.check(
            "the provider serves the bootstrapped key and keeps the one it already had",
            {first_kid, foreign_kid} <= served,
            f"steps {[(step.action, step.detail) for step in first.steps]}, "
            f"foreign kid {foreign_kid}, kids {sorted(served)}",
        )

        load = Load(cand=cand, users=users[1:])
        load.start()
        await asyncio.wait_for(load.ready.wait(), timeout=60.0)
        # The claim adoption exists for, checked while the adopted key is still inside its
        # overlap and through Eulen's own verifier: a token signed before the tool wrote
        # anything must still be accepted afterwards.
        provider = eulen.build_provider(
            http,
            provider="bakeoff",
            issuer=cand.issuer,
            jwks_url=cand.jwks_url,
            audience=cand.audience,
        )
        adopted_survivor = await eulen.verify(provider, foreign.access_token)
        evidence.check(
            "a token signed by a key the tool never minted still verifies after the first write",
            bool(adopted_survivor.get("ok")),
            f"Eulen's verifier said {json.dumps(adopted_survivor)[:200]}",
        )
        # Minted under the tool's own first key, so this one tests the overlap rather than adoption.
        before_rotation = await cand.sign_in(*users[0])

        # Publish, then promote, both while the load runs and on the real clock.
        await asyncio.sleep(policy.key_lifetime_seconds + 1)
        published = await rotate.apply(deployment, probe=probe, timeout=RELOAD_WAIT)
        pending_kid = next(
            keys.from_state(entry).kid
            for entry in store.load_state()["keys"]
            if keys.from_state(entry).state == keys.PENDING
        )
        kids_after_publish = await wait_for_kids(
            policy.jwks_url, {first_kid, pending_kid}, timeout=RELOAD_WAIT
        )
        evidence.check(
            "publish lists the next key beside the signing one",
            {first_kid, pending_kid} <= kids_after_publish,
            f"steps {[step.action for step in published.steps]}, kids {sorted(kids_after_publish)}",
        )

        # Long enough for the promotion to be due *and* for the key adopted at the bootstrap to have
        # finished its overlap, since `promote` will not run while any other key is inside one.
        await asyncio.sleep(policy.propagation_seconds + policy.overlap_seconds)
        promoted = await rotate.apply(deployment, probe=probe, timeout=RELOAD_WAIT)
        kids_after_promote = await wait_for_kids(
            policy.jwks_url, {first_kid, pending_kid}, timeout=RELOAD_WAIT
        )
        evidence.check(
            "promote keeps the previous key published",
            first_kid in kids_after_promote,
            f"steps {[step.action for step in promoted.steps]}, kids {sorted(kids_after_promote)}",
        )

        # A published key starts signing only when the provider next reloads, so the observable that
        # the promotion took effect is which key signs a *new* token, not what the JWKS lists.
        fresh_kid, fresh = await wait_for_signer(cand, users[0], pending_kid, timeout=RELOAD_WAIT)
        evidence.check(
            "new tokens are signed by the promoted key",
            fresh_kid == pending_kid,
            f"token kid {fresh_kid}, promoted {pending_kid}",
        )

        # The other claim the overlap exists for: a token minted under the key that has just stopped
        # signing is still accepted, because that key stays published.
        survivor = await eulen.verify(provider, before_rotation.access_token)
        evidence.check(
            "a token minted before the rotation still verifies after it",
            bool(survivor.get("ok")),
            f"Eulen's verifier said {json.dumps(survivor)[:200]}",
        )
        newest = await eulen.verify(provider, fresh.access_token)
        evidence.check(
            "a token minted after the rotation verifies through Eulen's verifier",
            bool(newest.get("ok")),
            f"Eulen's verifier said {json.dumps(newest)[:200]}",
        )

        # Retirement: once the overlap that covers the tokens it signed has elapsed, the key that
        # stopped signing leaves the document and the JWKS.
        await asyncio.sleep(policy.overlap_seconds + 1)
        dropped = await rotate.apply(deployment, probe=probe, timeout=RELOAD_WAIT)
        kids_after_drop = await wait_until_absent(policy.jwks_url, first_kid, timeout=RELOAD_WAIT)
        evidence.check(
            "retirement removes the previous key once its overlap has elapsed",
            first_kid not in kids_after_drop,
            f"steps {[step.action for step in dropped.steps]}, kids {sorted(kids_after_drop)}",
        )

        # Apple: replace the client secret, then use Apple's flow again. The mock validates
        # the presented secret Apple's way — signature against the team key, and the
        # claims Apple requires — so a sign-in completing proves the provider still holds
        # a secret Apple would take. It cannot tell the new secret from the old one,
        # because both are valid by design; what makes the replacement safe is the check
        # in `apple.verify` before it is ever written.
        first_secret = store.read_config()[rotate.APPLE_SECRET_VARIABLE]
        await asyncio.sleep(policy.apple_lifetime_seconds - policy.apple_renew_before_seconds + 1)
        rotated = await rotate.apply(deployment, probe=probe, timeout=RELOAD_WAIT)
        second_secret = store.read_config()[rotate.APPLE_SECRET_VARIABLE]
        evidence.check(
            "Apple's client secret is replaced",
            second_secret != first_secret
            and any(step.action == "apple-renewed" for step in rotated.steps),
            f"steps {[step.action for step in rotated.steps]}",
        )
        apple_identity = identity_for("apple", 1, email="rotation-apple@students.test")
        await environment.mock.queue("apple", **apple_identity)
        log_before = len(await environment.mock.log())
        social = await cand.social("apple", email_hint="rotation-apple@students.test")
        exchange = [
            entry
            for entry in await environment.mock.log(since=log_before)
            if "token" in str(entry.get("path", ""))
        ]
        evidence.check(
            "a mock Apple sign-in succeeds after the secret is replaced",
            social.status == "tokens",
            f"status {social.status} {social.detail[:200]}; "
            f"provider saw {json.dumps(exchange)[:300]}",
        )

        # A document GoTrue refuses must not become an incident.
        good = store.read_config()
        broken = json.dumps(
            [
                keys.generate("broken-a", created_at=1).emitted(),
                keys.generate("broken-b", created_at=2).emitted(),
            ]
        )
        store.config.write_text(json.dumps({"GOTRUE_JWT_KEYS": broken}), encoding="utf-8")
        before_failure = len(load.failures)
        await asyncio.sleep(RELOAD_WAIT)
        kids_during_failure = {str(key["kid"]) for key in await live_jwks(policy.jwks_url)}
        evidence.check(
            "a key set with two signers is refused without disturbing the running service",
            "broken-a" not in kids_during_failure
            and len(load.failures) == before_failure
            and keys.active([keys.from_state(entry) for entry in store.load_state()["keys"]]).kid
            in kids_during_failure,
            f"kids {sorted(kids_during_failure)}, load failures {len(load.failures)}",
        )
        store.write_config(good)
        await wait_for_kids(policy.jwks_url, {pending_kid}, timeout=RELOAD_WAIT)

        evidence.check(
            "no request failed while the rotation was applied",
            not load.failures,
            f"{load.sign_ins} sign-ins and {load.refreshes} refreshes, failures {load.failures}",
        )
        trail = store.audit.read_text(encoding="utf-8")
        state_text = store.state.read_text(encoding="utf-8")
        evidence.check(
            "the audit trail records the rotations without carrying material",
            first_secret not in trail
            and second_secret not in trail
            and '"d"' not in trail
            and '"d"' in state_text,
            f"{len(store.read_audit())} audit records, "
            f"client secrets absent from the trail: "
            f"{first_secret not in trail and second_secret not in trail}, "
            f"private material present only in the 0600 state file: "
            f"{'"d"' not in trail and '"d"' in state_text}",
        )
    except Exception:
        logger.exception("the proof stopped early")
        evidence.check("the proof ran to completion", False, "see the log")
    finally:
        if load is not None:
            await load.stop()
        await cand.identity_container.stop()
        await cand.stop()
        await mock.stop()
        await remove_network(NETWORK)
        await browser.aclose()
        await environment.mail.aclose()
        await environment.mock.aclose()
        await http.aclose()
    (out / "proof.md").write_text(evidence.render(), encoding="utf-8")
    (out / "proof.json").write_text(
        json.dumps([{"claim": n, "ok": o, "observed": d} for n, o, d in evidence.claims], indent=1),
        encoding="utf-8",
    )
    return 0 if evidence.ok else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    raise SystemExit(asyncio.run(run(args.out.resolve())))


if __name__ == "__main__":
    main()
