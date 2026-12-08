"""Account emails end to end, against the pinned identity provider (§32.115, founder decision D20).

`python -m tools.account_email_e2e --out <dir>`, in CI's `Account email (end to end)` job on every
pull request. It needs Docker, and `DATABASE_URL` and `REDIS_URL` pointing at a migrated Postgres
and a Redis — the job's own service containers.

What runs, all of it real:

- **the identity provider** — `vendors/supabase_auth/pins.py`'s `IMAGE_REFERENCE`, the image the
  deployment is built from, configured with the template's own mail settings
  (`vendors/supabase_auth/config/auth.env.example`): the send-email hook on, the per-address
  interval, autoconfirm off, the role and hook SQL the entrypoint applies;
- **the backend** — `eulen.main:create_app` under uvicorn, with its real hook, mailer and settings;
- **the mail provider's side** — a capture server at `EMAIL_API_URL`, standing where Resend's
  endpoint stands, which records exactly the request the backend sends and answers as Resend does.

What it proves, each step against the server's own answers: a sign-up makes the identity provider
call the backend's hook; the backend sends a message in the student's language whose link is the
client's `/verify` with a token hash and a type; that token hash, posted to the identity provider's
`POST /verify` as the client posts it, confirms the address. Then the same for a password reset, a
sign-in link and an email change to both addresses; an Arabic sign-up's account keeping Arabic
after its first authenticated request; the saved preference deciding the language
once the student has a Eulen account; English when the client sent no language; the
per-address interval still refusing a second message inside a second; a password change from a
session more than a day old refused until the code the backend emails comes back with it; and
afterwards no token hash or link in the backend's log, its database or its Redis.

**Differences from production, each deliberate.** Plain `http` on loopback (GoTrue accepts it only
there); no Turnstile, which a script cannot solve; no OAuth providers, which no mail flow touches;
and the provider's signing keys and secrets generated for the run.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qs, urlsplit

import httpx2
import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from config import Environment, inherited_environment, load_settings
from eulen.accounts.account_email import WORDS, MessageKind
from eulen.accounts.models import Language
from eulen.accounts.send_email_hook import HOOK_PATH
from eulen.data.engine import normalise_database_url
from tools.identity_bakeoff.hook_receiver import free_port
from vendors.supabase_auth.pins import IMAGE_DIGEST, IMAGE_REFERENCE, UPSTREAM_RELEASE

logger = logging.getLogger("account_email_e2e")

REPOSITORY: Final = Path(__file__).resolve().parents[1]
TEMPLATE: Final = REPOSITORY / "vendors" / "supabase_auth" / "config" / "auth.env.example"
SQL: Final = REPOSITORY / "vendors" / "supabase_auth" / "sql"

GOTRUE_PORT: Final = 9999
GOTRUE: Final = f"http://localhost:{GOTRUE_PORT}"
CLIENT_ORIGIN: Final = "http://localhost:3000"
CONTAINER: Final = "eulen-account-email-e2e"
AUTH_DATABASE: Final = "eulen_e2e_auth"
PASSWORD: Final = "a-Long-and-unguessable-passw0rd!"
SENDER: Final = "Eulen <no-reply@eulen.test>"

FROM_TEMPLATE: Final = (
    "GOTRUE_API_HOST",
    "GOTRUE_JWT_AUD",
    "GOTRUE_JWT_EXP",
    "GOTRUE_JWT_DEFAULT_GROUP_NAME",
    "GOTRUE_JWT_ADMIN_ROLES",
    "GOTRUE_DB_DRIVER",
    "GOTRUE_DB_NAMESPACE",
    "DB_NAMESPACE",
    "GOTRUE_HOOK_SEND_EMAIL_ENABLED",
    "GOTRUE_SMTP_MAX_FREQUENCY",
    "GOTRUE_MAILER_AUTOCONFIRM",
    "GOTRUE_EXTERNAL_EMAIL_ENABLED",
    "GOTRUE_EXTERNAL_PHONE_ENABLED",
    "GOTRUE_DISABLE_SIGNUP",
    "GOTRUE_HOOK_CUSTOM_ACCESS_TOKEN_ENABLED",
    "GOTRUE_HOOK_CUSTOM_ACCESS_TOKEN_URI",
    "GOTRUE_RATE_LIMIT_EMAIL_SENT",
    "GOTRUE_RATE_LIMIT_VERIFY",
    "GOTRUE_RATE_LIMIT_TOKEN_REFRESH",
    "GOTRUE_RATE_LIMIT_OTP",
    "GOTRUE_RATE_LIMIT_HEADER",
    "GOTRUE_MAILER_OTP_LENGTH",
    "GOTRUE_MAILER_OTP_EXP",
    "GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION",
)
"""The template's settings this run takes verbatim, so the mail behaviour proven here is the
deployment's: a changed value in the template is a changed value here."""


class StepFailedError(AssertionError):
    """A step did not do what the deployment promises."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise StepFailedError(message)


def template_values() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in TEMPLATE.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        values[name.strip()] = value.strip()
    taken = {name: values[name] for name in FROM_TEMPLATE}
    placeholders = [name for name, value in taken.items() if "<" in value]
    require(not placeholders, f"the template's {placeholders} are placeholders")
    return taken


# --------------------------------------------------------------------- the provider's side ---


@dataclass
class Captured:
    headers: dict[str, str]
    body: dict[str, Any]

    @property
    def to(self) -> str:
        return str(self.body["to"][0])


@dataclass
class CaptureServer:
    """Where Resend's endpoint would be: records each request and answers as Resend does."""

    port: int = field(default_factory=free_port)
    captured: list[Captured] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _server: ThreadingHTTPServer | None = None

    def start(self) -> None:
        capture = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # the name `http.server` dispatches a POST to
                body = self.rfile.read(int(self.headers.get("content-length", "0")))
                with capture._lock:
                    capture.captured.append(
                        Captured(
                            headers={
                                "authorization": self.headers.get("authorization", ""),
                                "idempotency-key": self.headers.get("idempotency-key", ""),
                                "path": self.path,
                            },
                            body=json.loads(body),
                        )
                    )
                answer = json.dumps({"id": str(uuid.uuid4())}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — stdlib's name
                """Silent: what was captured is asserted on, not logged."""

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    async def wait_for(self, to: str, *, count: int = 1, timeout: float = 20.0) -> list[Captured]:
        """The last `count` messages to `to`, once `count` messages to it have arrived in all."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                matching = [message for message in self.captured if message.to == to]
            if len(matching) >= count:
                return matching[-count:]
            await asyncio.sleep(0.2)
        raise StepFailedError(f"no message to {to} reached the mail provider within {timeout:.0f}s")

    def count_to(self, to: str) -> int:
        with self._lock:
            return sum(1 for message in self.captured if message.to == to)


# ------------------------------------------------------------------------------ the links ---


@dataclass(frozen=True)
class Link:
    token_hash: str
    type: str


def link_in(message: Captured) -> Link:
    """The one verification link in the plain-text part, checked to be exactly the client's
    `/verify` with a token hash and a type, and the same link the HTML carries."""
    lines = [line for line in message.body["text"].splitlines() if "/verify?" in line]
    require(len(lines) == 1, f"one link in the plain-text part, found {len(lines)}")
    url = urlsplit(lines[0])
    require(f"{url.scheme}://{url.netloc}" == CLIENT_ORIGIN, "the link is on the client's origin")
    require(url.path == "/verify", "the link is the client's /verify route")
    query = parse_qs(url.query, strict_parsing=True)
    require(set(query) == {"token_hash", "type"}, f"the link carries exactly {sorted(query)}")
    escaped = lines[0].replace("&", "&amp;")
    require(f'href="{escaped}"' in message.body["html"], "the button carries the same link")
    return Link(token_hash=query["token_hash"][0], type=query["type"][0])


def check_message(message: Captured, kind: MessageKind, language: Language) -> None:
    words = WORDS[kind]
    body = message.body
    require(body["from"] == SENDER, "sent from the configured sender")
    require(
        body["subject"] == words.subject.resolve(language),
        f"subject in {language.value}: {body['subject']!r}",
    )
    direction = "rtl" if language is Language.AR else "ltr"
    require(
        body["html"].startswith(f'<!DOCTYPE html><html lang="{language.value}" dir="{direction}">'),
        f"the HTML part is {language.value}/{direction}",
    )
    require(
        [attachment["content_id"] for attachment in body["attachments"]] == ["eulen-app-icon"],
        "the icon travels inline",
    )
    require(message.headers["authorization"].startswith("Bearer "), "the provider's key is sent")
    require(message.headers["idempotency-key"].startswith("eulen-account-email/"), "idempotent")
    require(message.headers["path"] == "/emails", "posted to the send endpoint")


# ----------------------------------------------------------------------------- the servers ---


def signing_keys() -> tuple[str, str]:
    """The identity provider's key set — one ES256 key that signs, and the HS256 admin key it
    refuses to boot without — and the admin secret."""
    key = ec.generate_private_key(ec.SECP256R1())
    jwk: dict[str, Any] = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key))
    jwk.update(kid=str(uuid.uuid4()), alg="ES256", use="sig", key_ops=["sign", "verify"])
    admin = secrets.token_urlsafe(32)
    oct_key = {
        "kty": "oct",
        "k": base64.urlsafe_b64encode(admin.encode()).rstrip(b"=").decode(),
        "alg": "HS256",
    }
    return json.dumps([jwk, oct_key]), admin


def _engine(url: str, **options: Any) -> AsyncEngine:
    """An engine on `url`, which the backend's own normaliser puts on `asyncpg`."""
    normalised, connect_args = normalise_database_url(url)
    return create_async_engine(normalised, connect_args=connect_args, **options)


async def prepare_auth_database(database_url: str, password: str) -> str:
    """A database of the identity provider's own on the job's Postgres, with the entrypoint's role
    and hook SQL applied exactly as the entrypoint applies them."""
    admin = _engine(database_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            await connection.execute(
                text(f'drop database if exists "{AUTH_DATABASE}" with (force)')
            )
            await connection.execute(text(f'create database "{AUTH_DATABASE}"'))
    finally:
        await admin.dispose()
    url = urlsplit(database_url)
    auth = _engine(url._replace(path=f"/{AUTH_DATABASE}").geturl(), isolation_level="AUTOCOMMIT")
    try:
        async with auth.connect() as connection:
            await connection.execute(
                text("select set_config('eulen.auth_admin_password', :password, false)"),
                {"password": password},
            )
            # Each file is a script of several statements, as `psql --file` runs it in the
            # entrypoint; the driver's own connection runs one through the simple protocol.
            raw = (await connection.get_raw_connection()).driver_connection
            if raw is None:
                raise StepFailedError("the database driver's connection is not open")
            for path in sorted(SQL.glob("*.sql")):
                await raw.execute(path.read_text(encoding="utf-8"))
    finally:
        await auth.dispose()
    return (
        f"postgres://supabase_auth_admin:{password}@{url.hostname}:{url.port or 5432}"
        f"/{AUTH_DATABASE}"
    )


def start_backend(
    port: int, log: Path, capture: CaptureServer, hook_secret: str
) -> subprocess.Popen[bytes]:
    environment = {
        **inherited_environment(without_prefixes=("GOTRUE_",)),
        "EULEN_ENV": "local",
        "LOG_LEVEL": "DEBUG",
        "IDENTITY_ISSUER": GOTRUE,
        "IDENTITY_JWKS_URL": f"{GOTRUE}/.well-known/jwks.json",
        "IDENTITY_AUDIENCE": "authenticated",
        "ACCOUNT_EMAIL_HOOK_SECRETS": hook_secret,
        "CLIENT_ORIGIN": CLIENT_ORIGIN,
        "EMAIL_API_KEY": "re_e2e_" + secrets.token_hex(12),
        "EMAIL_FROM_ADDRESS": SENDER,
        "EMAIL_API_URL": f"http://127.0.0.1:{capture.port}/emails",
    }
    handle = log.open("wb")
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "eulen.main:create_app",
            "--factory",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        env=environment,
        stdout=handle,
        stderr=subprocess.STDOUT,
        cwd=REPOSITORY,
    )


def start_gotrue(environment: Mapping[str, str], work: Path) -> None:
    """The pinned image on the host network, so `localhost` is the runner for both directions —
    and loopback is the one host GoTrue lets a hook use plain `http` for."""
    env_file = work / "gotrue.env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in environment.items()), encoding="utf-8")
    env_file.chmod(0o600)
    subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True, check=False)
    started = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            CONTAINER,
            "--network",
            "host",
            "--env-file",
            str(env_file),
            IMAGE_REFERENCE,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    require(started.returncode == 0, f"docker run failed: {started.stderr.strip()[-2000:]}")


async def wait_until_healthy(client: httpx2.AsyncClient, url: str, timeout: float = 120.0) -> Any:
    deadline = time.monotonic() + timeout
    last = "no answer"
    while time.monotonic() < deadline:
        try:
            response = await client.get(url)
            if response.status_code == 200:
                return response.json()
            last = f"HTTP {response.status_code}"
        except httpx2.HTTPError as error:
            last = type(error).__name__
        await asyncio.sleep(1.0)
    raise StepFailedError(f"{url} did not become healthy within {timeout:.0f}s ({last})")


# ------------------------------------------------------------------------------- the flows ---


def pkce() -> dict[str, str]:
    """What `@supabase/auth-js` sends with `flowType: 'pkce'`: an S256 challenge."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    return {"code_challenge": challenge.decode(), "code_challenge_method": "s256"}


@dataclass
class Run:
    http: httpx2.AsyncClient
    capture: CaptureServer
    backend: str
    database_url: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    hashes: set[str] = field(default_factory=set)

    def step(self, name: str, **facts: Any) -> None:
        self.steps.append({"step": name, "passed": True, **facts})
        logger.info("passed: %s", name)

    async def verify(
        self, link: Link, *, headers: Mapping[str, str] | None = None
    ) -> dict[str, Any]:
        """The client's `/verify`: both values, once, to the identity provider's `POST /verify`."""
        self.hashes.add(link.token_hash)
        response = await self.http.post(
            f"{GOTRUE}/verify",
            json={"type": link.type, "token_hash": link.token_hash},
            headers=dict(headers or {}),
        )
        require(response.status_code == 200, f"POST /verify answered {response.status_code}")
        answer: dict[str, Any] = response.json()
        return answer

    async def receive(self, to: str, *, count: int = 1) -> list[Captured]:
        """The last `count` messages the backend sent to `to`, once it has sent `count` in all."""
        return await self.capture.wait_for(to, count=count)


INTERVAL_SECONDS: Final = 1.0
"""`GOTRUE_SMTP_MAX_FREQUENCY` as the template sets it (`FROM_TEMPLATE`)."""


async def reset_twice(run: Run, address: str) -> tuple[int, httpx2.Response, float]:
    """A password reset and, at once, a second, timed from before the first is sent.

    The identity provider takes the time stamped on the address inside the first request, before it
    calls its hook (`internal/api/mail.go:411`), and refuses another message inside the interval
    from that stamp (`mail.go:402`). Timing from before the first request therefore bounds the gap
    from above: a pair answered inside the interval is a pair whose second request must be refused.
    A runner too slow for that leaves the check inconclusive rather than failed, so the pair is
    tried again past the interval, three times at most.

    Returns the number of messages sent to `address` once the first request was answered — the hook
    is called inside it, so its message has been captured by then — the second request's answer,
    and the seconds the pair took.
    """
    require(
        template_values()["GOTRUE_SMTP_MAX_FREQUENCY"] == f"{INTERVAL_SECONDS:.0f}s",
        "the template's interval is the one timed here",
    )
    for attempt in range(3):
        if attempt:
            await asyncio.sleep(INTERVAL_SECONDS + 0.2)
        started = time.monotonic()
        first = await run.http.post(f"{GOTRUE}/recover", json={"email": address, **pkce()})
        require(first.status_code == 200, f"recover answered {first.status_code}")
        sent = run.capture.count_to(address)
        second = await run.http.post(f"{GOTRUE}/recover", json={"email": address, **pkce()})
        elapsed = time.monotonic() - started
        if elapsed < INTERVAL_SECONDS:
            return sent, second, round(elapsed, 3)
        logger.info("a reset pair took %.2fs, past the interval; trying again", elapsed)
    raise StepFailedError("three pairs of reset requests each took a second or more to answer")


async def flows(run: Run) -> None:
    student = f"e2e-{uuid.uuid4().hex[:10]}@example.edu.jo"
    second = f"e2e-{uuid.uuid4().hex[:10]}@example.edu.jo"
    changed = f"e2e-{uuid.uuid4().hex[:10]}@example.edu.jo"

    # Sign-up, PKCE, in Arabic: no Eulen account exists yet, so the language is the client's.
    response = await run.http.post(
        f"{GOTRUE}/signup",
        json={"email": student, "password": PASSWORD, "data": {"locale": "ar"}, **pkce()},
    )
    require(response.status_code == 200, f"sign-up answered {response.status_code}")
    require(not response.json().get("access_token"), "no session before the address is confirmed")
    [message] = await run.receive(student)
    check_message(message, MessageKind.CONFIRM_SIGN_UP, Language.AR)
    link = link_in(message)
    require(link.type == "signup" and link.token_hash.startswith("pkce_"), "a PKCE sign-up link")
    session = await run.verify(link)
    user = (
        await run.http.get(
            f"{GOTRUE}/user", headers={"Authorization": f"Bearer {session['access_token']}"}
        )
    ).json()
    require(user.get("email_confirmed_at") is not None, "the address is confirmed")
    run.step("sign-up confirmed through the backend's email", language="ar", type=link.type)

    # Password reset, PKCE: the student still has no Eulen account, so still Arabic. A second
    # request straight after it is inside the per-address interval: the identity provider refuses
    # it before its hook is called, so nothing is sent for it.
    sent, refused, elapsed = await reset_twice(run, student)
    require(
        refused.status_code == 429, f"inside the interval, recover answered {refused.status_code}"
    )
    require(
        refused.json().get("error_code") == "over_email_send_rate_limit", "the interval's refusal"
    )
    messages = await run.receive(student, count=sent)
    await asyncio.sleep(1.0)
    require(run.capture.count_to(student) == sent, "nothing was sent for the refused request")
    run.step("the per-address interval still applies", second_request_after_seconds=elapsed)
    check_message(messages[-1], MessageKind.RESET_PASSWORD, Language.AR)
    link = link_in(messages[-1])
    require(link.type == "recovery", "a recovery link")
    recovered = await run.verify(link)
    require(bool(recovered.get("access_token")), "the reset link signs the student in")
    run.step("password reset link honoured", language="ar", type=link.type)

    # The Eulen account, created by the first authenticated request, keeps the Arabic the student
    # signed up in (§32.115): the account exists now, so the next email's language is the saved
    # preference, and it is Arabic only if account creation took it from the token.
    bearer = {"Authorization": f"Bearer {recovered['access_token']}"}
    me = await run.http.get(f"{run.backend}/v1/me", headers=bearer)
    require(me.status_code == 200, f"GET /v1/me answered {me.status_code}")
    require(
        me.json().get("preferred_language") == "ar", "the new account saved the sign-up language"
    )
    await asyncio.sleep(INTERVAL_SECONDS + 0.2)
    before = run.capture.count_to(student)
    response = await run.http.post(f"{GOTRUE}/recover", json={"email": student, **pkce()})
    require(response.status_code == 200, f"recover answered {response.status_code}")
    messages = await run.receive(student, count=before + 1)
    check_message(messages[-1], MessageKind.RESET_PASSWORD, Language.AR)
    run.hashes.add(link_in(messages[-1]).token_hash)
    run.step("an Arabic sign-up stays Arabic once the account exists", language="ar")

    # A second student, implicit flow, no language from the client: English, the default.
    response = await run.http.post(f"{GOTRUE}/signup", json={"email": second, "password": PASSWORD})
    require(response.status_code == 200, f"sign-up answered {response.status_code}")
    [message] = await run.receive(second)
    check_message(message, MessageKind.CONFIRM_SIGN_UP, Language.EN)
    link = link_in(message)
    require(not link.token_hash.startswith("pkce_"), "an implicit-flow link has no prefix")
    confirmed = await run.verify(link)
    require(bool(confirmed.get("access_token")), "the confirmation signs the student in")
    run.step("no language from the client means English", language="en")

    # The Eulen account, created by the first authenticated request, then Arabic saved on it.
    # Neither the sign-up (no language) nor the default (English) is Arabic, so an Arabic message
    # after this can only have come from the saved preference.
    bearer = {"Authorization": f"Bearer {confirmed['access_token']}"}
    me = await run.http.get(f"{run.backend}/v1/me", headers=bearer)
    require(me.status_code == 200, f"GET /v1/me answered {me.status_code}")
    saved = await run.http.patch(
        f"{run.backend}/v1/me/preferences", headers=bearer, json={"preferred_language": "ar"}
    )
    require(saved.status_code == 200, f"PATCH /v1/me/preferences answered {saved.status_code}")

    # A sign-in link for a confirmed account, in the saved language.
    response = await run.http.post(f"{GOTRUE}/otp", json={"email": second, "create_user": False})
    require(response.status_code == 200, f"otp answered {response.status_code}")
    messages = await run.receive(second, count=2)
    check_message(messages[-1], MessageKind.SIGN_IN_LINK, Language.AR)
    run.step("the saved preference decides the language", language="ar")
    link = link_in(messages[-1])
    require(link.type == "magiclink", "a sign-in link")
    signed_in = await run.verify(link)
    require(bool(signed_in.get("access_token")), "the sign-in link signs the student in")
    run.step("sign-in link honoured", type=link.type)

    # An email change: a message to each address, each with its own hash, both needed — and both
    # in the student's saved language, the new address's included.
    bearer = {"Authorization": f"Bearer {signed_in['access_token']}"}
    response = await run.http.put(f"{GOTRUE}/user", headers=bearer, json={"email": changed})
    require(response.status_code == 200, f"PUT /user answered {response.status_code}")
    [to_new] = await run.receive(changed)
    check_message(to_new, MessageKind.CONFIRM_NEW_EMAIL, Language.AR)
    current = await run.receive(second, count=3)
    to_current = current[-1]
    check_message(to_current, MessageKind.CONFIRM_EMAIL_CHANGE, Language.AR)
    require(changed in to_current.body["text"], "the current address is told the new one")
    new_link, current_link = link_in(to_new), link_in(to_current)
    require(new_link.token_hash != current_link.token_hash, "each address has its own hash")
    first = await run.verify(new_link)
    require("access_token" not in first, "one confirmation of two is not yet a change")
    done = await run.verify(current_link)
    require(done.get("user", {}).get("email") == changed, "both confirmations change the address")
    run.step("email change confirmed from both addresses", type=new_link.type)

    await one_time_codes(run, student, {"Authorization": f"Bearer {recovered['access_token']}"})
    await password_change(run, changed)


GUESSES: Final = 40
GUESSER: Final = "203.0.113.50"
STUDENT_ADDRESS: Final = "203.0.113.51"
"""Two clients, as Railway's edge names them in `X-Real-IP` (`GOTRUE_RATE_LIMIT_HEADER`): it
replaces whatever a client sends there with the connecting address, so a client cannot choose
its own (measured through the edge, `config/auth.env.example`). Here nothing stands in front of
the identity provider, so this run writes the header the edge would — and the client's own
forgeries go in every header the edge leaves alone."""


async def one_time_codes(run: Run, address: str, bearer: Mapping[str, str]) -> None:
    """BLK-1: the code is as long as the template says; forty wrong codes from one client meet a
    refusal before the fortieth however that client rewrites its forwarding headers; and the
    student's own link, from the student's own address, still signs them in."""
    values = template_values()
    digits = int(values["GOTRUE_MAILER_OTP_LENGTH"])
    header = values["GOTRUE_RATE_LIMIT_HEADER"]

    # The one message that carries the code itself rather than a link.
    await asyncio.sleep(INTERVAL_SECONDS + 0.2)
    before = run.capture.count_to(address)
    response = await run.http.get(f"{GOTRUE}/reauthenticate", headers=dict(bearer))
    require(response.status_code == 200, f"reauthenticate answered {response.status_code}")
    message = (await run.receive(address, count=before + 1))[-1]
    check_message(message, MessageKind.VERIFICATION_CODE, Language.AR)
    codes = set(re.findall(r"(?<![0-9])[0-9]{6,}(?![0-9])", message.body["text"]))
    require(len(codes) == 1, f"one code in the message, found {len(codes)}")
    require(len(next(iter(codes))) == digits, f"the code is {digits} digits")
    run.step("the one-time code is the template's length", digits=digits)

    # A reset the guesser asked for, as anybody may, and then guesses at its code.
    await asyncio.sleep(INTERVAL_SECONDS + 0.2)
    before = run.capture.count_to(address)
    response = await run.http.post(f"{GOTRUE}/recover", json={"email": address, **pkce()})
    require(response.status_code == 200, f"recover answered {response.status_code}")
    link = link_in((await run.receive(address, count=before + 1))[-1])
    statuses: list[int] = []
    for attempt in range(1, GUESSES + 1):
        forged = f"198.51.100.{attempt}"
        response = await run.http.post(
            f"{GOTRUE}/verify",
            json={
                "type": "recovery",
                "email": address,
                "token": f"{secrets.randbelow(10**digits):0{digits}d}",
            },
            headers={
                header: GUESSER,
                "X-Forwarded-For": forged,
                "True-Client-IP": forged,
                "Forwarded": f"for={forged}",
            },
        )
        statuses.append(response.status_code)
        require(
            response.status_code in (403, 429),
            f"guess {attempt} answered {response.status_code}, neither refused nor rate-limited",
        )
        if response.status_code == 429:
            require(
                response.json().get("error_code") == "over_request_rate_limit",
                "the request limit's refusal",
            )
    require(429 in statuses, f"{GUESSES} guesses from one client were never rate-limited")
    first = statuses.index(429) + 1
    require(first < GUESSES, f"the first refusal came at guess {first}, not before {GUESSES}")
    run.step(
        "one client's guesses at a code are rate-limited whatever it forges",
        first_refusal_at=first,
        guesses=GUESSES,
    )

    recovered = await run.verify(link, headers={header: STUDENT_ADDRESS})
    require(bool(recovered.get("access_token")), "the student's own link still signs them in")
    run.step("the token-hash link still works beside a rate-limited guesser", type=link.type)


FRESH_FOR: Final = 24 * 3600
"""How long GoTrue counts a session as fresh, fixed in code: `session.CreatedAt.Add(24*time.Hour)`
(`internal/api/user.go:157`). Not a setting, so not read from the template."""


async def sign_in(run: Run, address: str, password: str) -> httpx2.Response:
    """A password sign-in, as the client makes it, which starts a new session."""
    return await run.http.post(
        f"{GOTRUE}/token",
        params={"grant_type": "password"},
        json={"email": address, "password": password},
    )


async def password_change(run: Run, address: str) -> None:
    """`GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION` as the template sets it: a fresh
    session changes the password with nothing else; a session older than a day is refused with
    `reauthentication_needed` and changes nothing, until the code `GET /reauthenticate` emails comes
    back as `nonce` — and a wrong code is refused as `reauthentication_not_valid`."""
    values = template_values()
    require(
        values["GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION"] == "true",
        "the template requires the code for a stale session's password change",
    )
    digits = int(values["GOTRUE_MAILER_OTP_LENGTH"])

    # A new sign-in is a new session, so it is fresh: no code is asked for.
    signed_in = await sign_in(run, address, PASSWORD)
    require(signed_in.status_code == 200, f"sign-in answered {signed_in.status_code}")
    token = signed_in.json()["access_token"]
    bearer = {"Authorization": f"Bearer {token}"}
    fresh = secrets.token_urlsafe(18)
    response = await run.http.put(f"{GOTRUE}/user", headers=bearer, json={"password": fresh})
    require(response.status_code == 200, f"fresh: PUT /user answered {response.status_code}")
    run.step("a fresh session changes its password without a code")

    # The same session, a day and an hour old. Its access token is still valid; the session's own
    # creation time is the only thing GoTrue reads, so it is the only thing moved.
    session_id = jwt.decode(token, options={"verify_signature": False})["session_id"]
    auth = _engine(urlsplit(run.database_url)._replace(path=f"/{AUTH_DATABASE}").geturl())
    try:
        async with auth.begin() as connection:
            aged = await connection.execute(
                text(
                    "update auth.sessions set created_at = now() - make_interval(secs => :age) "
                    "where id = cast(:id as uuid)"
                ),
                {"age": FRESH_FOR + 3600, "id": session_id},
            )
            require(aged.rowcount == 1, "the signed-in session exists to be aged")
    finally:
        await auth.dispose()

    changed = secrets.token_urlsafe(18)
    response = await run.http.put(f"{GOTRUE}/user", headers=bearer, json={"password": changed})
    require(response.status_code == 400, f"stale: PUT /user answered {response.status_code}")
    require(
        response.json().get("error_code") == "reauthentication_needed",
        "the refusal names what the client must do",
    )
    refused = await sign_in(run, address, changed)
    require(refused.status_code == 400, "the refused change did not change the password")
    run.step("a session older than a day is asked for the code", fresh_for_seconds=FRESH_FOR)

    await asyncio.sleep(INTERVAL_SECONDS + 0.2)
    before = run.capture.count_to(address)
    response = await run.http.get(f"{GOTRUE}/reauthenticate", headers=bearer)
    require(response.status_code == 200, f"reauthenticate answered {response.status_code}")
    message = (await run.receive(address, count=before + 1))[-1]
    check_message(message, MessageKind.VERIFICATION_CODE, Language.AR)
    codes = re.findall(rf"(?<![0-9])[0-9]{{{digits}}}(?![0-9])", message.body["text"])
    require(len(codes) == 1, f"one {digits}-digit code in the message, found {len(codes)}")
    [code] = codes

    wrong = f"{(int(code) + 1) % 10**digits:0{digits}d}"
    response = await run.http.put(
        f"{GOTRUE}/user", headers=bearer, json={"password": changed, "nonce": wrong}
    )
    require(response.status_code == 422, f"a wrong code answered {response.status_code}")
    require(
        response.json().get("error_code") == "reauthentication_not_valid", "a wrong code's refusal"
    )
    response = await run.http.put(
        f"{GOTRUE}/user", headers=bearer, json={"password": changed, "nonce": code}
    )
    require(response.status_code == 200, f"with a code: PUT /user answered {response.status_code}")
    accepted = await sign_in(run, address, changed)
    require(accepted.status_code == 200, "the new password signs the student in")
    run.step("the emailed code lets a stale session change its password", digits=digits)


# ------------------------------------------------------------------------- confidentiality ---


async def no_secret_anywhere(
    run: Run, backend_log: Path, *, database_url: str, redis_url: str
) -> None:
    """No token hash or link in the backend's log, any row of its database, or any of its keys."""
    markers = {*run.hashes, "token_hash="}
    require(len(run.hashes) >= 6, "the run collected the hashes it sent")
    log = backend_log.read_text(encoding="utf-8", errors="replace")
    require("Account email sent" in log, "the backend logged its sends")
    leaked = sorted(marker[:12] for marker in markers if marker in log)
    require(not leaked, f"the backend's log carries {leaked}")

    database = _engine(database_url)
    try:
        async with database.connect() as connection:
            tables = (
                await connection.execute(
                    text("select tablename from pg_tables where schemaname = 'public'")
                )
            ).scalars()
            for table in list(tables):
                rows = await connection.execute(
                    text(f'select row_to_json(t)::text from "{table}" t')
                )
                for (row,) in rows:
                    require(
                        not any(marker in row for marker in markers),
                        f"a row of {table} carries a token hash",
                    )
    finally:
        await database.dispose()

    redis = Redis.from_url(redis_url)
    try:
        recorded = 0
        async for key in redis.scan_iter(match="eulen:*"):
            name = key.decode() if isinstance(key, bytes) else str(key)
            require(not any(marker in name for marker in markers), "a Redis key carries a hash")
            if await redis.type(key) in (b"string", "string"):
                value = await redis.get(key)
                if value is not None:
                    content = value.decode(errors="replace") if isinstance(value, bytes) else value
                    require(
                        not any(marker in content for marker in markers),
                        "a Redis value carries a hash",
                    )
            recorded += name.startswith("eulen:cache:account-email:webhook:")
        # One request id per hook call: sign-up, two resets, the second sign-up, the sign-in link
        # and the email change — one call for its two messages. A retried call adds an id, never
        # removes one, so six is the floor.
        require(recorded >= 6, f"the request ids were recorded ({recorded} of at least 6)")
    finally:
        await redis.aclose()
    run.step("no token hash or link in the backend's log, database or Redis")


# --------------------------------------------------------------------------------- the run ---


async def main(out: Path) -> int:
    settings = load_settings(Environment.LOCAL)
    if settings.database_url is None or settings.redis_url is None:
        raise StepFailedError(
            "DATABASE_URL and REDIS_URL must name a migrated Postgres and a Redis"
        )
    database_url, redis_url = settings.database_url, settings.redis_url
    out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="account-email-e2e-"))
    backend_log = out / "backend.log"
    capture = CaptureServer()
    capture.start()
    hook_secret = "v1,whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()
    backend_port = free_port()
    backend_url = f"http://127.0.0.1:{backend_port}"
    backend = start_backend(backend_port, backend_log, capture, hook_secret)
    started = time.monotonic()
    evidence: dict[str, Any] = {"image": IMAGE_REFERENCE, "steps": []}
    status = 1
    async with httpx2.AsyncClient(timeout=30.0) as http:
        run = Run(http=http, capture=capture, backend=backend_url, database_url=database_url)
        try:
            await wait_until_healthy(http, f"{backend_url}/health")
            password = secrets.token_hex(16)
            auth_url = await prepare_auth_database(database_url, password)
            keys, admin_secret = signing_keys()
            start_gotrue(
                {
                    **template_values(),
                    "PORT": str(GOTRUE_PORT),
                    "GOTRUE_API_PORT": str(GOTRUE_PORT),
                    "API_EXTERNAL_URL": GOTRUE,
                    "GOTRUE_SITE_URL": CLIENT_ORIGIN,
                    "GOTRUE_URI_ALLOW_LIST": f"{CLIENT_ORIGIN},{CLIENT_ORIGIN}/**",
                    "GOTRUE_JWT_ISSUER": GOTRUE,
                    "GOTRUE_JWT_SECRET": admin_secret,
                    "GOTRUE_JWT_KEYS": keys,
                    "DATABASE_URL": auth_url,
                    "GOTRUE_DB_DATABASE_URL": auth_url,
                    "GOTRUE_HOOK_SEND_EMAIL_URI": f"http://localhost:{backend_port}{HOOK_PATH}",
                    "GOTRUE_HOOK_SEND_EMAIL_SECRETS": hook_secret,
                    "GOTRUE_LOG_LEVEL": "info",
                },
                work,
            )
            health = await wait_until_healthy(http, f"{GOTRUE}/health")
            digests = subprocess.run(
                ["docker", "inspect", "--format", "{{json .RepoDigests}}", IMAGE_REFERENCE],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            require(IMAGE_DIGEST in digests, f"the running image is not {IMAGE_DIGEST}")
            run.step(
                "the pinned identity provider is the one running",
                release=UPSTREAM_RELEASE,
                digest=IMAGE_DIGEST,
                reported_version=health.get("version"),
            )
            await flows(run)
            await no_secret_anywhere(
                run, backend_log, database_url=database_url, redis_url=redis_url
            )
            status = 0
        except Exception as error:
            logger.exception("the end-to-end run failed")
            evidence["failure"] = f"{type(error).__name__}: {error}"
            gotrue_log = subprocess.run(
                ["docker", "logs", "--tail", "200", CONTAINER],
                capture_output=True,
                text=True,
                check=False,
            )
            (out / "gotrue.log").write_text(gotrue_log.stdout + gotrue_log.stderr, encoding="utf-8")
            # Into the job's own log as well: nothing uploads `out`, and a failed run's cause is
            # usually in one of these. Every value in them was generated for this run.
            logger.error("the identity provider's log:\n%s", gotrue_log.stdout + gotrue_log.stderr)
            tail = backend_log.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
            logger.error("the backend's log:\n%s", "\n".join(tail))
        finally:
            evidence["steps"] = run.steps
            evidence["seconds"] = round(time.monotonic() - started, 1)
            evidence["messages_captured"] = len(capture.captured)
            (out / "account-email-e2e.json").write_text(
                json.dumps(evidence, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True, check=False)
            backend.terminate()
            try:
                backend.wait(timeout=20)
            except subprocess.TimeoutExpired:
                backend.kill()
            capture.stop()
    return status


def cli() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--out", type=Path, default=Path("account-email-e2e"))
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(asyncio.run(main(arguments.out)))


if __name__ == "__main__":
    cli()
