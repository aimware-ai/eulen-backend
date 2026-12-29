"""The staff console's settings (`eulen/console`), and none of the backend's.

The console is a separate service (founder, 2026-12-28): its own deployment, staff list,
sessions and secrets. So its settings are a class of their own rather than fields of
`AppSettings`. It reads these seven variables and how to log, and nothing else — a database
address or a payment key set on its service by mistake is never read, so the process never
holds it.

**Every variable is required, wherever the console runs.** There is no local or test profile
for it to fall back to: an absent or malformed value stops the process during construction,
before it listens, which is this module's "absent means unavailable, never open" (§32.44)
applied to a sign-in boundary. That is why `environment` is fixed at `production` and
`EULEN_ENV` is not read: nothing here is relaxed anywhere, so there is no other profile to
name. The one thing a developer's machine is allowed is plain `http` on `localhost`, which
`CONSOLE_PUBLIC_URL` states for itself.
"""

from __future__ import annotations

from typing import ClassVar, Final, Self
from urllib.parse import urlsplit

from pydantic import model_validator

from config.base import Environment, ProcessSettings, ServiceRole, _is_origin

SESSION_SECRET_MINIMUM_BYTES: Final = 32
"""A session secret's least length: an HMAC-SHA256 key of the hash's own size."""

LOCAL_HOSTS: Final[frozenset[str]] = frozenset({"localhost", "127.0.0.1"})
"""The hosts the dashboard may be served from over plain `http`: a developer's own machine."""


def normalise_address(address: str) -> str:
    """An email address as the staff allowlist compares it: trimmed, and without case."""
    return address.strip().casefold()


class ConsoleSettings(ProcessSettings):
    """Every environment variable the staff console reads."""

    environment: ClassVar[Environment] = Environment.PRODUCTION

    service_role: ServiceRole = ServiceRole.CONSOLE
    """Which process wrote a log line. The console's own, so its lines are separable from the
    backend's in one stream."""

    console_public_url: str
    """The dashboard's origin, as a browser shows and sends it: `https://admin.eulen.ai`.

    Lower case, no path and no trailing slash. The OAuth redirect address
    (`<this>/api/auth/callback`), the `Origin` every changing request must carry and the
    redirects after sign-in are all built from it and never from a request's headers, which
    whoever sends the request controls. `https`, except on `localhost` or `127.0.0.1`."""

    console_google_client_id: str
    """The Google OAuth client staff sign in through. Used by nothing else: it is also the
    audience an ID token must name, so a token issued to any other client is refused."""

    console_google_client_secret: str
    """That client's secret, presented when a sign-in's code is exchanged."""

    console_staff_emails: tuple[str, ...]
    """Who may use the console, as a JSON array of addresses: `["staff@example.com"]`.

    One role, full access. An address is compared trimmed and without case, and checked on
    every request, so removing one and redeploying ends that person's access at once. Never
    empty: a console nobody may enter is a mistake in this variable, not a deployment."""

    console_session_secret: str
    """Signs the session and sign-in cookies. At least 32 bytes; changing it signs everyone
    out."""

    console_api_url: str
    """Where the Eulen API is reached, as an origin: its private address in production."""

    admin_api_secret: str
    """The operator secret every forwarded request is signed with (§19.6): the same variable,
    and the same value, the API verifies with (`AppSettings.admin_api_secret`)."""

    @property
    def staff(self) -> frozenset[str]:
        """The allowlist as it is compared (`normalise_address`)."""
        return frozenset(normalise_address(address) for address in self.console_staff_emails)

    @property
    def served_securely(self) -> bool:
        """Whether the dashboard is served over `https`, so its cookies can require it."""
        return self.console_public_url.startswith("https://")

    @model_validator(mode="after")
    def _the_dashboard_is_served_over_tls(self) -> Self:
        """The public address is an origin a browser would send, and `https` anywhere but a
        developer's machine: the session cookie travels to it."""
        url = self.console_public_url
        if not _is_origin(url) or url != url.lower():
            raise ValueError(
                "CONSOLE_PUBLIC_URL must be an origin in lower case: scheme, host and optional "
                "port, with no path"
            )
        if not self.served_securely and urlsplit(url).hostname not in LOCAL_HOSTS:
            raise ValueError("CONSOLE_PUBLIC_URL must use https, except on localhost")
        return self

    @model_validator(mode="after")
    def _the_api_address_is_an_origin(self) -> Self:
        """The operator surface's path is appended to it, so it carries none of its own."""
        if not _is_origin(self.console_api_url):
            raise ValueError(
                "CONSOLE_API_URL must be an origin: scheme, host and optional port, with no path"
            )
        return self

    @model_validator(mode="after")
    def _somebody_may_sign_in(self) -> Self:
        """The allowlist names at least one address, and every entry is one. No entry is
        repeated in the error: the list is who holds full access."""
        if not self.console_staff_emails:
            raise ValueError("CONSOLE_STAFF_EMAILS must name at least one address")
        for address in self.staff:
            local, _, domain = address.partition("@")
            if (
                not local
                or not domain
                or "@" in domain
                or any(character.isspace() for character in address)
            ):
                raise ValueError("CONSOLE_STAFF_EMAILS holds an entry that is not an address")
        return self

    @model_validator(mode="after")
    def _the_session_secret_is_a_key(self) -> Self:
        """Short enough to guess is short enough to forge a session with."""
        if len(self.console_session_secret.encode("utf-8")) < SESSION_SECRET_MINIMUM_BYTES:
            raise ValueError(
                f"CONSOLE_SESSION_SECRET must be at least {SESSION_SECRET_MINIMUM_BYTES} bytes"
            )
        return self


def load_console_settings() -> ConsoleSettings:
    """The console's settings, read from the environment. Uncached, as `load_settings` is.

    `SERVICE_ROLE` is fixed here rather than configured, on the reasoning `eulen/scheduler.py`
    records: which process this is is a fact about which command ran, and a variable shared
    with another service must not put the console's lines under that service's name.
    """
    # The fields have no defaults on purpose, and `pydantic-settings` supplies them from the
    # environment, which the type checker cannot know.
    settings = ConsoleSettings()  # type: ignore[call-arg]
    return settings.model_copy(update={"service_role": ServiceRole.CONSOLE})
