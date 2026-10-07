"""The checks, written once and run unchanged against every candidate.

Each check states what Eulen needs and observes what the candidate did; where a candidate's
behaviour differs, that difference is the result. A check marked `gate` is a requirement of
Eulen's contract (`eulen/accounts/identity.py`, §5.2, §6, §22): failing one means the candidate
cannot be Eulen's identity provider without a workaround that this suite counts and reports.

Load is the same operation for all three — a full interactive-equivalent password sign-in
(`authorization request → credentials → authorization code → token`) and a refresh-token grant —
with the same concurrency, the same user population and the same container limits, so CPU time
per thousand operations is comparable. Provider-side cost (the password hash) is part of the
measurement on purpose: it is what a campus sign-in spike costs.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import statistics
import time
from collections.abc import Awaitable, Callable
from typing import Any, Final

import jwt
from cryptography.hazmat.primitives import serialization

from tools.identity_bakeoff import eulen_verifier as eulen
from tools.identity_bakeoff.candidates.base import (
    PASSWORD,
    PROVIDERS,
    Candidate,
    Environment,
    SignInRefused,
    SocialOutcome,
    Tokens,
    Unsupported,
)
from tools.identity_bakeoff.dockerx import Sampler, adocker, cgroup_delta, wait_http
from tools.identity_bakeoff.results import Recorder

logger = logging.getLogger(__name__)

PROVIDER_LABEL: Final = "bakeoff"
FORGED_EMAIL: Final = "forged@attacker.test"
EXPECTED_VERIFIED: Final[dict[str, bool | None]] = {
    # Google, Apple and X assert verification in their own responses; Microsoft's `mail` is not
    # a verified claim (the "nOAuth" class of takeover); Facebook sends no flag either way.
    "google": True,
    "apple": True,
    "x": True,
    "microsoft": False,
    "facebook": None,
}
ID_TOKEN_PROVIDERS: Final = ("google", "apple", "microsoft")
FAULTS: Final = ("bad_signature", "wrong_aud", "wrong_iss", "expired", "nonce_mismatch")
LOAD_USERS: Final = 40
SIGN_INS: Final = 240
SIGN_IN_CONCURRENCY: Final = 8
REFRESHES_PER_USER: Final = 8
REFRESH_CONCURRENCY: Final = 16
VERIFICATIONS: Final = 2000


def identity_for(provider: str, n: int = 1, **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        # X's user ids are numeric, and one candidate's client parses them as such.
        "sub": str(1_000_000_000 + n) if provider == "x" else f"{provider}-subject-{n}",
        "email": f"{provider}.user{n}@students.test",
        "name": "Ada Lovelace",
        "username": "ada",
    }
    if provider == "google":
        base["email_verified"] = True
    if provider == "apple":
        base["email_verified"] = "true"
    return {**base, **over}


async def verify_token(
    cand: Candidate,
    env: Environment,
    token: str,
    *,
    issuer: str | None = None,
    audience: str | None = None,
) -> dict[str, Any]:
    provider = eulen.build_provider(
        env.http,
        provider=PROVIDER_LABEL,
        issuer=issuer or cand.issuer,
        jwks_url=cand.jwks_url,
        audience=audience or cand.audience,
    )
    return await eulen.verify(provider, token)


def describe_token(token: str) -> dict[str, Any]:
    header, claims = eulen.decode_unverified(token)
    audience = claims.get("aud")
    return {
        "header": header,
        "claim_names": sorted(claims),
        "iss": claims.get("iss"),
        "aud": audience,
        "aud_is_list": isinstance(audience, list),
        "email_verified_type": type(claims.get("email_verified")).__name__,
        "lifetime_seconds": (claims.get("exp") or 0) - (claims.get("iat") or 0),
        "bytes": len(token),
    }


def _flip_signature(token: str) -> str:
    head, payload, signature = token.split(".")
    index = len(signature) // 2
    replacement = "A" if signature[index] != "A" else "B"
    return ".".join([head, payload, signature[:index] + replacement + signature[index + 1 :]])


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _alg_none(token: str) -> str:
    header, claims = eulen.decode_unverified(token)
    forged = {"alg": "none", "typ": "JWT", **({"kid": header["kid"]} if "kid" in header else {})}
    return f"{_b64(json.dumps(forged).encode())}.{_b64(json.dumps(claims).encode())}."


async def _hs256_confusion(cand: Candidate, env: Environment, token: str) -> str:
    """A token MACed with the server's *public key* as the secret: the classic confusion attack."""
    header, claims = eulen.decode_unverified(token)
    keys = (await env.http.get(cand.jwks_url)).json()["keys"]
    usable = next(k for k in keys if k.get("kid") == header.get("kid"))
    algorithm = jwt.algorithms.get_default_algorithms()[header["alg"]]
    public = algorithm.from_jwk(json.dumps(usable))
    pem = public.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    forged_header = {"alg": "HS256", "typ": "JWT", "kid": header.get("kid")}
    head = _b64(json.dumps(forged_header).encode())
    signing_input = f"{head}.{_b64(json.dumps(claims).encode())}"
    mac = hmac.new(pem, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64(mac)}"


def _percentiles(values: list[float]) -> dict[str, float]:
    if not values:
        return {}
    ordered = sorted(values)

    def at(p: float) -> float:
        return ordered[min(len(ordered) - 1, int(p * len(ordered)))]

    return {
        "p50_ms": round(at(0.50) * 1000, 1),
        "p95_ms": round(at(0.95) * 1000, 1),
        "p99_ms": round(at(0.99) * 1000, 1),
        "mean_ms": round(statistics.fmean(ordered) * 1000, 1),
        "max_ms": round(ordered[-1] * 1000, 1),
    }


class Suite:
    """Runs every check against one candidate, recording into `rec`."""

    def __init__(
        self,
        cand: Candidate,
        env: Environment,
        rec: Recorder,
        sampler: Sampler,
    ) -> None:
        self.cand = cand
        self.env = env
        self.rec = rec
        self.sampler = sampler
        self._tag = int(time.time())
        self._counter = 0
        self._windows: dict[str, dict[str, Any]] = {}
        self._primary: tuple[str, Tokens] | None = None

    def _email(self, label: str) -> str:
        self._counter += 1
        return f"{label}{self._counter}.{self._tag}@students.test"

    # ------------------------------------------------------------------ measurement windows
    async def _window(self, name: str, body: Callable[[], Awaitable[Any]]) -> Any:
        idp, db = self.cand.identity_container, self.cand.database_container
        idp0, db0 = await idp.cgroup(), await db.cgroup()
        t0 = time.time()
        try:
            return await body()
        finally:
            t1 = time.time()
            idp1, db1 = await idp.cgroup(), await db.cgroup()
            self._windows[name] = {
                "seconds": round(t1 - t0, 2),
                "identity": {
                    **cgroup_delta(idp0, idp1),
                    **self.sampler.window(idp.name, t0, t1),
                },
                "database": {
                    **cgroup_delta(db0, db1),
                    **self.sampler.window(db.name, t0, t1),
                },
            }

    # ------------------------------------------------------------------ orchestration
    async def run(self) -> None:
        cand, rec = self.cand, self.rec
        boot = await self._start()
        rec.number("boot", boot)
        configured = await cand.configure()
        rec.setup = {
            "api_calls": configured.api_calls,
            "restarts": configured.restarts,
            "seconds": configured.seconds,
            "settings": configured.settings,
            "workarounds": configured.workarounds,
            "workaround_count": len(configured.workarounds),
        }

        async def idle() -> None:
            await asyncio.sleep(45.0)

        await self._window("idle_after_setup", idle)
        await self._capabilities()
        await self._window("functional", self._functional)
        await self._load()
        await self._operations()
        await self._captcha()
        rec.number("windows", self._windows)
        rec.number("database", await self._database_probe())

    async def _start(self) -> dict[str, Any]:
        cand = self.cand
        boot = await cand.start()
        idp, db = cand.identity_container, cand.database_container
        reading = await idp.cgroup()
        db_reading = await db.cgroup()
        if reading is not None:
            boot["identity_cpu_seconds_to_ready"] = round(reading.cpu_usec / 1e6, 2)
            boot["identity_memory_peak_mib"] = round(reading.memory_peak / 1024**2, 1)
            boot["identity_memory_anon_mib"] = round(reading.memory_anon / 1024**2, 1)
        if db_reading is not None:
            boot["database_cpu_seconds_to_ready"] = round(db_reading.cpu_usec / 1e6, 2)
        boot["image_bytes"] = await idp.image_size()
        return boot

    async def _functional(self) -> None:
        await self._contract()
        await self._rotation()
        await self._social()

    # ------------------------------------------------------------------ capabilities
    async def _capabilities(self) -> None:
        async with self.rec.check(
            "capability.providers", "capability", "Providers the candidate itself reports"
        ) as ctx:
            report = await self.cand.provider_support()
            ctx.data["report"] = report
            ctx.info("; ".join(f"{k}: {v}" for k, v in report.items())[:600])

    # ------------------------------------------------------------------ contract
    async def _contract(self) -> None:
        cand, env, rec = self.cand, self.env, self.rec
        email = self._email("primary")

        async with rec.check(
            "email.signup_pending", "email", "Self-service sign-up leaves the address unverified"
        ) as ctx:
            outcome = await cand.sign_up(email, PASSWORD)
            ctx.data.update(status=outcome.status, detail=outcome.detail)
            assert outcome.status in ("pending_verification", "tokens"), outcome.detail
            if outcome.status == "tokens" and outcome.tokens is not None:
                verified = await verify_token(cand, env, outcome.tokens.access_token)
                ctx.data["verifier"] = verified
                assert verified.get("email_verified") is not True, (
                    "a session was issued at sign-up and it already claims a verified address"
                )

        async with rec.check(
            "email.unverified_cannot_obtain_verified_token",
            "email",
            "Before verification no token asserts a verified address",
            gate=True,
        ) as ctx:
            try:
                tokens = await cand.sign_in(email, PASSWORD)
            except SignInRefused as error:
                ctx.data.update(refused_with=error.reason, kind=error.kind)
                assert error.kind != "other", (
                    f"sign-in was refused for a reason unrelated to verification: {error.reason}"
                )
            else:
                verified = await verify_token(cand, env, tokens.access_token)
                ctx.data["verifier"] = verified
                assert verified.get("email_verified") is not True, (
                    "an unverified account obtained a token claiming email_verified=true"
                )

        async with rec.check(
            "email.verification_flow",
            "email",
            "Mailed verification completes and is honoured",
            gate=True,
        ) as ctx:
            started = time.monotonic()
            await cand.complete_verification(email)
            ctx.data["seconds_to_complete"] = round(time.monotonic() - started, 2)
            tokens = await cand.sign_in(email, PASSWORD)
            self._primary = (email, tokens)

        primary: tuple[str, Tokens] | None = self._primary
        if primary is None:
            return
        _, tokens = primary

        async with rec.check(
            "contract.token_verifies",
            "contract",
            "Eulen's verifier accepts the token and reads the four facts",
            gate=True,
        ) as ctx:
            ctx.data["token"] = describe_token(tokens.access_token)
            verified = await verify_token(cand, env, tokens.access_token)
            ctx.data["verifier"] = verified
            assert verified["ok"], f"verifier refused: {verified}"
            assert verified["email"] == email, f"email claim {verified['email']!r} != {email!r}"
            assert verified["email_verified"] is True, "email_verified is not literally True"
            assert verified["subject"], "no subject"

        async with rec.check(
            "contract.rejects_wrong_issuer_and_audience",
            "contract",
            "A verifier configured for another issuer or audience refuses the token",
            gate=True,
        ) as ctx:
            wrong_issuer = await verify_token(
                cand, env, tokens.access_token, issuer="https://x.test"
            )
            wrong_audience = await verify_token(cand, env, tokens.access_token, audience="nobody")
            ctx.data.update(wrong_issuer=wrong_issuer, wrong_audience=wrong_audience)
            assert not wrong_issuer["ok"] and not wrong_audience["ok"], "accepted a mismatch"

        async with rec.check(
            "contract.rejects_forged_tokens",
            "contract",
            "Tampered signature, alg=none and HS256-with-public-key are all refused",
            gate=True,
        ) as ctx:
            forged = {
                "signature_flipped": _flip_signature(tokens.access_token),
                "alg_none": _alg_none(tokens.access_token),
                "hs256_confusion": await _hs256_confusion(cand, env, tokens.access_token),
            }
            results = {name: await verify_token(cand, env, value) for name, value in forged.items()}
            ctx.data["results"] = results
            accepted = [name for name, result in results.items() if result["ok"]]
            assert not accepted, f"accepted: {accepted}"

        async with rec.check(
            "contract.expiry_enforced", "contract", "An expired token is refused", gate=True
        ) as ctx:
            lifetime = describe_token(tokens.access_token)["lifetime_seconds"]
            ctx.data["lifetime_seconds"] = lifetime
            provider = eulen.build_provider(
                env.http,
                provider=PROVIDER_LABEL,
                issuer=cand.issuer,
                jwks_url=cand.jwks_url,
                audience=cand.audience,
            )
            assert (await eulen.verify(provider, tokens.access_token))["ok"]
            with eulen.clock_ahead(lifetime + 120):
                late = await eulen.verify(provider, tokens.access_token)
            ctx.data["after_expiry"] = late
            assert not late["ok"], "an expired token was accepted"

        async with rec.check(
            "contract.discovery_consistent",
            "contract",
            "Discovery document, token issuer and configured JWKS agree",
            gate=True,
        ) as ctx:
            url = cand.discovery_url()
            assert url is not None, "no discovery document"
            document = (await env.http.get(url)).json()
            claims = eulen.decode_unverified(tokens.access_token)[1]
            ctx.data.update(
                discovery_issuer=document.get("issuer"),
                token_issuer=claims.get("iss"),
                discovery_jwks_uri=document.get("jwks_uri"),
                configured_jwks_url=cand.jwks_url,
            )
            assert document.get("issuer") == claims.get("iss"), "issuer mismatch"
            assert document.get("jwks_uri") == cand.jwks_url, (
                "jwks_uri differs from the URL Eulen is given"
            )

        async with rec.check(
            "contract.jwks_shape", "contract", "The JWKS parses and every key is identifiable"
        ) as ctx:
            response = await env.http.get(cand.jwks_url)
            keys = response.json()["keys"]
            ctx.data["cache_control"] = response.headers.get("cache-control")
            ctx.data["keys"] = [
                {k: key.get(k) for k in ("kty", "alg", "use", "kid", "crv")} for key in keys
            ]
            parsed = jwt.PyJWKSet.from_dict({"keys": keys})
            ctx.data["usable_keys"] = len(parsed.keys)
            assert parsed.keys, "no usable key"
            assert all(key.get("kid") for key in keys), "a key has no kid"

        async with rec.check(
            "contract.refresh_preserves_claims",
            "contract",
            "A refreshed token verifies with the same subject and verified address",
            gate=True,
        ) as ctx:
            assert tokens.refresh_token, "no refresh token issued"
            refreshed = await cand.refresh(tokens)
            before = await verify_token(cand, env, tokens.access_token)
            after = await verify_token(cand, env, refreshed.access_token)
            ctx.data.update(before=before, after=after)
            assert after["ok"], f"refused: {after}"
            assert after["subject"] == before["subject"], "subject changed"
            assert after["email_verified"] is True, "email_verified lost on refresh"
            self._primary = (email, refreshed)

    # ------------------------------------------------------------------ rotation
    async def _rotation(self) -> None:
        cand, env, rec = self.cand, self.env, self.rec
        if self._primary is None:
            return
        email, old = self._primary
        async with rec.check(
            "rotation.picked_up_by_eulen_verifier",
            "rotation",
            "After a key rotation Eulen's cached verifier accepts the new key without a restart",
            gate=True,
        ) as ctx:
            provider = eulen.build_provider(
                env.http,
                provider=PROVIDER_LABEL,
                issuer=cand.issuer,
                jwks_url=cand.jwks_url,
                audience=cand.audience,
            )
            assert (await eulen.verify(provider, old.access_token))["ok"]
            report = await cand.rotate_keys()
            ctx.data["rotation"] = report
            fresh = await cand.sign_in(email, PASSWORD)
            old_kid = eulen.decode_unverified(old.access_token)[0].get("kid")
            new_kid = eulen.decode_unverified(fresh.access_token)[0].get("kid")
            ctx.data.update(old_kid=old_kid, new_kid=new_kid)
            assert new_kid != old_kid, "the new token is still signed with the old key"
            new_result = await eulen.verify(provider, fresh.access_token)
            ctx.data["new_token_with_cached_verifier"] = new_result
            assert new_result["ok"], f"the cached verifier refused the new key: {new_result}"
            old_result = await eulen.verify(provider, old.access_token)
            ctx.data["old_token_after_rotation"] = old_result
            self._primary = (email, fresh)

        async with rec.check(
            "rotation.old_tokens_survive",
            "rotation",
            "Tokens issued before the rotation stay valid until they expire",
        ) as ctx:
            result = await verify_token(cand, env, old.access_token)
            ctx.data["result"] = result
            assert result["ok"], f"old token refused after rotation: {result}"

    # ------------------------------------------------------------------ social
    async def _social_login(
        self,
        provider: str,
        n: int = 1,
        *,
        faults: list[str] | None = None,
        identity_extra: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> tuple[SocialOutcome, dict[str, Any] | None, dict[str, Any], list[dict[str, Any]]]:
        env = self.env
        await env.mock.reset()
        extra: dict[str, Any] = dict(identity_extra or {})
        if faults:
            extra["faults"] = faults
            extra["forged"] = {"sub": "forged-subject", "email": FORGED_EMAIL}
        identity = identity_for(provider, n, **extra)
        await env.mock.queue(provider, **identity)
        since = await env.mock.log_length()
        outcome = await self.cand.social(provider, email_hint=identity.get("email"), **kwargs)
        upstream = await env.mock.log(since)
        verified = None
        if outcome.tokens is not None:
            verified = await verify_token(self.cand, env, outcome.tokens.access_token)
        return outcome, verified, identity, upstream

    @staticmethod
    def _wire(upstream: list[dict[str, Any]]) -> list[dict[str, Any]]:
        keep = (
            "host",
            "method",
            "path",
            "status",
            "client_auth",
            "pkce",
            "pkce_method",
            "graph_version",
            "response_mode",
            "appsecret_proof",
            "client_secret_is_jwt",
            "client_secret_error",
            "nonce_sent",
            "include_email",
            "grant_type",
            "verifier_sent",
        )
        return [{k: entry[k] for k in keep if k in entry} for entry in upstream]

    async def _social(self) -> None:
        rec = self.rec
        subjects: dict[str, str] = {}
        for provider in PROVIDERS:
            async with rec.check(
                f"social.{provider}.sign_in",
                "social",
                f"{provider}: sign-in completes and Eulen's verifier accepts the token",
                gate=True,
            ) as ctx:
                outcome, verified, identity, upstream = await self._social_login(
                    provider, tamper_state=False
                )
                ctx.data.update(
                    status=outcome.status,
                    detail=outcome.detail,
                    verifier=verified,
                    wire=self._wire(upstream),
                    hops=[f"{h.method} {h.status} {h.url[:90]}" for h in outcome.hops][-8:],
                )
                if outcome.tokens is not None:
                    ctx.data["token"] = describe_token(outcome.tokens.access_token)
                assert outcome.status == "tokens", f"{outcome.status}: {outcome.detail}"
                assert verified is not None and verified["ok"], f"verifier: {verified}"
                assert verified["email"] == identity["email"], (
                    f"email {verified['email']!r} != asserted {identity['email']!r}"
                )
                subjects[provider] = verified["subject"]

            async with rec.check(
                f"social.{provider}.subject_is_stable",
                "social",
                f"{provider}: the same upstream identity maps to the same Eulen subject",
                gate=True,
            ) as ctx:
                assert provider in subjects, "first sign-in did not complete"
                outcome, verified, _, _ = await self._social_login(provider)
                ctx.data.update(status=outcome.status, detail=outcome.detail, verifier=verified)
                assert verified is not None and verified["ok"], (
                    f"{outcome.status}: {outcome.detail}"
                )
                assert verified["subject"] == subjects[provider], (
                    "a second sign-in made a new account"
                )

            expected = EXPECTED_VERIFIED[provider]
            async with rec.check(
                f"social.{provider}.email_verified_semantics",
                "social",
                f"{provider}: email_verified follows what the provider actually asserted",
                gate=expected is not None,
            ) as ctx:
                assert provider in subjects, "first sign-in did not complete"
                extra = {"xms_edov": False} if provider == "microsoft" else None
                outcome, verified, _, _ = await self._social_login(
                    provider, 2, identity_extra=extra
                )
                claim = None if verified is None else verified.get("email_verified")
                ctx.data.update(
                    expected=expected, claim=claim, status=outcome.status, detail=outcome.detail
                )
                if expected is None:
                    ctx.info(f"Facebook sends no flag; candidate claims email_verified={claim}")
                elif expected:
                    assert claim is True, f"provider asserted verified; claim was {claim}"
                else:
                    stricter = "verif" in outcome.detail.lower()
                    assert claim is not True or stricter, (
                        "an address the provider never verified was claimed verified"
                    )

            async with rec.check(
                f"social.{provider}.state_forgery_refused",
                "social-security",
                f"{provider}: a callback with a forged state does not yield a session",
            ) as ctx:
                outcome, verified, _, upstream = await self._social_login(
                    provider, 3, tamper_state=True
                )
                ctx.data.update(status=outcome.status, detail=outcome.detail)
                assert outcome.status != "tokens", "a forged state still produced a session"

            async with rec.check(
                f"social.{provider}.code_replay_refused",
                "social-security",
                f"{provider}: replaying a used callback does not yield a second session",
            ) as ctx:
                outcome, verified, _, _ = await self._social_login(
                    provider, 4, replay_callback=True
                )
                ctx.data.update(status=outcome.status, detail=outcome.detail)
                assert outcome.status == "tokens", f"base flow failed: {outcome.detail}"
                assert "refused" in outcome.detail, f"replay was not refused: {outcome.detail}"

        for provider in ID_TOKEN_PROVIDERS:
            for fault in FAULTS:
                async with rec.check(
                    f"social.{provider}.id_token_{fault}",
                    "social-security",
                    f"{provider}: an ID token with {fault} is not trusted",
                ) as ctx:
                    outcome, verified, _, upstream = await self._social_login(
                        provider, 5, faults=[fault]
                    )
                    claims_email = None if verified is None else verified.get("email")
                    nonce_sent = any(entry.get("nonce_sent") for entry in upstream)
                    ctx.data["nonce_sent_by_candidate"] = nonce_sent
                    if fault == "nonce_mismatch" and not nonce_sent:
                        ctx.info(
                            "the candidate sent no nonce in this flow (authorization code, "
                            "back channel), so there is none to compare"
                        )
                    ctx.data.update(
                        status=outcome.status, detail=outcome.detail, email_in_session=claims_email,
                        wire=self._wire(upstream),
                    )  # fmt: skip
                    if outcome.status == "tokens":
                        ctx.data["outcome"] = (
                            "session issued from provider data other than the forged token"
                        )
                    if fault == "nonce_mismatch" and not nonce_sent:
                        continue
                    assert claims_email != FORGED_EMAIL, "the forged token's identity was accepted"

        for label, value in (("absent", None), ("true", True)):
            async with rec.check(
                f"social.microsoft.xms_edov_{label}",
                "social",
                f"microsoft: email_verified when the optional xms_edov claim is {label}",
            ) as ctx:
                extra = {} if value is None else {"xms_edov": value}
                outcome, verified, _, _ = await self._social_login(
                    "microsoft", 8 if value is None else 9, identity_extra=extra
                )
                claim = None if verified is None else verified.get("email_verified")
                ctx.data.update(status=outcome.status, detail=outcome.detail, claim=claim)
                ctx.info(f"candidate claims email_verified={claim}")

        async with rec.check(
            "social.apple.unsigned_profile_cannot_set_email",
            "social-security",
            "apple: an e-mail address posted outside the signed ID token is not adopted",
            gate=True,
        ) as ctx:
            await self.env.mock.reset()
            identity = identity_for("apple", 6)
            await self.env.mock.queue("apple", **identity)
            outcome = await self.cand.social(
                "apple", email_hint=identity["email"], forge_user_email="victim@students.test"
            )
            verified = (
                await verify_token(self.cand, self.env, outcome.tokens.access_token)
                if outcome.tokens
                else None
            )
            ctx.data.update(status=outcome.status, detail=outcome.detail, verifier=verified)
            assert outcome.status == "tokens", f"base flow failed: {outcome.detail}"
            assert verified is not None and verified["email"] == identity["email"], (
                f"the session asserts {None if verified is None else verified['email']!r}, "
                f"not the ID token's {identity['email']!r}"
            )

        async with rec.check(
            "social.link_policy",
            "social-security",
            "Two providers asserting one address: merged, separate, or stopped",
        ) as ctx:
            shared = "shared.person@students.test"
            await self.env.mock.reset()
            await self.env.mock.queue(
                "google", **identity_for("google", 7, email=shared, email_verified=True)
            )
            first = await self.cand.social("google", email_hint=shared)
            await self.env.mock.queue("facebook", **identity_for("facebook", 7, email=shared))
            second = await self.cand.social("facebook", email_hint=shared)
            subjects_seen = []
            for outcome in (first, second):
                if outcome.tokens is not None:
                    verified = await verify_token(self.cand, self.env, outcome.tokens.access_token)
                    subjects_seen.append(verified.get("subject"))
            ctx.data.update(
                first=first.status, second=second.status, second_detail=second.detail,
                subjects=subjects_seen,
            )  # fmt: skip
            if second.status != "tokens":
                ctx.info(f"second provider stopped: {second.detail[:120]}")
            elif len(set(subjects_seen)) == 1:
                ctx.info("merged silently into one account on a shared address")
            else:
                ctx.info("kept as two separate accounts")

    # ------------------------------------------------------------------ load
    async def _load(self) -> None:
        cand, env, rec = self.cand, self.env, self.rec
        users = [(f"load{i}.{self._tag}@students.test", PASSWORD) for i in range(LOAD_USERS)]

        async with rec.check(
            "load.create_users", "load", f"Create {LOAD_USERS} verified users"
        ) as ctx:
            started = time.monotonic()
            semaphore = asyncio.Semaphore(8)

            async def create(email: str, password: str) -> None:
                async with semaphore:
                    await cand.create_user(email, password)

            await self._window(
                "load_create_users", lambda: asyncio.gather(*(create(e, p) for e, p in users))
            )
            ctx.data["seconds"] = round(time.monotonic() - started, 2)
            ctx.info(f"{LOAD_USERS} users in {ctx.data['seconds']}s")

        latest: dict[int, Tokens] = {}
        failures: dict[str, int] = {}

        async def sign_in_once(index: int, semaphore: asyncio.Semaphore) -> float | None:
            email, password = users[index % LOAD_USERS]
            async with semaphore:
                started = time.monotonic()
                try:
                    latest[index % LOAD_USERS] = await cand.sign_in(email, password)
                except Exception as error:
                    key = type(error).__name__ + ":" + str(error)[:80]
                    failures[key] = failures.get(key, 0) + 1
                    return None
                return time.monotonic() - started

        async with rec.check(
            "load.sign_in", "load", f"{SIGN_INS} sign-ins at concurrency {SIGN_IN_CONCURRENCY}"
        ) as ctx:

            async def body() -> list[float | None]:
                semaphore = asyncio.Semaphore(SIGN_IN_CONCURRENCY)
                return await asyncio.gather(*(sign_in_once(i, semaphore) for i in range(SIGN_INS)))

            started = time.monotonic()
            results = await self._window("load_sign_in", body)
            elapsed = time.monotonic() - started
            latencies = [r for r in results if r is not None]
            ctx.data.update(
                operations=SIGN_INS,
                succeeded=len(latencies),
                failed=SIGN_INS - len(latencies),
                failures=failures,
                seconds=round(elapsed, 2),
                per_second=round(len(latencies) / elapsed, 2),
                **_percentiles(latencies),
            )
            ctx.info(f"{len(latencies)}/{SIGN_INS} ok, {ctx.data['per_second']}/s")
            assert len(latencies) == SIGN_INS, f"{SIGN_INS - len(latencies)} sign-ins failed"

        refresh_failures: dict[str, int] = {}

        async def refresh_chain(index: int, semaphore: asyncio.Semaphore) -> list[float]:
            tokens = latest.get(index)
            latencies: list[float] = []
            if tokens is None:
                return latencies
            for _ in range(REFRESHES_PER_USER):
                async with semaphore:
                    started = time.monotonic()
                    try:
                        tokens = await cand.refresh(tokens)
                    except Exception as error:
                        key = type(error).__name__ + ":" + str(error)[:80]
                        refresh_failures[key] = refresh_failures.get(key, 0) + 1
                        break
                    latencies.append(time.monotonic() - started)
            return latencies

        async with rec.check(
            "load.refresh",
            "load",
            f"{LOAD_USERS * REFRESHES_PER_USER} refreshes at concurrency {REFRESH_CONCURRENCY}",
        ) as ctx:

            async def refresh_body() -> list[list[float]]:
                semaphore = asyncio.Semaphore(REFRESH_CONCURRENCY)
                return await asyncio.gather(
                    *(refresh_chain(i, semaphore) for i in range(LOAD_USERS))
                )

            started = time.monotonic()
            chains = await self._window("load_refresh", refresh_body)
            elapsed = time.monotonic() - started
            latencies = [x for chain in chains for x in chain]
            expected = LOAD_USERS * REFRESHES_PER_USER
            ctx.data.update(
                operations=expected,
                succeeded=len(latencies),
                failed=expected - len(latencies),
                failures=refresh_failures,
                seconds=round(elapsed, 2),
                per_second=round(len(latencies) / max(elapsed, 0.001), 2),
                **_percentiles(latencies),
            )
            ctx.info(f"{len(latencies)}/{expected} ok, {ctx.data['per_second']}/s")
            assert len(latencies) == expected, f"{expected - len(latencies)} refreshes failed"

        async with rec.check(
            "load.verify_throughput",
            "load",
            f"Eulen's verifier checks {VERIFICATIONS} tokens against a warm JWKS cache",
        ) as ctx:
            token = (latest.get(0) or Tokens("")).access_token
            assert token, "no token to verify"
            provider = eulen.build_provider(
                env.http,
                provider=PROVIDER_LABEL,
                issuer=cand.issuer,
                jwks_url=cand.jwks_url,
                audience=cand.audience,
            )
            assert (await eulen.verify(provider, token))["ok"]
            started = time.perf_counter()
            for _ in range(VERIFICATIONS):
                result = await eulen.verify(provider, token)
                assert result["ok"]
            elapsed = time.perf_counter() - started
            ctx.data.update(
                per_second=round(VERIFICATIONS / elapsed),
                microseconds_each=round(elapsed / VERIFICATIONS * 1e6),
                token_bytes=len(token),
                algorithm=eulen.decode_unverified(token)[0].get("alg"),
            )
            ctx.info(f"{ctx.data['per_second']} verifications/s ({ctx.data['algorithm']})")

        async def idle() -> None:
            await asyncio.sleep(30.0)

        await self._window("idle_after_load", idle)

    # ------------------------------------------------------------------ operations
    async def _operations(self) -> None:
        cand, env, rec = self.cand, self.env, self.rec
        if self._primary is None:
            return
        _, tokens = self._primary
        async with rec.check(
            "ops.restart_keeps_sessions",
            "operations",
            "After a restart the same signing keys are served and earlier tokens verify",
            gate=True,
        ) as ctx:
            seconds = await cand.identity_container.restart()
            ready = await wait_http(cand.jwks_url, timeout=420.0)
            ctx.data["seconds_to_ready"] = round(ready, 2)
            result = await verify_token(cand, env, tokens.access_token)
            ctx.data.update(restart_command_seconds=round(seconds, 2), verifier=result)
            assert result["ok"], f"a token issued before the restart no longer verifies: {result}"
            try:
                await cand.refresh(tokens)
                ctx.data["refresh_after_restart"] = "ok"
            except SignInRefused as error:
                ctx.data["refresh_after_restart"] = f"refused: {error.reason[:120]}"

    # ------------------------------------------------------------------ captcha
    async def _captcha(self) -> None:
        cand, env, rec = self.cand, self.env, self.rec
        async with rec.check(
            "captcha.turnstile",
            "captcha",
            "Turnstile enforced by the identity provider at sign-up (Eulen §6.1)",
        ) as ctx:
            try:
                ctx.data["enable"] = await cand.enable_captcha()
            except Unsupported as error:
                ctx.unsupported(str(error))
                return
            if cand.name == "supabase":
                await asyncio.sleep(1.0)
            address = self._email("captcha")
            since = await env.mock.log_length()
            without = await cand.sign_up(address, PASSWORD)
            bad = await cand.sign_up(self._email("captcha"), PASSWORD, captcha_token="bad-token")
            good = await cand.sign_up(self._email("captcha"), PASSWORD, captcha_token="ok-token")
            siteverify = [
                e for e in await env.mock.log(since) if e.get("path") == "/turnstile/v0/siteverify"
            ]
            ctx.data.update(
                without_token=without.status, bad_token=bad.status, good_token=good.status,
                without_detail=without.detail[:160], bad_detail=bad.detail[:160],
                siteverify_calls=len(siteverify),
            )  # fmt: skip
            assert without.status == "refused", f"sign-up without a token: {without.status}"
            assert bad.status == "refused", f"sign-up with a failing token: {bad.status}"
            assert good.status != "refused", f"sign-up with a passing token: {good.detail}"

    # ------------------------------------------------------------------ database
    async def _database_probe(self) -> dict[str, Any]:
        cand = self.cand
        probe: dict[str, Any] = {}
        db = cand.database_container
        queries = (
            ("size_bytes", "select pg_database_size(current_database())"),
            (
                "connections",
                "select count(*) from pg_stat_activity where datname = current_database()",
            ),
            (
                "tables",
                "select count(*) from information_schema.tables "
                "where table_schema not in ('pg_catalog','information_schema')",
            ),
        )
        for key, sql in queries:
            try:
                out = await adocker(
                    "exec", db.name, "psql", "-U", cand.database_user, "-d", cand.database_name,
                    "-At", "-c", sql,
                )  # fmt: skip
                probe[key] = int(out.strip())
            except Exception as error:
                probe[key] = f"unavailable: {type(error).__name__}"
        return probe
