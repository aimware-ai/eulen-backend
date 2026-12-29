"""What the console sends to the Eulen API, what it refuses to, and what it answers with."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient

from eulen.console.forwarding import OPERATIONS, Operation
from eulen.console.session import SAFE_METHODS
from eulen.security.body_limit import INTERNAL_BODY_BYTES
from eulen.security.signed_requests import OPERATOR_SIGNATURE_HEADER, verify_operator
from tests.eulen.console.conftest import Launch
from tests.eulen.console.world import (
    ACCOUNT_ID,
    API_SECRET,
    CLIENT_SECRET,
    SESSION_COOKIE,
    SESSION_SECRET,
    STAFF,
    Api,
    Google,
    Sent,
    address_of,
    changing,
    console_settings,
    refused,
    sign_in,
)


def signature_holds(sent: Sent) -> bool:
    """Whether the signature a request left with covers exactly what was sent."""
    return verify_operator(
        API_SECRET,
        sent.headers.get(OPERATOR_SIGNATURE_HEADER),
        method=sent.method,
        target=sent.target,
        body=sent.body,
    )


def forwarding_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """What the forwarder itself logged, apart from the HTTP client's and the stand-in API's."""
    return [record for record in caplog.records if record.name == "eulen.console.forwarding"]


class TestTheTable:
    def test_it_is_the_operations_the_founders_listed(self) -> None:
        assert [
            (operation.method, operation.path, operation.query) for operation in OPERATIONS
        ] == [
            ("GET", "/accounts", ("email",)),
            ("GET", "/accounts/{id}", ()),
            ("GET", "/accounts/{id}/standing", ()),
            ("POST", "/accounts/{id}/standing/suspend", ()),
            ("POST", "/accounts/{id}/standing/close", ()),
            ("POST", "/accounts/{id}/standing/reopen", ()),
            ("GET", "/accounts/{id}/picture", ()),
            ("POST", "/accounts/{id}/picture/remove", ()),
            ("POST", "/accounts/{id}/picture/suspend", ()),
            ("POST", "/accounts/{id}/picture/restore", ()),
            ("POST", "/accounts/{id}/plan/grant", ()),
            ("POST", "/accounts/{id}/plan/grant/revoke", ()),
            ("POST", "/accounts/{id}/plan/renewal/stop", ()),
            ("GET", "/institutions", ()),
            ("POST", "/institutions", ()),
            ("GET", "/institutions/quote", ("seats", "tier")),
            ("GET", "/institutions/{id}", ()),
            ("POST", "/institutions/{id}/lapse", ()),
            ("POST", "/institutions/{id}/renew", ()),
            ("PUT", "/institutions/{id}/admin", ()),
            ("PUT", "/institutions/{id}/seats", ()),
            ("POST", "/institutions/{id}/keys", ()),
            ("GET", "/announcements", ()),
            ("POST", "/announcements", ()),
            ("POST", "/announcements/{id}/withdraw", ()),
        ]

    def test_the_export_and_the_events_feed_are_not_in_it(self) -> None:
        """Both are on the API's signed surface, and neither is the console's to call."""
        for operation in OPERATIONS:
            assert "export" not in operation.path
            assert "event" not in operation.path

    @pytest.mark.parametrize("operation", OPERATIONS, ids=lambda operation: operation.name)
    def test_every_operation_is_sent_signed_to_the_operator_surface(
        self, signed_in: TestClient, api: Api, operation: Operation
    ) -> None:
        reading = operation.method in SAFE_METHODS

        response = signed_in.request(
            operation.method,
            address_of(operation),
            json=None if reading else {"reason": "A reason"},
            headers={} if reading else changing(signed_in),
        )

        assert response.status_code == httpx2.codes.OK
        (sent,) = api.accepted
        assert sent.method == operation.method
        assert sent.target == "/internal/v1/admin" + operation.path.replace("{id}", ACCOUNT_ID)
        assert signature_holds(sent)
        if reading:
            assert sent.body == b""
        else:
            assert json.loads(sent.body) == {"reason": "A reason", "operator": STAFF}
            assert sent.headers["content-type"] == "application/json"


class TestWhatIsSigned:
    def test_a_read_with_a_query_is_signed_over_the_address_exactly_as_sent(
        self, signed_in: TestClient, api: Api
    ) -> None:
        response = signed_in.get("/api/accounts", params={"email": "a student+x@example.com"})

        assert response.status_code == httpx2.codes.OK
        (sent,) = api.accepted
        assert sent.target == "/internal/v1/admin/accounts?email=a%20student%2Bx%40example.com"
        assert sent.body == b""
        assert signature_holds(sent)

    def test_the_parameters_are_sent_in_the_tables_order_whatever_order_they_came_in(
        self, signed_in: TestClient, api: Api
    ) -> None:
        signed_in.get("/api/institutions/quote?tier=plus&seats=25")

        (sent,) = api.accepted
        assert sent.target == "/internal/v1/admin/institutions/quote?seats=25&tier=plus"
        assert signature_holds(sent)

    def test_a_parameter_may_be_left_out(self, signed_in: TestClient, api: Api) -> None:
        signed_in.get("/api/accounts")

        (sent,) = api.accepted
        assert sent.target == "/internal/v1/admin/accounts"

    def test_a_value_cannot_add_a_parameter_of_its_own(
        self, signed_in: TestClient, api: Api
    ) -> None:
        signed_in.get("/api/accounts?email=a%26limit%3D5%23x")

        (sent,) = api.accepted
        assert sent.target == "/internal/v1/admin/accounts?email=a%26limit%3D5%23x"
        assert signature_holds(sent)

    def test_an_id_is_sent_in_one_form(self, signed_in: TestClient, api: Api) -> None:
        signed_in.get(f"/api/accounts/{ACCOUNT_ID.upper()}")

        (sent,) = api.accepted
        assert sent.target == f"/internal/v1/admin/accounts/{ACCOUNT_ID}"

    def test_the_signature_covers_the_body_as_sent_and_is_not_good_for_another(
        self, signed_in: TestClient, api: Api
    ) -> None:
        signed_in.post(
            f"/api/accounts/{ACCOUNT_ID}/standing/suspend",
            json={"reason": "Chargeback"},
            headers=changing(signed_in),
        )

        (sent,) = api.accepted
        assert signature_holds(sent)
        header = sent.headers[OPERATOR_SIGNATURE_HEADER]
        target = sent.target
        assert not verify_operator(
            API_SECRET, header, method="POST", target=target, body=sent.body + b" "
        )
        assert not verify_operator(
            API_SECRET,
            header,
            method="POST",
            target=target.replace("suspend", "close"),
            body=sent.body,
        )
        assert not verify_operator(API_SECRET, header, method="PUT", target=target, body=sent.body)

    def test_nothing_of_the_browsers_request_is_passed_on(
        self, signed_in: TestClient, api: Api
    ) -> None:
        signed_in.get(
            f"/api/accounts/{ACCOUNT_ID}",
            headers={
                "Authorization": "Bearer a-browser-token",
                "X-Eulen-Admin-Signature": "t=1,v1=forged",
                "X-Forwarded-For": "203.0.113.9",
            },
        )

        (sent,) = api.accepted
        assert "cookie" not in sent.headers
        assert "authorization" not in sent.headers
        assert "x-forwarded-for" not in sent.headers
        assert "x-csrf-token" not in sent.headers
        assert sent.headers.get_list(OPERATOR_SIGNATURE_HEADER) != ["t=1,v1=forged"]
        assert len(sent.headers.get_list(OPERATOR_SIGNATURE_HEADER)) == 1


class TestTheOperator:
    def suspend(self, client: TestClient, content: bytes) -> httpx2.Response:
        return client.post(
            f"/api/accounts/{ACCOUNT_ID}/standing/suspend",
            content=content,
            headers=changing(client) | {"Content-Type": "application/json"},
        )

    def test_it_is_the_signed_in_address(self, signed_in: TestClient, api: Api) -> None:
        self.suspend(signed_in, b'{"reason": "r"}')

        assert json.loads(api.accepted[0].body)["operator"] == STAFF

    def test_the_browsers_own_is_overwritten(self, signed_in: TestClient, api: Api) -> None:
        self.suspend(signed_in, b'{"operator": "somebody.else@example.com", "reason": "r"}')

        (sent,) = api.accepted
        assert json.loads(sent.body) == {"operator": STAFF, "reason": "r"}
        assert b"somebody.else" not in sent.body

    def test_a_repeated_key_cannot_carry_another_past_the_console(
        self, signed_in: TestClient, api: Api
    ) -> None:
        """What is signed is written out again, so it holds the key once."""
        self.suspend(
            signed_in, b'{"operator": "a@example.com", "reason": "r", "operator": "b@example.com"}'
        )

        (sent,) = api.accepted
        assert sent.body.count(b'"operator"') == 1
        assert json.loads(sent.body)["operator"] == STAFF

    def test_the_rest_of_the_body_arrives_as_it_was_written(
        self, signed_in: TestClient, api: Api
    ) -> None:
        body: dict[str, Any] = {
            "reason": "طلب الجامعة",
            "seats": 25,
            "price": 12.5,
            "nested": {"list": [1, None, True]},
        }

        self.suspend(signed_in, json.dumps(body, ensure_ascii=False).encode("utf-8"))

        (sent,) = api.accepted
        assert json.loads(sent.body) == body | {"operator": STAFF}
        assert "طلب الجامعة".encode() in sent.body
        assert signature_holds(sent)


class TestOperationsTheConsoleDoesNotOffer:
    @pytest.mark.parametrize(
        ("method", "address"),
        [
            # The two the brief names: on the API's signed surface, not the console's.
            ("GET", "/api/exports/accounts"),
            ("POST", "/api/exports/accounts"),
            ("GET", f"/api/exports/accounts/{ACCOUNT_ID}"),
            ("GET", "/api/events"),
            # Climbing out of the operator surface, spelled every way a path can be.
            ("GET", "/api/accounts/%2e%2e/exports/accounts"),
            ("GET", "/api/accounts/..%2f..%2fexports%2faccounts"),
            ("GET", f"/api/accounts/{ACCOUNT_ID}/%2e%2e/%2e%2e/%2e%2e/exports/accounts"),
            ("GET", f"/api/accounts/{ACCOUNT_ID}%2f..%2f..%2f..%2fevents"),
            ("GET", "/api/%2e%2e/%2e%2e/v1/users/me"),
            ("GET", "/api//internal/v1/exports/accounts"),
            ("GET", "/api/accounts/%2e"),
            # An id that is not a UUID, or not written as one.
            ("GET", "/api/accounts/not-an-id"),
            ("GET", "/api/accounts/1"),
            ("GET", f"/api/accounts/{ACCOUNT_ID.replace('-', '')}"),
            ("GET", f"/api/accounts/%7B{ACCOUNT_ID}%7D"),
            ("GET", f"/api/accounts/urn:uuid:{ACCOUNT_ID}"),
            ("GET", f"/api/accounts/{ACCOUNT_ID}%20"),
            ("GET", f"/api/accounts/{ACCOUNT_ID}%00"),
            ("GET", f"/api/accounts/{ACCOUNT_ID}%3Femail=x"),
            ("POST", "/api/accounts/quote/standing/suspend"),
            # A path the table does not hold, or holds for another method.
            ("GET", "/api"),
            ("GET", "/api/"),
            ("GET", "/api/accounts/"),
            ("GET", f"/api/accounts/{ACCOUNT_ID}/"),
            ("GET", f"/api/accounts/{ACCOUNT_ID}/standing/suspend"),
            ("POST", f"/api/accounts/{ACCOUNT_ID}/standing"),
            ("POST", f"/api/accounts/{ACCOUNT_ID}/standing/delete"),
            ("DELETE", f"/api/accounts/{ACCOUNT_ID}"),
            ("PATCH", f"/api/accounts/{ACCOUNT_ID}"),
            ("PUT", f"/api/institutions/{ACCOUNT_ID}/keys"),
            ("POST", f"/api/institutions/{ACCOUNT_ID}/seats"),
            ("GET", "/api/ACCOUNTS"),
            ("GET", "/api/skills"),
            # A query parameter the operation does not list, or lists once.
            ("GET", "/api/accounts?email=a@example.com&limit=5"),
            ("GET", "/api/accounts?email=a@example.com&email=b@example.com"),
            ("GET", "/api/accounts?Email=a@example.com"),
            ("GET", f"/api/accounts/{ACCOUNT_ID}?email=a@example.com"),
            ("GET", "/api/institutions/quote?seats=25&tier=plus&discount=100"),
            ("GET", "/api/institutions?cursor=x"),
            ("POST", f"/api/accounts/{ACCOUNT_ID}/standing/suspend?dry_run=true"),
        ],
    )
    def test_it_never_reaches_the_api(
        self, signed_in: TestClient, api: Api, method: str, address: str
    ) -> None:
        response = signed_in.request(
            method,
            address,
            json=None if method == "GET" else {"reason": "r"},
            headers={} if method == "GET" else changing(signed_in),
        )

        refused(response, 404, "unknown_operation")
        assert api.sent == []

    @pytest.mark.parametrize("method", ["HEAD", "OPTIONS"])
    def test_a_method_the_console_does_not_route_is_refused_in_its_own_shape(
        self, signed_in: TestClient, api: Api, method: str
    ) -> None:
        response = signed_in.request(method, f"/api/accounts/{ACCOUNT_ID}")

        assert response.status_code == httpx2.codes.NOT_FOUND
        assert "access-control-allow-origin" not in response.headers
        assert api.sent == []

    @pytest.mark.parametrize(
        "address", ["/", "/internal/v1/admin/institutions", "/docs", "/openapi.json", "/health/"]
    )
    def test_nothing_outside_api_exists(
        self, signed_in: TestClient, api: Api, address: str
    ) -> None:
        refused(signed_in.get(address), 404, "unknown_operation")
        assert api.sent == []


class TestTheBody:
    def send(self, client: TestClient, **request: Any) -> httpx2.Response:
        headers = changing(client) | request.pop("headers", {"Content-Type": "application/json"})
        return client.post(
            f"/api/accounts/{ACCOUNT_ID}/standing/suspend", headers=headers, **request
        )

    @pytest.mark.parametrize(
        "content_type",
        [None, "text/plain", "application/x-www-form-urlencoded", "application/json-patch+json"],
    )
    def test_it_must_be_sent_as_json(
        self, signed_in: TestClient, api: Api, content_type: str | None
    ) -> None:
        headers = {} if content_type is None else {"Content-Type": content_type}

        response = self.send(signed_in, content=b'{"reason":"r"}', headers=headers)

        refused(response, 415, "invalid_request")
        assert api.sent == []

    @pytest.mark.parametrize(
        "content_type",
        ["application/json; charset=utf-8", "Application/JSON", "application/json;x=y"],
    )
    def test_json_may_state_its_charset(
        self, signed_in: TestClient, api: Api, content_type: str
    ) -> None:
        response = self.send(
            signed_in, content=b'{"reason":"r"}', headers={"Content-Type": content_type}
        )

        assert response.status_code == httpx2.codes.OK
        assert api.accepted[0].headers["content-type"] == "application/json"

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(b"", id="empty"),
            pytest.param(b"{", id="not JSON"),
            pytest.param(b"[]", id="a list"),
            pytest.param(b'"text"', id="a string"),
            pytest.param(b"null", id="null"),
            pytest.param(b"7", id="a number"),
            pytest.param(b'{"seats": NaN}', id="NaN"),
            pytest.param(b'{"seats": -Infinity}', id="infinity"),
            pytest.param(b'{"reason": "\xff"}', id="not UTF-8"),
            pytest.param(b'{"reason": "\\ud800"}', id="half of a surrogate pair"),
            pytest.param(b'{"seats": ' + b"9" * 5000 + b"}", id="a number too long to read"),
            pytest.param(b'{"a":' * 20_000 + b"1" + b"}" * 20_000, id="nested too deeply"),
        ],
    )
    def test_it_must_be_a_json_object(
        self, signed_in: TestClient, api: Api, content: bytes
    ) -> None:
        refused(self.send(signed_in, content=content), 400, "invalid_request")
        assert api.sent == []

    def test_one_at_the_cap_is_sent(self, signed_in: TestClient, api: Api) -> None:
        signed = json.dumps({"reason": "", "operator": STAFF}, separators=(",", ":"))
        content = b'{"reason":"' + b"r" * (INTERNAL_BODY_BYTES - len(signed)) + b'"}'

        response = self.send(signed_in, content=content)

        assert response.status_code == httpx2.codes.OK
        assert len(api.accepted[0].body) == INTERNAL_BODY_BYTES

    def test_one_over_the_cap_is_refused(self, signed_in: TestClient, api: Api) -> None:
        content = b'{"reason":"' + b"r" * INTERNAL_BODY_BYTES + b'"}'

        refused(self.send(signed_in, content=content), 413, "invalid_request")
        assert api.sent == []

    def test_one_over_the_cap_is_refused_when_its_length_is_not_declared(
        self, signed_in: TestClient, api: Api
    ) -> None:
        def chunks() -> Iterator[bytes]:
            yield b'{"reason":"'
            for _ in range(INTERNAL_BODY_BYTES // 1024 + 1):
                yield b"r" * 1024
            yield b'"}'

        response = self.send(signed_in, content=chunks())

        refused(response, 413, "invalid_request")
        assert api.sent == []

    def test_one_that_setting_the_operator_carries_over_the_cap_is_refused(
        self, signed_in: TestClient, api: Api
    ) -> None:
        content = b'{"reason":"' + b"r" * (INTERNAL_BODY_BYTES - len(b'{"reason":""}')) + b'"}'
        assert len(content) == INTERNAL_BODY_BYTES

        refused(self.send(signed_in, content=content), 413, "invalid_request")
        assert api.sent == []

    def test_a_read_sends_none_even_if_the_browser_sent_one(
        self, signed_in: TestClient, api: Api
    ) -> None:
        response = signed_in.request(
            "GET", f"/api/accounts/{ACCOUNT_ID}", content=b'{"operator": "x"}'
        )

        assert response.status_code == httpx2.codes.OK
        assert api.accepted[0].body == b""


class TestTheApisAnswer:
    @pytest.mark.parametrize(
        ("status", "body"),
        [
            (200, b'{"id": "6f1c2a9e", "items": [1, 2],  "spaced":   true}'),
            (201, b'{"institution": {"name": "\xd8\xac\xd8\xa7\xd9\x85\xd8\xb9\xd8\xa9"}}'),
            (404, b'{"error": {"code": "not_found", "message": {"en": "No such account."}}}'),
            (409, b'{"error": {"code": "conflict"}}'),
            (422, b'{"detail": [{"loc": ["body", "reason"], "msg": "Field required"}]}'),
            (429, b'{"error": {"code": "rate_limited"}}'),
            (500, b'{"detail": "Internal Server Error"}'),
            (503, b'{"error": {"code": "unavailable"}}'),
        ],
    )
    def test_its_status_and_body_come_back_untouched(
        self, signed_in: TestClient, api: Api, status: int, body: bytes
    ) -> None:
        api.status, api.body = status, body

        response = signed_in.post(
            f"/api/accounts/{ACCOUNT_ID}/standing/suspend",
            json={"reason": "r"},
            headers=changing(signed_in),
        )

        assert response.status_code == status
        assert response.content == body
        assert response.headers["content-type"] == "application/json"
        assert response.headers["cache-control"] == "no-store"
        assert "console_error" not in response.json()

    def test_an_answer_with_no_body_comes_back_with_none(
        self, signed_in: TestClient, api: Api
    ) -> None:
        api.status, api.body, api.media_type = 204, b"", None

        response = signed_in.post(
            f"/api/announcements/{ACCOUNT_ID}/withdraw", json={}, headers=changing(signed_in)
        )

        assert response.status_code == httpx2.codes.NO_CONTENT
        assert response.content == b""

    def test_a_redirect_is_not_followed(self, signed_in: TestClient, api: Api) -> None:
        api.status, api.body = 307, b"{}"

        response = signed_in.get(f"/api/accounts/{ACCOUNT_ID}")

        assert response.status_code == httpx2.codes.TEMPORARY_REDIRECT
        assert len(api.sent) == 1

    def test_the_api_refusing_the_signature_is_the_consoles_failure_not_the_staff_members(
        self, launch: Launch, google: Google, api: Api, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The two services hold different secrets: the API's real check answers `401`."""
        with launch(console_settings(api_secret="a-secret-the-api-does-not-hold")) as console:
            sign_in(console, google)
            response = console.post(
                f"/api/accounts/{ACCOUNT_ID}/standing/suspend",
                json={"reason": "r"},
                headers=changing(console),
            )

            refused(response, 502, "api_refused")
            assert len(api.sent) == 1
            assert api.accepted == []
            (record,) = forwarding_records(caplog)
            assert record.levelno == logging.ERROR
            assert record.__dict__["operation"] == "POST /accounts/{id}/standing/suspend"
            # Still signed in: the staff member did nothing wrong.
            assert console.get("/api/session").status_code == httpx2.codes.OK

    def test_the_api_not_answering_is_said_once_and_not_retried(
        self, signed_in: TestClient, api: Api, caplog: pytest.LogCaptureFixture
    ) -> None:
        api.unreachable = True

        response = signed_in.post(
            f"/api/accounts/{ACCOUNT_ID}/standing/suspend",
            json={"reason": "r"},
            headers=changing(signed_in),
        )

        refused(response, 502, "api_unreachable")
        assert len(api.sent) == 1, "a changing request is never sent twice"
        (record,) = forwarding_records(caplog)
        assert record.levelno == logging.WARNING
        assert record.__dict__["failure"] == "ConnectError"
        assert record.__dict__["staff"] == STAFF

    def test_a_read_is_not_retried_either(self, signed_in: TestClient, api: Api) -> None:
        api.unreachable = True

        refused(signed_in.get(f"/api/accounts/{ACCOUNT_ID}"), 502, "api_unreachable")
        assert len(api.sent) == 1


class TestTheAuditLog:
    def test_a_change_is_one_line_naming_who_did_what_to_whom(
        self, signed_in: TestClient, api: Api, caplog: pytest.LogCaptureFixture
    ) -> None:
        api.status = 409

        with caplog.at_level(logging.INFO, logger="eulen.console"):
            signed_in.post(
                f"/api/accounts/{ACCOUNT_ID}/standing/suspend",
                json={"reason": "r"},
                headers=changing(signed_in),
            )

        (record,) = forwarding_records(caplog)
        assert record.levelno == logging.INFO
        assert record.__dict__["staff"] == STAFF
        assert record.__dict__["operation"] == "POST /accounts/{id}/standing/suspend"
        assert record.__dict__["target"] == ACCOUNT_ID
        assert record.__dict__["upstream_status"] == httpx2.codes.CONFLICT

    def test_a_read_is_a_line_too_naming_who_looked_at_whom(
        self, signed_in: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """At the level a deployment writes at: which staff member read which account is
        what the line is for."""
        with caplog.at_level(logging.INFO, logger="eulen.console"):
            signed_in.get(f"/api/accounts/{ACCOUNT_ID}")

        (record,) = forwarding_records(caplog)
        assert record.levelno == logging.INFO
        assert record.__dict__["staff"] == STAFF
        assert record.__dict__["operation"] == "GET /accounts/{id}"
        assert record.__dict__["target"] == ACCOUNT_ID
        assert record.__dict__["upstream_status"] == httpx2.codes.OK

    def test_a_lookups_line_names_no_account_and_not_the_address_searched_for(
        self, signed_in: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger="eulen.console"):
            signed_in.get("/api/accounts", params={"email": "student@example.com"})

        (record,) = forwarding_records(caplog)
        assert record.levelno == logging.INFO
        assert record.__dict__["operation"] == "GET /accounts"
        assert record.__dict__["target"] is None
        assert "student" not in f"{record.getMessage()} {record.__dict__}"

    def test_the_written_line_keeps_the_staff_address_and_the_correlation_id(
        self, launch: Launch, google: Google, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Through the real formatter: `email` would be redacted there, `staff` is not."""
        with launch(console_settings()) as console:
            sign_in(console, google)
            capsys.readouterr()
            response = console.post(
                f"/api/accounts/{ACCOUNT_ID}/standing/suspend",
                json={"reason": "r"},
                headers=changing(console),
            )

        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        (line,) = [entry for entry in lines if entry["logger"] == "eulen.console.forwarding"]
        assert line["extra"] == {
            "staff": STAFF,
            "operation": "POST /accounts/{id}/standing/suspend",
            "target": ACCOUNT_ID,
            "upstream_status": 200,
        }
        assert line["correlation_id"] == response.headers["x-correlation-id"]
        assert line["service_role"] == "console"

    def test_no_line_holds_a_body_a_key_a_token_or_a_secret(
        self,
        launch: Launch,
        google: Google,
        api: Api,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The path that returns activation keys, at the most the console can be made to log."""
        keys = ["EULEN-AAAA-BBBB-CCCC", "EULEN-DDDD-EEEE-FFFF"]
        api.status = 201
        api.body = json.dumps(
            {"institution": {"name": "A University"}, "activation_keys": keys}
        ).encode()

        with launch(console_settings()) as console, caplog.at_level(logging.DEBUG):
            sign_in(console, google)
            proof = changing(console)
            cookie = console.cookies[SESSION_COOKIE]
            response = console.post(
                "/api/institutions",
                json={"name": "A University", "seats": 2, "evidence": "Invoice 2026-118, paid"},
                headers=proof,
            )
            console.get("/api/accounts", params={"email": "student@example.com"})

        assert response.json()["activation_keys"] == keys
        signature = api.accepted[0].headers[OPERATOR_SIGNATURE_HEADER]
        private = [
            *keys,
            "Invoice 2026-118",
            "A University",
            cookie,
            proof["X-CSRF-Token"],
            signature,
            signature.partition("v1=")[2],
            API_SECRET,
            SESSION_SECRET,
            CLIENT_SECRET,
            google.exchanges[0]["code_verifier"],
            "google-access-token",
        ]
        # What the console's own code handed the logger, before any redaction...
        own = "\n".join(
            f"{record.getMessage()} {record.__dict__}"
            for record in caplog.records
            if record.name.startswith("eulen.")
        )
        # ...and every line the process wrote, the HTTP client's included.
        written = capsys.readouterr().out
        assert "An operation was forwarded" in own
        assert "An operation was forwarded" in written
        for value in private:
            assert value not in own
            assert value not in written
        assert "student@example.com" not in written
        assert "student%40example.com" not in written
