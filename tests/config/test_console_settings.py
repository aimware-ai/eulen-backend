"""The staff console's settings: every value required, and each refused when it is wrong.

The console is a sign-in boundary, so there is nothing for a missing value to fall back to:
construction fails, which is the process refusing to start (`config/console.py`).
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from pydantic_settings import SettingsError

from config.base import AppSettings, BlankConfigurationValueError, Environment, ServiceRole
from config.console import ConsoleSettings, load_console_settings

VARIABLES = {
    "CONSOLE_PUBLIC_URL": "https://admin.example.com",
    "CONSOLE_GOOGLE_CLIENT_ID": "console-client-id.apps.example.com",
    "CONSOLE_GOOGLE_CLIENT_SECRET": "a-google-client-secret",
    "CONSOLE_STAFF_EMAILS": '["staff@example.com", "lead@example.com"]',
    "CONSOLE_SESSION_SECRET": "0123456789abcdef0123456789abcdef",
    "CONSOLE_API_URL": "http://api.internal:8000",
    "ADMIN_API_SECRET": "an-operator-secret",
}
"""A whole, valid environment. The session secret is exactly the 32 bytes required."""


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exactly `VARIABLES`: whatever the developer's shell holds for the console is removed."""
    for name in ConsoleSettings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    for name, value in VARIABLES.items():
        monkeypatch.setenv(name, value)


def refusal(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> str:
    """What the console says when it refuses to start with `name` set to `value`."""
    monkeypatch.setenv(name, value)
    # `SettingsError` is a list that is not written as JSON, refused before validation.
    with pytest.raises((ValidationError, SettingsError)) as refused:
        load_console_settings()
    return str(refused.value)


class TestAWholeEnvironment:
    def test_it_loads(self) -> None:
        settings = load_console_settings()

        assert settings.console_public_url == "https://admin.example.com"
        assert settings.console_api_url == "http://api.internal:8000"
        assert settings.staff == {"staff@example.com", "lead@example.com"}
        assert settings.served_securely

    def test_it_has_one_posture_whatever_profile_is_named(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("EULEN_ENV", "local")

        assert load_console_settings().environment is Environment.PRODUCTION

    def test_it_logs_as_the_console_whatever_role_is_named(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SERVICE_ROLE", "api")

        assert load_console_settings().service_role is ServiceRole.CONSOLE
        assert ConsoleSettings.model_fields["service_role"].default is ServiceRole.CONSOLE

    def test_it_holds_none_of_the_backends_variables(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A credential attached to the service by mistake is never read."""
        monkeypatch.setenv("DATABASE_URL", "postgresql://user:password@db.internal/eulen")
        monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_never_read")

        settings = load_console_settings()

        assert AppSettings not in ConsoleSettings.__mro__
        assert "password" not in repr(settings.model_dump())
        assert "sk_live_never_read" not in repr(settings.model_dump())
        backend_only = set(AppSettings.model_fields) - set(ConsoleSettings.model_fields)
        assert {"database_url", "stripe_secret_key", "redis_url"} <= backend_only
        assert set(ConsoleSettings.model_fields) - set(AppSettings.model_fields) == {
            "console_public_url",
            "console_google_client_id",
            "console_google_client_secret",
            "console_staff_emails",
            "console_session_secret",
            "console_api_url",
        }


class TestEveryVariableIsRequired:
    @pytest.mark.parametrize("name", sorted(VARIABLES))
    def test_missing_refuses_to_start(self, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
        monkeypatch.delenv(name)

        with pytest.raises(ValidationError) as refused:
            load_console_settings()

        assert name.lower() in str(refused.value)

    @pytest.mark.parametrize("name", sorted(VARIABLES))
    @pytest.mark.parametrize("blank", ["", "   "])
    def test_blank_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch, name: str, blank: str
    ) -> None:
        monkeypatch.setenv(name, blank)

        with pytest.raises(BlankConfigurationValueError):
            load_console_settings()

    def test_a_refusal_never_quotes_a_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The failure is printed before logging exists, so nothing would redact it."""
        said = refusal(monkeypatch, "CONSOLE_PUBLIC_URL", "http://admin.example.com")

        for value in VARIABLES.values():
            assert value not in said
        assert "admin.example.com" not in said


class TestThePublicAddress:
    @pytest.mark.parametrize(
        "address",
        [
            "http://localhost:5173",
            "http://127.0.0.1:8000",
            "http://localhost",
            "https://localhost:5173",
            "https://admin.example.com:8443",
        ],
    )
    def test_https_anywhere_and_http_on_a_developers_machine(
        self, monkeypatch: pytest.MonkeyPatch, address: str
    ) -> None:
        monkeypatch.setenv("CONSOLE_PUBLIC_URL", address)

        settings = load_console_settings()

        assert settings.console_public_url == address
        assert settings.served_securely is address.startswith("https://")

    @pytest.mark.parametrize(
        "address",
        [
            "http://admin.example.com",
            "http://localhost.example.com",
            "http://127.0.0.1.example.com",
            "http://127.0.0.2",
            "http://0.0.0.0:8000",
            "http://[::1]:8000",
        ],
    )
    def test_plain_http_on_any_other_host_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch, address: str
    ) -> None:
        assert "must use https" in refusal(monkeypatch, "CONSOLE_PUBLIC_URL", address)

    @pytest.mark.parametrize(
        "address",
        [
            "https://admin.example.com/",
            "https://admin.example.com/console",
            "https://admin.example.com?x=1",
            "https://admin.example.com#x",
            "https://user:password@admin.example.com",
            "https://Admin.Example.com",
            "HTTPS://admin.example.com",
            "admin.example.com",
            "//admin.example.com",
            "ftp://admin.example.com",
            "https://",
            "https://admin.example.com, https://other.example.com",
        ],
    )
    def test_anything_but_an_origin_as_a_browser_sends_it_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch, address: str
    ) -> None:
        """It is compared with the `Origin` header character for character."""
        assert "must be an origin" in refusal(monkeypatch, "CONSOLE_PUBLIC_URL", address)


class TestTheApiAddress:
    @pytest.mark.parametrize(
        "address", ["http://api.internal:8000", "https://api.example.com", "http://[fd12::1]:8000"]
    )
    def test_an_origin_is_accepted(self, monkeypatch: pytest.MonkeyPatch, address: str) -> None:
        monkeypatch.setenv("CONSOLE_API_URL", address)

        assert load_console_settings().console_api_url == address

    @pytest.mark.parametrize(
        "address",
        [
            "http://api.internal:8000/",
            "http://api.internal:8000/internal/v1/admin",
            "api.internal:8000",
            "http://user:password@api.internal",
            "http://api.internal?x=1",
        ],
    )
    def test_anything_else_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch, address: str
    ) -> None:
        assert "CONSOLE_API_URL must be an origin" in refusal(
            monkeypatch, "CONSOLE_API_URL", address
        )


class TestTheAllowlist:
    def test_an_empty_one_refuses_to_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert "at least one address" in refusal(monkeypatch, "CONSOLE_STAFF_EMAILS", "[]")

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("staff@example.com", id="not a list"),
            pytest.param('"staff@example.com"', id="a string"),
            pytest.param("[1]", id="not text"),
            pytest.param('["staff@example.com", ""]', id="an empty entry"),
            pytest.param('["staff"]', id="no domain"),
            pytest.param('["@example.com"]', id="no name"),
            pytest.param('["staff@"]', id="nothing after the at sign"),
            pytest.param('["a@b@example.com"]', id="two at signs"),
            pytest.param('["staff @example.com"]', id="a space inside"),
            pytest.param('["staff@example.com,lead@example.com"]', id="two in one entry"),
        ],
    )
    def test_an_entry_that_is_not_an_address_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        said = refusal(monkeypatch, "CONSOLE_STAFF_EMAILS", value)

        assert "staff@example.com" not in said, "the list is who holds full access"

    def test_addresses_are_compared_trimmed_and_without_case(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CONSOLE_STAFF_EMAILS", '["  Staff@Example.COM ", "staff@example.com"]')

        assert load_console_settings().staff == {"staff@example.com"}


class TestTheSessionSecret:
    def test_thirty_two_bytes_is_enough(self) -> None:
        assert len(load_console_settings().console_session_secret) == 32

    @pytest.mark.parametrize("secret", ["0123456789abcdef0123456789abcde", "short", "ص" * 15 + "a"])
    def test_fewer_refuses_to_start(self, monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
        assert len(secret.encode()) < 32

        said = refusal(monkeypatch, "CONSOLE_SESSION_SECRET", secret)

        assert "at least 32 bytes" in said
        assert secret not in said
