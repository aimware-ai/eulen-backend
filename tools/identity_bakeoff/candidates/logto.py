"""Logto, self-hosted: `svhd/logto`, MPL-2.0, a Node server and Postgres.

Configured the way Eulen would run it, entirely through the Management API a real operator would
use: e-mail and password sign-up with a mailed verification code, the SMTP connector pointed at
the mail sink, the five social connectors Logto ships, an API resource whose JWT access tokens
carry the audience Eulen verifies, RSA signing (Logto's default curve is not one Eulen accepts),
and a custom-claims script for the claims a stock Logto access token does not carry.

The Management API is reached the way Logto's own documentation describes for self-hosted
instances: the first administrator registers on the admin tenant, and that user's token for the
`https://default.logto.app/api` resource drives the configuration. No test-mode switch is used,
because Logto's integration-test mode changes password policy, connector loading and sign-in
experience behaviour, which would make the instance under test a different product.
"""

from __future__ import annotations

import json
import time
from typing import Any, Final
from urllib.parse import urlencode

from tools.identity_bakeoff.candidates.base import (
    CLIENT_REDIRECT,
    Candidate,
    Environment,
    SetupReport,
    SignInRefused,
    SignUpOutcome,
    SocialOutcome,
    Tokens,
)
from tools.identity_bakeoff.dockerx import Container, adocker, wait_http
from tools.identity_bakeoff.flows import (
    Browser,
    code_in,
    pkce_pair,
    query_of,
    random_token,
)

IMAGE: Final = "svhd/logto:1.44.0"
DATABASE_IMAGE: Final = "postgres:17-alpine"
ENDPOINT: Final = "http://localhost:3001"
ADMIN_ENDPOINT: Final = "http://localhost:3002"
ADMIN_CALLBACK: Final = f"{ADMIN_ENDPOINT}/console/callback"
MANAGEMENT_RESOURCE: Final = "https://default.logto.app/api"
RESOURCE: Final = "https://api.eulen.test"
ADMIN_USERNAME: Final = "bakeoff_admin"
ADMIN_PASSWORD: Final = "Bakeoff-Admin-Passw0rd!x"
SCOPE: Final = "openid offline_access email profile"
TARGETS: Final = {
    "google": "google",
    "apple": "apple",
    "facebook": "facebook",
    "microsoft": "azuread",
    "x": "x",
}

_CLAIMS_SCRIPT: Final = """\
const getCustomJwtClaims = async ({ token, context, environmentVariables }) => {
  const email = context.user.primaryEmail ?? null;
  return { email, email_verified: Boolean(email) };
};
"""


class Logto(Candidate):
    name = "logto"
    audience = RESOURCE
    algorithms = ("RS256",)
    database_user = "postgres"
    database_name = "logto"

    def __init__(self, env: Environment) -> None:
        super().__init__(env)
        self._idp = Container(f"{self.name}-idp", IMAGE)
        self._db = Container(f"{self.name}-db", DATABASE_IMAGE)
        self._app_id = ""
        self._connector_ids: dict[str, str] = {}
        self._management_token = ""
        self._pending: dict[str, tuple[Browser, str, str, str]] = {}
        self._captcha = False

    # ------------------------------------------------------------------ coordinates
    @property
    def issuer(self) -> str:
        return f"{ENDPOINT}/oidc"

    @property
    def jwks_url(self) -> str:
        return f"{ENDPOINT}/oidc/jwks"

    def discovery_url(self) -> str | None:
        return f"{ENDPOINT}/oidc/.well-known/openid-configuration"

    @property
    def identity_container(self) -> Container:
        return self._idp

    @property
    def database_container(self) -> Container:
        return self._db

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> dict[str, Any]:
        boot: dict[str, Any] = {}
        await self._db.start(
            network=self.env.network,
            aliases=["db"],
            env={"POSTGRES_USER": "postgres", "POSTGRES_PASSWORD": "p0stgr3s"},
            cpus=1.0,
            memory="1g",
        )
        self.containers.append(self._db)
        for _ in range(60):
            if "accepting" in await adocker(
                "exec", self._db.name, "pg_isready", "-U", "postgres", check=False
            ):
                break
            await _sleep(1.0)
        started = time.monotonic()
        await self._idp.start(
            network=self.env.network,
            env={
                "DB_URL": "postgres://postgres:p0stgr3s@db:5432/logto",
                "ENDPOINT": ENDPOINT,
                "ADMIN_ENDPOINT": ADMIN_ENDPOINT,
                "NODE_EXTRA_CA_CERTS": "/ca/ca.pem",
                "SSRF_ALLOWED_ADDRESSES": "172.16.0.0/12,10.0.0.0/8,192.168.0.0/16",
            },
            volumes={str(self.env.certs): "/ca"},
            ports={3001: 3001, 3002: 3002},
            cpus=2.0,
            memory="2g",
            entrypoint="sh",
            command=["-c", "npm run cli db seed -- --swe && npm start"],
        )
        self.containers.append(self._idp)
        await wait_http(f"{ENDPOINT}/oidc/.well-known/openid-configuration", timeout=480.0)
        boot["seconds_to_ready"] = round(time.monotonic() - started, 2)
        return boot

    # ------------------------------------------------------------------ OIDC plumbing
    def _new_browser(self) -> Browser:
        return Browser(self.env.ca_file, self.env.mock_tls_port)

    async def _authorize(
        self,
        browser: Browser,
        endpoint: str,
        client_id: str,
        redirect_uri: str,
        challenge: str,
        *,
        scope: str,
        resource: str | None,
    ) -> None:
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": scope,
            "state": random_token(8),
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "prompt": "consent",
        }
        if resource:
            params["resource"] = resource
        url = f"{endpoint}/oidc/auth?{urlencode(params)}"
        response = await browser.request("GET", url)
        location = response.headers.get("location", "")
        if response.status_code != 303 or not location.startswith("/sign-in"):
            raise RuntimeError(
                f"authorization did not reach the sign-in page: {response.status_code} "
                f"{location} {response.text[:200]}"
            )

    async def _api(
        self,
        browser: Browser,
        endpoint: str,
        method: str,
        path: str,
        body: Any = None,
        *,
        expect: tuple[int, ...] = (200, 201, 204),
    ) -> Any:
        response = await browser.request(
            method, f"{endpoint}/api/{path}", json=body, headers=self._headers(endpoint)
        )
        if response.status_code not in expect:
            raise ApiError(response.status_code, path, response.text[:500])
        if response.status_code == 204 or not response.content:
            return {}
        if "json" not in response.headers.get("content-type", ""):
            return {}
        return response.json()

    def _headers(self, endpoint: str) -> dict[str, str]:
        if endpoint == ENDPOINT and self._management_token:
            return {"Authorization": f"Bearer {self._management_token}"}
        return {}

    async def _complete(
        self, browser: Browser, endpoint: str, redirect_to: str, callback: str
    ) -> str:
        """Resume the authorization after an interaction and return the authorization code."""
        response = await browser.request("GET", redirect_to)
        result = await browser.follow(response, redirect_to, stop=lambda u: u.startswith(callback))
        if result.stopped_at is None:
            raise RuntimeError(
                f"authorization did not return to the client: HTTP "
                f"{response.status_code} {response.text[:200]}"
            )
        landed = query_of(result.stopped_at)
        if "code" not in landed:
            raise RuntimeError(f"no code in {result.stopped_at[:200]}")
        return landed["code"]

    async def _resource_tokens(self, body: dict[str, Any]) -> dict[str, Any]:
        """Turn an authorization-code response into one whose access token is a JWT.

        The code exchange returns an opaque access token whatever `resource` the authorization
        request named; the JWT for the API resource comes from a second, refresh-token request
        that names the resource again (RFC 8707). Every client has to do this round trip.
        """
        if str(body["access_token"]).count(".") == 2 or not body.get("refresh_token"):
            return body
        return await self._token(
            ENDPOINT,
            grant_type="refresh_token",
            refresh_token=str(body["refresh_token"]),
            client_id=self._app_id,
            resource=RESOURCE,
        )

    async def _token(self, endpoint: str, **form: str) -> dict[str, Any]:
        response = await self.env.http.post(f"{endpoint}/oidc/token", data=form)
        body: dict[str, Any] = response.json()
        if response.status_code != 200:
            raise SignInRefused(f"token endpoint: {body}")
        return body

    # ------------------------------------------------------------------ administrator
    async def _bootstrap_management_access(self) -> None:
        """Register the first administrator and obtain a Management API token for them."""
        browser = self._new_browser()
        try:
            verifier, challenge = pkce_pair()
            await self._authorize(
                browser, ADMIN_ENDPOINT, "admin-console", ADMIN_CALLBACK, challenge,
                scope="openid offline_access all", resource=MANAGEMENT_RESOURCE,
            )  # fmt: skip
            await self._api(
                browser, ADMIN_ENDPOINT, "PUT", "experience", {"interactionEvent": "Register"}
            )
            verification = await self._api(
                browser,
                ADMIN_ENDPOINT,
                "POST",
                "experience/verification/new-password-identity",
                {
                    "identifier": {"type": "username", "value": ADMIN_USERNAME},
                    "password": ADMIN_PASSWORD,
                },
            )
            await self._api(
                browser,
                ADMIN_ENDPOINT,
                "POST",
                "experience/identification",
                {"verificationId": verification["verificationId"]},
            )
            submitted = await self._api(browser, ADMIN_ENDPOINT, "POST", "experience/submit")
            code = await self._complete(
                browser, ADMIN_ENDPOINT, submitted["redirectTo"], ADMIN_CALLBACK
            )
            tokens = await self._token(
                ADMIN_ENDPOINT,
                grant_type="authorization_code",
                code=code,
                redirect_uri=ADMIN_CALLBACK,
                client_id="admin-console",
                code_verifier=verifier,
            )
            management = await self._token(
                ADMIN_ENDPOINT,
                grant_type="refresh_token",
                refresh_token=tokens["refresh_token"],
                client_id="admin-console",
                resource=MANAGEMENT_RESOURCE,
            )
            self._management_token = management["access_token"]
        finally:
            await browser.aclose()

    async def _mgmt(self, method: str, path: str, body: Any = None) -> Any:
        self.count_call()
        browser = self._new_browser()
        try:
            return await self._api(browser, ENDPOINT, method, path, body)
        finally:
            await browser.aclose()

    # ------------------------------------------------------------------ configuration
    async def configure(self) -> SetupReport:
        started = time.monotonic()
        await self._bootstrap_management_access()
        self.count_call(5)

        smtp_templates = [
            {
                "usageType": usage,
                "contentType": "text/plain",
                "subject": "Your Eulen code",
                "content": "Your verification code is {{code}}.",
            }
            for usage in ("Register", "SignIn", "ForgotPassword", "Generic")
        ]
        await self._mgmt(
            "POST",
            "connectors",
            {
                "connectorId": "simple-mail-transfer-protocol",
                "config": {
                    "host": "mailpit",
                    "port": 1025,
                    "auth": {"user": "eulen", "pass": "eulen"},
                    "fromEmail": "Eulen <no-reply@eulen.test>",
                    "templates": smtp_templates,
                },
            },
        )
        social: dict[str, tuple[str, dict[str, Any]]] = {
            "google": (
                "google-universal",
                {"clientId": "eulen-google-client", "clientSecret": "mock-secret-google"},
            ),
            "apple": ("apple-universal", {"clientId": "eulen.web"}),
            "facebook": (
                "facebook-universal",
                {"clientId": "eulen-facebook-client", "clientSecret": "mock-secret-facebook"},
            ),
            "azuread": (
                "azuread-universal",
                {
                    "clientId": "eulen-microsoft-client",
                    "clientSecret": "mock-secret-microsoft",
                    "cloudInstance": "https://login.microsoftonline.com",
                    "tenantId": "common",
                },
            ),
            "x": (
                "x-universal",
                {"clientId": "eulen-x-client", "clientSecret": "mock-secret-x"},
            ),
        }
        for target, (factory, config) in social.items():
            created = await self._mgmt(
                "POST", "connectors", {"connectorId": factory, "config": config}
            )
            self._connector_ids[target] = created["id"]
        await self._mgmt(
            "PATCH",
            "sign-in-exp",
            {
                "signInMode": "SignInAndRegister",
                "signUp": {"identifiers": ["email"], "password": True, "verify": True},
                "signIn": {
                    "methods": [
                        {
                            "identifier": "email",
                            "password": True,
                            "verificationCode": False,
                            "isPasswordPrimary": True,
                        }
                    ]
                },
                "socialSignInConnectorTargets": list(social),
            },
        )
        await self._mgmt(
            "POST",
            "resources",
            {"name": "Eulen API", "indicator": RESOURCE, "accessTokenTtl": 3600},
        )
        application = await self._mgmt(
            "POST",
            "applications",
            {
                "name": "Eulen Web",
                "type": "SPA",
                "oidcClientMetadata": {
                    "redirectUris": [CLIENT_REDIRECT],
                    "postLogoutRedirectUris": [],
                },
            },
        )
        self._app_id = application["id"]
        await self._mgmt(
            "POST",
            "configs/oidc/private-keys/rotate",
            {"signingKeyAlgorithm": "RSA", "rotationGracePeriod": 0},
        )
        await self._mgmt("PUT", "configs/jwt-customizer/access-token", {"script": _CLAIMS_SCRIPT})
        self.setup.workarounds = [
            "Management API access: no pre-created credential exists on a self-hosted instance; "
            "the first administrator registers on the admin tenant and their token is used",
            "Signing key rotated to RSA: the default key is elliptic-curve and Eulen accepts "
            "RS256/ES256 only",
            "Custom-claims script: a stock access token carries neither email nor email_verified",
            "An API resource must be registered for a client to receive a JWT access token "
            "(without one the access token is opaque)",
            "SSRF_ALLOWED_ADDRESSES set to the container network's private ranges",
        ]
        self.setup.settings = {
            "social_connectors": len(social),
            "management_calls": self.setup.api_calls,
        }
        self.setup.seconds = round(time.monotonic() - started, 2)
        return self.setup

    # ------------------------------------------------------------------ users
    async def create_user(self, email: str, password: str) -> None:
        await self._mgmt(
            "POST", "users", {"primaryEmail": email, "password": password, "name": email}
        )

    async def _start_interaction(
        self, event: str, captcha_token: str | None
    ) -> tuple[Browser, str]:
        browser = self._new_browser()
        verifier, challenge = pkce_pair()
        await self._authorize(
            browser, ENDPOINT, self._app_id, CLIENT_REDIRECT, challenge,
            scope=SCOPE, resource=RESOURCE,
        )  # fmt: skip
        body: dict[str, Any] = {"interactionEvent": event}
        if captcha_token is not None:
            body["captchaToken"] = captcha_token
        await self._api(browser, ENDPOINT, "PUT", "experience", body)
        return browser, verifier

    async def sign_up(
        self, email: str, password: str, captcha_token: str | None = None
    ) -> SignUpOutcome:
        try:
            browser, verifier = await self._start_interaction("Register", captcha_token)
        except ApiError as error:
            return SignUpOutcome("refused", str(error)[:300])
        try:
            sent = await self._api(
                browser,
                ENDPOINT,
                "POST",
                "experience/verification/verification-code",
                {"identifier": {"type": "email", "value": email}, "interactionEvent": "Register"},
            )
        except ApiError as error:
            await browser.aclose()
            return SignUpOutcome("refused", str(error)[:300])
        self._pending[email] = (browser, verifier, sent["verificationId"], password)
        return SignUpOutcome(
            "pending_verification", "an account does not exist until the code is entered"
        )

    async def complete_verification(self, email: str) -> None:
        browser, _, verification_id, password = self._pending.pop(email)
        try:
            message = await self.env.mail.wait_for(email, timeout=30.0)
            code = code_in(message)
            if code is None:
                raise RuntimeError(f"no code in mail: {message.get('Text', '')[:200]}")
            identifier = {"type": "email", "value": email}
            await self._api(
                browser,
                ENDPOINT,
                "POST",
                "experience/verification/verification-code/verify",
                {"identifier": identifier, "verificationId": verification_id, "code": code},
            )
            await self._api(
                browser, ENDPOINT, "POST", "experience/profile",
                {"type": "password", "value": password},
            )  # fmt: skip
            await self._api(
                browser,
                ENDPOINT,
                "POST",
                "experience/identification",
                {"verificationId": verification_id},
                expect=(200, 201, 204),
            )
            submitted = await self._api(browser, ENDPOINT, "POST", "experience/submit")
            await self._complete(browser, ENDPOINT, submitted["redirectTo"], CLIENT_REDIRECT)
        finally:
            await browser.aclose()

    async def sign_in(self, email: str, password: str, captcha_token: str | None = None) -> Tokens:
        browser = None
        try:
            browser, verifier = await self._start_interaction("SignIn", captcha_token)
            verification = await self._api(
                browser,
                ENDPOINT,
                "POST",
                "experience/verification/password",
                {"identifier": {"type": "email", "value": email}, "password": password},
            )
            await self._api(
                browser,
                ENDPOINT,
                "POST",
                "experience/identification",
                {"verificationId": verification["verificationId"]},
            )
            submitted = await self._api(browser, ENDPOINT, "POST", "experience/submit")
            code = await self._complete(browser, ENDPOINT, submitted["redirectTo"], CLIENT_REDIRECT)
            body = await self._token(
                ENDPOINT,
                grant_type="authorization_code",
                code=code,
                redirect_uri=CLIENT_REDIRECT,
                client_id=self._app_id,
                code_verifier=verifier,
            )
            return _tokens(await self._resource_tokens(body))
        except ApiError as error:
            text = str(error).lower()
            kind = (
                "no_account"
                if "not_exist" in text or "not exist" in text
                else "invalid_credentials"
                if "invalid_credentials" in text
                else "other"
            )
            raise SignInRefused(str(error)[:300], kind) from error
        finally:
            if browser is not None:
                await browser.aclose()

    async def refresh(self, tokens: Tokens) -> Tokens:
        body = await self._token(
            ENDPOINT,
            grant_type="refresh_token",
            refresh_token=tokens.refresh_token or "",
            client_id=self._app_id,
            resource=RESOURCE,
        )
        return _tokens(body)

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
        target = TARGETS[provider]
        connector = self._connector_ids[target]
        outcome = SocialOutcome(provider, "error")
        browser = None
        try:
            browser, verifier = await self._start_interaction("SignIn", None)
            redirect_uri = f"{ENDPOINT}/callback/{connector}"
            state = random_token(8)
            created = await self._api(
                browser,
                ENDPOINT,
                "POST",
                f"experience/verification/social/{connector}/authorization-uri",
                {"redirectUri": redirect_uri, "state": state},
            )
            authorization_uri = created["authorizationUri"]
            first = await browser.request("GET", authorization_uri)
            hops = await browser.follow(
                first,
                authorization_uri,
                stop=lambda u: u.startswith(redirect_uri),
                submit_hidden_forms=False,
            )
            outcome.hops = hops.hops
            if hops.stopped_at is None and not _is_form(hops.response):
                outcome.detail = f"provider step did not complete: HTTP {first.status_code}"
                return outcome
            data = _callback_data(hops, redirect_uri)
            if tamper_state:
                data["state"] = "forged-state"
            if forge_user_email is not None and "user" in data:
                forged = json.loads(data["user"])
                forged["email"] = forge_user_email
                data["user"] = json.dumps(forged)
            verification_id = created["verificationId"]
            verified = await self._api(
                browser,
                ENDPOINT,
                "POST",
                f"experience/verification/social/{connector}/verify",
                {"verificationId": verification_id, "connectorData": data},
            )
            verification_id = verified["verificationId"]
            try:
                await self._api(
                    browser, ENDPOINT, "POST", "experience/identification",
                    {"verificationId": verification_id},
                )  # fmt: skip
            except ApiError as error:
                if "identity_not_exist" not in str(error) and "not_exist" not in str(error):
                    raise
                await self._api(
                    browser, ENDPOINT, "PUT", "experience/interaction-event",
                    {"interactionEvent": "Register"},
                )  # fmt: skip
                await self._api(
                    browser, ENDPOINT, "POST", "experience/identification",
                    {"verificationId": verification_id},
                )  # fmt: skip
            submitted = await self._api(browser, ENDPOINT, "POST", "experience/submit")
            code = await self._complete(browser, ENDPOINT, submitted["redirectTo"], CLIENT_REDIRECT)
            body = await self._token(
                ENDPOINT,
                grant_type="authorization_code",
                code=code,
                redirect_uri=CLIENT_REDIRECT,
                client_id=self._app_id,
                code_verifier=verifier,
            )
            outcome.tokens = _tokens(await self._resource_tokens(body))
            outcome.status = "tokens"
            if replay_callback:
                try:
                    again = await self._api(
                        browser,
                        ENDPOINT,
                        "POST",
                        f"experience/verification/social/{connector}/verify",
                        {"verificationId": created["verificationId"], "connectorData": data},
                    )
                    outcome.detail = f"replay: verification accepted ({list(again)})"
                except ApiError as error:
                    outcome.detail = f"replay: refused ({error.status})"
            return outcome
        except ApiError as error:
            outcome.status = "blocked"
            outcome.detail = f"{error.status} {error.path}: {error.body}"[:400]
            return outcome
        except (RuntimeError, SignInRefused) as error:
            outcome.status = "blocked"
            outcome.detail = str(error)[:400]
            return outcome
        finally:
            if browser is not None:
                await browser.aclose()

    async def provider_support(self) -> dict[str, str]:
        factories = await self._mgmt("GET", "connector-factories")
        known = {entry["id"]: entry for entry in factories}
        report: dict[str, str] = {}
        for provider, factory in (
            ("google", "google-universal"),
            ("apple", "apple-universal"),
            ("facebook", "facebook-universal"),
            ("microsoft", "azuread-universal"),
            ("x", "x-universal"),
        ):
            report[provider] = (
                f"GET /api/connector-factories lists '{factory}'"
                if factory in known
                else f"GET /api/connector-factories has no '{factory}'"
            )
        return report

    # ------------------------------------------------------------------ keys, captcha
    async def rotate_keys(self) -> dict[str, Any]:
        before = (await self.env.http.get(self.jwks_url)).json()["keys"]
        started = time.monotonic()
        await self._mgmt(
            "POST",
            "configs/oidc/private-keys/rotate",
            {"signingKeyAlgorithm": "RSA", "rotationGracePeriod": 0},
        )
        api_seconds = time.monotonic() - started
        old = {k["kid"] for k in before}
        after: list[dict[str, Any]] = before
        for _ in range(40):
            after = (await self.env.http.get(self.jwks_url)).json()["keys"]
            if {k["kid"] for k in after} - old:
                break
            await _sleep(0.5)
        return {
            "mechanism": "Management API: POST /configs/oidc/private-keys/rotate",
            "downtime_seconds": 0.0,
            "api_seconds": round(api_seconds, 2),
            "seconds_until_jwks_lists_new_key": round(time.monotonic() - started, 2),
            "old_kids": sorted(old),
            "new_kids": sorted({k["kid"] for k in after} - old),
            "old_key_still_published": bool(old & {k["kid"] for k in after}),
        }

    async def enable_captcha(self) -> dict[str, Any]:
        await self._mgmt(
            "PUT",
            "captcha-provider",
            {
                "config": {
                    "type": "Turnstile",
                    "siteKey": "eulen-turnstile-site",
                    "secretKey": "mock-secret-turnstile",
                }
            },
        )
        await self._mgmt("PATCH", "sign-in-exp", {"captchaPolicy": {"enabled": True}})
        self._captcha = True
        return {
            "mechanism": "Management API: PUT /captcha-provider, then PATCH /sign-in-exp "
            "captchaPolicy.enabled",
            "downtime_seconds": 0.0,
            "provider": "turnstile",
            "applies_to": "sign-in, registration and password recovery (token on the interaction)",
        }


class ApiError(Exception):
    """A Logto API call answered with an unexpected status."""

    def __init__(self, status: int, path: str, body: str) -> None:
        self.status = status
        self.path = path
        self.body = body
        super().__init__(f"{status} {path}: {body}")


async def _sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)


def _tokens(body: dict[str, Any]) -> Tokens:
    return Tokens(
        access_token=str(body["access_token"]),
        refresh_token=body.get("refresh_token"),
        id_token=body.get("id_token"),
        expires_in=body.get("expires_in"),
        response_keys=sorted(body),
    )


def _is_form(response: Any) -> bool:
    return (
        response is not None
        and "html" in response.headers.get("content-type", "")
        and "<form" in response.text
    )


def _callback_data(hops: Any, redirect_uri: str) -> dict[str, Any]:
    """What the sign-in page's callback route would hand to Logto: query or POSTed fields."""
    from tools.identity_bakeoff.flows import parse_page

    if hops.stopped_at is not None:
        data: dict[str, Any] = dict(query_of(hops.stopped_at))
    else:
        page = parse_page(hops.response.text)
        data = dict(page.forms[0].fields)
    data["redirectUri"] = redirect_uri
    return data
