"""The application as a whole: what every answer carries, and what it is built without."""

from __future__ import annotations

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from eulen.console.forwarding import Forwarder
from eulen.console.main import create_app
from eulen.security.headers import SECURITY_HEADERS
from tests.eulen.console.world import (
    ACCOUNT_ID,
    PUBLIC_URL,
    SESSION_COOKIE,
    Api,
    changing,
    refused,
)


class TestHealth:
    def test_it_answers_like_the_apis_and_needs_no_session(self, console: TestClient) -> None:
        response = console.get("/health")

        assert response.status_code == httpx2.codes.OK
        assert response.json() == {"status": "alive"}


class TestEveryAnswer:
    @pytest.fixture(
        params=[
            ("GET", "/health"),
            ("GET", "/api/auth/login"),
            ("GET", "/api/auth/callback"),
            ("GET", "/api/session"),
            ("POST", "/api/auth/logout"),
            ("GET", f"/api/accounts/{ACCOUNT_ID}"),
            ("POST", f"/api/accounts/{ACCOUNT_ID}/standing/suspend"),
            ("GET", "/api/no/such/thing"),
            ("GET", "/nothing"),
            ("OPTIONS", "/api/session"),
        ],
        ids=lambda case: " ".join(case),
    )
    def answer(self, request: pytest.FixtureRequest, signed_in: TestClient) -> httpx2.Response:
        method, address = request.param
        return signed_in.request(
            method,
            address,
            json=None if method != "POST" else {"reason": "r"},
            headers={} if method != "POST" else changing(signed_in),
        )

    def test_is_never_stored(self, answer: httpx2.Response) -> None:
        assert answer.headers.get_list("cache-control") == ["no-store"]

    def test_carries_the_security_headers(self, answer: httpx2.Response) -> None:
        for name, value in SECURITY_HEADERS.items():
            assert answer.headers[name] == value
        assert answer.headers["strict-transport-security"].startswith("max-age=")

    def test_carries_a_correlation_id(self, answer: httpx2.Response) -> None:
        assert answer.headers["x-correlation-id"]

    def test_can_be_read_by_no_other_origin(self, answer: httpx2.Response) -> None:
        for name in answer.headers:
            assert not name.lower().startswith("access-control-")


class TestNoCors:
    def test_a_preflight_is_refused(self, console: TestClient) -> None:
        response = console.options(
            "/api/session",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "GET",
            },
        )

        assert response.status_code == httpx2.codes.NOT_FOUND
        assert "access-control-allow-origin" not in response.headers

    def test_another_origins_read_gets_no_permission_to_see_the_answer(
        self, signed_in: TestClient
    ) -> None:
        response = signed_in.get("/api/session", headers={"Origin": "https://evil.example"})

        assert "access-control-allow-origin" not in response.headers
        assert "access-control-allow-credentials" not in response.headers


class TestAFailureNothingHandled:
    def test_it_is_a_bare_500_that_says_nothing_and_still_carries_the_headers(
        self, signed_in: TestClient, api: Api, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def broken(*_arguments: object) -> None:
            raise RuntimeError("a defect, quoting a-secret-value")

        monkeypatch.setattr(Forwarder, "forward", broken)
        # The same application, through a client that returns the `500` instead of raising it.
        client = TestClient(signed_in.app, base_url=PUBLIC_URL, raise_server_exceptions=False)

        response = client.get(
            f"/api/accounts/{ACCOUNT_ID}",
            headers={"Cookie": f"{SESSION_COOKIE}={signed_in.cookies[SESSION_COOKIE]}"},
        )

        assert response.status_code == httpx2.codes.INTERNAL_SERVER_ERROR
        assert response.text == "Internal Server Error"
        assert response.headers.get_list("cache-control") == ["no-store"]
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-correlation-id"]
        assert api.sent == []


class TestStarting:
    def test_the_factory_refuses_to_build_without_its_settings(self) -> None:
        with pytest.raises(ValidationError):
            create_app()

    def test_there_is_no_schema_and_no_documentation_page(self, console: TestClient) -> None:
        for address in ("/docs", "/redoc", "/openapi.json"):
            refused(console.get(address), 404, "unknown_operation")

    def test_a_trailing_slash_is_not_redirected(self, console: TestClient) -> None:
        """Starlette would build that redirect from the request's `Host`."""
        response = console.get("/health/", headers={"Host": "evil.example"})

        refused(response, 404, "unknown_operation")
        assert "location" not in response.headers
