"""The surface every candidate is driven through, so the suite is written once.

A driver does the candidate-specific part — starting it, configuring it the way Eulen would, and
speaking its sign-up, sign-in, refresh, social and key-rotation protocols — and nothing else. The
suite never branches on which candidate it is talking to: a behaviour that differs is a result,
not a special case.
"""

from __future__ import annotations

import abc
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import httpx2

from tools.identity_bakeoff.dockerx import Container
from tools.identity_bakeoff.flows import Browser, Hop, Mailpit, MockControl

PROVIDERS: Final = ("google", "apple", "facebook", "microsoft", "x")
CLIENT_ORIGIN: Final = "http://localhost:3000"
CLIENT_REDIRECT: Final = f"{CLIENT_ORIGIN}/callback"
"""Where the Eulen web client receives an authorization response. Nothing listens there; the
driver reads the redirect instead of following it."""

PASSWORD: Final = "Correct-Horse-9-Battery"


class SignInRefused(Exception):  # noqa: N818
    """A candidate declined to issue tokens.

    `reason` is its own explanation; `kind` is the harness's reading of it, one of `unverified`
    (the address is not confirmed), `no_account` (nothing exists to sign in to),
    `invalid_credentials`, or `other`.
    """

    def __init__(self, reason: str, kind: str = "other") -> None:
        self.reason = reason
        self.kind = kind
        super().__init__(reason)


class Unsupported(Exception):  # noqa: N818
    """The candidate has no way to do what was asked."""


@dataclass(slots=True)
class Tokens:
    access_token: str
    refresh_token: str | None = None
    id_token: str | None = None
    expires_in: int | None = None
    response_keys: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SignUpOutcome:
    """What a self-service sign-up produced."""

    status: str  # "pending_verification" | "tokens" | "refused"
    detail: str = ""
    tokens: Tokens | None = None


@dataclass(slots=True)
class SocialOutcome:
    """What a social sign-in produced."""

    provider: str
    status: str  # "tokens" | "blocked" | "error"
    tokens: Tokens | None = None
    detail: str = ""
    hops: list[Hop] = field(default_factory=list)


@dataclass(slots=True)
class Environment:
    """The shared infrastructure one candidate runs in."""

    work: Path
    certs: Path
    network: str
    mock_tls_port: int
    mock_control_port: int
    mail_api_port: int
    browser: Browser
    mail: Mailpit
    mock: MockControl
    http: httpx2.AsyncClient

    @property
    def ca_file(self) -> Path:
        return self.certs / "ca.pem"


@dataclass(slots=True)
class SetupReport:
    """What it took to make the candidate meet Eulen's contract."""

    api_calls: int = 0
    restarts: int = 0
    seconds: float = 0.0
    workarounds: list[str] = field(default_factory=list)
    settings: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


class Candidate(abc.ABC):
    """One identity provider, configured as Eulen would run it."""

    name: str
    audience: str
    algorithms: tuple[str, ...]
    database_user: str
    database_name: str

    def __init__(self, env: Environment) -> None:
        self.env = env
        self.containers: list[Container] = []
        self.setup = SetupReport()
        self._calls_started = time.monotonic()

    # ------------------------------------------------------------------ coordinates
    @property
    @abc.abstractmethod
    def issuer(self) -> str:
        """The `iss` Eulen's `IDENTITY_ISSUER` must equal."""

    @property
    @abc.abstractmethod
    def jwks_url(self) -> str:
        """Eulen's `IDENTITY_JWKS_URL`."""

    @property
    @abc.abstractmethod
    def identity_container(self) -> Container:
        """The container whose resource use is the candidate's own."""

    @property
    @abc.abstractmethod
    def database_container(self) -> Container:
        """Its Postgres."""

    @property
    def image(self) -> str:
        return self.identity_container.image

    # ------------------------------------------------------------------ lifecycle
    @abc.abstractmethod
    async def start(self) -> dict[str, Any]:
        """Start the candidate and its database; return boot timings."""

    @abc.abstractmethod
    async def configure(self) -> SetupReport:
        """Configure it as Eulen would, and record what that took."""

    async def stop(self) -> None:
        for container in reversed(self.containers):
            await container.stop()

    def count_call(self, n: int = 1) -> None:
        self.setup.api_calls += n

    # ------------------------------------------------------------------ users
    @abc.abstractmethod
    async def create_user(self, email: str, password: str) -> None:
        """Create a *verified* account through the candidate's administrative interface."""

    @abc.abstractmethod
    async def sign_up(
        self, email: str, password: str, captcha_token: str | None = None
    ) -> SignUpOutcome:
        """Self-service registration, as the web client does it."""

    @abc.abstractmethod
    async def complete_verification(self, email: str) -> None:
        """Click the verification link (or enter the code) that the candidate mailed."""

    @abc.abstractmethod
    async def sign_in(self, email: str, password: str, captcha_token: str | None = None) -> Tokens:
        """Password sign-in. Raises `SignInRefused` with the candidate's reason."""

    @abc.abstractmethod
    async def refresh(self, tokens: Tokens) -> Tokens:
        """Exchange the refresh token for a new access token."""

    # ------------------------------------------------------------------ social
    @abc.abstractmethod
    async def social(
        self,
        provider: str,
        *,
        email_hint: str | None = None,
        tamper_state: bool = False,
        replay_callback: bool = False,
        forge_user_email: str | None = None,
    ) -> SocialOutcome:
        """Sign in through `provider`. The identity must already be queued on the mock.

        `email_hint` is the address the identity asserts, for a candidate that insists on mailing
        a confirmation first. `forge_user_email` plays a hostile browser: where a provider returns
        an unsigned profile alongside its signed token, it substitutes this address.
        """

    @abc.abstractmethod
    async def provider_support(self) -> dict[str, str]:
        """For each of `PROVIDERS`, what the candidate itself reports about support."""

    # ------------------------------------------------------------------ keys, captcha
    @abc.abstractmethod
    async def rotate_keys(self) -> dict[str, Any]:
        """Rotate the signing key the way an operator would; returns what that took."""

    @abc.abstractmethod
    async def enable_captcha(self) -> dict[str, Any]:
        """Turn on Turnstile for sign-up. Raises `Unsupported` where it cannot be done."""

    # ------------------------------------------------------------------ shared helpers
    def discovery_url(self) -> str | None:
        return None

    def snapshot(self, label: str, response: httpx2.Response | None) -> str:
        """Keep a page for the evidence bundle and return where it was written."""
        directory = self.env.work / "pages"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{self.name}-{label}.html"
        if response is None:
            path.write_text("(no response)", encoding="utf-8")
        else:
            head = f"<!-- HTTP {response.status_code} {response.url} -->\n"
            path.write_text(head + response.text[:200_000], encoding="utf-8")
        return path.name
