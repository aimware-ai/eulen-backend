"""Supabase Auth (GoTrue), self-hosted: `supabase/gotrue`, MIT-licensed, one Go binary and Postgres.

Configured the way Eulen would run it: asymmetric signing keys only (Eulen refuses HS256), the
Custom Access Token hook adding `email_verified`, SMTP to the mail sink, the five providers
enabled, and Turnstile switched on for the captcha check. Everything is environment variables
(`GOTRUE_*`, names from `supabase/auth`'s `example.env` and `internal/conf`) plus one SQL
function, and a change to either means a container restart — measured, not hidden.
"""

from __future__ import annotations

import base64
import json
import secrets
import time
import uuid
from typing import Any, Final

import jwt
from cryptography.hazmat.primitives.asymmetric import ec

from tools.identity_bakeoff import pki
from tools.identity_bakeoff.candidates.base import (
    CLIENT_ORIGIN,
    CLIENT_REDIRECT,
    Candidate,
    Environment,
    SetupReport,
    SignInRefused,
    SignUpOutcome,
    SocialOutcome,
    Tokens,
)
from tools.identity_bakeoff.dockerx import Container, adocker, wait_http, wait_postgres
from tools.identity_bakeoff.flows import (
    links_in,
    parse_page,
    pkce_pair,
    query_of,
    random_token,
    with_query_param,
)

IMAGE: Final = "supabase/gotrue:v2.197.0"
DATABASE_IMAGE: Final = "postgres:17-alpine"
PORT: Final = 9999
BASE: Final = f"http://localhost:{PORT}"
APPLE_CLIENT_ID: Final = "eulen.web"
PROVIDER_KEY: Final = {
    "google": "google",
    "apple": "apple",
    "facebook": "facebook",
    "microsoft": "azure",
    "x": "x",
}

_ROLES_SQL: Final = """
create role anon nologin noinherit;
create role authenticated nologin noinherit;
create role service_role nologin noinherit bypassrls;
create role authenticator noinherit login password 'root';
create role dashboard_user nosuperuser createdb createrole replication;
create role pgbouncer login;
create role supabase_admin login createrole createdb replication bypassrls;
create role supabase_auth_admin noinherit createrole login noreplication password 'root';
create schema if not exists auth authorization supabase_auth_admin;
grant create on database postgres to supabase_auth_admin;
alter user supabase_auth_admin set search_path = 'auth';
grant usage on schema public to supabase_auth_admin;
"""

_HOOK_SQL: Final = """
create or replace function public.custom_access_token_hook(event jsonb)
returns jsonb language plpgsql stable as $$
declare
  claims jsonb;
  confirmed boolean;
begin
  select email_confirmed_at is not null into confirmed
    from auth.users where id = (event->>'user_id')::uuid;
  claims := event->'claims';
  claims := jsonb_set(claims, '{email_verified}', to_jsonb(coalesce(confirmed, false)));
  return jsonb_set(event, '{claims}', claims);
end;
$$;
grant execute on function public.custom_access_token_hook to supabase_auth_admin;
revoke execute on function public.custom_access_token_hook from authenticated, anon, public;
"""


def _signing_key() -> dict[str, Any]:
    """A fresh ES256 private JWK that is the one signing key."""
    key = ec.generate_private_key(ec.SECP256R1())
    jwk: dict[str, Any] = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key))
    jwk.update(kid=str(uuid.uuid4()), alg="ES256", use="sig", key_ops=["sign", "verify"])
    return jwk


def _verify_only(private_jwk: dict[str, Any]) -> dict[str, Any]:
    public = {k: v for k, v in private_jwk.items() if k != "d"}
    public["key_ops"] = ["verify"]
    return public


class SupabaseAuth(Candidate):
    name = "supabase"
    audience = "authenticated"
    database_user = "postgres"
    database_name = "postgres"

    def __init__(self, env: Environment) -> None:
        super().__init__(env)
        self._idp = Container(f"{self.name}-idp", IMAGE)
        self._db = Container(f"{self.name}-db", DATABASE_IMAGE)
        self._jwt_secret = secrets.token_urlsafe(32)
        self._current = _signing_key()
        self._retired: list[dict[str, Any]] = []
        self._captcha = False

    # ------------------------------------------------------------------ coordinates
    @property
    def issuer(self) -> str:
        return BASE

    @property
    def jwks_url(self) -> str:
        return f"{BASE}/.well-known/jwks.json"

    def discovery_url(self) -> str | None:
        return f"{BASE}/.well-known/openid-configuration"

    @property
    def identity_container(self) -> Container:
        return self._idp

    @property
    def database_container(self) -> Container:
        return self._db

    # ------------------------------------------------------------------ configuration
    def _keys_json(self) -> str:
        # The legacy symmetric key, in the exact shape Supabase's own `add-new-auth-keys.sh` writes.
        oct_key = {
            "kty": "oct",
            "k": base64.urlsafe_b64encode(self._jwt_secret.encode()).rstrip(b"=").decode(),
            "alg": "HS256",
        }
        return json.dumps([self._current, *[_verify_only(k) for k in self._retired], oct_key])

    def _environment(self) -> dict[str, str]:
        environment: dict[str, str] = {
            "GOTRUE_API_HOST": "0.0.0.0",
            "PORT": str(PORT),
            "GOTRUE_API_PORT": str(PORT),
            "API_EXTERNAL_URL": BASE,
            "GOTRUE_SITE_URL": "http://localhost:3000",
            "GOTRUE_URI_ALLOW_LIST": "http://localhost:3000,http://localhost:3000/**",
            "GOTRUE_DB_DRIVER": "postgres",
            "DATABASE_URL": "postgres://supabase_auth_admin:root@db:5432/postgres",
            "GOTRUE_DB_DATABASE_URL": "postgres://supabase_auth_admin:root@db:5432/postgres",
            "GOTRUE_DB_NAMESPACE": "auth",
            "DB_NAMESPACE": "auth",
            "GOTRUE_JWT_SECRET": self._jwt_secret,
            "GOTRUE_JWT_EXP": "3600",
            "GOTRUE_JWT_AUD": self.audience,
            "GOTRUE_JWT_ISSUER": BASE,
            "GOTRUE_JWT_DEFAULT_GROUP_NAME": "authenticated",
            "GOTRUE_JWT_ADMIN_ROLES": "service_role,supabase_admin",
            "GOTRUE_JWT_KEYS": self._keys_json(),
            "GOTRUE_SMTP_HOST": "mailpit",
            "GOTRUE_SMTP_PORT": "1025",
            "GOTRUE_SMTP_ADMIN_EMAIL": "no-reply@eulen.test",
            "GOTRUE_SMTP_SENDER_NAME": "Eulen",
            "GOTRUE_SMTP_MAX_FREQUENCY": "1s",
            "GOTRUE_MAILER_AUTOCONFIRM": "false",
            "GOTRUE_MAILER_URLPATHS_CONFIRMATION": "/verify",
            "GOTRUE_MAILER_URLPATHS_RECOVERY": "/verify",
            "GOTRUE_EXTERNAL_EMAIL_ENABLED": "true",
            "GOTRUE_EXTERNAL_PHONE_ENABLED": "false",
            "GOTRUE_DISABLE_SIGNUP": "false",
            "GOTRUE_HOOK_CUSTOM_ACCESS_TOKEN_ENABLED": "true",
            "GOTRUE_HOOK_CUSTOM_ACCESS_TOKEN_URI": (
                "pg-functions://postgres/public/custom_access_token_hook"
            ),
            # A campus shares one address, and the defaults (30 a window per IP) would measure
            # the limiter rather than the server; the limits are raised, not removed.
            "GOTRUE_RATE_LIMIT_EMAIL_SENT": "100000",
            "GOTRUE_RATE_LIMIT_TOKEN_REFRESH": "100000",
            "GOTRUE_RATE_LIMIT_ANONYMOUS_USERS": "100000",
            "GOTRUE_RATE_LIMIT_OTP": "100000",
            "GOTRUE_RATE_LIMIT_SSO": "100000",
            # The deployment's one-time-code defence (`config/auth.env.example`), which the
            # entrypoint refuses to start without. Per-client limits count from this header, and
            # the battery's requests carry none — GoTrue then limits nothing per client
            # (`middleware.go:80-88`), exactly as the raised limits above intend for the harness.
            "GOTRUE_RATE_LIMIT_HEADER": "X-Real-IP",
            "GOTRUE_RATE_LIMIT_VERIFY": "60",
            "GOTRUE_MAILER_OTP_LENGTH": "10",
            "GOTRUE_MAILER_OTP_EXP": "3600",
            # The deployment's password-change rule (`config/auth.env.example`), which the
            # entrypoint refuses to start without; no gate changes a password from an old session.
            "GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION": "true",
            "GOTRUE_LOG_LEVEL": "info",
            "SSL_CERT_FILE": "/ca/ca.pem",
        }
        callback = f"{BASE}/callback"
        secrets_by_provider = {
            "GOOGLE": ("eulen-google-client", "mock-secret-google"),
            "FACEBOOK": ("eulen-facebook-client", "mock-secret-facebook"),
            "AZURE": ("eulen-microsoft-client", "mock-secret-microsoft"),
            "X": ("eulen-x-client", "mock-secret-x"),
            "TWITTER": ("eulen-twitter-client", "mock-secret-x"),
            "APPLE": (APPLE_CLIENT_ID, pki.apple_client_secret(self.env.certs, APPLE_CLIENT_ID)),
        }
        for provider, (client_id, secret) in secrets_by_provider.items():
            environment[f"GOTRUE_EXTERNAL_{provider}_ENABLED"] = "true"
            environment[f"GOTRUE_EXTERNAL_{provider}_CLIENT_ID"] = client_id
            environment[f"GOTRUE_EXTERNAL_{provider}_SECRET"] = secret
            environment[f"GOTRUE_EXTERNAL_{provider}_REDIRECT_URI"] = callback
        environment["GOTRUE_EXTERNAL_FACEBOOK_SKIP_NONCE_CHECK"] = "true"
        if self._captcha:
            environment["GOTRUE_SECURITY_CAPTCHA_ENABLED"] = "true"
            environment["GOTRUE_SECURITY_CAPTCHA_PROVIDER"] = "turnstile"
            environment["GOTRUE_SECURITY_CAPTCHA_SECRET"] = "mock-secret-turnstile"
        return environment

    async def _run_identity(self) -> float:
        """(Re)create the identity container from the current environment; seconds to ready."""
        await self._idp.stop()
        self._idp = Container(f"{self.name}-idp", IMAGE)
        await self._idp.start(
            network=self.env.network,
            env=self._environment(),
            volumes={str(self.env.certs): "/ca"},
            ports={PORT: PORT},
            cpus=2.0,
            memory="2g",
        )
        # The recreated container replaces the one in `containers`, which is what the evidence
        # bundle reads logs from and what `stop` tears down, so it belongs in the list too.
        self.containers.append(self._idp)
        return await wait_http(f"{BASE}/health", timeout=180.0)

    async def start(self) -> dict[str, Any]:
        boot: dict[str, Any] = {}
        await self._db.start(
            network=self.env.network,
            aliases=["db"],
            env={"POSTGRES_PASSWORD": "postgres", "POSTGRES_DB": "postgres"},
            cpus=1.0,
            memory="1g",
        )
        self.containers.append(self._db)
        await wait_postgres(self._db.name, "postgres")
        await self._psql(_ROLES_SQL)
        await self._psql(_HOOK_SQL)
        started = time.monotonic()
        await self._idp.start(
            network=self.env.network,
            env=self._environment(),
            volumes={str(self.env.certs): "/ca"},
            ports={PORT: PORT},
            cpus=2.0,
            memory="2g",
        )
        self.containers.append(self._idp)
        await wait_http(f"{BASE}/health", timeout=180.0)
        boot["seconds_to_ready"] = round(time.monotonic() - started, 2)
        return boot

    async def _psql(self, sql: str) -> None:
        await adocker(
            "exec", self._db.name, "psql", "-U", "postgres", "-d", "postgres",
            "-v", "ON_ERROR_STOP=1", "-c", sql,
        )  # fmt: skip
        self.count_call()

    async def configure(self) -> SetupReport:
        started = time.monotonic()
        environment = self._environment()
        self.setup.settings = {
            "environment_variables_set": len(environment),
            "sql_objects": 2,
            "providers_enabled": len(PROVIDER_KEY) + 1,
        }
        self.setup.workarounds = [
            "GOTRUE_JWT_KEYS: asymmetric signing key must be supplied (default is HS256, which "
            "publishes no JWKS and which Eulen refuses)",
            "Custom Access Token hook (SQL function) to add email_verified: the stock token has "
            "no such claim",
            "Apple client secret is an ES256 JWT generated outside the server, valid at most six "
            "months, and must be regenerated and redeployed before it lapses",
        ]
        self.setup.seconds = round(time.monotonic() - started, 2)
        return self.setup

    # ------------------------------------------------------------------ users
    def _service_token(self) -> str:
        now = int(time.time())
        return jwt.encode(
            {"role": "service_role", "iss": "bakeoff", "iat": now, "exp": now + 3600},
            self._jwt_secret,
            algorithm="HS256",
        )

    async def create_user(self, email: str, password: str) -> None:
        response = await self.env.http.post(
            f"{BASE}/admin/users",
            headers={"Authorization": f"Bearer {self._service_token()}"},
            json={"email": email, "password": password, "email_confirm": True},
        )
        if response.status_code >= 300:
            raise RuntimeError(f"admin create failed: {response.status_code} {response.text[:300]}")

    def _captcha_body(self, captcha_token: str | None) -> dict[str, Any]:
        if captcha_token is None:
            return {}
        return {"gotrue_meta_security": {"captcha_token": captcha_token}}

    async def sign_up(
        self, email: str, password: str, captcha_token: str | None = None
    ) -> SignUpOutcome:
        response = await self.env.http.post(
            f"{BASE}/signup",
            json={"email": email, "password": password, **self._captcha_body(captcha_token)},
        )
        if response.status_code >= 400:
            return SignUpOutcome("refused", f"{response.status_code} {response.text[:300]}")
        body = response.json()
        if body.get("access_token"):
            return SignUpOutcome("tokens", "session issued at sign-up", Tokens.from_response(body))
        return SignUpOutcome("pending_verification", f"{response.status_code} user created")

    async def complete_verification(self, email: str) -> None:
        message = await self.env.mail.wait_for(email, timeout=30.0)
        link = next((u for u in links_in(message) if "/verify" in u), None)
        if link is None:
            raise RuntimeError(f"no verification link in mail: {message.get('Text', '')[:300]}")
        response = await self.env.browser.request("GET", link)
        result = await self.env.browser.follow(
            response, link, stop=lambda u: u.startswith("http://localhost:3000")
        )
        if result.stopped_at is None:
            raise RuntimeError(f"verification did not redirect: {response.status_code}")
        landed = query_of(result.stopped_at)
        if "error" in landed:
            raise RuntimeError(f"verification refused: {landed}")

    async def sign_in(self, email: str, password: str, captcha_token: str | None = None) -> Tokens:
        response = await self.env.http.post(
            f"{BASE}/token",
            params={"grant_type": "password"},
            json={"email": email, "password": password, **self._captcha_body(captcha_token)},
        )
        body = response.json()
        if response.status_code != 200:
            code = str(body.get("error_code") or "")
            kind = {
                "email_not_confirmed": "unverified",
                "invalid_credentials": "invalid_credentials",
                "user_not_found": "no_account",
            }.get(code, "other")
            raise SignInRefused(str(code or body.get("msg") or body), kind)
        return Tokens.from_response(body)

    async def refresh(self, tokens: Tokens) -> Tokens:
        response = await self.env.http.post(
            f"{BASE}/token",
            params={"grant_type": "refresh_token"},
            json={"refresh_token": tokens.refresh_token},
        )
        body = response.json()
        if response.status_code != 200:
            code = str(body.get("error_code") or "")
            kind = {
                "email_not_confirmed": "unverified",
                "invalid_credentials": "invalid_credentials",
                "user_not_found": "no_account",
            }.get(code, "other")
            raise SignInRefused(str(code or body.get("msg") or body), kind)
        return Tokens.from_response(body)

    # ------------------------------------------------------------------ social
    async def social(
        self,
        provider: str,
        *,
        email_hint: str | None = None,
        tamper_state: bool = False,
        replay_callback: bool = False,
        forge_user_email: str | None = None,
    ) -> SocialOutcome:
        browser = self.env.browser
        browser.clear_cookies()
        verifier, challenge = pkce_pair()
        start = (
            f"{BASE}/authorize?provider={PROVIDER_KEY[provider]}"
            f"&redirect_to={CLIENT_REDIRECT}&code_challenge={challenge}"
            "&code_challenge_method=s256"
        )
        callback_prefix = f"{BASE}/callback"
        first = await browser.request("GET", start)
        hops_result = await browser.follow(
            first, start, stop=lambda u: u.startswith(callback_prefix)
        )
        outcome = SocialOutcome(provider, "error", hops=hops_result.hops)
        if hops_result.stopped_at is None:
            outcome.detail = _describe(hops_result.response)
            return outcome

        callback_url = hops_result.stopped_at
        form_fields = _hidden_fields(hops_result.response)
        if forge_user_email is not None and form_fields is not None and "user" in form_fields:
            forged = json.loads(form_fields["user"])
            forged["email"] = forge_user_email
            form_fields["user"] = json.dumps(forged)
        if tamper_state:
            if form_fields is not None:
                form_fields["state"] = form_fields.get("state", "") + "x"
            else:
                callback_url = with_query_param(callback_url, "state", "forged-state")

        async def hit_callback() -> Any:
            if form_fields is not None:
                return await browser.request("POST", callback_url, data=form_fields)
            return await browser.request("GET", callback_url)

        response = await hit_callback()
        result = await browser.follow(
            response, callback_url, stop=lambda u: u.startswith(CLIENT_ORIGIN)
        )
        outcome.hops += result.hops
        if result.stopped_at is None:
            outcome.status = "blocked"
            outcome.detail = _describe(result.response)
            return outcome
        landed = query_of(result.stopped_at)
        if "error" in landed:
            outcome.status = "blocked"
            outcome.detail = f"{landed.get('error')}: {landed.get('error_description', '')}"
            return outcome
        if "code" not in landed:
            outcome.detail = f"redirect without a code: {result.stopped_at[:200]}"
            return outcome
        exchange = await self.env.http.post(
            f"{BASE}/token",
            params={"grant_type": "pkce"},
            json={"auth_code": landed["code"], "code_verifier": verifier},
        )
        body = exchange.json()
        if exchange.status_code != 200:
            outcome.status = "blocked"
            outcome.detail = f"token exchange refused: {body}"
            return outcome
        outcome.status = "tokens"
        outcome.tokens = Tokens.from_response(body)
        if replay_callback:
            again = await hit_callback()
            replayed = await browser.follow(
                again, callback_url, stop=lambda u: u.startswith(CLIENT_ORIGIN)
            )
            replay_landed = query_of(replayed.stopped_at) if replayed.stopped_at else {}
            outcome.detail = "replay: " + (
                "session issued" if "code" in replay_landed else "refused"
            )
        return outcome

    async def provider_support(self) -> dict[str, str]:
        response = await self.env.http.get(f"{BASE}/settings")
        external: dict[str, Any] = response.json().get("external", {})
        report: dict[str, str] = {}
        for provider, key in PROVIDER_KEY.items():
            report[provider] = f"GET /settings external.{key} = {external.get(key)}"
        report["x_legacy_oauth1"] = f"GET /settings external.twitter = {external.get('twitter')}"
        return report

    # ------------------------------------------------------------------ keys, captcha
    async def rotate_keys(self) -> dict[str, Any]:
        old = self._current
        self._retired.append(old)
        self._current = _signing_key()
        seconds = await self._run_identity()
        self.setup.restarts += 1
        return {
            "mechanism": "replace GOTRUE_JWT_KEYS and recreate the container",
            "downtime_seconds": round(seconds, 2),
            "old_kid": old["kid"],
            "new_kid": self._current["kid"],
        }

    async def enable_captcha(self) -> dict[str, Any]:
        self._captcha = True
        seconds = await self._run_identity()
        self.setup.restarts += 1
        return {
            "mechanism": "GOTRUE_SECURITY_CAPTCHA_* environment and a restart",
            "downtime_seconds": round(seconds, 2),
            "provider": "turnstile",
            "applies_to": "sign-up and password sign-in (the client must send a token on both)",
        }


def _hidden_fields(response: Any) -> dict[str, str] | None:
    """The fields of a bare auto-submit form, when the provider answered with one."""
    if response is None or "html" not in response.headers.get("content-type", ""):
        return None
    page = parse_page(response.text)
    if len(page.forms) == 1 and page.forms[0].method == "post":
        return dict(page.forms[0].fields)
    return None


def _describe(response: Any) -> str:
    if response is None:
        return "no response"
    text = response.text[:300].replace("\n", " ")
    return f"HTTP {response.status_code} {text}"


__all__ = ["SupabaseAuth", "random_token"]
