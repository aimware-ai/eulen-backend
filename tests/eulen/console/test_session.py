"""The session cookie, the allowlist on every request, and the proof a changing request owes."""

from __future__ import annotations

import base64
import time
from collections.abc import Iterator
from typing import Any

import httpx2
import jwt
import pytest
from fastapi.testclient import TestClient

from eulen.console.forwarding import OPERATIONS, Operation
from eulen.console.session import SAFE_METHODS, SESSION_AUDIENCE, SIGN_IN_AUDIENCE
from tests.eulen.console.conftest import Launch
from tests.eulen.console.world import (
    ACCOUNT_ID,
    PUBLIC_URL,
    SESSION_COOKIE,
    SESSION_SECRET,
    SIGN_IN_COOKIE,
    STAFF,
    Api,
    Google,
    address_of,
    changing,
    console_settings,
    refused,
    sign_in,
)

CHANGING = tuple(operation for operation in OPERATIONS if operation.method not in SAFE_METHODS)


def session_token(secret: str = SESSION_SECRET, **claims: Any) -> str:
    """A session cookie as the console would sign it, with `claims` changed or, with `None`,
    removed."""
    now = int(time.time())
    payload = {
        "email": STAFF,
        "csrf": "a-csrf-token",
        "aud": SESSION_AUDIENCE,
        "iat": now,
        "exp": now + 3600,
    } | claims
    payload = {name: value for name, value in payload.items() if value is not None}
    return jwt.encode(payload, secret, algorithm="HS256")


def unsigned(token: str) -> str:
    """`token`'s claims in a token that says it carries no signature at all."""
    header = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b"=").decode()
    return f"{header}.{token.split('.')[1]}."


class TestTheSessionCookie:
    def test_nobody_is_signed_in_without_one(self, console: TestClient) -> None:
        refused(console.get("/api/session"), 401, "not_signed_in")

    def test_a_token_the_console_signed_is_a_session(self, console: TestClient) -> None:
        """The forged tokens below differ from this one in exactly the way each names."""
        response = console.get(
            "/api/session", headers={"Cookie": f"{SESSION_COOKIE}={session_token()}"}
        )

        assert response.status_code == httpx2.codes.OK
        assert response.json()["email"] == STAFF

    def test_one_signed_by_a_replica_whose_clock_is_ahead_is_a_session(
        self, console: TestClient
    ) -> None:
        token = session_token(iat=int(time.time()) + 30)

        response = console.get("/api/session", headers={"Cookie": f"{SESSION_COOKIE}={token}"})

        assert response.status_code == httpx2.codes.OK

    @pytest.mark.parametrize(
        "token",
        [
            pytest.param(session_token(exp=int(time.time()) - 1), id="expired"),
            pytest.param(session_token(iat=None), id="no time of issue"),
            pytest.param(session_token(exp=None), id="no expiry"),
            pytest.param(session_token(aud=SIGN_IN_AUDIENCE), id="signed for a sign-in"),
            pytest.param(session_token(aud=None), id="no purpose"),
            pytest.param(session_token(email=None), id="no address"),
            pytest.param(session_token(csrf=None), id="no CSRF token"),
            pytest.param(
                session_token("another-secret-of-at-least-thirty-two-bytes"),
                id="signed with another secret",
            ),
            pytest.param(unsigned(session_token()), id="unsigned"),
            pytest.param("not-a-token", id="not a token"),
            pytest.param("", id="empty"),
        ],
    )
    def test_a_cookie_that_does_not_verify_is_no_session(
        self, console: TestClient, api: Api, token: str
    ) -> None:
        cookie = {"Cookie": f"{SESSION_COOKIE}={token}"}

        refused(console.get("/api/session", headers=cookie), 401, "not_signed_in")
        refused(console.get(f"/api/accounts/{ACCOUNT_ID}", headers=cookie), 401, "not_signed_in")
        assert api.sent == []

    @pytest.mark.parametrize("part", [0, 1, 2], ids=["header", "claims", "signature"])
    def test_a_tampered_cookie_is_no_session(
        self, signed_in: TestClient, api: Api, part: int
    ) -> None:
        parts = signed_in.cookies[SESSION_COOKIE].split(".")
        parts[part] = parts[part][:-2] + ("AA" if parts[part][-2:] != "AA" else "BB")
        signed_in.cookies.clear()
        cookie = {"Cookie": f"{SESSION_COOKIE}={'.'.join(parts)}"}

        refused(signed_in.get("/api/session", headers=cookie), 401, "not_signed_in")
        refused(signed_in.get(f"/api/accounts/{ACCOUNT_ID}", headers=cookie), 401, "not_signed_in")
        assert api.sent == []

    def test_the_sign_in_cookie_is_not_a_session(self, console: TestClient) -> None:
        console.get("/api/auth/login")
        token = console.cookies[SIGN_IN_COOKIE]

        response = console.get("/api/session", headers={"Cookie": f"{SESSION_COOKIE}={token}"})

        refused(response, 401, "not_signed_in")

    def test_a_session_ends_twelve_hours_after_sign_in_however_much_it_is_used(
        self, signed_in: TestClient
    ) -> None:
        first = signed_in.get("/api/session")
        again = signed_in.get("/api/session")

        assert again.json()["expires_at"] == first.json()["expires_at"]
        assert "set-cookie" not in again.headers, "a session is never renewed"
        claims = jwt.decode(
            signed_in.cookies[SESSION_COOKIE],
            SESSION_SECRET,
            algorithms=["HS256"],
            audience=SESSION_AUDIENCE,
        )
        assert claims["exp"] - claims["iat"] == 12 * 60 * 60

    def test_every_session_has_its_own_csrf_token(self, launch: Launch, google: Google) -> None:
        with launch(console_settings()) as one, launch(console_settings()) as other:
            sign_in(one, google)
            sign_in(other, google)

            assert (
                one.get("/api/session").json()["csrf_token"]
                != other.get("/api/session").json()["csrf_token"]
            )


class TestTheAllowlistOnEveryRequest:
    @pytest.fixture
    def removed(self, launch: Launch, google: Google) -> Iterator[TestClient]:
        """A browser holding a good session, facing a console redeployed without its address."""
        with launch(console_settings()) as before:
            sign_in(before, google)
            token = before.cookies[SESSION_COOKIE]
        with launch(console_settings(staff=("another@example.com",))) as after:
            after.cookies.set(SESSION_COOKIE, token, domain="admin.example.com")
            yield after

    def test_a_removed_address_is_refused_on_its_next_request(
        self, removed: TestClient, api: Api
    ) -> None:
        refused(removed.get("/api/session"), 403, "not_allowed")
        refused(removed.get(f"/api/accounts/{ACCOUNT_ID}"), 403, "not_allowed")
        refused(
            removed.post(
                f"/api/accounts/{ACCOUNT_ID}/standing/suspend",
                json={"reason": "r"},
                headers={"Origin": PUBLIC_URL, "X-CSRF-Token": "whatever"},
            ),
            403,
            "not_allowed",
        )
        assert api.sent == []

    def test_changing_the_session_secret_signs_everyone_out(
        self, launch: Launch, google: Google
    ) -> None:
        with launch(console_settings()) as before:
            sign_in(before, google)
            token = before.cookies[SESSION_COOKIE]
        rotated = console_settings(
            session_secret="a-new-session-secret-of-thirty-two-bytes-or-more"
        )
        with launch(rotated) as after:
            after.cookies.set(SESSION_COOKIE, token, domain="admin.example.com")

            refused(after.get("/api/session"), 401, "not_signed_in")


class TestNotSignedIn:
    @pytest.mark.parametrize("operation", OPERATIONS, ids=lambda operation: operation.name)
    def test_no_operation_reaches_the_api(
        self, console: TestClient, api: Api, operation: Operation
    ) -> None:
        response = console.request(
            operation.method,
            address_of(operation),
            json=None if operation.method in SAFE_METHODS else {"reason": "r"},
            headers={"Origin": PUBLIC_URL, "X-CSRF-Token": "a-guess"},
        )

        refused(response, 401, "not_signed_in")
        assert api.sent == []

    def test_what_exists_is_not_told_to_somebody_who_is_not_signed_in(
        self, console: TestClient
    ) -> None:
        """An operation and a path that is nothing get the same answer."""
        refused(console.get("/api/no/such/thing"), 401, "not_signed_in")
        refused(console.get("/api/exports/accounts"), 401, "not_signed_in")

    def test_signing_out_needs_a_session(self, console: TestClient) -> None:
        refused(
            console.post("/api/auth/logout", headers={"Origin": PUBLIC_URL}), 401, "not_signed_in"
        )


class TestAChangingRequest:
    @pytest.mark.parametrize("operation", CHANGING, ids=lambda operation: operation.name)
    @pytest.mark.parametrize(
        "proof",
        [
            pytest.param({"Origin": PUBLIC_URL}, id="no token"),
            pytest.param({"Origin": PUBLIC_URL, "X-CSRF-Token": ""}, id="empty token"),
            pytest.param({"Origin": PUBLIC_URL, "X-CSRF-Token": "a-guess"}, id="wrong token"),
            pytest.param(
                {"Origin": PUBLIC_URL, "X-CSRF-Token": "رمز"}, id="token that is not ASCII"
            ),
            pytest.param({"X-CSRF-Token": "<the session's>"}, id="no origin"),
            pytest.param(
                {"Origin": "https://evil.example", "X-CSRF-Token": "<the session's>"},
                id="another origin",
            ),
            pytest.param(
                {
                    "Origin": "https://admin.example.com.evil.example",
                    "X-CSRF-Token": "<the session's>",
                },
                id="an origin that begins like ours",
            ),
            pytest.param(
                {"Origin": "http://admin.example.com", "X-CSRF-Token": "<the session's>"},
                id="our host over http",
            ),
            pytest.param({"Origin": "null", "X-CSRF-Token": "<the session's>"}, id="opaque origin"),
        ],
    )
    def test_without_both_proofs_it_is_refused_before_the_api(
        self, signed_in: TestClient, api: Api, operation: Operation, proof: dict[str, str]
    ) -> None:
        token = signed_in.get("/api/session").json()["csrf_token"]
        # As bytes: a header is whatever was sent, and the client refuses to send text that is
        # not ASCII.
        headers = [(b"Content-Type", b"application/json")] + [
            (name.encode(), (token if value == "<the session's>" else value).encode("utf-8"))
            for name, value in proof.items()
        ]

        response = signed_in.request(
            operation.method, address_of(operation), content=b'{"reason":"r"}', headers=headers
        )

        refused(response, 403, "csrf_failed")
        assert api.sent == []

    @pytest.mark.parametrize("operation", CHANGING, ids=lambda operation: operation.name)
    def test_with_both_it_reaches_the_api(
        self, signed_in: TestClient, api: Api, operation: Operation
    ) -> None:
        response = signed_in.request(
            operation.method,
            address_of(operation),
            json={"reason": "r"},
            headers=changing(signed_in),
        )

        assert response.status_code == httpx2.codes.OK
        assert len(api.accepted) == 1

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_a_method_no_operation_uses_owes_the_proofs_all_the_same(
        self, signed_in: TestClient, api: Api, method: str
    ) -> None:
        refused(signed_in.request(method, "/api/no/such/thing"), 403, "csrf_failed")
        assert api.sent == []

    def test_a_read_owes_neither(self, signed_in: TestClient, api: Api) -> None:
        assert signed_in.get(f"/api/accounts/{ACCOUNT_ID}").status_code == httpx2.codes.OK
        assert len(api.accepted) == 1


class TestSigningOut:
    def test_it_clears_the_session(self, signed_in: TestClient) -> None:
        response = signed_in.post("/api/auth/logout", headers=changing(signed_in))

        assert response.status_code == httpx2.codes.NO_CONTENT
        assert response.content == b""
        cleared = response.headers["set-cookie"]
        assert cleared.startswith(f'{SESSION_COOKIE}="";')
        assert "Max-Age=0" in cleared
        assert "Secure" in cleared
        assert "Path=/" in cleared
        refused(signed_in.get("/api/session"), 401, "not_signed_in")

    def test_another_site_cannot_sign_a_staff_member_out(self, signed_in: TestClient) -> None:
        refused(
            signed_in.post("/api/auth/logout", headers={"Origin": "https://evil.example"}),
            403,
            "csrf_failed",
        )
        refused(signed_in.post("/api/auth/logout"), 403, "csrf_failed")
        assert signed_in.get("/api/session").status_code == httpx2.codes.OK

    def test_a_link_cannot_sign_a_staff_member_out(self, signed_in: TestClient) -> None:
        refused(signed_in.get("/api/auth/logout"), 404, "unknown_operation")
        assert signed_in.get("/api/session").status_code == httpx2.codes.OK
