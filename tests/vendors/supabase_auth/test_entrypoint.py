"""`vendors/supabase_auth/image/entrypoint.sh`, run against stand-ins on `PATH`.

The script is the environment boundary for this container and the only place a credential could leak
into a place another process can read, so it is tested as behaviour rather than reviewed as text:
every other program it starts is replaced by a shim that records what it was asked to do, and the
assertions are about the *order*, the *arguments* and the *environment* those shims saw.

What this cannot prove is that GoTrue accepts what it is given — that is `identity-bakeoff.yml`,
which runs the built image through the contract battery. What it can prove is that the image's own
startup path does the five things it claims to: refuse a broken configuration by name, write the key
material private, apply the DDL before the rotation, rotate before the server starts, and hand the
server the watch directory with the database owner's credentials gone from its environment.
"""

from __future__ import annotations

import base64
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Final

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from vendors.supabase_auth.rotation.store import Store

ROOT = Path(__file__).resolve().parents[3]
ENTRYPOINT = ROOT / "vendors" / "supabase_auth" / "image" / "entrypoint.sh"

SHELL = shutil.which("sh")
posix_shell = pytest.mark.skipif(
    SHELL is None or os.name == "nt", reason="entrypoint.sh runs under a POSIX shell"
)

OWNER_PASSWORD: Final = "ownerpassword-distinctive"
HOOK_SECRET: Final = "v1,whsec_" + base64.b64encode(b"hook-secret-for-the-entrypoint!!").decode()
SERVICE_PASSWORD: Final = "servicepassword1234"

PROVIDERS: Final = ("GOOGLE", "FACEBOOK", "APPLE", "AZURE", "X")

# Each shim records what it was asked to do, and the two that would otherwise need a real
# program — `su-exec` and `chown` — only pretend. `wget` stands in for the readiness probe
# against the service, and a real service answers only once it has been started, so this one
# waits (at most ten seconds) for the server's shim to have logged before it does: the script
# starts the server in the background and probes at once, and on a loaded runner the two log
# lines otherwise land in either order. `auth` stays alive for two seconds so
# the supervisor's loop runs, then exits non-zero, which is the status the script has to propagate.
SHIMS: Final = {
    "su-exec": 'shift\nprintf "su-exec %s\\n" "$*" >> "$AUTH_TEST_LOG"\n'
    'if [ "$1" = "auth" ]; then\n'
    '  printf "auth-env admin=%s service=%s keys=%s apple=%s team=%s\\n" '
    '"${AUTH_DATABASE_ADMIN_URL:-<unset>}" "${DATABASE_URL:-<unset>}" '
    '"${GOTRUE_JWT_KEYS:-<unset>}" '
    '"${GOTRUE_EXTERNAL_APPLE_SECRET:-<unset>}" "${AUTH_APPLE_TEAM_KEY:-<unset>}" '
    '>> "$AUTH_TEST_LOG"\nfi\n"$@"\n',
    "psql": 'printf "psql %s\\n" "$*" >> "$AUTH_TEST_LOG"\nexit 0\n',
    "python3": 'printf "python3 %s\\n" "$*" >> "$AUTH_TEST_LOG"\nexit 0\n',
    "auth": 'printf "auth %s\\n" "$*" >> "$AUTH_TEST_LOG"\nsleep 2\nexit 7\n',
    "chown": 'printf "chown %s\\n" "$*" >> "$AUTH_TEST_LOG"\nexit 0\n',
    "wget": "waited=0\n"
    'while [ "$waited" -lt 100 ] && ! grep -q "auth --config-dir" "$AUTH_TEST_LOG"; do\n'
    "  sleep 0.1\n  waited=$((waited + 1))\ndone\n"
    'printf "wget %s\\n" "$*" >> "$AUTH_TEST_LOG"\nexit 0\n',
}


def _environment(tmp_path: Path, **overrides: str) -> dict[str, str]:
    """A valid deployment's environment, so each test can vary exactly one thing."""
    variables: dict[str, str] = {
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "AUTH_TEST_LOG": str(tmp_path / "calls.log"),
        "AUTH_BASE_DIR": str(tmp_path / "auth"),
        # The image keeps these at `/etc/auth/sql`; a runner has no such directory, and without
        # one the loop applies a literal `*.sql` and the order test cannot find the files by name.
        "AUTH_SQL_DIR": str(ROOT / "vendors" / "supabase_auth" / "sql"),
        "AUTH_ROTATION_POLL_SECONDS": "1",
        "AUTH_DATABASE_ADMIN_URL": f"postgres://owner:{OWNER_PASSWORD}@db:5432/auth",
        "AUTH_DATABASE_SERVICE_URL": f"postgres://supabase_auth_admin:{SERVICE_PASSWORD}@db:5432/auth",
        "AUTH_DB_ADMIN_PASSWORD": SERVICE_PASSWORD,
        "API_EXTERNAL_URL": "https://auth.test",
        "GOTRUE_SITE_URL": "https://app.test",
        "GOTRUE_JWT_ISSUER": "https://auth.test",
        "GOTRUE_JWT_AUD": "authenticated",
        "GOTRUE_JWT_SECRET": "0123456789abcdef0123456789abcdef",
        "GOTRUE_HOOK_SEND_EMAIL_ENABLED": "true",
        "GOTRUE_HOOK_SEND_EMAIL_URI": "https://api.eulen.test/webhooks/account-email",
        "GOTRUE_HOOK_SEND_EMAIL_SECRETS": HOOK_SECRET,
        "GOTRUE_SMTP_MAX_FREQUENCY": "1s",
        "GOTRUE_SECURITY_CAPTCHA_SECRET": "turnstile-0123456789abcdef",
        "GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION": "true",
        "GOTRUE_RATE_LIMIT_HEADER": "X-Real-IP",
        "GOTRUE_RATE_LIMIT_VERIFY": "60",
        "GOTRUE_MAILER_OTP_LENGTH": "10",
        "GOTRUE_MAILER_OTP_EXP": "3600",
        "AUTH_APPLE_TEAM_KEY": "-----BEGIN PRIVATE KEY-----\nTEAMKEY\n-----END PRIVATE KEY-----\n",
        "AUTH_APPLE_TEAM_ID": "TEAM123456",
        "AUTH_APPLE_KEY_ID": "KEY1234567",
        "GOTRUE_EXTERNAL_APPLE_CLIENT_ID": "com.eulen.web",
        "GOTRUE_HOOK_CUSTOM_ACCESS_TOKEN_ENABLED": "true",
        "GOTRUE_HOOK_CUSTOM_ACCESS_TOKEN_URI": "pg-functions://postgres/public/custom_access_token_hook",
        # The rotation owns these two, and a deployment can easily inherit them from a hosted
        # configuration. They are supplied here so that their removal is proven rather than assumed.
        "GOTRUE_JWT_KEYS": (
            '{"keys":[{"kty":"EC","kid":"inherited-from-an-environment","key_ops":["sign"]}]}'
        ),
        "GOTRUE_EXTERNAL_APPLE_SECRET": "an-inherited-apple-client-secret",
    }
    for provider in PROVIDERS:
        variables[f"GOTRUE_EXTERNAL_{provider}_ENABLED"] = "true"
        for suffix in ("CLIENT_ID", "SECRET"):
            variables[f"GOTRUE_EXTERNAL_{provider}_{suffix}"] = (
                f"{provider.lower()}-{suffix.lower()}"
            )
        variables[f"GOTRUE_EXTERNAL_{provider}_REDIRECT_URI"] = "https://auth.test/callback"
    variables.update(overrides)
    return variables


def _shims(tmp_path: Path) -> None:
    """Every external program the script starts, replaced by something that records the call."""
    directory = tmp_path / "bin"
    directory.mkdir(exist_ok=True)
    for name, body in SHIMS.items():
        shim = directory / name
        shim.write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
        shim.chmod(0o755)


def _run_with(environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    assert SHELL is not None
    return subprocess.run(
        [SHELL, str(ENTRYPOINT)], env=environment, capture_output=True, text=True, check=False
    )


def _run(tmp_path: Path, **overrides: str) -> subprocess.CompletedProcess[str]:
    _shims(tmp_path)
    return _run_with(_environment(tmp_path, **overrides))


def _calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "calls.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


@posix_shell
@pytest.mark.parametrize(
    "variable",
    [
        "AUTH_DATABASE_SERVICE_URL",
        "GOTRUE_JWT_ISSUER",
        "GOTRUE_HOOK_SEND_EMAIL_URI",
        "GOTRUE_HOOK_SEND_EMAIL_SECRETS",
    ],
)
def test_it_refuses_to_start_without_a_required_variable(tmp_path: Path, variable: str) -> None:
    _shims(tmp_path)
    environment = _environment(tmp_path)
    del environment[variable]

    ran = _run_with(environment)

    assert ran.returncode == 64
    assert variable in ran.stderr
    assert _calls(tmp_path) == [], "nothing may be started before the configuration is accepted"


def _credentials(provider: str) -> list[str]:
    """What a provider signs in with. Apple's secret is not here: the rotation mints it."""
    shared = [f"GOTRUE_EXTERNAL_{provider}_{suffix}" for suffix in ("CLIENT_ID", "REDIRECT_URI")]
    if provider == "APPLE":
        return [*shared, "AUTH_APPLE_TEAM_ID", "AUTH_APPLE_KEY_ID", "AUTH_APPLE_TEAM_KEY"]
    return [*shared, f"GOTRUE_EXTERNAL_{provider}_SECRET"]


@posix_shell
@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_provider_that_is_off_needs_none_of_its_credentials(
    tmp_path: Path, provider: str
) -> None:
    _shims(tmp_path)
    environment = _environment(tmp_path, **{f"GOTRUE_EXTERNAL_{provider}_ENABLED": "false"})
    for variable in _credentials(provider):
        del environment[variable]

    ran = _run_with(environment)

    assert ran.returncode == 7, ran.stderr


@posix_shell
@pytest.mark.parametrize(
    "variable", [name for provider in PROVIDERS for name in _credentials(provider)]
)
def test_a_provider_that_is_on_is_refused_without_one_of_its_credentials(
    tmp_path: Path, variable: str
) -> None:
    """Half-configured is a button that fails on a deployment that looks healthy."""
    _shims(tmp_path)
    environment = _environment(tmp_path)
    del environment[variable]

    ran = _run_with(environment)

    assert ran.returncode == 64
    assert variable in ran.stderr
    assert _calls(tmp_path) == []


@posix_shell
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("value", [None, "", "True", "1", "off", "<true or false>"])
def test_every_provider_says_whether_it_is_on(
    tmp_path: Path, provider: str, value: str | None
) -> None:
    """Unset would be off without anybody having decided it."""
    _shims(tmp_path)
    variable = f"GOTRUE_EXTERNAL_{provider}_ENABLED"
    environment = _environment(tmp_path)
    del environment[variable]
    if value is not None:
        environment[variable] = value

    ran = _run_with(environment)

    assert ran.returncode == 64
    assert variable in ran.stderr
    assert _calls(tmp_path) == []


@posix_shell
def test_apple_needs_no_client_secret_because_the_rotation_mints_it(tmp_path: Path) -> None:
    _shims(tmp_path)
    environment = _environment(tmp_path)
    del environment["GOTRUE_EXTERNAL_APPLE_SECRET"]

    ran = _run_with(environment)

    assert ran.returncode == 7, ran.stderr


# GoTrue as far as the engine can see it: it publishes the public half of the watched document's
# key set. It leaves once the supervisor's first round, whose last call is `status`, has finished.
SERVICE: Final = """
import json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

log = Path(os.environ["AUTH_TEST_LOG"])
document = Path(sys.argv[2]) / "50-managed.json"

class Service(BaseHTTPRequestHandler):
    def do_GET(self):
        entries = json.loads(json.loads(document.read_text())["GOTRUE_JWT_KEYS"])
        public = [{k: v for k, v in e.items() if k != "d"} for e in entries if e["kty"] != "oct"]
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"keys": public}).encode())

    def log_message(self, *_):
        pass

server = HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Service)
threading.Thread(target=server.serve_forever, daemon=True).start()
deadline = time.monotonic() + 60
while time.monotonic() < deadline and "finished status" not in log.read_text():
    time.sleep(0.1)
sys.exit(7)
"""


def _run_the_real_engine(tmp_path: Path) -> None:
    """Swap the `python3` stand-in for this interpreter, still logging each call that ended."""
    (tmp_path / "bin" / "python3").write_text(
        f'#!/bin/sh\n"{sys.executable}" "$@"\nstatus=$?\n'
        'for last in "$@"; do :; done\n'
        'printf "finished %s\\n" "$last" >> "$AUTH_TEST_LOG"\nexit "$status"\n',
        encoding="utf-8",
    )


def _team_key(curve: ec.EllipticCurve) -> str:
    return (
        ec.generate_private_key(curve)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )


@posix_shell
@pytest.mark.parametrize("fault", ["damaged", "truncated", "one line", "another curve"])
def test_a_team_key_apple_could_not_have_issued_is_refused_by_name(
    tmp_path: Path, fault: str
) -> None:
    """Its first line is right in every case, and only reading the key tells. Left to the first
    rotation, it is reported as a deployment with no signing key, after the database step."""
    good = _team_key(ec.SECP256R1())
    lines = good.splitlines()
    value = {
        "damaged": good.replace(lines[1], lines[1][::-1]),
        "truncated": "\n".join([lines[0], lines[1], lines[-1]]),
        "one line": good.replace("\n", "\\n"),
        "another curve": _team_key(ec.SECP384R1()),
    }[fault]
    _shims(tmp_path)
    _run_the_real_engine(tmp_path)

    ran = _run_with(_environment(tmp_path, AUTH_APPLE_TEAM_KEY=value, PYTHONPATH=str(ROOT)))

    assert ran.returncode == 64, ran.stderr
    assert "AUTH_APPLE_TEAM_KEY" in ran.stderr
    assert lines[1] not in ran.stderr and lines[1][::-1] not in ran.stderr
    assert not [call for call in _calls(tmp_path) if call.startswith("psql ")]


@posix_shell
def test_apple_can_be_off_and_turned_on_and_off_again_on_one_volume(tmp_path: Path) -> None:
    """Three boots of one volume with the real engine: first pass, live pass, hourly pass, status.

    Off, the engine holds the signing keys and nothing of Apple's, and no pass of it fails or
    alarms. On, it mints. Off again with its credentials still set, none of them is used, and what
    it minted and the key it minted from are gone.
    """
    _shims(tmp_path)
    _run_the_real_engine(tmp_path)
    service = tmp_path / "service.py"
    service.write_text(SERVICE, encoding="utf-8")
    for name, body in {
        "auth": f'exec "{sys.executable}" "{service}" "$@"\n',
        "wget": f'exec "{sys.executable}" -c '
        '"import sys, urllib.request; urllib.request.urlopen(sys.argv[1])" "$4"\n',
    }.items():
        (tmp_path / "bin" / name).write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    team_key = _team_key(ec.SECP256R1())
    base = tmp_path / "auth"
    store = Store(base=base)

    def boot(*, apple: bool, credentials: bool) -> str:
        environment = _environment(
            tmp_path,
            PORT=str(port),
            PYTHONPATH=str(ROOT),
            AUTH_ROTATION_TEMPLATE=str(
                ROOT / "vendors" / "supabase_auth" / "config" / "rotation.json.example"
            ),
            AUTH_ROTATION_TIMEOUT_SECONDS="20",
            AUTH_APPLE_TEAM_KEY=team_key,
            GOTRUE_EXTERNAL_APPLE_ENABLED="true" if apple else "false",
        )
        if not credentials:
            for variable in _credentials("APPLE"):
                del environment[variable]
        (tmp_path / "calls.log").write_text("", encoding="utf-8")
        ran = _run_with(environment)
        assert ran.returncode == 7, ran.stderr
        assert "finished status" in _calls(tmp_path), "the hourly round ran to its end"
        assert "ALARM" not in ran.stderr, ran.stderr
        assert "## Alarms\n\n- none" in ran.stderr
        return ran.stderr

    team_key_file = base / "keys" / "apple_team_key.pem"
    apple_secret = "GOTRUE_EXTERNAL_APPLE_SECRET"

    assert "apple-" not in boot(apple=False, credentials=False)
    assert set(store.read_config()) == {"GOTRUE_JWT_KEYS"}
    assert store.load_state()["apple"] is None
    assert not team_key_file.exists()
    signing = store.load_state()["keys"]

    assert "apple-renewed" in boot(apple=True, credentials=True)
    minted = store.read_config()[apple_secret]
    assert set(store.read_config()) == {"GOTRUE_JWT_KEYS", apple_secret}
    assert team_key_file.exists()

    report = boot(apple=False, credentials=True)
    assert "apple-dropped" in report
    assert "apple-renewed" not in report
    calls = _calls(tmp_path)
    assert not [call for call in calls if "--apple-" in call]
    assert "team=<unset>" in next(call for call in calls if call.startswith("auth-env "))
    kept = [path for path in base.rglob("*") if path.is_file()]
    for material in (minted, team_key.splitlines()[1]):
        assert not [path for path in kept if material in path.read_text(encoding="utf-8")]
    assert set(store.read_config()) == {"GOTRUE_JWT_KEYS"}
    assert store.load_state()["apple"] is None
    assert not team_key_file.exists()
    assert store.load_state()["keys"] == signing, "the signing key is untouched throughout"


@posix_shell
def test_it_refuses_to_start_with_the_send_email_hook_disabled(tmp_path: Path) -> None:
    """With no SMTP host GoTrue's own mailer is a no-op (`template.go:42-45`), so a deployment with
    the hook off would accept every sign-up and send nobody a link (§32.115)."""
    ran = _run(tmp_path, GOTRUE_HOOK_SEND_EMAIL_ENABLED="false")

    assert ran.returncode == 64
    assert "GOTRUE_HOOK_SEND_EMAIL_ENABLED" in ran.stderr
    assert _calls(tmp_path) == []


@posix_shell
def test_it_refuses_a_hook_secret_that_is_not_a_standard_webhooks_secret(tmp_path: Path) -> None:
    ran = _run(tmp_path, GOTRUE_HOOK_SEND_EMAIL_SECRETS="whsec_" + "A" * 44)

    assert ran.returncode == 64
    assert "GOTRUE_HOOK_SEND_EMAIL_SECRETS" in ran.stderr
    assert HOOK_SECRET not in ran.stderr and "A" * 44 not in ran.stderr


@posix_shell
@pytest.mark.parametrize(
    "variable",
    [
        "GOTRUE_SMTP_HOST",
        "GOTRUE_SMTP_PORT",
        "GOTRUE_SMTP_USER",
        "GOTRUE_SMTP_PASS",
        "GOTRUE_SMTP_ADMIN_EMAIL",
        "GOTRUE_SMTP_SENDER_NAME",
    ],
)
def test_it_refuses_a_mail_transport_the_hook_replaces(tmp_path: Path, variable: str) -> None:
    """The mail provider's key has no business in a service that sends no mail; a deployment carried
    over from before the hook sheds it rather than keeping it."""
    ran = _run(tmp_path, **{variable: "smtp-value-carried-over"})

    assert ran.returncode == 64
    assert variable in ran.stderr
    assert "smtp-value-carried-over" not in ran.stderr
    assert _calls(tmp_path) == []


@posix_shell
def test_the_per_address_frequency_is_the_one_smtp_setting_that_stays(tmp_path: Path) -> None:
    """GoTrue checks it before every account email, whatever sends it (`mail.go:323-327`)."""
    ran = _run(tmp_path, GOTRUE_SMTP_MAX_FREQUENCY="1s")

    assert ran.returncode == 7, ran.stderr


@posix_shell
@pytest.mark.parametrize(
    ("variable", "value"),
    [
        # Unset: GoTrue limits nothing per client (`middleware.go:75-78`).
        ("GOTRUE_RATE_LIMIT_HEADER", ""),
        # Headers a client can write, which Railway's edge passes through or GoTrue reads first.
        ("GOTRUE_RATE_LIMIT_HEADER", "X-Forwarded-For"),
        ("GOTRUE_RATE_LIMIT_HEADER", "True-Client-IP"),
        ("GOTRUE_RATE_LIMIT_HEADER", "Forwarded"),
        ("GOTRUE_RATE_LIMIT_VERIFY", ""),
        ("GOTRUE_RATE_LIMIT_VERIFY", "sixty"),
        ("GOTRUE_RATE_LIMIT_VERIFY", "60.5"),
        ("GOTRUE_RATE_LIMIT_VERIFY", "-60"),
        ("GOTRUE_RATE_LIMIT_VERIFY", "060"),
        ("GOTRUE_RATE_LIMIT_VERIFY", "1000000"),
        ("GOTRUE_MAILER_OTP_LENGTH", ""),
        ("GOTRUE_MAILER_OTP_LENGTH", "5"),
        ("GOTRUE_MAILER_OTP_LENGTH", "11"),
        ("GOTRUE_MAILER_OTP_EXP", ""),
        ("GOTRUE_MAILER_OTP_EXP", "0"),
        ("GOTRUE_MAILER_OTP_EXP", "1h"),
    ],
)
def test_it_refuses_a_one_time_code_a_client_could_guess(
    tmp_path: Path, variable: str, value: str
) -> None:
    """`POST /verify` takes a code and an address and nothing else, so the client-address header,
    the verify limit and the code's length and life are refused together unless
    `(30 + VERIFY/300 × EXP) / 10^LENGTH ≤ 1/1000` from a header only the edge writes."""
    _shims(tmp_path)
    environment = _environment(tmp_path, **{variable: value})
    if not value:
        del environment[variable]

    ran = _run_with(environment)

    assert ran.returncode == 64, ran.stderr
    assert variable in ran.stderr
    assert _calls(tmp_path) == [], "nothing may be started before the configuration is accepted"


@posix_shell
@pytest.mark.parametrize(
    ("length", "expiry", "verify", "starts"),
    [
        ("10", "3600", "60", True),  # the template: (30 + 720) / 10^10
        ("10", "86400", "60", True),  # (30 + 17,280) / 10^10
        ("8", "3600", "60", True),  # (30 + 720) / 10^8
        ("6", "3600", "80", True),  # (30 + 960) / 10^6 = 9.9e-4, just inside
        ("6", "1", "0", True),  # the burst alone: 30 / 10^6
        ("10", "999999", "60", True),  # the longest life: (30 + 199,999.8) / 10^10
        # GoTrue's defaults, six digits for a day: 1.7 % for one client even at 60 a window.
        ("6", "86400", "60", False),
        ("6", "3600", "81", False),  # (30 + 972) / 10^6 = 1.002e-3, just outside
        ("10", "3600", "999999", False),  # (30 + 12M) / 10^10 = 1.2e-3
        # The largest operands: ~10^15 against 3 × 10^12, refused rather than wrapped round.
        ("10", "999999", "999999", False),
    ],
)
def test_it_starts_exactly_when_the_code_is_within_the_bound(
    tmp_path: Path, length: str, expiry: str, verify: str, starts: bool
) -> None:
    """The bound is the rule, not the template's numbers: every setting inside it starts, and every
    setting outside it is refused by name."""
    ran = _run(
        tmp_path,
        GOTRUE_MAILER_OTP_LENGTH=length,
        GOTRUE_MAILER_OTP_EXP=expiry,
        GOTRUE_RATE_LIMIT_VERIFY=verify,
    )

    if starts:
        assert ran.returncode == 7, ran.stderr
    else:
        assert ran.returncode == 64, ran.stderr
        assert "1/1000" in ran.stderr
        assert _calls(tmp_path) == []


@posix_shell
@pytest.mark.parametrize("value", ["", "false", "True", "1"])
def test_it_refuses_a_password_change_without_the_emailed_code(tmp_path: Path, value: str) -> None:
    """Founder decision 2026-12-07: a session more than a day old changes no password without the
    code `GET /reauthenticate` emails. Unset or anything but `true` is GoTrue's default, off."""
    _shims(tmp_path)
    environment = _environment(
        tmp_path, GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION=value
    )
    if not value:
        del environment["GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION"]

    ran = _run_with(environment)

    assert ran.returncode == 64, ran.stderr
    assert "GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION" in ran.stderr
    assert _calls(tmp_path) == [], "nothing may be started before the configuration is accepted"


@posix_shell
def test_it_refuses_a_value_still_carrying_a_placeholder(tmp_path: Path) -> None:
    ran = _run(tmp_path, API_EXTERNAL_URL="https://<domain>")

    assert ran.returncode == 64
    assert "placeholder" in ran.stderr


@posix_shell
def test_it_refuses_a_signing_secret_too_short_to_be_one(tmp_path: Path) -> None:
    ran = _run(tmp_path, GOTRUE_JWT_SECRET="short")

    assert ran.returncode == 64
    assert "GOTRUE_JWT_SECRET" in ran.stderr


@posix_shell
def test_it_refuses_to_start_with_the_hook_disabled(tmp_path: Path) -> None:
    """Without the hook there is no `email_verified`, so every student is unverified (§6.2)."""
    ran = _run(tmp_path, GOTRUE_HOOK_CUSTOM_ACCESS_TOKEN_ENABLED="false")

    assert ran.returncode == 64
    assert "email_verified" in ran.stderr


@posix_shell
def test_it_becomes_ready_in_order_and_then_supervises(tmp_path: Path) -> None:
    ran = _run(tmp_path)
    calls = _calls(tmp_path)
    joined = "\n".join(calls)

    assert ran.returncode == 7, ran.stderr + joined

    # Composed, then the database, then the DDL, then the rotation, then the server.
    policy = next(index for index, call in enumerate(calls) if " policy " in call)
    probe = next(index for index, call in enumerate(calls) if "--command select 1" in call)
    roles = next(index for index, call in enumerate(calls) if "0001_auth_roles.sql" in call)
    hook = next(index for index, call in enumerate(calls) if "0002_email_verified_hook.sql" in call)
    bootstrap = next(
        index
        for index, call in enumerate(calls)
        if " apply " in call and "--applied-by bootstrap" in call
    )
    serving = next(index for index, call in enumerate(calls) if "auth --config-dir" in call)

    assert policy < probe < roles < hook < bootstrap < serving

    # The bootstrap is the offline pass: nothing is listening when it writes the key set, and the
    # pass after the server answers is what confirms the document it wrote.
    assert "--offline" in calls[bootstrap]
    live = next(
        index
        for index, call in enumerate(calls)
        if " apply " in call and "--applied-by first-live-pass" in call
    )
    health = next(index for index, call in enumerate(calls) if "wget" in call)
    assert serving < health < live
    assert "--offline" not in calls[live]

    # The server is handed the directory GoTrue watches, not a mode where it cannot be rotated.
    assert f"--config-dir {tmp_path / 'auth' / 'config'}" in calls[serving]


@posix_shell
def test_the_directory_gotrue_watches_is_the_one_the_rotation_writes(tmp_path: Path) -> None:
    """Both halves of the hot reload have to name the same directory.

    The engine writes its document into `Store.config_directory`; the entrypoint tells GoTrue which
    directory to watch. Those disagreed by one character for a whole container run — `conf` against
    `config` — and the consequence was silent and total: GoTrue served the key set it had been given
    in the environment, read no rotation at all, and the gate that drives one waited three minutes
    for a key that could never appear. Neither half was wrong on its own, which is why this reads
    the name from each of them instead of restating either in the test.
    """
    ran = _run(tmp_path)
    assert ran.returncode == 7, ran.stderr
    serving = next(call for call in _calls(tmp_path) if "auth --config-dir" in call)
    watched = Path(serving.split("--config-dir ", 1)[1].strip())

    assert watched == tmp_path / "auth" / Store(base=tmp_path / "layout").config_directory.name


@posix_shell
def test_an_inherited_config_directory_cannot_misdirect_the_watch(tmp_path: Path) -> None:
    """A platform or an image can hand this container any variable; the watch directory ignores it.

    This is the failure the neighbouring test could not see: the entrypoint's own default was right
    and the image's `ENV` overrode it. The directory is derived from the base now, so an inherited
    value is not an input at all.
    """
    ran = _run(tmp_path, AUTH_CONFIG_DIR=str(tmp_path / "auth" / "conf"))
    assert ran.returncode == 7, ran.stderr
    serving = next(call for call in _calls(tmp_path) if "auth --config-dir" in call)

    assert serving.split("--config-dir ", 1)[1].strip() == str(tmp_path / "auth" / "config")


@posix_shell
def test_the_supervisor_keeps_rotating_while_the_server_runs(tmp_path: Path) -> None:
    """The loop is not decoration: the first pass after startup applies a rotation."""
    ran = _run(tmp_path)
    calls = _calls(tmp_path)

    assert ran.returncode == 7
    assert any("--applied-by daily-loop" in call for call in calls)
    assert any(" status" in call for call in calls)


@posix_shell
def test_the_owners_credentials_are_used_by_the_bootstrap_and_only_by_it(tmp_path: Path) -> None:
    """The property is about *when* the credential exists, not about which channel carries it.

    `/proc/<pid>/cmdline` is world-readable inside the container, so `psql`'s argument is visible to
    the service's own user — which is why `entrypoint.sh` argues the ordering instead: the bootstrap
    runs before anything unprivileged is alive, and the credential is gone from the environment
    before `auth` starts. What this test holds is the second half: the pass that serves requests
    carries neither the owner's URL nor the owner's password. The neighbouring test holds the first
    half, that the service's own environment sees `admin=<unset>`.
    """
    ran = _run(tmp_path)
    calls = _calls(tmp_path)
    bootstrap = [call for call in calls if call.startswith("psql ")]
    serving = [call for call in calls if " auth " in call]

    assert ran.returncode == 7
    assert bootstrap, "the bootstrap must have reached the database"
    assert any(OWNER_PASSWORD in call for call in bootstrap), "the bootstrap needs the owner"
    assert serving, "the service must have been started"
    for call in serving:
        assert OWNER_PASSWORD not in call
        assert SERVICE_PASSWORD not in call


@posix_shell
def test_the_server_gets_the_service_credentials_and_not_the_owners(tmp_path: Path) -> None:
    ran = _run(tmp_path)
    calls = _calls(tmp_path)
    auth_environment = next(call for call in calls if call.startswith("auth-env "))

    assert ran.returncode == 7
    assert "admin=<unset>" in auth_environment
    assert (
        f"service=postgres://supabase_auth_admin:{SERVICE_PASSWORD}@db:5432/auth"
        in auth_environment
    )


@posix_shell
def test_the_settings_the_rotation_owns_do_not_reach_the_server(tmp_path: Path) -> None:
    """GoTrue prefers the environment's value to the watched document's, so these two must be gone.

    GoTrue's loader lets the watched document override the environment, so removal is not what
    makes a rotation take effect; it is what makes a *misdirected* watch fail loudly. With an
    inherited key set left in the environment, a service watching the wrong directory keeps signing
    with the inherited keys and looks healthy while no rotation can ever reach it, which is exactly
    what the deployment's gate run saw. The Apple client secret is owned by the same document, so it
    goes for the same reason; and a signing key belongs on disk at 0600, which is where the document
    puts it. The Apple team key goes with them: the file at 0600 is its only place too.
    """
    ran = _run(tmp_path)
    calls = _calls(tmp_path)
    auth_environment = next(call for call in calls if call.startswith("auth-env "))

    assert ran.returncode == 7
    assert "keys=<unset>" in auth_environment
    assert "apple=<unset>" in auth_environment
    assert "team=<unset>" in auth_environment


@posix_shell
def test_the_key_material_is_written_private(tmp_path: Path) -> None:
    ran = _run(tmp_path)
    base = tmp_path / "auth"

    assert ran.returncode == 7
    key = base / "keys" / "apple_team_key.pem"
    assert key.read_text(encoding="utf-8").startswith("-----BEGIN PRIVATE KEY-----")
    assert key.stat().st_mode & 0o077 == 0, "the team key is nobody else's to read"
    for directory in (base, base / "config", base / "state", base / "keys"):
        assert directory.stat().st_mode & 0o077 == 0, f"{directory} holds private material"


@posix_shell
def test_the_admin_credential_reaches_the_rotation_through_a_file_and_never_an_argument(
    tmp_path: Path,
) -> None:
    """The key set the rotation writes must still admit HS256, or the admin API has no credential.

    Without that entry GoTrue validates asymmetric tokens only and refuses every admin call with
    `signing method HS256 is invalid` — which the deployment's gate run found the moment the key set
    stopped being inherited from the environment. The secret therefore travels to the engine as a
    `0600` file whose bytes are exactly the secret, named by an argument; the secret itself is never
    an argument, where every process in the container could read it.
    """
    ran = _run(tmp_path)
    base = tmp_path / "auth"
    secret_file = base / "keys" / "jwt_secret"

    assert ran.returncode == 7, ran.stderr
    assert secret_file.read_bytes() == b"0123456789abcdef0123456789abcdef"
    assert secret_file.stat().st_mode & 0o077 == 0
    policy = next(call for call in _calls(tmp_path) if " policy " in call)
    assert f"--legacy-hmac-file {secret_file}" in policy
    assert all("0123456789abcdef0123456789abcdef" not in call for call in _calls(tmp_path))


@posix_shell
def test_a_team_key_that_is_not_a_key_is_refused(tmp_path: Path) -> None:
    ran = _run(tmp_path, AUTH_APPLE_TEAM_KEY="not-a-pem-at-all-but-long-enough")

    assert ran.returncode == 64
    assert "AUTH_APPLE_TEAM_KEY" in ran.stderr
