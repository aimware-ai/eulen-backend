"""The image this repository builds, started by the entrypoint it ships, through the same gates.

The bake-off measured the upstream image configured by hand in Python. This driver measures the
*deployment*: the Dockerfile under `vendors/supabase_auth/image/`, the variables the environment
template documents, the SQL files the entrypoint applies at boot, and the rotation that writes into
the watched directory. It exists because "the configuration is equivalent" is an argument, and a
gate battery that passes against the built artifact is evidence.

Three things differ from `SupabaseAuth` on purpose:

* the harness's own role and hook SQL is *not* applied — the entrypoint applies
  `vendors/supabase_auth/sql/`, which is the half of the integration a parity test can only compare
  textually;
* `rotate_keys` is the real mechanism (a document written into the watched directory, picked up by
  GoTrue's reloader, with the service up) rather than a container recreation; and
* `enable_captcha` recreates the container while keeping the volume, which is what a redeploy is,
  so the gate also shows the signing key set surviving one.

The environment handed to the container is the proven one, from `SupabaseAuth._environment`, plus
the variables the entrypoint requires. A variable the deployment needs and the proven configuration
never set therefore shows up as a container that refuses to boot, not as a comment.

**Mail is the one place the two differ by design** (founder decision D20, architecture §32.115).
The proven configuration sent GoTrue's own mail to a sink; the deployment hands every message to
the backend's send-email hook and its entrypoint refuses a mail transport of GoTrue's own. So this
driver drops the proven SMTP and link-path variables, points the hook at a receiver of its own
(`hook_receiver.py`), and completes a verification the way the client does — the token hash the
hook was handed, posted to `POST /verify`.

The rotation intervals are shortened so a gate can observe a publish and a promotion inside one job.
The *base document* is the file the image ships — read, not restated — so a template that stops
parsing fails the run, and the overlap stays longer than anything a gate waits for, so the overlap
is exercised rather than bypassed.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Final

import jwt

from tools.identity_bakeoff import pki
from tools.identity_bakeoff.candidates.base import (
    PASSWORD,
    Environment,
    SetupReport,
    Tokens,
)
from tools.identity_bakeoff.candidates.supabase import (
    BASE,
    DATABASE_IMAGE,
    PORT,
    SupabaseAuth,
)
from tools.identity_bakeoff.dockerx import Container, adocker, wait_http, wait_postgres
from tools.identity_bakeoff.hook_receiver import PATH as HOOK_PATH
from tools.identity_bakeoff.hook_receiver import HookReceiver

ROOT: Final = Path(__file__).resolve().parents[3]
DOCKERFILE: Final = ROOT / "vendors" / "supabase_auth" / "image" / "Dockerfile"
TEMPLATE: Final = ROOT / "vendors" / "supabase_auth" / "config" / "rotation.json.example"

IMAGE: Final = "eulen/supabase-auth:deployed"
"""A local tag. The service manifest is what names the image for a platform."""

VOLUME_MOUNT: Final = "/var/lib/auth"
"""Where the entrypoint expects its volume, and where the runbook says to mount one."""

ROTATION_TEMPLATE_MOUNT: Final = "/etc/auth/rotation.json"

HOOK_HOST: Final = "host.docker.internal"
"""The name the identity container reaches the runner by, for the send-email hook's receiver."""

RUN_USER: Final = "supabase"
"""The user the upstream image already declares, which the entrypoint drops to."""

SERVICE_DB_USER: Final = "supabase_auth_admin"
SERVICE_DB_PASSWORD: Final = "service-role-password-1234"
ADMIN_DB_URL: Final = "postgres://postgres:postgres@db:5432/postgres"
PROBE_EMAIL: Final = "rotation-probe@students.test"

TEMPLATE_OVERRIDES: Final = {
    "key_lifetime_seconds": 86_400,
    "propagation_seconds": 3,
    "overlap_seconds": 120,
}
"""Short enough to observe in one job, with an overlap longer than any gate waits."""


def _test_policy() -> dict[str, Any]:
    """The shipped template with the three intervals a gate needs to see move."""
    document = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    return {**document, **TEMPLATE_OVERRIDES}


def _kid(tokens: Tokens) -> str:
    return str(jwt.get_unverified_header(tokens.access_token).get("kid"))


class SupabaseAuthDeployed(SupabaseAuth):
    """The production integration, measured by the battery that chose the provider."""

    name = "supabase-deployed"

    def __init__(self, env: Environment) -> None:
        super().__init__(env)
        self._idp = Container(f"{self.name}-idp", IMAGE)
        self._db = Container(f"{self.name}-db", DATABASE_IMAGE)
        self._volume = env.work / "auth-volume"
        self._volume.mkdir(parents=True, exist_ok=True)
        self._policy = env.work / "test-rotation.json"
        self._policy.write_text(json.dumps(_test_policy(), indent=2), encoding="utf-8")
        self._probe_ready = False
        self._hook = HookReceiver(secrets.token_bytes(32))

    # ------------------------------------------------------------------ lifecycle
    async def _build(self) -> float:
        """Build the deployment's image. The artifact is the thing tested, so this always runs."""
        started = time.monotonic()
        await adocker("build", "--file", str(DOCKERFILE), "--tag", IMAGE, str(ROOT), timeout=2400.0)
        return round(time.monotonic() - started, 2)

    def _deployment_environment(self) -> dict[str, str]:
        """The proven configuration, its mail handed to the hook, plus every variable the
        entrypoint requires."""
        proven = {
            name: value
            for name, value in self._environment().items()
            if not (
                (name.startswith("GOTRUE_SMTP_") and name != "GOTRUE_SMTP_MAX_FREQUENCY")
                or name.startswith("GOTRUE_MAILER_URLPATHS_")
            )
        }
        return {
            **proven,
            "GOTRUE_HOOK_SEND_EMAIL_ENABLED": "true",
            # GoTrue accepts plain `http` for this name only (`ValidateExtensibilityPoint`), which
            # is what `extra_hosts` maps to the runner below.
            "GOTRUE_HOOK_SEND_EMAIL_URI": f"http://{HOOK_HOST}:{self._hook.port}{HOOK_PATH}",
            "GOTRUE_HOOK_SEND_EMAIL_SECRETS": self._hook.secret,
            "AUTH_BASE_DIR": VOLUME_MOUNT,
            "AUTH_RUN_USER": RUN_USER,
            "AUTH_DATABASE_ADMIN_URL": ADMIN_DB_URL,
            "AUTH_DATABASE_SERVICE_URL": (
                f"postgres://{SERVICE_DB_USER}:{SERVICE_DB_PASSWORD}@db:5432/postgres"
            ),
            "AUTH_DB_ADMIN_PASSWORD": SERVICE_DB_PASSWORD,
            "AUTH_APPLE_TEAM_ID": pki.APPLE_TEAM_ID,
            "AUTH_APPLE_KEY_ID": pki.APPLE_KEY_ID,
            "AUTH_APPLE_TEAM_KEY": (self.env.certs / pki.APPLE_PRIVATE_KEY_FILE).read_text(
                encoding="utf-8"
            ),
            # Nothing else beyond the proven environment is invented here: the entrypoint requires
            # the captcha secret only when Turnstile is switched on, so outside the mail this driver
            # carries exactly what the battery's own candidate carries — which is the parity the
            # comparison rests on.
        }

    async def _start_identity(self) -> None:
        """(Re)create the identity container from the current environment, keeping the volume."""
        await self._idp.stop()
        self._idp = Container(f"{self.name}-idp", IMAGE)
        await self._idp.start(
            network=self.env.network,
            env=self._deployment_environment(),
            volumes={
                str(self.env.certs): "/ca",
                str(self._policy): ROTATION_TEMPLATE_MOUNT,
            },
            writable_volumes={str(self._volume): VOLUME_MOUNT},
            ports={PORT: PORT},
            cpus=2.0,
            memory="2g",
            extra_hosts={HOOK_HOST: "host-gateway"},
        )
        # This driver has its own start path, so it does its own bookkeeping: the container the
        # evidence bundle reads logs from and that `stop` tears down is the one that replaced the
        # previous one.
        self.containers.append(self._idp)

    async def start(self) -> dict[str, Any]:
        boot: dict[str, Any] = {}
        boot["image_build_seconds"] = await self._build()
        self._hook.start()
        await self._db.start(
            network=self.env.network,
            aliases=["db"],
            env={"POSTGRES_PASSWORD": "postgres", "POSTGRES_DB": "postgres"},
            cpus=1.0,
            memory="1g",
        )
        self.containers.append(self._db)
        database_started = time.monotonic()
        await wait_postgres(self._db.name, "postgres")
        boot["database_ready_seconds"] = round(time.monotonic() - database_started, 2)

        # Deliberately no `_psql(_ROLES_SQL)` and no `_psql(_HOOK_SQL)`: applying those is the
        # entrypoint's job, and a driver that did it for the container would be testing the harness.
        await self._start_identity()
        boot["seconds_to_ready"] = round(await self._wait_for_health(), 2)
        return boot

    async def stop(self) -> None:
        await super().stop()
        self._hook.stop()

    async def complete_verification(self, email: str) -> None:
        """The client's half of a mailed confirmation: the token hash the hook was handed, posted
        with its type to `POST /verify`, which answers with a session when it is honoured."""
        data = await self._hook.wait_for(email, "signup")
        response = await self.env.http.post(
            f"{BASE}/verify", json={"type": "signup", "token_hash": data["token_hash"]}
        )
        if response.status_code != 200 or not response.json().get("access_token"):
            raise RuntimeError(f"verification refused: {response.status_code}")

    async def configure(self) -> SetupReport:
        report = await super().configure()
        report.workarounds = [
            "A deployment supplies an Apple team key, a volume and a database; the image needs no "
            "workaround of its own: the signing key set is the rotation's, the email_verified hook "
            "is in sql/, and Apple's client secret is minted rather than pasted in",
        ]
        return report

    # ------------------------------------------------------------------ keys
    async def _jwks_kids(self) -> set[str]:
        response = await self.env.http.get(self.jwks_url)
        return {str(entry["kid"]) for entry in response.json().get("keys", []) if entry.get("kid")}

    async def _rotate(self, *arguments: str) -> str:
        """Run the rotation the way the deployment runs it: as the run user, through the CLI."""
        return await self._idp.exec(
            "su-exec",
            RUN_USER,
            "python3",
            "-m",
            "vendors.supabase_auth.rotation.rotate",
            "--base",
            VOLUME_MOUNT,
            "apply",
            *arguments,
            "--applied-by",
            "bakeoff",
            timeout=180.0,
        )  # fmt: skip

    async def _signed_in_kid(self) -> str:
        return _kid(await self.sign_in(PROBE_EMAIL, PASSWORD))

    async def _wait_until(self, condition: Callable[[], Awaitable[bool]]) -> bool:
        deadline = time.monotonic() + 90.0
        while time.monotonic() < deadline:
            if await condition():
                return True
            await asyncio.sleep(1.0)
        return False

    async def _wait_for_health(self) -> float:
        """Wait for the service, and on failure say what the container said.

        The entrypoint refuses a bad configuration in its first second and names the variable it
        wanted, where `wait_http` reports a five-minute `ConnectError` that reads like a networking
        problem. Both failures this driver has had were of that shape, and each cost a round trip to
        a log artifact to explain.
        """
        try:
            return await wait_http(f"{BASE}/health", timeout=300.0)
        except Exception as error:  # the point is to add the container's own account of it
            logs = await self._idp.logs()
            raise RuntimeError(f"{error}\n--- {self._idp.name} ---\n{logs}") from error

    async def rotate_keys(self) -> dict[str, Any]:
        """The real mechanism: a document in the watched directory, with the service up.

        No container is recreated and nothing restarts, so the downtime a deployment pays for a key
        rotation is zero — which is precisely the claim `--config-dir` exists to make.
        """
        if not self._probe_ready:
            await self.create_user(PROBE_EMAIL, PASSWORD)
            self._probe_ready = True
        before_keys = await self._jwks_kids()
        before_kid = await self._signed_in_kid()

        started = time.monotonic()
        await self._rotate("--force")

        async def published() -> bool:
            return len(await self._jwks_kids()) > len(before_keys)

        published_ok = await self._wait_until(published)

        # The promotion is due once the propagation delay has elapsed; the loop's own pass takes
        # it eventually, and asking again is what an operator does.
        await asyncio.sleep(TEMPLATE_OVERRIDES["propagation_seconds"] + 2)
        await self._rotate()

        async def signs_a_new_key() -> bool:
            return await self._signed_in_kid() != before_kid

        promoted_ok = await self._wait_until(signs_a_new_key)
        return {
            "mechanism": "a rotation through the watched directory; the service is not restarted",
            "config_dir": f"{VOLUME_MOUNT}/config",
            "downtime_seconds": 0.0,
            "wall_seconds": round(time.monotonic() - started, 2),
            "old_kid": before_kid,
            "new_kid": await self._signed_in_kid(),
            "candidate_key_published": published_ok,
            "the_new_key_signs": promoted_ok,
            "volume": str(self._volume),
        }

    async def enable_captcha(self) -> dict[str, Any]:
        """Turn Turnstile on the way a deployment does: the variable changes, the container does.

        The volume survives, which is what holding the keys in one is for: the signing key set is
        not regenerate-on-boot state, and the boot rotation is a no-op because nothing is due.
        """
        self._captcha = True
        await self._start_identity()
        seconds = await self._wait_for_health()
        self.setup.restarts += 1
        return {
            "mechanism": "GOTRUE_SECURITY_CAPTCHA_* in the environment and a container recreation",
            "downtime_seconds": round(seconds, 2),
            "provider": "turnstile",
            "applies_to": "sign-up and password sign-in (the client must send a token on both)",
            "keys_after_restart": sorted(await self._jwks_kids()),
        }


__all__ = ["SupabaseAuthDeployed"]
