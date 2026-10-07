"""Keycloak, self-hosted: `quay.io/keycloak/keycloak`, Apache-2.0, a Java server and Postgres.

Configured the way Eulen would run it: one realm with e-mail as the username, e-mail
verification required, SMTP to the mail sink, a public PKCE client whose access tokens carry the
audience `eulen-api`, and the social providers Keycloak ships. Keycloak has no Apple provider
and implements X through OAuth 1.0a, so those two are configured through its generic OpenID
Connect provider and its Twitter provider respectively — and the suite reports what happens,
rather than skipping what Keycloak cannot do natively.
"""

from __future__ import annotations

import time
from typing import Any, Final
from urllib.parse import urlencode

from tools.identity_bakeoff import pki
from tools.identity_bakeoff.candidates.base import (
    CLIENT_REDIRECT,
    Candidate,
    Environment,
    SetupReport,
    SignInRefused,
    SignUpOutcome,
    SocialOutcome,
    Tokens,
    Unsupported,
)
from tools.identity_bakeoff.dockerx import Container, adocker, wait_http
from tools.identity_bakeoff.flows import (
    Browser,
    FollowResult,
    links_in,
    parse_page,
    pkce_pair,
    query_of,
    random_token,
)

IMAGE: Final = "quay.io/keycloak/keycloak:26.8.0"
DATABASE_IMAGE: Final = "postgres:17-alpine"
PORT: Final = 8080
BASE: Final = f"http://localhost:{PORT}"
REALM: Final = "eulen"
CLIENT_ID: Final = "eulen-web"
OIDC: Final = f"{BASE}/realms/{REALM}/protocol/openid-connect"
ALIAS: Final = {
    "google": "google",
    "apple": "apple",
    "facebook": "facebook",
    "microsoft": "microsoft",
    "x": "twitter",
}
APPLE_CLIENT_ID: Final = "eulen.web"


class Keycloak(Candidate):
    name = "keycloak"
    audience = "eulen-api"
    algorithms = ("RS256",)
    database_user = "keycloak"
    database_name = "keycloak"

    def __init__(self, env: Environment) -> None:
        super().__init__(env)
        self._idp = Container(f"{self.name}-idp", IMAGE)
        self._db = Container(f"{self.name}-db", DATABASE_IMAGE)
        self._admin_token = ""
        self._admin_token_at = 0.0
        self._signups: dict[str, Browser] = {}
        self._passwords: dict[str, str] = {}

    # ------------------------------------------------------------------ coordinates
    @property
    def issuer(self) -> str:
        return f"{BASE}/realms/{REALM}"

    @property
    def jwks_url(self) -> str:
        return f"{OIDC}/certs"

    def discovery_url(self) -> str | None:
        return f"{self.issuer}/.well-known/openid-configuration"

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
            env={
                "POSTGRES_USER": "keycloak",
                "POSTGRES_PASSWORD": "keycloak",
                "POSTGRES_DB": "keycloak",
            },
            cpus=1.0,
            memory="1g",
        )
        self.containers.append(self._db)
        for _ in range(60):
            if "accepting" in await adocker(
                "exec", self._db.name, "pg_isready", "-U", "keycloak", check=False
            ):
                break
            await _sleep(1.0)
        started = time.monotonic()
        await self._idp.start(
            network=self.env.network,
            env={
                "KC_BOOTSTRAP_ADMIN_USERNAME": "admin",
                "KC_BOOTSTRAP_ADMIN_PASSWORD": "admin",
            },
            volumes={str(self.env.certs): "/ca"},
            ports={PORT: PORT},
            cpus=2.0,
            memory="2g",
            command=[
                "start",
                "--http-enabled=true",
                f"--hostname={BASE}",
                "--db=postgres",
                "--db-url=jdbc:postgresql://db:5432/keycloak",
                "--db-username=keycloak",
                "--db-password=keycloak",
                "--truststore-paths=/ca/ca.pem",
                "--health-enabled=true",
            ],
        )
        self.containers.append(self._idp)
        await wait_http(f"{BASE}/realms/master/.well-known/openid-configuration", timeout=420.0)
        boot["seconds_to_ready"] = round(time.monotonic() - started, 2)
        # The master realm demands HTTPS from any address that is not loopback, and a published
        # container port arrives from the Docker gateway. Behind Railway's HTTPS edge this does not
        # arise; here it is relaxed from inside the container, where the request *is* loopback.
        kcadm = "/opt/keycloak/bin/kcadm.sh"
        await self._idp.exec(
            kcadm, "config", "credentials", "--server", BASE, "--realm", "master",
            "--user", "admin", "--password", "admin",
        )  # fmt: skip
        await self._idp.exec(kcadm, "update", "realms/master", "-s", "sslRequired=NONE")
        return boot

    # ------------------------------------------------------------------ admin API
    async def _headers(self) -> dict[str, str]:
        if time.monotonic() - self._admin_token_at > 40.0:
            response = await self.env.http.post(
                f"{BASE}/realms/master/protocol/openid-connect/token",
                data={
                    "grant_type": "password",
                    "client_id": "admin-cli",
                    "username": "admin",
                    "password": "admin",
                },
            )
            response.raise_for_status()
            self._admin_token = response.json()["access_token"]
            self._admin_token_at = time.monotonic()
        return {"Authorization": f"Bearer {self._admin_token}"}

    async def _admin(
        self, method: str, path: str, *, json: Any = None, expect: tuple[int, ...] = (200, 201, 204)
    ) -> Any:
        response = await self.env.http.request(
            method, f"{BASE}/admin{path}", headers=await self._headers(), json=json
        )
        self.count_call()
        if response.status_code not in expect:
            raise RuntimeError(f"{method} {path} -> {response.status_code}: {response.text[:400]}")
        if response.status_code == 204 or not response.content:
            return None
        return response.json() if "json" in response.headers.get("content-type", "") else None

    async def configure(self) -> SetupReport:
        started = time.monotonic()
        await self._admin(
            "POST",
            "/realms",
            json={
                "realm": REALM,
                "enabled": True,
                "sslRequired": "none",
                "registrationAllowed": True,
                "registrationEmailAsUsername": True,
                "loginWithEmailAllowed": True,
                "duplicateEmailsAllowed": False,
                "verifyEmail": True,
                "resetPasswordAllowed": True,
                "accessTokenLifespan": 3600,
                "smtpServer": {
                    "host": "mailpit",
                    "port": "1025",
                    "from": "no-reply@eulen.test",
                    "fromDisplayName": "Eulen",
                    "auth": "false",
                    "ssl": "false",
                    "starttls": "false",
                },
            },
        )
        profile = await self._admin("GET", f"/realms/{REALM}/users/profile")
        for attribute in profile["attributes"]:
            if attribute["name"] in ("firstName", "lastName"):
                attribute.pop("required", None)
        await self._admin("PUT", f"/realms/{REALM}/users/profile", json=profile)
        await self._admin(
            "POST",
            f"/realms/{REALM}/clients",
            json={
                "clientId": CLIENT_ID,
                "protocol": "openid-connect",
                "publicClient": True,
                "standardFlowEnabled": True,
                "directAccessGrantsEnabled": False,
                "redirectUris": ["http://localhost:3000/*"],
                "webOrigins": ["+"],
                "attributes": {"pkce.code.challenge.method": "S256"},
                "protocolMappers": [
                    {
                        "name": "eulen-api-audience",
                        "protocol": "openid-connect",
                        "protocolMapper": "oidc-audience-mapper",
                        "config": {
                            "included.custom.audience": self.audience,
                            "access.token.claim": "true",
                            "id.token.claim": "false",
                            "introspection.token.claim": "true",
                        },
                    }
                ],
            },
        )
        providers: dict[str, dict[str, Any]] = {
            "google": {
                "providerId": "google",
                "trustEmail": True,
                "config": {
                    "clientId": "eulen-google-client",
                    "clientSecret": "mock-secret-google",
                    "defaultScope": "openid email profile",
                },
            },
            "facebook": {
                "providerId": "facebook",
                "trustEmail": False,
                "config": {
                    "clientId": "eulen-facebook-client",
                    "clientSecret": "mock-secret-facebook",
                },
            },
            "microsoft": {
                "providerId": "microsoft",
                "trustEmail": False,
                "config": {
                    "clientId": "eulen-microsoft-client",
                    "clientSecret": "mock-secret-microsoft",
                },
            },
            "twitter": {
                "providerId": "twitter",
                "trustEmail": False,
                "config": {"clientId": "eulen-twitter-client", "clientSecret": "mock-secret-x"},
            },
            "apple": {
                "providerId": "oidc",
                "trustEmail": True,
                "config": {
                    "authorizationUrl": "https://appleid.apple.com/auth/authorize",
                    "tokenUrl": "https://appleid.apple.com/auth/token",
                    "jwksUrl": "https://appleid.apple.com/auth/keys",
                    "issuer": "https://appleid.apple.com",
                    "useJwksUrl": "true",
                    "validateSignature": "true",
                    "clientAuthMethod": "client_secret_post",
                    "clientId": APPLE_CLIENT_ID,
                    "clientSecret": pki.apple_client_secret(self.env.certs, APPLE_CLIENT_ID),
                    "defaultScope": "openid email name",
                },
            },
        }
        for alias, definition in providers.items():
            await self._admin(
                "POST",
                f"/realms/{REALM}/identity-provider/instances",
                json={"alias": alias, "enabled": True, **definition},
            )
        self.setup.workarounds = [
            "Realm user profile: firstName and lastName made optional (Apple and X return no name "
            "in the ID token, and the default profile would stop every such sign-in on a form)",
            "Apple: no built-in provider; configured through the generic OpenID Connect provider "
            "with the client secret pre-generated outside the server",
            "X: only the legacy OAuth 1.0a 'twitter' provider is built in",
            "Audience mapper on the client: access tokens carry aud=account by default",
            "trustEmail set per provider by hand: Keycloak records an address as verified only "
            "when the provider is marked trusted, whatever the provider's own claim says",
            "Container-network accommodation: master realm sslRequired relaxed from inside",
        ]
        self.setup.settings = {"realm_objects": 4 + len(providers), "identity_providers": 5}
        self.setup.seconds = round(time.monotonic() - started, 2)
        return self.setup

    # ------------------------------------------------------------------ flows
    def _auth_params(self, challenge: str, **extra: str) -> dict[str, str]:
        return {
            "client_id": CLIENT_ID,
            "redirect_uri": CLIENT_REDIRECT,
            "response_type": "code",
            "scope": "openid email profile",
            "state": random_token(8),
            "nonce": random_token(8),
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            **extra,
        }

    async def _exchange(self, code: str, verifier: str) -> Tokens:
        response = await self.env.http.post(
            f"{OIDC}/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": CLIENT_REDIRECT,
                "client_id": CLIENT_ID,
                "code_verifier": verifier,
            },
        )
        body = response.json()
        if response.status_code != 200:
            raise SignInRefused(f"token endpoint: {body}")
        return _tokens(body)

    def _new_browser(self) -> Browser:
        return Browser(self.env.ca_file, self.env.mock_tls_port)

    async def create_user(self, email: str, password: str) -> None:
        await self._admin(
            "POST",
            f"/realms/{REALM}/users",
            json={
                "username": email,
                "email": email,
                "enabled": True,
                "emailVerified": True,
                "credentials": [{"type": "password", "value": password, "temporary": False}],
            },
        )

    async def sign_up(
        self, email: str, password: str, captcha_token: str | None = None
    ) -> SignUpOutcome:
        """Registration is two pages in Keycloak 26 (profile, then password); fill whichever."""
        browser = self._new_browser()
        _, challenge = pkce_pair()
        url = f"{OIDC}/registrations?{urlencode(self._auth_params(challenge))}"
        response = await browser.request("GET", url)
        current = url
        known = {"email", "username", "password", "password-new", "password-confirm"}
        for _ in range(4):
            page = parse_page(response.text)
            text = " ".join([page.title, *page.text])
            if "verify" in text.lower():
                self._signups[email] = browser
                self._passwords[email] = password
                return SignUpOutcome("pending_verification", text[:200])
            form = next((f for f in page.forms if known & set(f.fields)), None)
            if form is None:
                kept = self.snapshot("registration-page", response)
                await browser.aclose()
                return SignUpOutcome(
                    "refused",
                    f"no registration form: HTTP {response.status_code} ({kept}); "
                    f"{_forms_summary(response.text)} cookies={browser.cookie_log[-6:]}",
                )
            fields = dict(form.fields)
            for name, value in (
                ("email", email),
                ("username", email),
                ("password", password),
                ("password-new", password),
                ("password-confirm", password),
            ):
                if name in fields:
                    fields[name] = value
            current = _absolute(current, form.action)
            response = await browser.request("POST", current, data=fields)
            result = await browser.follow(
                response, current, stop=lambda u: u.startswith(CLIENT_REDIRECT)
            )
            if result.stopped_at is not None:
                await browser.aclose()
                return SignUpOutcome("tokens", "authorization code issued at registration")
            if result.response is not None:
                response = result.response
        await browser.aclose()
        return SignUpOutcome("refused", "registration did not finish within four pages")

    async def complete_verification(self, email: str) -> None:
        """Follow the mailed link, then set the password if Keycloak asks for one.

        Keycloak 26's default registration page collects only the profile; the password is
        requested after the address is verified, as an "Update password" required action.
        """
        browser = self._signups.pop(email, None) or self._new_browser()
        password = self._passwords.pop(email, "")
        try:
            message = await self.env.mail.wait_for(email, timeout=45.0)
            link = next((u for u in links_in(message) if "action-token" in u), None)
            if link is None:
                raise RuntimeError(f"no verification link in mail: {message.get('Text', '')[:300]}")
            response = await browser.request("GET", link)
            result = await browser.follow(
                response, link, stop=lambda u: u.startswith(CLIENT_REDIRECT)
            )
            for _ in range(3):
                if result.stopped_at is not None or result.response is None:
                    break
                form = next(
                    (
                        f
                        for f in parse_page(result.response.text).forms
                        if "password-new" in f.fields
                    ),
                    None,
                )
                if form is None:
                    break
                base = result.hops[-1].url
                fields = {**form.fields, "password-new": password, "password-confirm": password}
                target = _absolute(base, form.action)
                response = await browser.request("POST", target, data=fields)
                result = await browser.follow(
                    response, target, stop=lambda u: u.startswith(CLIENT_REDIRECT)
                )
            if result.stopped_at is None and "verified" not in _text_of(result).lower():
                raise RuntimeError(f"verification did not complete: {_text_of(result)[:300]}")
        finally:
            await browser.aclose()

    async def sign_in(self, email: str, password: str, captcha_token: str | None = None) -> Tokens:
        browser = self._new_browser()
        try:
            verifier, challenge = pkce_pair()
            url = f"{OIDC}/auth?{urlencode(self._auth_params(challenge))}"
            page_response = await browser.request("GET", url)
            form = next(
                (f for f in parse_page(page_response.text).forms if "password" in f.fields), None
            )
            if form is None:
                kept = self.snapshot("login-page", page_response)
                raise SignInRefused(
                    f"no login form: HTTP {page_response.status_code} ({kept}); "
                    f"{_forms_summary(page_response.text)} cookies={browser.cookie_log[-6:]}"
                )
            target = _absolute(url, form.action)
            response = await browser.request(
                "POST", target, data={**form.fields, "username": email, "password": password}
            )
            result = await browser.follow(
                response, target, stop=lambda u: u.startswith(CLIENT_REDIRECT)
            )
            if result.stopped_at is None:
                text = _text_of(result).lower()
                if "invalid" in text:
                    raise SignInRefused("invalid_credentials", "invalid_credentials")
                if "verify" in text:
                    raise SignInRefused("verify_email_required", "unverified")
                raise SignInRefused(text[:200])
            landed = query_of(result.stopped_at)
            if "code" not in landed:
                raise SignInRefused(f"no code: {landed}")
            return await self._exchange(landed["code"], verifier)
        finally:
            await browser.aclose()

    async def refresh(self, tokens: Tokens) -> Tokens:
        response = await self.env.http.post(
            f"{OIDC}/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens.refresh_token or "",
                "client_id": CLIENT_ID,
            },
        )
        body = response.json()
        if response.status_code != 200:
            raise SignInRefused(f"refresh refused: {body}")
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
        alias = ALIAS[provider]
        browser = self._new_browser()
        outcome = SocialOutcome(provider, "error")
        try:
            verifier, challenge = pkce_pair()
            start = f"{OIDC}/auth?{urlencode(self._auth_params(challenge, kc_idp_hint=alias))}"
            callback_prefix = f"{BASE}/realms/{REALM}/broker/{alias}/endpoint"
            first = await browser.request("GET", start)
            hops = await browser.follow(
                first,
                start,
                stop=lambda u: u.startswith(callback_prefix),
                submit_hidden_forms=False,
            )
            outcome.hops = hops.hops
            if hops.stopped_at is None:
                kept = self.snapshot(f"social-{provider}-start", hops.response)
                outcome.detail = (
                    f"{_text_of(hops)[:300] or 'HTTP ' + str(first.status_code)} ({kept}); "
                    f"hops: {[(h.status, h.url[:80]) for h in hops.hops]} "
                    f"cookies={browser.cookie_log[-6:]}"
                )
                return outcome
            callback_url = hops.stopped_at
            if tamper_state:
                callback_url = _with_param(callback_url, "state", "forged-state")
            response = await browser.request("GET", callback_url)
            result = await browser.follow(
                response, callback_url, stop=lambda u: u.startswith(CLIENT_REDIRECT)
            )
            outcome.hops += result.hops
            for _ in range(3):
                if result.stopped_at is not None:
                    break
                text = _text_of(result).lower()
                if "verify" in text and email_hint:
                    message = await self.env.mail.wait_for(email_hint, timeout=45.0)
                    link = next((u for u in links_in(message) if "action-token" in u), None)
                    if link is None:
                        break
                    followed = await browser.request("GET", link)
                    result = await browser.follow(
                        followed, link, stop=lambda u: u.startswith(CLIENT_REDIRECT)
                    )
                    outcome.hops += result.hops
                    outcome.detail = "required an e-mail verification before issuing a session"
                    continue
                break
            if result.stopped_at is None:
                outcome.status = "blocked"
                outcome.detail = (outcome.detail + " | " + _text_of(result)[:300]).strip(" |")
                return outcome
            landed = query_of(result.stopped_at)
            if "error" in landed:
                outcome.status = "blocked"
                outcome.detail = f"{landed['error']}: {landed.get('error_description', '')}"
                return outcome
            if "code" not in landed:
                outcome.detail = f"no code: {result.stopped_at[:200]}"
                return outcome
            outcome.tokens = await self._exchange(landed["code"], verifier)
            outcome.status = "tokens"
            if replay_callback:
                stranger = self._new_browser()
                try:
                    again = await stranger.request("GET", callback_url)
                    replayed = await stranger.follow(
                        again, callback_url, stop=lambda u: u.startswith(CLIENT_REDIRECT)
                    )
                finally:
                    await stranger.aclose()
                outcome.detail += " replay: " + (
                    "session issued" if replayed.stopped_at else "refused"
                )
            return outcome
        except SignInRefused as error:
            outcome.status = "blocked"
            outcome.detail = error.reason
            return outcome
        finally:
            await browser.aclose()

    async def provider_support(self) -> dict[str, str]:
        info = await self._admin("GET", "/serverinfo")
        present = {
            entry["id"]
            for key in ("socialProviders", "identityProviders")
            for entry in info.get(key, [])
        }
        report: dict[str, str] = {}
        for provider, alias in (
            ("google", "google"),
            ("facebook", "facebook"),
            ("microsoft", "microsoft"),
            ("apple", "apple"),
            ("x", "twitter"),
        ):
            report[provider] = (
                f"GET /admin/serverinfo lists '{alias}'"
                if alias in present
                else f"GET /admin/serverinfo has no '{alias}' provider (ids: {sorted(present)})"
            )
        return report

    # ------------------------------------------------------------------ keys, captcha
    async def rotate_keys(self) -> dict[str, Any]:
        before = (await self.env.http.get(self.jwks_url)).json()["keys"]
        realm = await self._admin("GET", f"/realms/{REALM}")
        started = time.monotonic()
        await self._admin(
            "POST",
            f"/realms/{REALM}/components",
            json={
                "name": "rsa-rotated",
                "providerId": "rsa-generated",
                "providerType": "org.keycloak.keys.KeyProvider",
                "parentId": realm["id"],
                "config": {
                    "priority": ["200"],
                    "keySize": ["2048"],
                    "algorithm": ["RS256"],
                    "active": ["true"],
                    "enabled": ["true"],
                },
            },
        )
        seconds = time.monotonic() - started
        after = (await self.env.http.get(self.jwks_url)).json()["keys"]
        old = {k["kid"] for k in before}
        return {
            "mechanism": "admin API: add a higher-priority rsa-generated key provider",
            "downtime_seconds": 0.0,
            "api_seconds": round(seconds, 2),
            "old_kids": sorted(old),
            "new_kids": sorted({k["kid"] for k in after} - old),
            "old_key_still_published": bool(old & {k["kid"] for k in after}),
        }

    async def enable_captcha(self) -> dict[str, Any]:
        forms = await self._admin("GET", f"/realms/{REALM}/authentication/form-action-providers")
        authenticators = await self._admin(
            "GET", f"/realms/{REALM}/authentication/authenticator-providers"
        )
        found = sorted({str(e.get("id")) for e in [*forms, *authenticators] if _is_captcha(e)})
        turnstile = [entry for entry in found if "turnstile" in entry.lower()]
        if not turnstile:
            raise Unsupported(
                "no Turnstile provider among the realm's authentication providers; captcha "
                f"providers present: {found or 'none'}"
            )
        return {"mechanism": "built-in authentication provider", "provider": turnstile[0]}


def _is_captcha(entry: dict[str, Any]) -> bool:
    haystack = f"{entry.get('id', '')} {entry.get('displayName', '')}".lower()
    return "captcha" in haystack or "turnstile" in haystack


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


def _absolute(base: str, action: str) -> str:
    from urllib.parse import urljoin

    return urljoin(base, action)


def _with_param(url: str, key: str, value: str) -> str:
    from urllib.parse import parse_qsl, urlsplit

    parts = urlsplit(url)
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != key]
    pairs.append((key, value))
    return parts._replace(query=urlencode(pairs)).geturl()


def _text_of(result: FollowResult) -> str:
    if result.response is None:
        return ""
    page = parse_page(result.response.text)
    return " ".join([page.title, *page.text]).strip()


def _forms_summary(markup: str) -> str:
    """What forms a page offers, for a failure message: `[(id, action, field names)]`."""
    page = parse_page(markup)
    forms = [(f.form_id, f.action[:60], sorted(f.fields)) for f in page.forms]
    return f"title={page.title.strip()!r} forms={forms} text={' '.join(page.text)[:200]!r}"
