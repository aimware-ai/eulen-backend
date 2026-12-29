"""Signing in with Google: what opens a session, and everything that must not."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastapi.testclient import TestClient

from eulen.console import google as google_module
from eulen.console.google import code_challenge
from tests.eulen.console.conftest import Launch
from tests.eulen.console.world import (
    CLIENT_ID,
    CLIENT_SECRET,
    PUBLIC_URL,
    SESSION_COOKIE,
    SESSION_SECRET,
    SIGN_IN_COOKIE,
    STAFF,
    Api,
    Google,
    console_settings,
    published,
    sign_in,
    signing_key,
    start_sign_in,
)


def cookies_set(response: httpx2.Response) -> dict[str, Any]:
    """The `Set-Cookie` headers of a response, by cookie name."""
    jar: SimpleCookie = SimpleCookie()
    for header in response.headers.get_list("set-cookie"):
        jar.load(header)
    return dict(jar)


def later(seconds: float) -> SimpleNamespace:
    """The clock `google.py` reads, `seconds` ahead. Its own name for it only: moving the
    interpreter's clock would move the event loop's with it."""
    return SimpleNamespace(monotonic=lambda: time.monotonic() + seconds)


def assert_failed(response: httpx2.Response, code: str = "failed") -> None:
    """The browser is sent home with only the code, and no session was opened."""
    assert response.status_code == httpx2.codes.SEE_OTHER
    assert response.headers["location"] == f"{PUBLIC_URL}/?sign_in={code}"
    assert SESSION_COOKIE not in cookies_set(response)


class TestStartingASignIn:
    def test_the_browser_is_sent_to_google_with_the_whole_request(
        self, console: TestClient
    ) -> None:
        location, _state = start_sign_in(console)

        address = urlsplit(location)
        query = {name: values[0] for name, values in parse_qs(address.query).items()}
        assert f"{address.scheme}://{address.netloc}{address.path}" == (
            "https://accounts.google.com/o/oauth2/v2/auth"
        )
        assert query["client_id"] == CLIENT_ID
        assert query["redirect_uri"] == f"{PUBLIC_URL}/api/auth/callback"
        assert query["response_type"] == "code"
        assert query["scope"] == "openid email"
        assert query["prompt"] == "select_account"
        assert query["code_challenge_method"] == "S256"
        assert set(query) == {
            "client_id",
            "redirect_uri",
            "response_type",
            "scope",
            "prompt",
            "code_challenge_method",
            "code_challenge",
            "state",
            "nonce",
        }
        assert CLIENT_SECRET not in location

    def test_the_sign_in_is_remembered_in_a_ten_minute_host_cookie(
        self, console: TestClient
    ) -> None:
        response = console.get("/api/auth/login")

        cookie = cookies_set(response)[SIGN_IN_COOKIE]
        assert cookie["max-age"] == "600"
        assert cookie["path"] == "/"
        assert cookie["domain"] == ""
        assert cookie["httponly"] is True
        assert cookie["secure"] is True
        assert cookie["samesite"] == "lax"

    def test_every_sign_in_has_its_own_state_nonce_and_challenge(self, console: TestClient) -> None:
        first = parse_qs(urlsplit(start_sign_in(console)[0]).query)
        second = parse_qs(urlsplit(start_sign_in(console)[0]).query)

        for name in ("state", "nonce", "code_challenge"):
            assert first[name] != second[name]

    def test_the_redirect_address_is_never_the_requests_own_host(self, console: TestClient) -> None:
        response = console.get(
            "/api/auth/login",
            headers={"Host": "evil.example", "X-Forwarded-Host": "evil.example"},
        )

        assert "evil.example" not in response.headers["location"]
        assert parse_qs(urlsplit(response.headers["location"]).query)["redirect_uri"] == [
            f"{PUBLIC_URL}/api/auth/callback"
        ]


class TestCompletingASignIn:
    def test_a_staff_member_is_signed_in(self, console: TestClient, google: Google) -> None:
        response = sign_in(console, google)

        assert response.status_code == httpx2.codes.SEE_OTHER
        assert response.headers["location"] == f"{PUBLIC_URL}/"
        cookies = cookies_set(response)
        session = cookies[SESSION_COOKIE]
        assert session["max-age"] == str(12 * 60 * 60)
        assert session["path"] == "/"
        assert session["domain"] == ""
        assert session["httponly"] is True
        assert session["secure"] is True
        assert session["samesite"] == "lax"
        # The sign-in's state is good once: its cookie is cleared with the attributes it had.
        cleared = cookies[SIGN_IN_COOKIE]
        assert cleared.value == ""
        assert cleared["max-age"] == "0"
        assert cleared["secure"] is True
        assert cleared["path"] == "/"

        me = console.get("/api/session")
        assert me.status_code == httpx2.codes.OK
        body = me.json()
        assert set(body) == {"email", "csrf_token", "expires_at"}
        assert body["email"] == STAFF
        assert len(body["csrf_token"]) >= 32
        ends = datetime.fromisoformat(body["expires_at"])
        assert ends.tzinfo is not None
        assert abs(ends - (datetime.now(UTC) + timedelta(hours=12))) < timedelta(minutes=1)

    def test_the_code_is_exchanged_with_the_secret_and_the_pkce_verifier(
        self, console: TestClient, google: Google
    ) -> None:
        location, state = start_sign_in(console)
        challenge = parse_qs(urlsplit(location).query)["code_challenge"][0]

        console.get(
            "/api/auth/callback", params={"code": google.authorize(location), "state": state}
        )

        (exchange,) = google.exchanges
        assert exchange["grant_type"] == "authorization_code"
        assert exchange["code"] == "code-1"
        assert exchange["client_id"] == CLIENT_ID
        assert exchange["client_secret"] == CLIENT_SECRET
        assert exchange["redirect_uri"] == f"{PUBLIC_URL}/api/auth/callback"
        assert code_challenge(exchange["code_verifier"]) == challenge
        assert 43 <= len(exchange["code_verifier"]) <= 128

    def test_an_address_is_matched_without_case_or_surrounding_space(
        self, launch: Launch, google: Google
    ) -> None:
        google.email = "Staff@Example.COM"

        with launch(console_settings(staff=("  STAFF@example.com ",))) as console:
            response = sign_in(console, google)

            assert response.headers["location"] == f"{PUBLIC_URL}/"
            assert console.get("/api/session").json()["email"] == STAFF

    def test_a_verified_account_that_is_not_staff_is_told_so_and_gets_no_session(
        self, console: TestClient, google: Google, caplog: pytest.LogCaptureFixture
    ) -> None:
        google.email = "visitor@example.com"

        with caplog.at_level(logging.WARNING, logger="eulen.console"):
            response = sign_in(console, google)

        assert_failed(response, "not_allowed")
        assert console.get("/api/session").status_code == httpx2.codes.UNAUTHORIZED
        (record,) = [r for r in caplog.records if r.name == "eulen.console.main"]
        assert record.__dict__["account"] == "visitor@example.com"

    def test_a_state_that_is_not_the_one_the_sign_in_started_with_fails(
        self, console: TestClient, google: Google
    ) -> None:
        location, _state = start_sign_in(console)

        response = console.get(
            "/api/auth/callback",
            params={"code": google.authorize(location), "state": "another-state"},
        )

        assert_failed(response)
        assert google.exchanges == [], "the code must not be exchanged for a forged callback"

    def test_a_callback_with_no_sign_in_started_fails(
        self, console: TestClient, google: Google
    ) -> None:
        response = console.get("/api/auth/callback", params={"code": "code-1", "state": "s"})

        assert_failed(response)
        assert google.exchanges == []

    def test_another_browsers_sign_in_cannot_be_completed_here(
        self, launch: Launch, google: Google
    ) -> None:
        """Login CSRF: an attacker's own code and state, delivered to a staff member's browser."""
        with launch(console_settings()) as attacker, launch(console_settings()) as victim:
            location, state = start_sign_in(attacker)
            start_sign_in(victim)

            response = victim.get(
                "/api/auth/callback", params={"code": google.authorize(location), "state": state}
            )

            assert_failed(response)
            assert google.exchanges == []

    def test_a_cancelled_sign_in_fails_without_quoting_google(
        self, console: TestClient, google: Google
    ) -> None:
        _location, state = start_sign_in(console)

        response = console.get(
            "/api/auth/callback", params={"error": "access_denied", "state": state}
        )

        assert_failed(response)
        assert google.exchanges == []

    @pytest.mark.parametrize(
        "claims",
        [
            pytest.param({"nonce": "another-sign-ins-nonce"}, id="wrong nonce"),
            pytest.param({"nonce": None}, id="no nonce"),
            pytest.param({"aud": "another-client.apps.example.com"}, id="wrong audience"),
            pytest.param(
                {"aud": [CLIENT_ID, "another"], "azp": "another"}, id="issued to another client"
            ),
            pytest.param({"iss": "https://accounts.example.com"}, id="wrong issuer"),
            pytest.param({"iss": None}, id="no issuer"),
            pytest.param({"exp": int(time.time()) - 60}, id="expired"),
            pytest.param({"exp": None}, id="no expiry"),
            pytest.param({"iat": lambda: int(time.time()) + 60}, id="issued a minute from now"),
            pytest.param({"iat": None}, id="no time of issue"),
            pytest.param({"sub": None}, id="no subject"),
            pytest.param({"email_verified": False}, id="address not verified"),
            pytest.param({"email_verified": None}, id="verification not stated"),
            pytest.param({"email_verified": "true"}, id="verification stated as text"),
            pytest.param({"email": None}, id="no address"),
        ],
    )
    def test_an_id_token_that_does_not_hold_fails(
        self, console: TestClient, google: Google, claims: dict[str, Any]
    ) -> None:
        # A claim given as a function is read now. The parameters are built when the module is
        # collected, which in a long run is minutes before this test: "a minute from now",
        # measured from then, is in the past by the time the token is checked.
        google.claims = {
            name: value() if callable(value) else value for name, value in claims.items()
        }

        response = sign_in(console, google)

        assert_failed(response)
        assert console.get("/api/session").status_code == httpx2.codes.UNAUTHORIZED

    def test_a_token_issued_seconds_ahead_of_this_clock_holds(
        self, console: TestClient, google: Google
    ) -> None:
        """Google's clock and this one are never the same, and the token is seconds old."""
        google.claims = {"iat": int(time.time()) + 5}

        assert sign_in(console, google).headers["location"] == f"{PUBLIC_URL}/"

    def test_googles_bare_issuer_is_accepted(self, console: TestClient, google: Google) -> None:
        google.claims = {"iss": "accounts.google.com"}

        assert sign_in(console, google).headers["location"] == f"{PUBLIC_URL}/"

    def test_a_token_signed_with_another_key_fails(
        self, console: TestClient, google: Google
    ) -> None:
        google.signing_secret = signing_key()

        assert_failed(sign_in(console, google))

    def test_a_token_signed_with_a_shared_secret_fails(
        self, console: TestClient, google: Google
    ) -> None:
        """The algorithm is the console's choice, never the token's."""
        google.algorithm = "HS256"
        google.signing_secret = CLIENT_SECRET

        assert_failed(sign_in(console, google))

    def test_a_refused_code_fails(self, console: TestClient, google: Google) -> None:
        google.token_status = 400

        assert_failed(sign_in(console, google))

    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param(b"<html>Service unavailable</html>", id="not JSON"),
            pytest.param(b"[]", id="not an object"),
            pytest.param(b'{"access_token": "google-access-token"}', id="no ID token"),
            pytest.param(b'{"id_token": 7}', id="an ID token that is not text"),
            pytest.param(b'{"id_token": "not-a-token"}', id="an ID token that is not a token"),
        ],
    )
    def test_an_exchange_that_returns_no_id_token_fails(
        self, console: TestClient, google: Google, answer: bytes
    ) -> None:
        google.token_answer = answer

        assert_failed(sign_in(console, google))

    def test_a_code_is_good_once(self, console: TestClient, google: Google) -> None:
        location, state = start_sign_in(console)
        code = google.authorize(location)
        console.get("/api/auth/callback", params={"code": code, "state": state})

        # The browser's back button: the sign-in's cookie is gone, so the code is not sent again.
        assert_failed(console.get("/api/auth/callback", params={"code": code, "state": state}))
        assert len(google.exchanges) == 1

    def test_google_being_unreachable_fails(self, console: TestClient, google: Google) -> None:
        location, state = start_sign_in(console)
        code = google.authorize(location)
        google.unreachable = True

        assert_failed(console.get("/api/auth/callback", params={"code": code, "state": state}))

    def test_a_failed_sign_in_leaves_the_session_already_open_alone(
        self, console: TestClient, google: Google
    ) -> None:
        sign_in(console, google)

        response = console.get("/api/auth/callback", params={"code": "forged", "state": "forged"})

        assert_failed(response)
        assert console.get("/api/session").status_code == httpx2.codes.OK

    def test_the_redirect_home_is_never_the_requests_own_host(
        self, console: TestClient, google: Google
    ) -> None:
        location, state = start_sign_in(console)

        response = console.get(
            "/api/auth/callback",
            params={"code": google.authorize(location), "state": state},
            headers={"Host": "evil.example", "X-Forwarded-Host": "evil.example"},
        )

        assert response.headers["location"] == f"{PUBLIC_URL}/"

    def test_a_failure_logs_a_reason_and_nothing_google_or_the_browser_sent(
        self,
        launch: Launch,
        google: Google,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        google.token_status = 400

        with launch(console_settings()) as console, caplog.at_level(logging.DEBUG):
            location, state = start_sign_in(console)
            code = google.authorize(location)
            console.get("/api/auth/callback", params={"code": code, "state": state})

        (record,) = [
            r
            for r in caplog.records
            if r.name.startswith("eulen.console") and r.levelno > logging.INFO
        ]
        assert record.__dict__["reason"] == "code_refused"
        # Everything the process wrote, the HTTP client's own line for each request included.
        written = capsys.readouterr().out
        assert "A sign-in failed" in written
        verifier = google.exchanges[0]["code_verifier"]
        for private in (CLIENT_SECRET, SESSION_SECRET, verifier, state, code, "invalid_grant"):
            assert private not in written


class TestGooglesKeys:
    def test_the_keys_are_fetched_once_and_reused(
        self, console: TestClient, google: Google
    ) -> None:
        sign_in(console, google)
        sign_in(console, google)

        assert google.key_fetches == 1

    def test_a_key_published_since_the_last_fetch_is_fetched_for(
        self, console: TestClient, google: Google, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sign_in(console, google)
        rotated = signing_key()
        google.key, google.kid = rotated, "rotated-key"
        google.published_keys = [published(rotated, "rotated-key")]
        # The floor between two such fetches has passed.
        monkeypatch.setattr(google_module, "time", later(31.0))

        response = sign_in(console, google)

        assert response.headers["location"] == f"{PUBLIC_URL}/"
        assert google.key_fetches == 2

    def test_tokens_naming_unknown_keys_cannot_make_the_console_hammer_google(
        self, console: TestClient, google: Google
    ) -> None:
        sign_in(console, google)
        google.kid = "a-key-google-never-published"

        for _attempt in range(3):
            assert_failed(sign_in(console, google))

        assert google.key_fetches == 1, "inside the floor, the cached set answers"

    def test_a_token_naming_a_key_google_does_not_publish_fails(
        self, console: TestClient, google: Google
    ) -> None:
        google.kid = "a-key-google-never-published"

        assert_failed(sign_in(console, google))
        assert google.key_fetches == 1

    def test_no_keys_at_all_fails(self, console: TestClient, google: Google) -> None:
        google.keys_unavailable = True

        assert_failed(sign_in(console, google))

    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param(b"<html>Service unavailable</html>", id="not JSON"),
            pytest.param(b"[]", id="not an object"),
            pytest.param(b"{}", id="no keys"),
            pytest.param(b'{"keys": []}', id="an empty set"),
            pytest.param(b'{"keys": "none"}', id="keys that are not a list"),
            pytest.param(b'{"keys": [{"kty": "unknown"}]}', id="no usable key"),
        ],
    )
    def test_an_answer_that_is_not_a_key_set_fails(
        self, console: TestClient, google: Google, answer: bytes
    ) -> None:
        google.keys_answer = answer

        assert_failed(sign_in(console, google))

    def test_a_failed_refresh_falls_back_to_the_keys_already_held(
        self, console: TestClient, google: Google, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sign_in(console, google)
        google.keys_unavailable = True
        monkeypatch.setattr(google_module, "time", later(3601.0))

        assert sign_in(console, google).headers["location"] == f"{PUBLIC_URL}/"
        assert google.key_fetches == 2


class TestOnADevelopersMachine:
    """Plain `http` on `localhost`: the same cookies, without what a browser would refuse."""

    def test_the_cookies_drop_the_prefix_and_secure_and_sign_in_still_works(
        self, launch: Launch, google: Google, api: Api
    ) -> None:
        local = "http://localhost:5173"
        with launch(console_settings(public_url=local)) as console:
            started = console.get("/api/auth/login")
            sign_in_cookie = cookies_set(started)["eulen_console_sign_in"]
            assert sign_in_cookie["secure"] == ""
            assert sign_in_cookie["httponly"] is True
            assert sign_in_cookie["samesite"] == "lax"

            location = started.headers["location"]
            query = parse_qs(urlsplit(location).query)
            assert query["redirect_uri"] == [f"{local}/api/auth/callback"]
            response = console.get(
                "/api/auth/callback",
                params={"code": google.authorize(location), "state": query["state"][0]},
            )

            assert response.headers["location"] == f"{local}/"
            session = cookies_set(response)["eulen_console_session"]
            assert session["secure"] == ""
            assert session["httponly"] is True
            assert console.get("/api/session").json()["email"] == STAFF

    def test_a_cookie_under_the_other_name_is_not_read(
        self, launch: Launch, google: Google
    ) -> None:
        """Only the names this deployment sets are read: over `https`, an unprefixed cookie,
        which another site under the same parent domain could have planted, is nothing."""
        with launch(console_settings()) as console:
            sign_in(console, google)
            token = console.cookies[SESSION_COOKIE]
            console.cookies.clear()

            response = console.get(
                "/api/session", headers={"Cookie": f"eulen_console_session={token}"}
            )

            assert response.status_code == httpx2.codes.UNAUTHORIZED
