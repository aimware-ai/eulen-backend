"""Every environment variable the Eulen backend reads, declared once (§30.3, §32.66).

This module is the single configuration surface. Nothing outside `config/` reads the
environment directly -- `tests/config/test_configuration_surface.py` enforces that --
so a provider change, a credential rotation, or an audit of "what does this backend
actually need to run" is one file, not a search across eleven packages.

Four rules govern this module, each from a recorded decision:

1. **Names are provider-agnostic** (`DATABASE_URL`, `OBJECT_STORAGE_ENDPOINT`,
   `INFERENCE_BASE_URL`), never vendor-named, so changing a provider costs no rename
   anywhere in the configuration surface (§30.3, §32.67). Where a capability has a
   single architecturally-decided provider rather than an interface with
   implementations -- Firecrawl (§32.42), Sentry (§32.17) -- the vendor name is the
   capability's name and is used as such. The two payment processors (§19.1) are named
   too, `STRIPE_*` and `DODO_*`: both sets stay configured so that `BILLING_PROVIDER`
   alone moves a deployment between them, which one shared set of names could not hold.
2. **Production refuses to boot without the secrets that must never silently fall
   back** -- `DATABASE_URL`, `REDIS_URL`, the provider key, the secrets of the payment
   processor in use, the Track A shared secret and the OCR service's endpoint and key.
   `config/production.py` requires them; local and test take documented fallbacks so a
   fresh checkout runs (§30.3).
3. **A blank value is never treated as an unset one** (§30.3, §32.66). A declared
   variable that is present in the environment but empty or whitespace-only is a
   configuration error naming that variable -- never a silent fall-through to a
   default. `_BlankRejectingEnvSource` below is the mechanism.
4. **Later phases extend this module rather than re-litigating it** (plan §0.4). Each
   field's docstring names the architecture section that owns it and the phase that
   consumes it; a field with no default is one whose value the architecture has not
   fixed and whose owning phase supplies per environment.

Every field is read-only: the settings object is frozen, so nothing can mutate the
configuration of a running process.
"""

from __future__ import annotations

import base64
import binascii
import re
from enum import StrEnum
from ipaddress import ip_network
from typing import Any, ClassVar, Final, Literal
from urllib.parse import urlsplit

from pydantic import Field, IPvAnyNetwork, SecretStr, model_validator
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)


class Environment(StrEnum):
    """The three settings profiles (§30.3)."""

    LOCAL = "local"
    TEST = "test"
    PRODUCTION = "production"


class ServiceRole(StrEnum):
    """The four process roles one codebase runs as (§30.1).

    `worker`, `scheduler` and `ingest` are named here and in the `Procfile` from the
    first deploy so the process split is legible; the code each runs arrives with the
    phase that implements it (§24 in Phase 2, §10.3 in Phase 9).

    `console` is not one of the four: it is the staff console (`eulen/console`), a separate
    service that shares this codebase's logging, so its lines carry a role of their own.
    """

    API = "api"
    WORKER = "worker"
    SCHEDULER = "scheduler"
    INGEST = "ingest"
    CONSOLE = "console"


class LogLevel(StrEnum):
    """Levels accepted by `LOG_LEVEL` (§25.1)."""

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class WebSearchProvider(StrEnum):
    """The web-search implementations behind one internal interface, in the fixed order
    discovery asks them (§32.11): the chat provider's own Search API, then the two
    configured fallbacks."""

    DEEPSEEK = "deepseek"
    BRAVE = "brave"
    TAVILY = "tavily"


class BlankConfigurationValueError(ValueError):
    """A declared variable is present in the environment but blank.

    Raised rather than falling back to the field's default, because a silent fallback
    is how a backend runs without the control it believes it has (§32.66).
    """

    def __init__(self, variable: str) -> None:
        self.variable = variable
        super().__init__(
            f"Environment variable {variable} is set but blank. A blank value is never "
            f"treated as an unset one: either give {variable} a real value or remove it "
            f"from the environment entirely."
        )


class _BlankRejectingEnvSource(EnvSettingsSource):
    """Environment source that rejects blank values for declared variables (§32.66).

    Checked before any value is parsed, so the error names the offending variable
    rather than surfacing later as a type error or a connection failure against an
    empty endpoint.
    """

    def __call__(self) -> dict[str, Any]:
        for field_name in self.settings_cls.model_fields:
            raw = self.env_vars.get(field_name.lower())
            if raw is not None and not raw.strip():
                raise BlankConfigurationValueError(field_name.upper())
        return super().__call__()


UNSUBSCRIBE_SECRET_MINIMUM_BYTES: Final = 32
"""A notification unsubscribe key's least length: an HMAC-SHA256 key of the hash's own size."""

DODO_METADATA_SECRET_MINIMUM_CHARACTERS: Final = 32
"""The shortest `DODO_PAYMENTS_METADATA_SECRETS` entry accepted: a long random string, never
the empty one a stray `|` leaves behind."""

HOOK_SECRET_PREFIX: Final = "v1,whsec_"
"""How a Standard Webhooks symmetric secret is written for the identity provider (§32.115)."""

HOOK_SECRET_FORMAT: Final = re.compile(r"v1,whsec_[A-Za-z0-9+/=]{32,88}")
"""The identity provider's own rule for a symmetric hook secret, anchored at both ends here.

GoTrue v2.197.0 checks each secret against `^v1,whsec_[A-Za-z0-9+/=]{32,88}`
(`internal/conf/configuration.go:35`) and refuses to start on one that fails, so a secret this
backend accepted and the provider refused would be a hook nobody could call. Matched whole,
because the provider's pattern is open at its end and this one has no reason to be."""


def _is_base64(text: str) -> bool:
    """Whether `text` is standard base64 — what a `whsec_` body is decoded as on both sides."""
    try:
        base64.b64decode(text, validate=True)
    except binascii.Error:
        return False
    return True


def _is_origin(value: str) -> bool:
    """Whether `value` is a bare `http(s)` origin: scheme, host and optional port, nothing else.

    Visible ASCII only, checked first: `urlsplit` strips tabs, line breaks and leading spaces
    before it parses, so without this an origin carrying a line break would pass and then reach
    a header built from it (§32.117's `List-Unsubscribe`)."""
    if not value or not all("!" <= character <= "~" for character in value):
        return False
    try:
        parts = urlsplit(value)
        # `port` raises for a port outside 0-65535, which is why it is read inside the `try`.
        port_is_usable = parts.port is None or parts.port > 0
    except ValueError:
        return False
    return (
        port_is_usable
        and parts.scheme in {"http", "https"}
        and bool(parts.hostname)
        and parts.username is None
        and parts.password is None
        and parts.path == ""
        and parts.query == ""
        and parts.fragment == ""
        and not value.endswith(("?", "#"))
    )


_UNRELATED_ORIGINS: Final[tuple[str, ...]] = (
    "null",
    "http://example.com",
    "https://example.com",
    "https://example.com.example.net",
)
"""Origins no `cors_allowed_origin_regex` may match. See `_cors_origin_pattern_is_narrow`."""


_DEFAULT_TRUSTED_PROXY_NETWORKS: tuple[IPvAnyNetwork, ...] = (
    ip_network("127.0.0.0/8"),
    ip_network("::1/128"),
    ip_network("10.0.0.0/8"),
    ip_network("172.16.0.0/12"),
    ip_network("192.168.0.0/16"),
    # Carrier-grade NAT, which is where several platforms' internal edges sit.
    ip_network("100.64.0.0/10"),
    ip_network("169.254.0.0/16"),
    ip_network("fc00::/7"),
    ip_network("fe80::/10"),
)
"""The private space, and nothing public (§21.7).

Each entry is a range an address cannot reach this service from as a client of the public
internet, which is what makes "the peer is one of these" and "the peer is a proxy in front
of us" the same statement often enough to be a usable default. `trusted_proxy_networks`
explains the rest, including why a public range is never here and why empty is legitimate.
"""


class ProcessSettings(BaseSettings):
    """What every process this repository runs reads, whichever service it is: which process
    it is, how it logs and where it reports errors.

    `eulen.observability` is configured from exactly this, and two surfaces are built on it:
    `AppSettings` below, the backend's, and the staff console's (`config/console.py`), which
    is a separate service and holds none of the backend's variables. Both inherit the rules
    this module states — frozen, no value in an error, a blank never read as unset.
    """

    model_config = SettingsConfigDict(
        frozen=True,
        case_sensitive=False,
        extra="forbid",
        env_prefix="",
        use_attribute_docstrings=True,
        hide_input_in_errors=True,
    )
    """`use_attribute_docstrings` promotes each field's docstring below to its schema
    description, so the prose explaining why a variable exists is the same text a
    generated configuration reference would carry -- there is no second place for it to
    drift from.

    `hide_input_in_errors` keeps every value out of a validation error (§21.1). Without it a
    model-level failure — a required variable missing in production, a validator below
    refusing a combination — renders `input_value={...}`, the whole set of variables the
    environment supplied, credentials included, and it renders it at the one moment nothing
    redacts: the settings fail before logging and Sentry are configured, so the traceback
    reaches the platform's log raw. The error still names each variable and what is wrong
    with it, which is all an operator needs."""

    environment: ClassVar[Environment]
    """The active profile. Fixed by the subclass, never read from the environment, so
    it can never disagree with the profile that was actually loaded."""

    # ---------------------------------------------------------------- application ---

    service_role: ServiceRole = ServiceRole.API
    """Which of §30.1's four process roles this process is. Threaded into every log
    line so one log stream is separable by role."""

    log_level: LogLevel = LogLevel.INFO
    """Threshold for the structured JSON logger (§25.1)."""

    # -------------------------------------------------------- observability (§25) ---

    sentry_dsn: str | None = None
    """Sentry ingestion endpoint (§32.17). Absent disables error reporting entirely,
    which is the correct local default; scrubbing is configured unconditionally at
    initialisation, never as a follow-up (§21.7)."""

    sentry_traces_sample_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    """Fraction of transactions sampled for performance tracing. Off by default:
    §25.3's quality metrics are the monitored signal, not trace volume."""

    sentry_release: str | None = None
    """Release identifier attached to every Sentry event, so an error is attributable
    to a specific deploy."""

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Replace the environment source with the blank-rejecting one (§32.66).

        The `.env` and secrets-file sources are dropped rather than left in place: a
        second configuration source the blank rule does not cover would be a hole in
        the rule. Secrets come from the environment, never source control (§21.1).
        """
        return (init_settings, _BlankRejectingEnvSource(settings_cls))


class AppSettings(ProcessSettings):
    """Declares every environment variable the backend reads.

    Subclassed once per profile (`local`, `test`, `production`). Field names map to
    environment variables by uppercasing: `database_url` is `DATABASE_URL`. There is no
    environment prefix, deliberately -- a prefix would make the deployment surface
    disagree with the names the architecture uses.
    """

    # ------------------------------------------------------- database (§4.1) — P2 ---

    database_url: str | None = None
    """Postgres connection string, pgvector required. Required in production. The
    database is portable on this string alone -- no vendor client, no vendor
    extension, no PostgREST (§32.67)."""

    # ---------------------------------------------------------- redis (§4.4) — P2 ---

    redis_url: str | None = None
    """Redis connection string, encrypted in transit in production (§32.6): `rediss://`, or a
    `redis://` address under `railway.internal`, which Railway's private network encrypts.
    Required in production. Backs job queues, credit buckets, admission control, generation
    streams and the application cache."""

    # ------------------------------------------------- object storage (§4.3) — P2 ---

    object_storage_endpoint: str | None = None
    """S3-compatible endpoint. Cloudflare R2 at launch; the provider is endpoint plus
    credentials and changes without touching application code (§32.5)."""

    object_storage_region: str | None = None
    """Region the S3-compatible endpoint expects."""

    object_storage_access_key_id: str | None = None
    """S3-compatible access key id."""

    object_storage_secret_access_key: str | None = None
    """S3-compatible secret access key."""

    object_storage_bucket: str | None = None
    """Private bucket holding the `att/`, `page/`, `exp/` and `tmp/` prefixes (§4.3)."""

    object_storage_presigned_ttl_seconds: int = Field(default=300, gt=0)
    """Expiry of a presigned read URL. 300 seconds is the decided default (§4.3): a
    student's coursework must never be reachable by an expired link surviving in a
    shared document."""

    # ------------------------------------------------------- identity (§5.2) — P3 ---

    identity_issuer: str | None = None
    """Expected `iss` claim. Supabase Auth at launch, behind the `IdentityProvider`
    interface; a different OIDC provider is a configuration change plus one interface
    implementation (§32.4, §32.67)."""

    identity_jwks_url: str | None = None
    """JWKS endpoint the bearer token's signature is verified against."""

    identity_audience: str | None = None
    """Expected `aud` claim."""

    identity_jwks_cache_seconds: int = Field(default=600, gt=0)
    """How long a fetched JWKS document is reused before it is fetched again (§5.2).

    Ten minutes is short enough that a rotated signing key is picked up without a
    deploy, and long enough that the JWKS endpoint is not on the hot path of every
    request. A key id absent from the cached document triggers an immediate refetch
    regardless of this value, which is what makes rotation correct rather than merely
    eventual."""

    # -------------------------------------------------- abuse prevention (§6) — P3 ---

    turnstile_secret_key: str | None = None
    """Cloudflare Turnstile server-side verification key (§6.1, §32.16).

    Absent means the checkpoint has no verifier, and §6.3's ladder then treats a
    challenge as unsatisfiable rather than as passed -- configuration is never
    availability (§32.44)."""

    disposable_domain_list_url: str = (
        "https://raw.githubusercontent.com/disposable-email-domains"
        "/disposable-email-domains/main/disposable_email_blocklist.conf"
    )
    """The maintained disposable-domain list §5.1 refreshes on a schedule.

    A default rather than a required variable, because the list is a *signal* and never
    a rejection (§5.1): a deployment that never sets it still gets the maintained list,
    and a deployment that wants a different one changes a URL. The value is a plain
    newline-delimited file of domains, which is the shape the refresh job parses."""

    disposable_domain_refresh_hours: int = Field(default=24, gt=0)
    """Interval between refreshes of that list (§24.1's scheduled class).

    Daily. The list changes on the order of a few domains a week, so a shorter interval
    would spend requests to learn nothing, and a longer one would leave a newly-created
    throwaway domain unrecognised for longer than it takes to abuse it."""

    abuse_correlation_window_hours: int = Field(default=24, gt=0)
    """The window §6.3's correlation thresholds are counted over.

    One window serves both the device-signal and the ASN threshold. §6.3 names the
    thresholds and the window without numbering either; every value in this block is
    therefore configuration with a documented default rather than a literal, so
    post-launch tuning against measured abuse is a configuration change."""

    abuse_device_account_threshold: int = Field(default=3, gt=0)
    """Distinct accounts sharing one device signal within the window before §6.3's first
    rung fires — a Turnstile challenge.

    Three, because a shared family or lab machine legitimately produces two, and a
    challenge is unobtrusive enough (§12.5) that a false positive costs a student a
    moment rather than access."""

    abuse_device_account_block_threshold: int = Field(default=50, gt=0)
    """Distinct accounts sharing one device signal within the window before the second
    rung fires — a soft block, and an `abuse.flag_raised` event (§6.3).

    Fifty, as the network's below, because the signal is hardly finer than a network: it is
    computed from what a browser shows of its device, so a room of identical computers has
    one, and so has every phone of one model set up alike. Those students are asked for the
    challenge, which a person passes, and refused only past what a room holds (founder,
    2026-12-25, §32.148). Raise it for a day when more than that sign up on one model."""

    abuse_asn_account_threshold: int = Field(default=25, gt=0)
    """Accounts created from one ASN within the window before the challenge rung fires.

    Sized well above a university campus's ordinary signup rate, because an ASN is a
    coarse unit — a whole institution, or a whole mobile carrier, sits behind one — and
    an ASN threshold that fires on legitimate concurrent signups is a threshold that
    challenges an entire lecture hall."""

    abuse_asn_account_block_threshold: int = Field(default=50, gt=0)
    """Accounts created from one ASN within the window before the soft block fires."""

    # ------------------------------------------------- rate limiting (§6.4) — P3 ---

    rate_limit_per_user_per_minute: int = Field(default=120, gt=0)
    """Requests one authenticated principal may make per minute (§6.4).

    §6.4 calls for "a generous per-user limit a real student cannot reach, sized to stop
    scripted enumeration only". Two requests a second sustained is far above any human
    interaction rate and far below what systematic interrogation (§21.2) needs. It is an
    infrastructure control and returns a bare `429`: it is never conflated with credit
    metering, which has honest user-visible exhaustion copy (§18.8)."""

    plans_rate_limit_per_address_per_minute: int = Field(default=120, gt=0)
    """Requests one client address may make to `GET /v1/plans` per minute (§6.4).

    The one `/v1` read that takes no credential — the public pricing page — so there is no
    principal to count against and the address is counted instead. Sized for a campus: one
    address can be a whole university network, every browser on it may reuse the response for a
    minute (`Cache-Control`), and a hundred and twenty a minute is still far below what a flood
    needs. Stripe is not what this protects — the catalogue already asks it at most once per
    process a minute (`PLANS_REUSE`) — but the `api` process itself."""

    # ------------------------------------------------------------- Eulen Kit (§16.7) ---

    kit_enabled: bool = False
    """Whether this deployment serves the Eulen Kit: its keys and the surface they open.

    Off, every `/v1/kit` and `/kit` path answers `404` and the capabilities say no plan includes it.
    Off by default because turning it on is the founders' act: the Terms in force have to allow
    what it sells. The local and test profiles turn it on."""

    kit_rate_limit_per_key_per_minute: int = Field(default=60, gt=0)
    """Requests one Eulen Kit key may make per minute (§6.4).

    Its own window, never the account's `rate_limit_per_user_per_minute`: a program in a loop must
    not lock its owner out of the app. What the requests may spend is the plan's own usage."""

    kit_rate_limit_per_account_per_minute: int = Field(default=120, gt=0)
    """Requests all of one account's Eulen Kit keys may make together per minute."""

    # ---------------------------------------------- transactional email (§6.2) — P3 ---

    email_api_key: str | None = None
    """Resend API key (§32.15), behind the internal mail interface. It sends notification
    email and, since §32.115, every account email: the identity provider hands those to this
    backend's send-email hook rather than sending them itself."""

    email_from_address: str | None = None
    """Envelope sender for transactional mail."""

    email_api_url: str = "https://api.resend.com/emails"
    """Where the mailer posts each message (§32.15): Resend's send endpoint, which is the
    default and the only value a deployment uses.

    A setting rather than a constant for one reason: CI's end-to-end run of the account emails
    (§32.115) points it at a local capture server, so the request this backend really builds
    is the one that run examines. Production refuses anything but `https`."""

    account_email_hook_secrets: str | None = None
    """The Standard Webhooks signing secret the identity provider signs its send-email hook
    with (§32.115), written exactly as the provider is given it: `v1,whsec_<base64>`, and
    two such entries separated by `|` while one replaces the other (OPERATIONS.md §6).

    Every account email — confirming an address, resetting a password — arrives at
    `POST /webhooks/account-email` signed with it, and a request it does not verify sends
    nothing. Absent, the hook verifies nothing and so accepts nothing: it answers `503`, and
    a production `api` refuses to start (`account_email`, D5 (a))."""

    client_origin: str | None = None
    """The client's public origin — `https://<host>`, no path, no trailing slash — and the base
    of every link an email carries: an account email's, which is always `<client_origin>/verify`
    (§32.115, `FRONTEND_TECH_STACK.md` §3.15), and a notification email's button, which is
    `<client_origin>/` (§32.116). The web app's origin — `https://app.eulen.ai` in production — and
    never the marketing site's, which has no session and nothing to return a student to. Read by
    `api` and by every worker that sends notification email; a process without it sends
    notification email without a button. Also where a reference manager's OAuth callback sends
    the student back, `<client_origin>/library/import` (§32.53); without it the callback answers
    in JSON.

    Configuration rather than anything the request carries: the identity provider's own
    `redirect_to` is a caller's value, and a link built from it would let a caller choose
    where a student's one-time value is sent. It equals the identity provider's
    `GOTRUE_SITE_URL`. Production refuses anything but `https`."""

    notification_unsubscribe_secrets: str | None = None
    """The key every notification email's one-click unsubscribe link is signed with (§32.117),
    as standard base64 of at least 32 random bytes, and two such entries separated by `|` while
    one replaces the other: the first signs, every entry verifies (`OPERATIONS.md` §6).

    Its only use is that link, which turns off one email category for one student, so it is a
    key of its own rather than any other secret this backend holds: a leaked unsubscribe key
    can switch emails off and do nothing else. A production process that can send email refuses
    to start without it (`config/production.py`)."""

    api_origin: str | None = None
    """This API's public origin — `https://<host>`, no path, no trailing slash — which a mail
    provider posts a one-click unsubscribe to and a student's browser opens the unsubscribe page
    at (§32.117). Configuration, never a request's `Host`. A production process that can send
    email refuses to start without it, and refuses anything but `https`."""

    # ------------------------------------------------------ inference (§9.1) — P5 ---

    inference_base_url: str | None = None
    """Served endpoint for the inference provider. The endpoint and the model
    identifier are configuration, never hardcoded (§9.1)."""

    inference_api_key: str | None = None
    """Provider credential. Required in production. Resolved per request from this
    reference, never a literal, and never named in an error (§9.3, §21.1)."""

    inference_model: str | None = None
    """Model identifier sent on the wire. One model, no selector, and never disclosed
    through the API (§1, §26.3)."""

    inference_provider: str = "deepseek"
    """Who serves `inference_model` — the provider half of its price key in
    `eulen/accounts/pricing/catalog.toml` (§18.3), and the spend-fuse account its calls count
    against (`spend_ceilings_usd`).

    Named rather than inferred from `inference_base_url`, because a price belongs to a
    contract and a hostname is not one. **The application refuses to start** where the
    configured model has no catalogued price under this provider
    (`eulen.accounts.pricing.readiness`), so a mismatch here is a failed deploy rather than a
    student charged at a guess. The models the gateway account serves price under
    `model_gateway_provider` instead."""

    inference_service_tier: str = "standard"
    """The tier half of every price key, for both provider accounts.

    Neither account offers a tier on the wire, so nothing requests one. It stays part of the
    key so that a tier a future contract introduces, changed here without a catalogued price
    for it, fails at startup instead of repricing every call silently."""

    inference_context_window_tokens: int = Field(default=1_048_576, gt=0)
    """The prompt + output window `inference_model` is served with (§8, §20.5).

    **Configuration because the model is configuration** (§9.1): the identifier on the wire
    changes with the provider's catalogue, and a window that stayed behind would be a number
    about a model nobody is calling. The default is the served model's published declaration —
    DeepSeek's `GET /models` states `context_window: 1048576` for `deepseek-flash`
    (`eval/launch/deepseek_pricing.json`) — against a 262,144-token budget, so Eulen's own
    assembly is nowhere near it.

    **What reads it is a *refusal's* classification, not a budget.** A 4xx whose request this
    process measured as larger than this window is an overflow whatever the provider's wording
    says (`inference.client._refusal_of`), which is the one part of that classification that
    does not depend on a third party's phrasing. `tests/eulen/inference/test_live_provider.py`
    checks this number against the catalogue's own declaration, so a window that drifts on
    either side is a red test rather than a silently wrong cause in a log."""

    # -- Reasoning levels: what the served model supports (§9.5) ------------------------

    inference_reasoning_levels: list[str] = Field(
        default_factory=lambda: ["none", "low", "high", "max"]
    )
    """The thinking levels the served model accepts, least to most intensive — exactly the
    set a student can choose from, and exactly the values sent as `reasoning_effort`.
    **[DECIDED — founder, 2026-11-07]**

    **The provider decides the set, not a fixed Eulen ladder.** Models change quickly, and a
    ladder written for one model either sends values the next one silently aliases or hides
    levels it supports. DeepSeek's `deepseek-flash` accepts `none`, `low`, `high` and `max`
    and quietly runs `medium` and `xhigh` as `high`, so neither is listed: an option that
    behaves like another one would be a dial that lies. A model change is a change to this
    list, and nothing else in the product names a level.

    Order matters: it is how a tier's ceiling (`entitlements.ReasoningCeiling`) and the
    capabilities endpoint read "more intensive". Readiness compares the set with the
    provider's own `GET /models` `effort.supported_levels` (`InferenceClient.probe`), which
    does not list `none` because `none` is how thinking is switched off rather than an
    effort, so `none` is exempt from that comparison."""

    inference_default_reasoning_level: str = "high"
    """The level a student starts at, and the one a stored level the served model no longer
    supports resolves to (§9.5). `high` is DeepSeek's own `effort.default_level` for
    `deepseek-flash`. **[DECIDED — founder, 2026-11-07]**"""

    inference_internal_reasoning_level: str = "low"
    """The level Eulen's own calls run at — the router, the memory judge and titling, which
    no student chooses (§9.5, §32.34), and the background work a student caused but does not
    set a level for: agent tasks, the weekly recap, card generation and drafting.

    `low` is the least intensive level that still thinks, which is what these calls ran at on
    the wire before the ladder became provider-driven."""

    inference_max_output_tokens: dict[str, int] = Field(
        default_factory=lambda: {"none": 16_000, "low": 16_000, "high": 96_000, "max": 128_000}
    )
    """The hard output bound a call at each reasoning level carries as `max_tokens` (§9.5,
    §18.5). Every listed level needs one; startup refuses a level without it.

    Every call carries `max_tokens`, so every call's cost has a ceiling
    (`eulen/accounts/pricing/bounds.py`; §18.1, §18.5).

    - `low` **16,000 [DECIDED — 2026-09-27]**, sized from the largest internal outputs
      measured (router 5,685; memory judge 3,125; title 1,679 — `eval/economics/calls.jsonl`).
    - `high` **96,000** and `max` **128,000 [DECIDED — founder, 2026-11-05]**, the bounds the
      same wire efforts carried before (largest measured 26,788 and 35,358,
      `eval/thinking/`).
    - `none` **16,000 [DECIDED — founder, 2026-11-07]**: without thinking the output is the
      answer alone, so the internal rung's bound is generous for it.

    **The route reports reasoning inside `completion_tokens`, and it does not always hold the
    total inside `max_tokens`** (`eval/thinking/runs/primary.jsonl` holds one turn that went
    past its cap with an answer that ends normally). An overrun is logged with both numbers
    where the turn closes (`TurnRunner._finish`), and the generation row keeps the provider's own
    count. A generation the route stops for room ends with `finish_reason = "length"`, and the
    turn is then `truncated`, never `complete` (`eulen/chat/models.py`), with the student
    charged exactly what was generated (§18.5).

    Measured on the previous provider's route; DeepSeek's own maxima have not been measured
    yet, and its documented ceiling is 393,216."""

    inference_max_output_tokens_router: int = Field(default=4_096, gt=0)
    """The router's own output bound (§10.2), tighter than its level's entry in
    `inference_max_output_tokens`. **[DECIDED — founder, 2026-10-22]**

    The router shares the internal level with the memory judge and titling, whose cap is
    16,000. The router's answer is a short JSON object. Across the 811 cases `tools.router_eval`
    measured after the 2026-10-22 instruction revision, the longest was 1,199 tokens. Before
    that revision, about 1 router call in 125 ran away: 9 of 1,157 recorded calls generated
    to 16,000 tokens, and the turn waited 160 to 415 s before falling back to unclassified
    retrieval (`eval/router/`, `eval/papers/free-stack-v2/router-*.jsonl`). At 4,096, 3.4
    times the longest healthy answer, no healthy call is cut, and a runaway costs its turn
    about 40 to 100 s rather than minutes. It still falls back, as before. The memory judge
    and titling keep 16,000."""

    # -- The model gateway: every model that is not the served chat model (§9.1) --------

    model_gateway_base_url: str | None = None
    """The OpenAI-compatible root of the account that serves every model besides
    `inference_model` — text embeddings, transcription, the visual embedder and the reranker:
    `https://openrouter.ai/api/v1`. **[DECIDED — founder, 2026-11-06]**

    A second account rather than a second path on the first, because the chat model is
    served by its own lab directly and that lab serves nothing else Eulen needs. Configuration,
    never hardcoded (§9.1); absent means none of those models is reachable, and each one's
    stage reports itself not configured (§32.44)."""

    model_gateway_api_key: str | None = None
    """The gateway's credential, resolved per request from this reference and never named in
    an error (§9.3, §21.1)."""

    model_gateway_provider: str = "openrouter"
    """Who bills the gateway's models: the provider half of their price keys in
    `eulen/accounts/pricing/catalog.toml` and the spend-fuse account they count against
    (§18.3, §18.9). Named rather than inferred, for the reason `inference_provider` is."""

    embedding_model: str | None = None
    """The gateway-served text embedding model, dimension ceiling 2000 (§32.14):
    `qwen/qwen3-embedding-4b`, requested at the schema's 1,024 dimensions.
    **[DECIDED — founder, 2026-11-06]**"""

    inference_request_timeout_seconds: float = Field(default=1_200.0, gt=0.0)
    """How long one provider call may take before it is a timeout (§20.5).

    A timeout is a provider failure: the turn fails honestly with a retryable state and
    the credit reservation is released, never a student charged for a call that did not
    answer.

    **1,200 seconds [DECIDED — founder, 2026-11-05], doubled from 600.** The measurement
    behind 600 stands: this field read 120, and `eval/thinking/` replaced that estimate
    with 504 real academic turns at every reasoning effort the route accepts. Doubling it
    does not re-derive that; it widens the ceiling the measurement set, so that the bound
    clears every arm rather than the default's p99.

    **A streamed turn was never the exposure.** `httpx2` reads this as the gap *between*
    bytes, and a generation that keeps emitting never trips it. Three paths call
    `complete` rather than `stream` at the student's own effort, and for those it bounds
    the whole call: §10.12's corrective regeneration, Council's takes and synthesis, and
    Deep Research's plan and synthesis.

    At the production default (wire `high`, **[DECIDED — founder, 2026-09-20]**) a
    turn's measured latency runs p50 111 s, p90 271 s, p95 401 s, p99 601 s, worst 657 s.
    **120 seconds sat below the median of the very calls it bounded** — 49% of turns at
    that effort ran past it — so a grounded turn whose citations failed verification was
    likelier than not to spend `inference_max_retries` x 120 s achieving nothing before
    §10.12 degraded it to an uncited answer. The student waited longer and got the worse
    of the two outcomes, and nothing about it looked like a fault.

    600 covered p99 of that distribution and would have failed 1 of the 72 measured turns
    at the default. 1,200 clears the worst turn of every arm a dial reaches — 657 s at
    wire `high` (the Medium dial) and 874 s at wire `max` (the High dial) — so no call
    this product makes at a student's effort is bounded below what it was measured to
    take. Re-derive it from `eval/thinking/statistics-primary.json` if the default effort
    ever moves: the distribution is a property of the level, not of the route."""

    inference_max_retries: int = Field(default=2, ge=0)
    """Provider-side retries on a transient failure, before the turn fails (§20.5).

    §18.9's Group B classifies the retry as **platform cost**: a student is not charged
    for Eulen retrying its own provider. Only an attempt that certainly cost nothing is
    retried — a `429`, a `5xx`, a connection that could not be opened (`client.may_retry`).
    One whose connection was lost after the request left may have been billed, so it ends
    the call and is recorded at its bound (§32.108)."""

    inference_stream_deadline_seconds: float = Field(default=1_800.0, gt=0.0)
    """A total bound on one streamed generation (§20.5), which nothing else provides.

    `inference_request_timeout_seconds` reaches the SDK as a single float, which `httpx2`
    spreads across connect, read, write and pool. For a stream, `read` is the gap between
    bytes — so a generation that keeps emitting **has no total bound at all**, and
    §20.5's honest-failure path can never fire however long it runs.

    Not hypothetical. During `eval/thinking/`'s sweep one `max` turn streamed for **26
    minutes** and an `xhigh` turn for 17, with bytes arriving throughout. From outside the
    process a very slow generation and a silently stalled stream are indistinguishable,
    and the consequence for a student is the same either way: an answer that never
    arrives and never fails.

    **This is the fallback, and what it falls back for.** 1,800 seconds
    **[DECIDED — founder, 2026-11-05]**, from 900. It bounds a streamed call whose level has
    no deadline of its own in `inference_stream_deadline_seconds_by_level` — today `none` and
    `low`, whose 16,000-token bounds need 356 s at the rate below, so the fallback is a bound
    on a stall rather than on their length. `InferenceClient.stream_deadline` is where the two
    are resolved.

    **Why a level gets its own number.** The bound exists to fail a generation the product
    would not have finished, not to fail one it would have. One value cannot do that once the
    output bounds differ by 8×: at 900 s the slowest measured `max` turn finished **26
    seconds** inside it (worst 874 s, `eval/thinking/` §3.5), so the longest honest answer at
    that level was one provider hiccup from being cut off. Each level's deadline is derived
    from its own bound at **45 output tokens a second** — the slow end of the 45 to 60 that
    sweep measured — with a **12.5% margin**, rounded up to the nearest 100 seconds: 96,000 →
    2,400, 128,000 → 3,200. So a level's bound can always be filled before its deadline fires.

    A turn that exceeds its deadline fails as `ProviderTimeoutError`: §20.5's retryable state,
    the reservation released, the student charged nothing. That is the outcome
    `EULEN_COMPETITIVE_LANDSCAPE.md` says students forgive; a silent stall is the one they do
    not."""

    inference_stream_deadline_seconds_by_level: dict[str, float] = Field(
        default_factory=lambda: {"high": 2_400.0, "max": 3_200.0}
    )
    """The streamed bound for each reasoning level that carries one of its own, in seconds
    (§20.5). **[DECIDED — founder, 2026-11-05]** for `high` and `max`, from their output
    bounds on the arithmetic `inference_stream_deadline_seconds` records. Every key must be a
    level in `inference_reasoning_levels`; a level absent here takes the fallback.

    The 45-tokens-a-second rate was measured on the previous provider's route. DeepSeek's own
    throughput has not been measured yet."""

    inference_max_concurrency: int = Field(default=400, ge=1)
    """§20.2's bounded concurrency semaphore. **400 [DECIDED — founder, 2026-11-07]**.

    DeepSeek counts concurrency per account, whichever key is used, and documents
    **2,500** concurrent requests for `deepseek-flash`; a request counts from when it is sent
    until its response completes, and one over the limit is answered `429`
    (`eval/launch/deepseek_api_contract.json`). The provider's number is a ceiling, not an
    operating point, and 400 is kept below it on the backend's own evidence (re-evaluated
    2026-12-15): the bound sets the interactive replica count (`interactive_worker_max_jobs`,
    `OPERATIONS.md`), so raising it raises standing cost for demand that load queues safely
    anyway (§20.1); Redis, one core, carried ~52k commands/s at 76% with ~200 streams in flight
    (`eval/launch/capacity_sim/REPORT.md` §4), so it saturates long before 2,500; and the
    account's limit is shared with every evaluation and CI run that uses the same account.
    Raise it when admission's own queue shows sustained waiting at 400, together with the
    replicas and Redis headroom that number needs.

    Enforced in Redis rather than per process, because the bound belongs to the provider
    and `api` scales horizontally (§30.1): a per-process semaphore under N replicas is
    an N-times-larger bound that changes whenever the platform scales, which is not a
    bound. Load beyond it is **absorbed by queueing, never a hard failure** (§20.1)."""

    inference_admission_aging_seconds: float = Field(default=30.0, gt=0.0)
    """§32.59's wait-time aging, as the one number the mechanism needs.

    Admission orders waiting requests by a **virtual deadline** — arrival instant plus a
    per-class offset — so a Standard-class request's effective priority rises with wait
    time by construction rather than by a timer that could be forgotten. This value is
    Standard's offset and the ceiling it buys: an Idle request outranks any Max
    request arriving more than 30 seconds after it, and any Plus request arriving more
    than 15 seconds after it (Plus takes half the offset, Pro none).

    **[DECIDED — founder, 2026-08-24]** Without aging, "priority queue" degrades into
    "Idle does not work during exam week", which is a different product from the one
    that was decided (§32.59). Priority still affects **queue position only** — never
    capability, never reasoning quality, never tool availability (§20.2)."""

    context_budget_tokens: int = Field(default=262_144, ge=1)
    """§8.1's shared context budget, in tokens — what the assembler allocates against.

    **262,144 — the full 256K ceiling. [DECIDED — founder, 2026-08-25]** §8.1 fixes the
    effective window at exactly 256K as a deliberate conservative floor beneath the served
    model's own 1,048,576-token window, and §33.1 item 3 names *a lower practical budget*
    as the safe default until the load test measures throughput and latency at that
    operating point. The decision was to operate at the ceiling rather than beneath it.

    **The measurement now exists** (§33.1 item 3, `eval/launch/load_test_256k/`, 2026-09-30).
    At this estimate — provider counted 257,180 — 200/200 streamed requests succeeded with
    zero failures (100 at concurrency 1, 100 at 8), TTFT p50 ≈12 s and far inside the 600 s
    timeout this was measured under (1,200 s since 2026-11-05,
    `inference_request_timeout_seconds`), so the ceiling is practical and the earlier gap §20.4
    named is closed for the input point. Eulen's estimator over-counts the provider by a
    stable ~1.94%, inside §8.7's tolerance and in the safe direction. It remains a variable so
    the value moves with a configuration change rather than a release. §20.2's semaphore size
    is a separate question, settled by decision rather than by any run — it is the provider's
    documented per-model limit; see `inference_max_concurrency`.

    One shared total, never per-layer allocations (§8.1). What happens when it binds is
    §8.4's strict priority order, and region A is never what gives.
    """

    inference_attachment_byte_budget: int = Field(default=262_144, ge=1)
    """§9.3's byte budget on accumulated attachment payload, in bytes of UTF-8.

    When a thread's attachments exceed it, the **oldest are replaced by an explicit
    model-visible placeholder rather than the request hard-failing** — a long thread with
    many attachments degrades, it does not stop working.

    256 KiB, which is roughly 64K tokens of English prose against the model's 256K
    ceiling (§8.1): large enough that no realistic single question is truncated, small
    enough that attachments cannot crowd out the message surface on their own. It is a
    **wire-layer guard, not the context budget** — Phase 6's assembler applies §8.4's
    priority-ordered truncation over the whole request on top of this."""

    # -------------------------------------------- retrieval & grounding (§10) — P7 ---

    retrieval_top_k: int = Field(default=8, ge=1)
    """How many passages may ground one turn (§10.5's `top k`, §8.4 priority 4).

    A cap on the *selection*, not a consequence of the budget running out — the same
    discipline §11.5 applies to memory, for the same reason: passages that arrive because
    there was room are passages nothing decided to include. Eight is the working figure
    §10.13's harness tunes; it is also the count at which the course books and the student's
    own files are enough for §10.1.1's hierarchy to ask nothing outside, because a turn with
    eight relevant passages has been satisfied. A question the router sends to the web is the
    exception (§32.161). A quarter of it is what a source that found something is sure of, or
    has room for (`retrieval.SHARE`)."""

    retrieval_candidate_limit: int = Field(default=50, ge=1)
    """How many candidates the hybrid arms produce before the cross-encoder (§10.5).

    Fifty, against §10.5's diagram of the rerank stage as "top ~40 → top k": the forty there is
    `retrieval_rerank_candidates`, the bound on what the model is asked to score, and this is
    the number each arm is asked for *before* that bound is applied (`ranking.rank`). The
    reranker is the stage that earns its cost by *removing* passages, so the number in front of
    it is what decides how much it has to work with — too few and the rerank cannot recover a
    passage the lexical and vector arms ranked badly, too many and CPU milliseconds become CPU
    seconds on every grounded turn. **Each arm returns the count it is asked for**:
    `ranking._scan_until_the_limit` exists because the filtered HNSW scan answered forty of the
    fifty for it (`docs/evaluations/tessera/EVALUATION.md` F1)."""

    retrieval_rung_ceiling: int = Field(default=5, ge=1)
    """How many of §10.1.1's rungs one turn may actually consult.

    Five, which is every one (founder, 2026-12-25, §32.148). It was three, and the student's
    course books and own files are always searched, so a question that needed papers never
    reached the web however little had been found. What bounds the walk now is what the turn
    needs: the outside sources are not asked once the first two hold `retrieval_top_k`
    passages, and the deadline below bounds them all. Lower this to ask fewer: the outside
    sources are asked together, so the places left go to them by priority before any answers,
    and the web, the last, is the first to lose its own. A skipped rung is recorded with its
    reason (§10.11)."""

    retrieval_descent_timeout_seconds: float = Field(default=8.0, gt=0.0)
    """The wall-clock deadline of one walk down the hierarchy, in seconds.

    The other half of §10.1.1's bounded descent. The course books and the student's own files
    are asked first; every outside source is then asked at the same time, each with all of what
    is left, so a slow one takes nothing from another (§32.161). A rung that has not answered by
    the deadline reports `error` — never `empty`, which would be a false statement about the
    student's coursework (§10.11). Eight seconds sits under the provider call it precedes rather
    than doubling a turn's latency.

    A walk that found next to nothing is followed by one more attempt, in other words, with a
    bound of its own (`retrieval.SECOND_ATTEMPT_SECONDS`, five seconds), so the longest a turn
    waits is the two together."""

    retrieval_relevance_floor: float = Field(default=0.42, ge=0.0, le=1.0)
    """The relevance beneath which a candidate is not a result at all (§10.11).

    Without a floor, `empty` becomes unreachable: a vector index answers every query with
    *something*, and a rung that always returned its worst matches would satisfy the
    descent at rung one and never fall through. The floor is what makes "consulted, and
    genuinely nothing matched" a state the pipeline can reach.

    **It governs `ranking.relevance` — the corpus rungs' absolute claim per candidate**,
    the weighted arms on absolute scales: the lexical arm's corpus-rarity-weighted coverage
    of the query's terms and the vector arm's raw cosine. It deliberately does not govern
    `ranking.blend`'s score, which is normalised within the candidate set: a set-normalised
    number cannot say whether a match is good — its best hit is `1.0` whatever it matched —
    and a floor beneath it admitted everything. Measured on `eval/gold/v2`, the old basis
    rejected 0 of 211 unanswerable pairs at `0.05`, so the descent never fell through to
    the academic and web rungs at all (Phase 2.1).

    **0.42, derived rather than chosen** (`tools/relevance_floor_eval.py`,
    `eval/launch/relevance_floor.json`): the largest floor that still grounds at least 95%
    of the labelled pairs in *both* languages on the hybrid pipeline — 0.952 Arabic, 0.991
    English at this value — which buys fallback on 0.857/0.925 of the pairs whose own
    document is excluded. The ≥95% rule guards the grounding side because the gold set's
    title-queries share vocabulary with their passages and real student phrasing does so
    less; the perfect-grounding operating point (0.28) and the equal-rates point (0.46)
    are recorded beside it in the evidence, and moving this default means re-deriving
    against that record, not retuning by feel. **Confirmed by the founders, 2026-10-18**, on
    the per-hundred-pairs trade the same evidence states (`reconciliation.trade_off`) —
    including the two Arabic grounding numbers it reconciles: 0.952 is this, the production
    rung; 0.819 is the same criterion on §11.6's degraded one-armed rung, which the gold
    manifest's own floors gate instead. The visual arm's single cosine arm is
    governed by the same number (`ranking.rank_pages`).

    The external rungs take no floor: the academic rung's spine is a
    reciprocal-rank sum of about `1/60`, whose units are not a threshold anybody could set,
    and both external rungs are bounded instead by the provider's own limit and the rung's
    `wanted` cut."""

    retrieval_reranker_model: str | None = None
    """The cross-encoder §10.5's rerank stage runs, or absent (§32.44).

    **Unset means the stage does not run** — the same "configuration is not availability"
    state every optional collaborator in this file keeps. The four stages in front of it have
    already produced a real ordering — the two hybrid arms, the silo boost and §10.7's
    credibility refinement — so an absent reranker degrades ordering rather than removing
    grounding, and the turn records that it did not run.

    **Hosted, on the model gateway.** A multilingual cross-encoder on the request host's own
    CPU costs about **2 400 ms per candidate** (`eval/launch/free_stack_rerank.json`): ~25 s at
    ten candidates and **~93 s at this file's forty**, against the eight-second descent the rung
    runs inside. With `model_gateway_base_url` set, the stage posts to the gateway's
    `/rerank` route (`rerank.HostedReranker`); without it, a configured model runs on the
    local CPU path (`retrieval_reranker_type`).

    **The selected model is `cohere/rerank-5-fast`** [selected 2026-11-07, desk evaluation]:
    multilingual with Arabic named among its focus languages, a 32,768-token context, and billed
    per input token at $0.02 per million — the same billing shape the stage was built for. The
    Qwen3 reranker the stage used before is not served on the gateway at its size, and the
    gateway's 8B Qwen3 reranker costs ten times as much. An English-only cross-encoder scoring
    Arabic pairs would score noise, which is worse than the fused order it replaced because it
    would look like a ranking. **Activated 2026-11-10 (§32.109).** On the 211-pair gold set it
    raised nDCG@10 by 0.048 pooled and 0.100 in Arabic and left English unchanged (-0.004, interval
    -0.045 to +0.039), and forty documents answered in 0.56 s at worst, well inside
    `retrieval_reranker_timeout_seconds` (`eval/reservations/activation/`).

    A billed rerank is charged to the action that asked for it, with the `reranking` compute
    purpose; one with no triggering action is Eulen's (§18.9, §32.83)."""

    retrieval_reranker_timeout_seconds: float = Field(default=5.0, gt=0.0)
    """The longest one rerank call may take before the stage keeps the produced order — a
    ceiling; each call is also bounded by what its rung has left (`rerank.bounded`).

    **Five seconds, because that is what the route takes.** Measured on production-shaped
    payloads, forty documents take 1.3 s at the median and up to 4.8 s, and none of 80 calls took
    longer (`eval/launch/rerank_latency.json`). The earlier three seconds rested on "a warm GPU
    answers the whole shortlist in tens of milliseconds", which this route does not, and it kept
    the unreranked order on 21 of 106 English turns of the 2026-10-20 gold generation.

    **The rung's deadline is what makes a longer ceiling safe.** The reranker runs inside one
    rung's own timeout, so a slow endpoint must degrade the *ordering* — which `rerank.py` does on
    every failure path — rather than consume the rung's deadline and turn a quality stage into a
    retrieval `error`. Every caller passes its deadline, so the stage uses the time the descent
    already allows and never extends it."""

    retrieval_reranker_max_retries: int = Field(default=2, ge=0)
    """Retries on a transient rerank failure (429, 500, 502, 503, 504) before the stage keeps the
    produced order — the same retryable set and posture `VisualEmbeddingClient` uses, because it is
    the same provider account and the same failure modes, and a rerank that fails must cost the
    ordering rather than the answer (§10.5)."""

    retrieval_reranker_hedge_seconds: float | None = Field(default=1.5, gt=0)
    """How long a hosted rerank request may go unanswered before one duplicate is sent, and
    whichever answers first is used (`rerank.HostedReranker._post`); `None` sends none.

    Rerank latency is the provider's, not the payload's. In the 2026-10-22 replay of the gold
    turns, two-document reranks ran from 0.4 s to the 5 s ceiling, and the same small call took
    0.31 s at the median on a warm connection. 1.5 s sits above the warm p90 (0.54 s) and the
    cold p90 (1.18 s), so a duplicate goes out on about a fifth of calls. Simulated over the
    replay's latencies, it cuts five-second outcomes about tenfold. The order is unchanged."""

    retrieval_rerank_candidates: int = Field(default=40, gt=0)
    """How many candidates the rerank stage is asked to score, at most (§10.5).

    The bound that stops the stage costing the most per candidate from being the one given the
    least bounded input. The list it cuts from is the *ranked* one — the corpus rung's blended
    order, the external rungs' fused order — so what is discarded is what the ranking already put
    lowest, and forty is comfortably inside what one hosted rerank call answers. Applied by both
    callers: `ranking.rank` for the corpus rungs and `candidate_ranking.rank` for the external
    ones, and inert while no endpoint is configured."""

    retrieval_rerank_candidates_arabic: int = Field(default=40, gt=0)
    """The same bound for an Arabic question's academic rung, in passages.

    A separate number because the evidence is: reranking a deeper shortlist helped Arabic questions
    and not English ones (`FREE_STACK_ENRICHMENT_PREREGISTRATION.md` §7), and one setting for both
    would be wrong for one of them. Read by the academic rung alone; the corpus rungs' and rung 4's
    ceiling stays `retrieval_rerank_candidates`."""

    retrieval_reranker_type: str | None = None
    """Which `rerankers` backend loads `retrieval_reranker_model` on the **local** CPU path.

    Consulted only when `model_gateway_base_url` is unset and a model is configured:
    `rerank.build` then constructs the in-process `CrossEncoderReranker` through the `rerankers`
    library, which needs a transformer runtime on the request host and, per the measurement
    above, hardware that can finish inside the budget. Absent lets the library infer the backend
    from the identifier."""

    # ------------------------------------------- book-library visual ranking (§10.5) ---
    # §33.1 item 5: confirmed on an independent corpus
    # (`eval/pixel/confirmatory-v1/PREREGISTRATION.md`) after first appearing on the
    # discovery corpus (`eval/pixel/books-v1/report.json`), with the previous model. See
    # `eulen/knowledge/library.py`'s `VisualPageSource` for how this degrades to the
    # existing hybrid ranking when unconfigured or unavailable.

    visual_embedding_model: str | None = None
    """The vision-language document embedder for book-library page ranking, or absent. Served
    on the model gateway's `/embeddings` route (`VisualEmbeddingClient`).

    **Absent means the book library ranks exactly as it did before this feature existed**
    — the same "configuration is not availability" honesty §32.44 applies to the reranker
    and the text embedding model.

    **The selected model is `cohere/embed-5-fast`** [selected 2026-11-07, desk evaluation]: it
    embeds text, images and interleaved page image and text in one space, is built for PDF
    pages, covers 100+ languages with Arabic among them, and returns the 2,048 dimensions the
    page-vector column already holds (`knowledge.models.VISUAL_EMBEDDING_DIMENSIONS`). The model
    the feature was first confirmed with is served on the gateway only as a free variant, with a
    free tier's rate limits and no production terms. **Activated 2026-11-10 (§32.109)** after
    `eval/pixel/confirmatory-v1/` was re-run on this model (`eval/reservations/activation/`).
    §28's licensing register carries the model's terms."""

    visual_embedding_image_long_side: int = Field(default=1536, gt=0)
    """The largest side a rendered page is sent at, in pixels — unchanged from the
    confirmed experimental configuration (`tools/pixel_retrieval.py:IMAGE_LONG_SIDE`).
    The model tiles into at most six 512-pixel tiles plus a thumbnail, so detail beyond
    this is discarded by the model itself; sending more would be bandwidth, not signal."""

    visual_embedding_jpeg_quality: int = Field(default=90, ge=1, le=100)
    """JPEG quality for a rendered page before it is sent, unchanged from the confirmed
    experimental configuration (`tools/pixel_retrieval.py:JPEG_QUALITY`)."""

    visual_embedding_page_text_characters: int = Field(default=8_000, gt=0)
    """How much of a page's own extracted text accompanies its image in the confirmed
    `visual_text` formulation, unchanged from the experiment
    (`tools/pixel_retrieval.py:PAGE_TEXT_CHARACTERS`). The model's context is 10,240
    tokens and an image costs about 1,800; this keeps the input inside context for the
    longest Arabic pages without truncating a typical one."""

    visual_embedding_request_timeout_seconds: float = Field(default=60.0, gt=0.0)
    """How long one page- or query-embedding call may take. Shorter than
    `inference_request_timeout_seconds` because this is a single-image embedding
    request, not a long-reasoning chat completion — the two calls have different latency
    profiles and a shared timeout would be tuned for the wrong one either way."""

    visual_embedding_max_retries: int = Field(default=3, ge=0)
    """Retries on a transient failure (429, 500, 502, 503, 504) before the call is
    reported unavailable — mirroring `tools/pixel_retrieval.py:VisualClient.embed`'s own
    retry-with-backoff, which is what both experimental runs actually measured under."""

    visual_embedding_ingest_concurrency: int = Field(default=8, ge=1)
    """Bounded concurrency for the batch ingestion path's page-embedding calls, mirroring
    `tools/pixel_retrieval.py:CONCURRENCY`. Unbounded fan-out over a book's hundreds of
    pages would be the one difference between "the confirmed experiment's shape" and
    "a burst that trips the provider's own rate limit"."""

    visual_embedding_query_timeout_seconds: float = Field(default=2.0, gt=0.0)
    """The share of the book-library rung's own deadline (`retrieval_descent_timeout_seconds`)
    a query-time visual embed call may spend before `VisualPageSource` gives up and falls
    back to the existing hybrid ranking with whatever budget remains.

    **Deliberately short relative to the descent's 8-second default**, because this call
    happens *inside* one rung's own timeout rather than being the whole descent's budget:
    a slow visual embed must still leave time for the fallback within the same rung,
    never mind the four rungs that may follow it. §10.1.1's shared deadline is what this
    number protects."""

    router_cache_seconds: int = Field(default=300, gt=0)
    """How long one routing classification is reused, per (thread, the message above, normalised
    turn) (§10.2), so a resend or a regenerate does not re-pay for classification. Five minutes
    covers a student pressing regenerate or sending a message again; the same words after another
    answer are classified again whatever this is."""

    retrieval_text_search_config_en: str = "english"
    """The Postgres text-search configuration the lexical arm lexes English with (§10.5).

    Configuration rather than a literal in the query, so a deployment that installs a
    better dictionary adopts it without a release. Ships with stock PostgreSQL, so it is
    not an extension dependency (§32.67)."""

    retrieval_text_search_config_ar: str = "arabic"
    """The same, for Arabic — and a separate variable rather than a shared one (§10.5,
    §22.1).

    §10.5 is explicit that "lexical scoring behaves differently under Arabic morphology",
    and §22.1 makes the two languages equal: a BM25 arm running English stemming over
    Arabic text is an arm that does not rank. One variable for both would make an Arabic
    regression invisible in exactly the way §10.13 scores per language to prevent."""

    # --------------------------------------------------------- billing (§19) — P4 ---

    billing_provider: Literal["stripe", "dodo"] = "stripe"
    """Which payment processor this deployment uses: Stripe or Dodo Payments (founder,
    2026-12-31, §19.1). Both are supported and exactly one is in use: its checkout, its portal
    and its webhook path are the ones served, and the other's variables are used for nothing, so
    both sets can stay configured and this one value moves a deployment between them.

    The identifiers on file (`subscriptions.stripe_customer_id` and the rest) are the ones of
    whichever processor wrote them, and the other does not know them. Changing this on a
    deployment that already has paying customers is therefore an operator's procedure, not only
    an edit (`OPERATIONS.md`, *Changing the payment processor*)."""

    stripe_secret_key: str | None = None
    """Stripe API key. Required in production while `billing_provider` is `stripe`, where
    Stripe is the sole source of truth for money (§19.1, §19.2)."""

    stripe_webhook_secret: str | None = None
    """Signing secret for `stripe.Webhook.construct_event`. Required in production while
    `billing_provider` is `stripe`: an unverified webhook is an unauthenticated write to
    entitlement state (§19.2)."""

    stripe_api_base: str | None = None
    """Where the Stripe client sends its API calls, in place of Stripe's own address — for a
    test stand-in that speaks the calls the gateway makes, so the billing flows can run end to
    end without reaching Stripe (eulen-frontend `docs/design/21-plans-usage-billing-architecture.md`
    §16.3). Unset, the client uses Stripe's address.

    **Refused at startup in production** (`config/production.py`): a deployment sending its
    secret key and its students' payments to any other address is the failure this exists only
    to simulate."""

    stripe_price_plus_month: str | None = None
    """Stripe price id — Plus, monthly (§19.2)."""

    stripe_price_plus_year: str | None = None
    """Stripe price id — Plus, annual. Annual ships at launch and is the default toggle
    position (§19.2)."""

    stripe_price_pro_month: str | None = None
    """Stripe price id — Pro, monthly (§19.2)."""

    stripe_price_pro_year: str | None = None
    """Stripe price id — Pro, annual (§19.2)."""

    stripe_price_max_month: str | None = None
    """Stripe price id — Max, monthly (§19.2)."""

    stripe_price_max_year: str | None = None
    """Stripe price id — Max, annual (§19.2)."""

    stripe_price_overage_credits: str | None = None
    """Stripe price id for an overage credit purchase (§18.7)."""

    dodo_payments_api_key: str | None = None
    """Dodo Payments API key. Required in production while `billing_provider` is `dodo`, where
    Dodo Payments is the sole source of truth for money (§19.1, §19.2)."""

    dodo_payments_webhook_key: str | None = None
    """Signing secret of the Dodo Payments webhook endpoint. Required in production while
    `billing_provider` is `dodo`: an unverified webhook is an unauthenticated write to
    entitlement state (§19.2)."""

    dodo_payments_metadata_secrets: str | None = None
    """The secret Eulen signs the account on a Dodo Payments checkout with, and two separated
    by `|` while one replaces the other: the first signs, every entry verifies. Any random
    string of 32 characters or more. Required in production while `billing_provider` is `dodo`.

    A key of its own because the processor's cannot do this job. Every Dodo product has a
    public payment link that takes metadata from its address, so the account a payment names
    is something a buyer can type; only a subscription or payment carrying this signature is
    acted on (`billing.dodo_events`). It is carried by every subscription for as long as that
    subscription lives, so an entry is removed only once nothing signed with it still renews —
    removing it sooner disowns those subscriptions, and their renewals and cancellations stop
    reaching the plan."""

    dodo_payments_environment: Literal["live_mode", "test_mode"] = "live_mode"
    """Which Dodo Payments environment the API key belongs to. The two are separate hosts, and
    a key is accepted only by its own; `test_mode` moves no money."""

    dodo_product_plus_month: str | None = None
    """Dodo Payments product id — Plus, monthly (§19.2). A Dodo product carries its one price,
    so a product id stands where a Stripe price id does."""

    dodo_product_plus_year: str | None = None
    """Dodo Payments product id — Plus, annual (§19.2)."""

    dodo_product_pro_month: str | None = None
    """Dodo Payments product id — Pro, monthly (§19.2)."""

    dodo_product_pro_year: str | None = None
    """Dodo Payments product id — Pro, annual (§19.2)."""

    dodo_product_max_month: str | None = None
    """Dodo Payments product id — Max, monthly (§19.2)."""

    dodo_product_max_year: str | None = None
    """Dodo Payments product id — Max, annual (§19.2)."""

    dodo_product_overage_credits: str | None = None
    """Dodo Payments product id for an overage credit purchase (§18.7): a one-time product."""

    institutional_card_fallback_enabled: bool = False
    """Whether §19.6's personal-card fallback may charge a student when their seat ends.

    **Off until a Stripe test-mode run has proven it** (founder, 2026-10-22, §32.101). It is
    the one path on which this backend moves money on its own initiative — an off-session
    charge against a card the student saved — and nothing in this repository can reach
    Stripe to prove it end to end. While off, the consent route answers
    `billing_unavailable`, the seven-day notice uses the pause wording, and every seat that
    ends takes §19.5's pause; everything else about the seat lifecycle runs regardless.

    It is Stripe's alone: Dodo Payments saves no card without a purchase, so under
    `billing_provider` `dodo` this has no effect and a seat that ends pauses.
    Turning it on is the founder's call, not a deploy's."""

    # ------------------------------------- entitlements & metering (§18) — P4 ---
    #
    # **A credit is $0.001 of cost, fixed** (`eulen.accounts.pricing.units.CREDIT_USD`, founder
    # decision 2026-09-27). What a student is charged is what their action cost at the
    # catalogued price of whatever served it (`eulen/accounts/pricing/catalog.toml`), so there
    # are no action weights here and no price: a model or a price change moves a catalog entry,
    # never this file. What remains is policy — how large each window is, how many actions
    # may run at once, how much company-side failure one student can cause Eulen to absorb.
    #
    # §18.1 still holds: these are configuration read from one source, never literals at a
    # call site. They are environment-settable so an operator can move one without a release;
    # the defaults are the decided values, and `tests/config/test_worst_case.py` fails if a
    # combination of them breaks the founder's worst-case bound.

    overage_price_multiplier: float = Field(default=1.4, ge=1.0)
    """Markup on `CREDIT_USD` at which purchased credits are sold (§18.7). **[DECIDED]**

    1.4x, so a purchased credit sells for $0.0014 and costs $0.001 to consume: a fixed
    28.57% margin on every one, with the payment processor's fee borne by the buyer
    (`eulen.billing.service`, founder decision 2026-09-27). It is the divisor that turns a
    Stripe purchase into a credit grant, which is why it lives here rather than being
    re-derived at the call site."""

    # -- General pool: text, attachments, Council, Deep Research (§18.1, §18.2) --------
    #
    # **[DECIDED — founder, 2026-11-08, §32.107]** Emptying every window of a 31-day period
    # that began with them full costs at most what a paid plan's ceiling leaves for usage,
    # at its lowest revenue: `7.2 × (general_5d + web_search_5d + absorbed_5d) × $0.001`. Each
    # 5-hour capacity is the 5-day one over 3.25, rounded down (`EULEN_UNIT_ECONOMICS.md`
    # §10.3's decided ratio). The windows shape use; `eulen.accounts.cost_ceiling`'s gate is the
    # guarantee.

    # -- What each plan sells for, and what it may cost (§32.107) ------------------------

    plan_price_plus_month_usd: float = Field(default=9.0, gt=0.0)
    """Plus, billed monthly. **[DECIDED — founder, 2026-11-08]**"""

    plan_price_plus_year_usd: float = Field(default=89.0, gt=0.0)
    """Plus, billed yearly. The windows are sized for each plan's annual price, its lowest
    revenue. **[DECIDED — founder, 2026-11-08]**"""

    plan_price_pro_month_usd: float = Field(default=19.0, gt=0.0)
    """Pro, billed monthly. **[DECIDED — founder, 2026-11-08]**"""

    plan_price_pro_year_usd: float = Field(default=179.0, gt=0.0)
    """Pro, billed yearly. **[DECIDED — founder, 2026-11-08]**"""

    plan_price_max_month_usd: float = Field(default=39.0, gt=0.0)
    """Max, billed monthly. **[DECIDED — founder, 2026-11-08]**"""

    plan_price_max_year_usd: float = Field(default=359.0, gt=0.0)
    """Max, billed yearly. **[DECIDED — founder, 2026-11-08]**"""

    cost_ceiling_fraction_plus: float = Field(default=0.62, gt=0.0, le=0.62)
    """The share of Plus's lowest monthly revenue that one student may cost, over any 31 days,
    everything included (`eulen.accounts.cost_ceiling`). **[DECIDED — founder, 2026-12-15]**,
    raised from 49% so Plus's windows could grow with the measured cost of a turn on
    DeepSeek-V4.1-Flash-1214. Bounded at 0.62 here, so no environment can raise it."""

    cost_ceiling_fraction_pro: float = Field(default=0.62, gt=0.0, le=0.62)
    """Pro's ceiling, as `cost_ceiling_fraction_plus`. **[DECIDED — founder, 2026-12-15]**"""

    cost_ceiling_fraction_max: float = Field(default=0.49, gt=0.0, le=0.49)
    """Max's ceiling, as `cost_ceiling_fraction_plus`, unchanged at 49%. **[DECIDED — founder,
    2026-11-08]** Bounded at 0.49 here, so no environment can raise it."""

    shared_cost_contribution_fraction: float = Field(default=0.05, ge=0.0, le=0.2)
    """The share of revenue set aside toward the bills every student shares: Firecrawl, the
    hosted browser, Tinybird, Railway, Postgres, Redis, storage, email and error tracking.

    A contribution, not a recovery: Eulen absorbs the rest, so it depends on no subscriber
    count, and students never carry the whole bill (founder, 2026-11-08). Adjustable because
    the bills and the student count move; `tools.cost_ceiling` reports what share of the bill
    it recovers at a given number of subscribers, which is the number to watch."""

    payment_fee_fraction: float = Field(default=0.044, ge=0.0, le=0.2)
    """The card processor's percentage: Stripe's 2.9% plus its 1.5% for a card issued abroad,
    which is what a student in Jordan, Palestine or Iraq pays with."""

    payment_fee_fixed_usd: float = Field(default=0.30, ge=0.0)
    """The card processor's fixed fee per successful charge."""

    idle_lifetime_input_tokens: int = Field(default=500_000, gt=0)
    """Half of what sets Idle's dollar cap: the cap is what this many input tokens and
    `idle_lifetime_output_tokens` output tokens cost together at the catalogued chat price,
    $0.75 at DeepSeek's peak rate. Every cost of the account's one free session counts
    against it, whatever it was spent on (§32.110). **[DECIDED — founder, 2026-11-11]**"""

    idle_lifetime_output_tokens: int = Field(default=500_000, gt=0)
    """The other half of Idle's dollar cap (`idle_lifetime_input_tokens`)."""

    credits_idle_5h: float = Field(default=1500.0, ge=0.0)
    """Not Idle's limit, and set where it can never be one: Idle is one free session under a
    dollar cap (`idle_lifetime_*`, §32.110), and the cap is 750 credits. The windows remain
    because every action is charged to one."""

    credits_idle_5d: float = Field(default=1500.0, ge=0.0)
    """Idle's 5-day window: as `credits_idle_5h`, never the limit that binds."""

    credits_plus_5h: float = Field(default=124.0, ge=0.0)
    """Plus's 5-hour general-pool capacity (§18.1). [DECIDED — founder, 2026-12-15] 1.40× the
    88 the plan's price first sized, the measured rise in a turn's mean cost on
    DeepSeek-V4.1-Flash-1214 (§32.109), inside Plus's 62% ceiling."""

    credits_plus_5d: float = Field(default=405.0, ge=0.0)
    """Plus's 5-day general-pool capacity (§18.1, §32.107). [DECIDED — founder, 2026-12-15]
    1.40× the 289 first sized; $0.405 of cost."""

    credits_pro_5h: float = Field(default=281.0, ge=0.0)
    """Pro's 5-hour general-pool capacity (§18.1). [DECIDED — founder, 2026-12-15] 1.40× the
    200 the plan's price first sized, inside Pro's 62% ceiling."""

    credits_pro_5d: float = Field(default=914.0, ge=0.0)
    """Pro's 5-day general-pool capacity (§18.1, §32.107). [DECIDED — founder, 2026-12-15]
    1.40× the 653 first sized; $0.914 of cost."""

    credits_max_5h: float = Field(default=422.0, ge=0.0)
    """Max's 5-hour general-pool capacity (§18.1). [DECIDED] Derived from the plan's price."""

    credits_max_5d: float = Field(default=1374.0, ge=0.0)
    """Max's 5-day general-pool capacity (§18.1, §32.107). [DECIDED] $1.374 of cost.

    The 5-day:5-hour ratio is 3.25x across every tier, deliberately widened from a
    first-pass 2.222x so a realistic multi-day exam-period pattern fits without granting
    five independent maximal days (`EULEN_UNIT_ECONOMICS.md` §10.3)."""

    # -- Web-search quota: the separate pool (§18.2) -----------------------------------
    #
    # A web-search request is charged its catalogued vendor price, from this pool. The
    # capacities keep the number of calls each tier bought when a call was costed at $0.006
    # (`EULEN_UNIT_ECONOMICS.md` §2.2), rounded down to whole credits.

    web_search_credits_idle_5h: float = Field(default=300.0, ge=0.0)
    """Idle's 5-hour web-search capacity, in credits (§18.2)."""

    web_search_credits_idle_5d: float = Field(default=300.0, ge=0.0)
    """Idle's 5-day web-search capacity (§18.2)."""

    web_search_credits_plus_5h: float = Field(default=14.0, ge=0.0)
    """Plus's 5-hour web-search capacity (§18.2)."""

    web_search_credits_plus_5d: float = Field(default=48.0, ge=0.0)
    """Plus's 5-day web-search capacity (§18.2)."""

    web_search_credits_pro_5h: float = Field(default=28.0, ge=0.0)
    """Pro's 5-hour web-search capacity (§18.2)."""

    web_search_credits_pro_5d: float = Field(default=97.0, ge=0.0)
    """Pro's 5-day web-search capacity (§18.2)."""

    web_search_credits_max_5h: float = Field(default=54.0, ge=0.0)
    """Max's 5-hour web-search capacity (§18.2)."""

    web_search_credits_max_5d: float = Field(default=181.0, ge=0.0)
    """Max's 5-day web-search capacity (§18.2)."""

    # -- Disclosure before the block (§18.8) -------------------------------------------

    usage_near_fraction_remaining: float = Field(default=0.25, gt=0.0, lt=1.0)
    """How little of a pool's tighter window may remain before its budget reports `near`
    (`eulen.accounts.capabilities.BudgetResponse.near`, §18.8).

    `EULEN_UX_BLUEPRINT.md` §10.3: the composer shows a lighter version of the usage signal
    "once a window is more than roughly three-quarters spent" — a quarter left. Published as
    the server's judgement rather than left for each client to derive from
    `fraction_remaining`, because a threshold a client hard-codes is a rule compiled into it.
    Deliberately earlier than §17.4's notice (`eulen.services.notifications.APPROACHING_SHARE`,
    a fifth): the quiet signal in place comes first, the notice that interrupts after it.
    Strictly between 0 and 1: at 0 nothing could ever be near, and at 1 a full window would
    be."""

    # -- What Eulen absorbs, and how much of it (§18.9) --------------------------------

    absorbed_budget_fraction: float = Field(default=0.05, ge=0.0, le=1.0)
    """How much company-side failure one student can cause Eulen to absorb, as a fraction of
    their tier's 5-day general capacity, per rolling 5 days (§18.9). **[DECIDED]**

    Absorbed cost is a closed list — a citation-correcting regeneration, a discarded
    structured-output attempt, the work of a turn that failed on Eulen's side — and every
    item on it is bounded per event. This bounds their sum per student: once it is spent,
    the optional items are skipped and the product degrades honestly (§10.12's uncited
    answer) rather than absorbing without limit."""

    absorbed_budget_floor_credits: float = Field(default=48.0, ge=0.0)
    """The least any plan's absorbed budget is, per rolling 5 days (§18.9, §32.107).

    One citation correction at the most expensive reasoning level: what a turn there was
    predicted to cost when this was set. Five percent of Plus's window would be about 14
    credits, under what a correction at the default level is predicted to cost, so the budget
    would refuse the one thing it exists for."""

    # -- The company-wide spend fuse (§18.9, `eulen.accounts.fuse`) --------------------

    spend_ceilings_usd: dict[str, float] = Field(
        default_factory=lambda: {
            "deepseek": 150.0,
            "openrouter": 25.0,
            "azure_document_intelligence": 50.0,
            "firecrawl": 20.0,
            "hosted_browser": 10.0,
            "brave": 25.0,
            "tavily": 25.0,
            "openalex": 2.0,
        }
    )
    """Each billing account's daily dollar ceiling, across every student and every platform
    job (§18.9). **[DECIDED — 2026-09-27; the `deepseek` and `openrouter` rows, founder,
    2026-11-07]** When an account's UTC day reaches it, Eulen
    stops calling that account until the day turns, and the capabilities it serves degrade
    exactly as an absent one does (`eulen.accounts.fuse`). Half and four-fifths of it alert.

    A student's own spend is already bounded exactly by their windows (§18.1); this bounds
    what no window pays for — loops, defects, platform jobs, evaluation left running, or
    more students at once than a contract was bought for. The defaults follow one rule:
    **one runaway day costs at most about a month of the plan the account runs on**.

    | account | $/day | what a day buys | against |
    |---|---|---|---|
    | `deepseek` | 150 | the chat model and its Search API | prepaid balance |
    | `openrouter` | 25 | embeddings, transcription, page embeddings, reranking | prepaid credits |
    | `azure_document_intelligence` | 50 | 5,000 pages | book runs: raise for a run |
    | `firecrawl` | 20 | 4,000 credits at $5 per 1,000 | Standard, $99 a month |
    | `hosted_browser` | 10 | 5,000 minutes | $20 a month; no vendor cap |
    | `brave` | 25 | 5,000 searches | pay-as-you-go |
    | `tavily` | 25 | 3,125 basic searches | pay-as-you-go |
    | `openalex` | 2 | 2,000 searches; pacing stops at 900 | $1 a day free |

    Firecrawl's account is Standard (2026-10-06), whose extra credits are $2.50 per 1,000 from
    2026-10-08 (8,000 a day here), and `pacing.py` holds Firecrawl to Free's 1,000 credits a month
    besides, so this fuse is the second line there.

    An account absent from the map has no fuse — the evaluation-only `exa` is never called by
    the product. An account nothing bills under is a boot failure, never a silent no-op.
    Supplied as a JSON object, e.g. `{"firecrawl": 40}`."""

    storage_allowance_bytes: int = Field(default=5_000_000_000, gt=0)
    """How many bytes of uploads one account may store, across chat attachments and
    Library uploads, counted once per distinct file and not once it is removed from the Library
    (`eulen.accounts.storage`). **[DECIDED — founder, 2026-09-28: confirmed product policy; removed
    files, 2026-12-25]**

    Storage is the one cost processing charges cannot bound: it is billed every month for
    as long as a file is kept, and files are kept indefinitely (§4.6). 5 GB costs about
    $0.075 a month in the object store, and about twice that with the page images a scanned
    file is rendered to — a few percent of a paid tier's price at the very top of the
    allowance, and a bounded acquisition cost for Idle. **The same for every tier**: §7.6's
    per-file cap has no tier multiplier and never becomes an upgrade prompt, by founder
    decision, and the aggregate follows it."""

    # -- Hard bounds on what one action can cost (§18.5) --------------------------------

    metering_max_concurrent_actions: int = Field(default=3, gt=0)
    """How many metered actions one student may have in flight at once, uploads apart (§18.5).
    [DECIDED]

    An action starts while its windows have something left and is charged its exact cost
    once it has finished (§32.155), so a balance may go negative, repaid by refill before
    anything else starts. This bounds how many charges can land on a window that had
    something left when they started: three."""

    metering_max_concurrent_uploads: int = Field(default=10, gt=0)
    """How many files one student may have being sent or read at once, in chat and the Library
    together (§18.5). **[DECIDED — founder, 2026-12-25]**

    As many as one message carries (`MAXIMUM_ATTACHMENTS_PER_MESSAGE`), and counted apart from
    every other action, so a file being read does not keep a message from being sent. Each is
    charged what reading it cost once it is read, as every action is (§32.155)."""

    metering_concurrency_lease_seconds: int = Field(default=7200, gt=0)
    """How long an open action counts toward the concurrency limit (§18.5).

    An action left open by a process that died must not lock its student out for good;
    one older than this stops counting. Two hours is above the longest action this product
    runs and far below a window."""

    # --------------------------------------------------------- billing (§19) — P4 ---

    billing_checkout_success_url: str | None = None
    """Where Stripe Checkout returns a student after a completed purchase (§19.2).

    Server-side configuration rather than a field on the request body. A client-supplied
    return URL is an open redirect wearing a checkout flow's clothes, and handing one to
    a payment processor is the worst available place to have it."""

    billing_checkout_cancel_url: str | None = None
    """Where Stripe Checkout returns a student who abandoned the purchase (§19.2)."""

    billing_portal_return_url: str | None = None
    """Where the Stripe billing portal returns a student when they are done (§19.2)."""

    billing_price_cache_seconds: int = Field(default=3600, gt=0)
    """How long a price fetched from Stripe is reused before it is fetched again.

    §19.3 requires prices, intervals and the daily-equivalent to be **computed values**
    so a price change never needs a client release, and §19.2 makes Stripe the sole
    source of truth for money -- so the amounts are read from Stripe rather than
    configured here, and this is the staleness bound on that read. An hour: long enough
    that a pricing page is not a Stripe round trip per view, short enough that a price
    change is live the same morning it is made."""

    admin_api_secret: str | None = None
    """Shared secret authenticating the machine-only administrative surface (§19.6).

    Institutional signup is **sales-assisted only**, and no self-serve institutional
    checkout endpoint exists -- so seat provisioning reaches this backend through a
    signed, machine-only endpoint outside `/v1` rather than through the product API.
    This is one capability of that administrative surface, not the whole of it.

    **Absent means the surface is unavailable, not open** -- every request to it is
    refused, which is the same "configuration is not availability" honesty §32.44 applies
    everywhere else (§21.1). It is deliberately not narrowed to required in production: a
    deployment that performs no administrative operations should not have to carry a
    credential that mints paid subscriptions."""

    # ---------------------------------------------------- cost ledger (§25.2) — P4 ---

    analytics_cost_ledger_datasource: str = "eulen_cost_ledger"
    """Tinybird datasource receiving §25.2's cost-ledger stream.

    A default rather than a required variable: the name is part of the schema Eulen
    owns, not a per-deployment fact, and a deployment that renames it has one variable to
    set. Ingestion is skipped entirely when `ANALYTICS_API_URL` is absent, which is the
    correct local behaviour -- the Postgres ledger is the transactional record either
    way, and Tinybird is the aggregate sink beside it."""

    # ----------------------------------------------- external retrieval (§10) — P8 ---

    firecrawl_api_key: str | None = None
    """Firecrawl hosted-API credential. Hosted only -- the server is AGPL-3.0 and
    self-hosting is architecturally excluded (§28, §32.42)."""

    firecrawl_pdf_max_pages: int = Field(default=4, ge=0)
    """How many pages of a PDF one Firecrawl scrape parses (§18.9).

    Firecrawl bills a credit per PDF page parsed on top of the page itself, so this is the
    bound on one scrape's cost, and a billed read is held at that bound before it is made
    (§18.5). `0` disables PDF parsing: a PDF then costs the page's one credit and yields
    no text.

    Since §32.82 this is the cost of the *fallback*, not of PDFs in general: a PDF with a text
    layer is read in-process (`knowledge/external/pdf.py`, up to 40,000 characters, for free)
    and reaches the hosted parser only when it is mostly a scan."""

    web_search_api_key: str | None = None
    """Credential for web search's first fallback, Brave (§32.11). Discovery asks the chat
    provider's own Search API first, over `inference_api_key`, and reaches this provider only
    when that one is unconfigured, paced out, failing or empty (`web_search_providers`)."""

    web_search_fallback_api_key: str | None = None
    """Credential for web search's second fallback, Tavily (§32.11), asked only when both
    providers before it did not answer. Named for its place in the order rather than for the
    vendor, so a change of fallback costs no rename (§30.3)."""

    eval_tavily_api_key: str | None = None
    """§33.1 item 7's bilingual provider comparison (`tools/websearch_provider.py`),
    deliberately named after the vendor rather than sitting behind
    `web_search_api_key`/`web_search_fallback_api_key`'s fixed order.

    **Exempted from `SWAPPABLE_VENDOR_NAMES`'s rule for the same reason `stripe` and
    `firecrawl` already are** (`tests/config/test_configuration_surface.py`):
    the vendor identity here *is* the capability, not an implementation detail to hide
    behind an interface. A head-to-head comparison needs both providers' credentials live
    at once, which one swappable variable structurally cannot hold — reading them straight
    from `os.environ` was §30.3's "one configuration surface" rule with no exception coded
    for it, found and fixed during the §33.1 item 5 / item 7 branch reconciliation."""

    eval_brave_api_key: str | None = None
    """The comparison's other side. See `eval_tavily_api_key` — same exemption, same
    reason, one field per vendor because the harness runs both at once."""

    eval_exa_api_key: str | None = None
    """§33.1 item 6's Exa-against-Firecrawl paper-rung comparison
    (`tools/paper_retrieval_comparison.py`, `tools/exa_websearch_arm.py`,
    `tools/exa_jordan_probe.py`). Declared here for the reason `eval_tavily_api_key`'s own
    docstring records: the item 6 harness read this one straight from `os.environ`, which is
    the rule those two were moved here to stop breaking. Unlike `eval_tavily_api_key` and
    `eval_brave_api_key`, no `SWAPPABLE_VENDOR_NAMES` exemption is needed — `exa` is not one
    of the names that list guards (`tests/config/test_configuration_surface.py`). One
    surface, or eleven (§30.3)."""

    @property
    def web_search_providers(self) -> tuple[WebSearchProvider, ...]:
        """The web-search providers this deployment can ask, in the order discovery asks them
        (§32.11). **[DECIDED — founder, 2026-12-15]**

        The chat provider's Search API comes first wherever the chat route is DeepSeek's: it
        answers over the credential the deployment already holds, bills $0.75 per 1,000
        searches that return results and nothing for an empty or failed one, and allows 100
        searches a second (`eval/launch/deepseek_api_contract.json`). Brave and Tavily follow,
        each where its key is set, so a search the first provider cannot answer still has two
        independent ones behind it."""
        order: list[WebSearchProvider] = []
        if self.inference_provider == WebSearchProvider.DEEPSEEK.value and (
            self.inference_api_key and self.inference_base_url
        ):
            order.append(WebSearchProvider.DEEPSEEK)
        if self.web_search_api_key:
            order.append(WebSearchProvider.BRAVE)
        if self.web_search_fallback_api_key:
            order.append(WebSearchProvider.TAVILY)
        return tuple(order)

    disabled_retrieval_providers: tuple[str, ...] = ()
    """Outbound content vendors this deployment must not call (§32.44, §32.73).

    **The availability fact §32.44 requires and four of §10.7's providers cannot express.**
    `doaj`, `crossref`, `arxiv` and `pubmed` need no key, so their `available()` returned
    `True` unconditionally: no configuration could stop Eulen calling them, and a vendor
    incident, a lapsed agreement or a legal takedown had no lever short of a code deploy.
    §32.44's rule that configuration is never *availability* has a mirror image — availability
    has to be something configuration can decide.

    Names are §32.73's vendor keys: `arxiv`, `doaj`, `pubmed`, `openalex`, `springer`,
    `crossref`, `core`, `semanticscholar`, `deepseek`, `brave`, `tavily`, `firecrawl`. An
    unrecognised name is a boot failure rather than a no-op, because a deployment that believed it
    had stopped calling a vendor would otherwise still be calling it (§30.3). Supplied as a JSON
    array, e.g. `["arxiv"]`; the empty default disables nothing.

    What a disabled vendor reports depends on who owns it. Rung 4 and rung 5 have one vendor
    each, so disabling it makes the rung `source_unavailable`. A disabled academic provider is
    simply one fewer in rung 3's fan-out, which is the same fact §10.7 already expresses for
    an unset key — fewer providers answered."""

    retrieval_enrichment_providers: tuple[str, ...] = ()
    """The best-effort enrichment providers this deployment switches on (`plans.ENRICHMENT`).

    **Empty by default, and a credential's presence never fills it.** CORE and Semantic Scholar
    raise the page a student sees (`eval/launch/free-stack-v3/enrichment-confirm.json`) and are
    the founders' to switch on once their terms are settled — attribution, commercial use and
    what may be stored are in `FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §15 — so naming one is an
    explicit, auditable act and an unnamed one is never called, whatever keys the environment
    holds. Names are `core` and `semanticscholar`; an unrecognised one is a boot failure
    (§30.3). Supplied as a JSON array, e.g. `["core", "semanticscholar"]`. A named provider
    still needs its own key and must not be in `disabled_retrieval_providers`; it is then asked
    beside the baseline and never waited for beyond `retrieval_enrichment_grace_seconds`."""

    retrieval_enrichment_grace_seconds: float = Field(default=0.5, ge=0.0, le=4.0)
    """How long the academic rung waits for enrichment after the baseline has finished.

    **The one number that trades quality for speed**, and it adds to the turn at most this much: the
    curve measured on the sealed set (`enrichment-confirm.json`, `languages.*.graces`) gives each
    value's gain in nDCG@10, the share of turns that get each provider, and the 90th percentile of
    the wait it adds. An enrichment provider still running when it ends is cancelled and left out,
    and the page is then the baseline's exactly. Zero waits for no one, keeping only what had
    already arrived."""

    openalex_api_key: str | None = None
    """OpenAlex credential. Metered since February 2026, so this is a real cost line
    rather than a free source (§10.7.2)."""

    openalex_daily_search_calls: int = Field(default=900, gt=0)
    """OpenAlex searches the fleet may make per UTC day, before pacing refuses the rest (§32.73).

    **Sized for the $1 a day OpenAlex grants a key, and the one number the retrieval plan's
    capacity turns on.** The plan asks OpenAlex on every academic turn — twice on an Arabic one,
    once in English and once in Arabic — at about 1.3 searches a call, so 900 covers roughly 350
    Arabic or 700 English turns a day. Past that OpenAlex is refused, the plan degrades to Crossref
    alone, and the page a student sees is measurably worse (`eval/launch/free-stack-v2/
    decision.json`, `operations.capacity`). Each search costs $0.001, so the allowance is a budget
    you choose rather than a wall: 10 000 Arabic turns a day is about $26 (set this to 26 000), and
    the spend fuse (`SPEND_CEILINGS_USD`) still bounds the day. Raise it with the load, not after
    `academic_paced_out` starts naming `openalex-en`."""

    core_api_key: str | None = None
    """CORE credential (`https://core.ac.uk/services/api`). Sent as a bearer header, never in a URL.
    Unset means the provider is unavailable, like OpenAlex's: an unkeyed deployment agreed no terms
    (`eulen/knowledge/external/providers/core.py`)."""

    semantic_scholar_api_key: str | None = None
    """Semantic Scholar Academic Graph credential. Sent as `x-api-key` (case-sensitive). The key's
    rate is one request a second across every endpoint, enforced fleet-wide by
    `pacing.POLICIES["semanticscholar"]`; the anonymous pool was measured refusing nine requests in
    ten, so unset means unavailable (`eulen/knowledge/external/providers/semanticscholar.py`)."""

    springer_nature_api_key: str | None = None
    """Springer Nature free-tier credential (§10.7)."""

    pubmed_api_key: str | None = None
    """NCBI E-utilities key for the PubMed/PMC open-access subset (§10.7)."""

    crossref_contact_email: str | None = None
    """Contact address identifying Eulen to Crossref's polite pool (§10.7)."""

    fetch_user_agent: str = "Eulen/1.0 (+https://eulen.ai)"
    """Stable, attributable `User-Agent` naming the product with a contact URL. Honest
    identification stands regardless of §21.4's `robots.txt` posture: an unattributable
    crawler is the one that gets blocked wholesale, which costs retrieval coverage.

    **A real default rather than `None`, and it is the one field in this block that has
    one.** Every other Phase 8 variable is a credential or an endpoint, where absent
    honestly means "this rung is unavailable" (§32.44). Identification is not that kind of
    fact: a deployment with no `User-Agent` does not fetch less politely, it fetches
    *anonymously*, which is the exact posture §21.4 names as the thing that gets a crawler
    blocked wholesale. So the default identifies Eulen, and a deployment that wants a
    different contact address overrides it.

    **No `bot` substring, deliberately (C1, measured 2026-09-29).** DOAJ's edge returns a
    plain nginx `403` to *any* `User-Agent` containing the case-insensitive substring `bot`
    — including the previous `.../bot` contact path — while serving `200` to a UA that names
    Eulen without it. That is a crude anti-scraper filter, not an access control: DOAJ's
    article metadata is CC0 and its public API is documented for exactly this use at two
    requests per second (`plans.py`, `pacing.py` DOAJ's row). Naming the product and giving
    a contact URL is the whole of §21.4's requirement, and this value does both; the word
    `bot` is a convention, not the requirement, so dropping it keeps Eulen honest and
    reachable at once. The prohibited postures — impersonating a browser, solving a
    challenge, presenting as another agent — are untouched."""

    browser_cdp_url: str | None = None
    """CDP websocket endpoint of the hosted browser at rung 3 of §32.43's ladder.

    **Client only: `playwright` connects to a browser somebody else runs.** No browser
    binary and no OS-level dependency enters Eulen's image, which is what lets §32.43's
    third rung exist without the dependency, licence and runtime-provisioning gaps a local
    Chromium would open in §27, §28 and §30.

    Provider-agnostic by name (§30.3, §32.67): CDP is a wire protocol, so Browserbase, a
    self-run Chromium in another container, or any other host is one URL rather than one
    integration. **Absent means the rung is unavailable, never that the ladder failed** --
    the fetch stops at Firecrawl and records which rung answered (§32.44).

    **A browser on a network that can reach Eulen's internals needs an egress policy.** Every
    request the browser makes is validated by the SSRF guard before it is sent
    (`fetch.BrowserRequestGuard`), which closes redirects, subresources and a page that names
    an internal address. A browser resolves names itself, though, so the guard cannot pin the
    connection it approves: against a resolver that answers differently the second time, only
    a network control holds. A hosted browser on somebody else's network needs none; a
    self-run one on Railway's private network does (OPERATIONS.md, rung 3).

    Treated as a secret in `eulen/observability/logging.py`: a hosted CDP endpoint carries
    its credential in the URL, and §21.1 makes a leaked credential in an indefinitely
    retained log a permanent record."""

    fetch_timeout_seconds: float = Field(default=20.0, gt=0.0)
    """Ceiling on one rung of the fetch ladder, in seconds.

    Per rung rather than per fetch, because the ladder escalates: a page that exhausts
    `curl-cffi` should still have time to reach Firecrawl. The descent's own deadline
    (`retrieval_descent_timeout_seconds`) binds above this and always wins -- this is what
    stops one unresponsive origin from consuming the whole of it."""

    fetch_max_bytes: int = Field(default=5_000_000, gt=0)
    """Largest response body one fetch will read.

    A bound on what an origin can make Eulen hold in memory, not a quality judgement. Five
    megabytes is far above any article and far below what a hostile or misconfigured server
    can stream: without it, a URL the model chose is an unbounded allocation chosen by
    somebody else (§21.3's trust posture, applied to bytes rather than to text)."""

    fetch_pdf_max_bytes: int = Field(default=25_000_000, gt=0)
    """Largest PDF one fetch will read, in bytes.

    Higher than `fetch_max_bytes` because a PDF cannot be read truncated: its cross-reference
    table is at the end, and PDFium refuses a file cut anywhere (measured at 5, 3 and 1
    megabytes of a 6.7-megabyte paper), so the page cap would send every larger PDF to the paid
    parser. Twenty-five megabytes holds a long lecture-note set or a book chapter and is still
    a bound on what an origin can make Eulen hold (§21.3)."""

    fetch_read_processes: int = Field(default=2, gt=0, le=16)
    """How many child processes read fetched pages, per Eulen process (`reader.MarkupReader`).

    Reading a page is CPU-bound and is done apart from the event loop so a page cannot stall
    it; this bounds the CPU and memory reading takes (each child holds the reading stack: 58 MiB
    resident before its first page, measured 2026-12-04) and how many pages are read at once. A
    search reads its pages together, so a third page waits for one of the two before it."""

    fetch_read_deadline_seconds: float = Field(default=10.0, gt=0.0, le=60.0)
    """Longest one page may take to read before its reader is killed and the page refused.

    The longest real page measured on 2026-12-04, Wikipedia's "United States" (3 MB), read in
    2.6 seconds, and a five-megabyte article in 1.9; ten seconds leaves room for a slower host
    while still bounding what a page built to be slow can take."""

    fetch_host_requests_per_minute: int = Field(default=60, gt=0)
    """§21.4's per-host rate limit, before adaptive throttling tightens it.

    Politeness is also self-preservation: hammering a university course page is the fastest
    route to an IP block that breaks recurring monitoring (§14.3). Per host rather than
    global, because the limit protects each origin from Eulen rather than Eulen from
    itself.

    **This is Eulen's own policy, and it is deliberately not a vendor's number.** The hosts
    it paces publish no rate at all — they are course pages, journals and news sites reached
    through §32.43's ladder — so nothing here is derived from a published limit; the vendor
    limits that *do* exist belong to the academic APIs and to §32.11's search provider, and
    neither is paced by this value. What it is derived from is the standing politeness norm
    for an identified crawler that obeys `429` and `Retry-After`: **one request per second
    per host**, which is what a full minute's allowance buys. `throttle.HOST_FETCH_BURST`
    bounds the burst to one turn's own leg of the descent (three result fetches plus a
    redirect or two), so this is a rate rather than sixty requests released at once.

    **It was 20 until 2026-09-17, and 60 is a correction rather than a relaxation.** 20/min
    is a third of the norm, and the cost of being stricter than necessary is paid in
    retrieval quality rather than in politeness: a refused fetch is a *dropped source* — the
    ladder raises `ThrottledError`, that URL contributes nothing, and a rung can end up
    reporting `empty` for a page Eulen simply declined to ask for. That loss is not spread
    evenly: an Arabic query set concentrates on `ar.wikipedia.org`, so the hosts a stricter
    limit penalises hardest are the ones §10.9 leans on most. The origins that genuinely
    mind are still handled by the adaptive half, which is a signal from the origin rather
    than a guess about it: a `429` or a `Retry-After` puts the host in cooldown whatever
    this number says (`fetch_host_penalty_seconds`)."""

    fetch_host_penalty_seconds: float = Field(default=60.0, gt=0.0)
    """How long a host stays throttled after it signals overload without a `Retry-After`.

    §21.4 obeys `429` and `Retry-After` as an explicit operational instruction. This covers
    the case where a host says "too many" and does not say for how long -- the adaptive half
    of "per-host rate limiting with adaptive throttling", and the reason the throttle is
    stateful rather than a fixed window."""

    web_cache_ttl_hours: int = Field(default=168, gt=0)
    """How long §10.10's shared scraped-content cache serves an entry before refetching.

    A week. The cache is **content-scoped and never user-scoped**, so this is a freshness
    decision about a page rather than a privacy one about a student. Freshness inside the
    window is Firecrawl's `changeTracking` (§10.10): `Same` refreshes the TTL without
    re-extracting, `Changed` re-extracts, and `Removed` marks the entry unusable for
    grounding rather than serving it stale."""

    corpus_retention_sweep_hours: int = Field(default=24, gt=0)
    """How often the superseded-chunk retention sweep runs (`knowledge/jobs.py`).

    Daily. The sweep is not urgent and never has been: an unswept corpus is merely larger
    than it needs to be, while every guarantee `knowledge/lifecycle.py` makes -- the
    citation resolves, the retired text is unreachable from retrieval -- already holds
    without it."""

    corpus_retention_days: int = Field(default=30, gt=0)
    """How long a superseded chunk is kept before one that nothing names may be swept.

    **Not a data-retention policy; a race horizon.** A cited chunk is kept for as long as
    its citation exists, whatever this is set to, which is the guarantee superseding exists
    to make. What this bounds is the window in which a chunk can be superseded and not yet
    cited: a citation is written after its turn finishes streaming, so a document
    re-ingested mid-turn briefly has retired chunks that nothing references and that a turn
    is about to reference. Thirty days is far longer than that window needs to be, and the
    cost of the margin is disk rather than correctness."""

    corpus_retention_sweep_limit: int = Field(default=1000, gt=0)
    """The most chunks one retention pass may delete.

    Bounds the lock one sweep takes, so a first run over a long-neglected corpus is a
    predictable amount of work rather than one proportional to the whole backlog. What a
    pass does not finish stays due and the next run continues; the selection is by age
    rather than by position, so nothing has to carry a cursor between runs."""

    retraction_refresh_hours: int = Field(default=24, gt=0)
    """How often §32.40's retraction sweep re-asks Crossref.

    **The schedule is the whole mechanism, not a refinement of it.** §32.40 excludes
    retracted sources from grounding entirely rather than down-ranking them, and a source
    can become retracted after Eulen first cited it -- so a status read once at first
    encounter would keep citing a paper that has since been withdrawn. Daily against
    Crossref's `update-type:retraction` filter (§10.7)."""

    arabic_verification_ratio: float = Field(default=0.25, ge=0.0, le=1.0)
    """The share of letters that must be Arabic script for a text to be labelled Arabic.

    Applied to a student's message (`LanguageResolver.detect`) and to every external candidate's
    own title and abstract (`LanguageResolver.resolve`, §10.7.1). **A candidate is relabelled by
    it and never dropped for it** (C4): the student's language does not constrain the source
    language, and an English paper is ordinary evidence for an Arabic question.

    **The upstream language flags are demonstrably noisy and none may be trusted** (§10.7.1):
    OpenAlex's `language` is `langdetect` run over an abstract -- both records sampled at random
    from `filter=language:ar` during verification were English-language false positives -- DOAJ's
    article-level filter is the *journal's* declared language, where the first sampled article from
    an Arabic-designated journal was Indonesian, and PubMed, arXiv, Crossref and Springer publish
    none on most records. So Eulen labels each candidate from its own title and abstract; the label
    selects the text-search configuration it is chunked and lexed under.

    A quarter rather than a half, because a genuine Arabic abstract routinely carries Latin
    script -- an English title beside the Arabic one, transliterated author names, a DOI, a
    chemical formula, a citation -- while an English false positive carries essentially no
    Arabic. §33.1 item 8 is the standing instruction to tune this against §10.13's gold set,
    which is why it is a variable rather than a literal.

    **Tuned 2026-09-10 over v1, and 0.25 stands** (`tools/language_threshold.py`,
    `eval/launch/language_threshold.json`). Over v1's 216 labelled documents the lowest
    genuine Arabic record scored 0.679 and the highest non-Arabic one scored **0.0** -- not
    low, absent -- so every threshold in [0.01, 0.67] made no error, and 0.25 makes none: no
    false positive, no false negative. It sits 0.43 below the nearest genuine Arabic record
    and 0.25 above the nearest impostor. Moving it to the interval's midpoint would buy margin
    on the side with no pressure at all and spend it on the side that has some.

    **The record that bounded that interval from above was `ar-065`, and it was Persian.** The
    0.679 "lowest genuine Arabic record" was the mislabelled pair the gold set has since
    removed (C2): the one document that reached the check's limit did so by being the wrong
    language, not by being a hard Arabic sample. Removing it widens the clean interval rather
    than narrowing it, so 0.25 stands; the measurement stays recorded against v1, the set it
    was taken over.

    **The wild is the reason the check exists, and it was measured too.** Of 150 records
    drawn live from DOAJ's Arabic-designated journals, **59 -- 39.3% -- are not Arabic**, and
    0.25 tells every one. §10.7.1 previously rested this on one anecdote ("the first sampled
    article was Indonesian"); it is now a rate. The check does not separate Arabic from
    Persian, which shares the script -- `ar-065` is that limit inside the gold set itself --
    and §10.7.1 does not ask it to, because the product's failure mode is English text
    flagged Arabic."""

    # ----------------------------------------------------- ingestion (§10.3) — P9 ---

    grobid_url: str | None = None
    """Base URL of the Grobid service handling the academic-reference lane. A separate
    JVM service, not a Python dependency (§32.13)."""

    ingestion_ocr_engine: str | None = "azure-document-intelligence"
    """Which OCR engine reads scanned pages, handwritten notes and uploaded images
    (§10.3.4).

    **A configuration value precisely because §10.3.4's Arabic acceptance bake-off decides
    it, and this value is what the gate decided** -- `eval/ocr/acceptance-v1`, 86 cases
    across both languages and all three modalities, report fingerprint `32c80874da5d`.
    The set has since been extended to **120 cases** and the adopted engine re-scored
    (`acceptance-v1/report.json`, now fingerprint `145f3790a858`, ar typeset 0.929 /
    handwriting bar 0.808), which is the run to quote; the table below is the original
    86-case comparison.
    Fourteen engines were scored on identical cases behind one protocol; these are the
    three that ever led a measure, on Arabic:

    | engine | typeset | handwriting | table cells | rectangles | s/page |
    |---|---|---|---|---|---|
    | **`azure-document-intelligence`** | **0.931** | **0.793** | **0.779** | **yes** | 8.7 |
    | `paddleocr` (the previous default) | 0.722 | 0.386 | 0.491 | yes | 27.4 |
    | `paddleocr-vl` (hosted) | 0.884 | 0.680 | 0.701 | **no** | 12.2 |

    **The four registered alternatives stay registered and none of them is the production
    path** (§32.44). `rapidocr` raises `Unsupported rec.lang_type='arabic'` on every Arabic
    page -- a structural incapability rather than a low score, and §22.1 makes Arabic and
    English equal. `paddleocr-vl` returns text with no detections, and §10.4 makes
    `(document_id, page, bbox)` the addressing primitive that
    `EULEN_UX_BLUEPRINT.md` §6.2's highlight depends on. They remain selectable because
    §33.1 item 1's gate is a standing measurement, not a one-time decision.

    Unset removes images and handwriting from the accepted-type registry (§7.6, §32.44) --
    the composer stops offering them rather than a student discovering the gap on upload.
    So does an engine whose own configuration is absent. A scanned PDF is still accepted,
    because a PDF with a text layer needs no engine, and is refused only once it is read,
    which is why production requires the two values below (`config/production.py`).

    **Capture quality is the other half of this decision, and it is not configuration.**
    §33.1 item 1 calls scan capture quality the irreversible variable of the book-library
    programme; the standard is `eulen/knowledge/ingestion/capture.py`: a requirement on the scanning
    operation at acquisition, and advice (a flag, never a refusal) on a student's uploaded
    image, with its thresholds read off measured degradation curves
    (`eval/ocr/capture-quality-v1/report.json`). It is a module constant rather than a setting
    for the reason `ANALYSIS_MODEL` is: a floor re-chosen at deploy time would be a floor no run
    measured. Where it applies operationally is `OPERATIONS.md` §7."""

    ingestion_ocr_endpoint: str | None = None
    """The OCR service's base URL, where the configured engine is a hosted one.

    Provider-agnostic for the reason every other name here is (§30.3): the engine choice is
    settled by a re-runnable gate, and a variable naming one vendor would be a rename waiting
    to happen. For the adopted engine this is the Azure AI Document Intelligence resource
    endpoint, `https://<resource>.cognitiveservices.azure.com/`.

    Required in production. Elsewhere, unset with a hosted engine configured means the engine
    reports unavailable and images leave the accepted-type registry (§32.44). A local engine
    ignores it."""

    ingestion_ocr_api_key: str | None = None
    """The OCR service's credential. Required in production.

    Resolved per request from a reference, never captured as a literal, and never named in
    an error -- errors name this entry point instead (§9.3, §21.1). It is scrubbed from
    every log line and every Sentry event by the credential-field rule in
    `eulen/observability/redaction.py`, which matches on the `key` segment of the name."""

    ingestion_ocr_handwriting_accepted: bool = True
    """Whether the configured OCR engine has cleared §10.3.4's handwriting bar.

    **True, and it took fourteen engines to earn it.** The bar is the *worse* of the two
    languages against a 0.75 floor, because §22.1 makes them equal.
    `azure-document-intelligence` reads Arabic handwriting at 0.848 and English at 0.808
    (120-case re-score), so the bar is 0.808 and it clears. Every other engine ever scored
    failed it -- the best bar any of the other thirteen reached was `paddleocr-vl`'s 0.680, and the
    previous default measured 0.386.

    The two languages landing within 0.015 of each other is also what distinguishes
    capability from corpus memorisation: an engine trained on the Arabic handwriting set
    would score it far above its English, which is the signature two rejected candidates
    showed and this one does not.

    **The flag is global and the capability is not**, so `runtime.HANDWRITING_CLEARED`
    refuses this at startup for an engine no run has cleared. An operator falling back to a
    local engine and leaving this true would have Eulen claiming a capability that engine
    measured 0.386 on, which is exactly what §7.6 says must never happen."""

    ingestion_ocr_concurrency: int = Field(default=4, ge=1, le=15)
    """How many pages of one scanned document the hosted OCR engine reads at once.

    The adopted service's S0 default is 15 analyze submissions and 50 result reads per
    second (Microsoft Learn, *Service quotas and limits*), and its own guidance is to raise
    load gradually; 4 turns a measured 5–9 seconds per page into minutes per book while using
    a small fraction of either. Raise it only with a raised quota. The ceiling is the service's
    own default, so a value past it is refused at startup rather than throttled in production."""

    ingestion_chunk_characters: int = Field(default=1_400, gt=0)
    """The target size of a corpus chunk, in characters (§10.4).

    Configuration rather than a constant because §10.4 makes chunking parameters something
    "tuned against the §10.13 evaluation harness, not fixed by fiat". The default matches
    the external boundary's, so a textbook page and a fetched article rank against each
    other as content rather than as lengths (§10.5).

    Characters rather than tokens because the corpus is bilingual: a token budget
    calibrated on English cuts Arabic chunks to a different real length, and §22.1 does not
    permit one language's chunks to be systematically shorter than the other's."""

    ingestion_chunk_overlap_characters: int = Field(default=150, ge=0)
    """How much of the previous chunk the next one repeats (§10.4, §10.12).

    Overlap exists for the citation guarantee rather than for recall: a claim straddling a
    boundary is quotable from neither side without it, and a model that read both chunks
    writes the sentence it saw -- which then matches no single chunk, fails §10.12, and
    pays for a corrective regeneration out of Eulen's own pocket (§18.9 Group B)."""

    transcription_model: str | None = None
    """The model that transcribes audio attachments (§7.6, §7.7).

    Reached over the model gateway (`model_gateway_base_url`, its own credential) at its
    OpenAI-compatible `/audio/transcriptions` route: `openai/whisper-large-v3-turbo`, billed per
    second of audio. Unset, or with no gateway configured, removes audio from the
    accepted-type registry (§32.44).

    Not `INFERENCE_MODEL`: transcription and chat are different model families on different
    accounts, and one variable naming both would make changing either change the other."""

    ingestion_manifest_key: str = "ingest/manifest.jsonl"
    """The object-storage key of the book-library manifest the batch pipeline consumes
    (§10.3.1, plan §0.5).

    The scanning operation is an external dependency produced outside engineering, and this
    is the one contract between it and this backend: one JSON object per line naming a
    scanned document, its storage key, its language, its silo, and whether clearance has
    been recorded. **The phase completes with no manifest at all** -- §10.1.1 makes an
    absent book library ordinary fallback rather than failure."""

    # ------------------------------------------------- agentic capability (§12-16.5) — P10 ---

    deep_research_batch_ceiling: int = Field(default=6, gt=0)
    """The hard batch ceiling on one Deep Research run (§12.3).

    A pathological query must not consume an entire run regardless of what the
    confidence signal says. Six batches is enough room for the stop condition to reach
    saturation on an ordinary query and a firm backstop against one that never will."""

    deep_research_tool_call_ceiling: int = Field(default=20, gt=0)
    """The hard ceiling on tool calls across one whole Deep Research run (§14.4).

    **Per run, shared by every batch** — a run's batches draw down one allowance, so six batches
    are not six allowances. The backstop behind the repeat-tool-reminder: a model that ignores
    the reminder and keeps calling tools must still stop, because a runaway loop spends the
    student's credits directly."""

    deep_research_search_result_budget: int = Field(default=30, gt=0)
    """Hidden, non-model-facing cap on the passages shown to one run (§14.4), counted **per
    run** and paced across its rounds: a round may use at most `ceil(remaining / rounds_left)`
    of it, so the first cannot spend what the last needs.

    Round-robin merged across the queries of a round rather than concatenated and truncated,
    which is what makes this a coverage bound rather than a first-queries-win bound. Not
    disclosed to the model: the tool schema stays stable regardless of what this value
    is tuned to."""

    deep_research_query_budget: int = Field(default=8, gt=0)
    """Hidden, non-model-facing cap on distinct search queries per **run** (§14.4), paced
    across its rounds exactly as the result budget is."""

    deep_research_output_character_budget: int = Field(default=20_000, gt=0)
    """Hidden, non-model-facing cap on tool-result characters per **round** (§14.4) — it
    refills for each round.

    Bounds how much a single round of tool results can grow the run's own context,
    independent of the model's own context budget (§8). A passage is shown whole or not at
    all: nothing is cut to fit, and a query that gets no room is told so."""

    tool_call_timeout_seconds: float = Field(default=25.0, gt=0.0)
    """Cooperative per-tool-call timeout, where a tool does not declare its own (§14.4).

    §14.4 makes per-tool timeouts something "declared by the tool itself rather than
    imposed uniformly"; this is the fallback for a tool that declares none."""

    deep_research_stop_threshold: float = Field(default=0.55, ge=0.0, le=1.0)
    """English's hybrid confidence threshold (§12.3, §32.47). The current value is from development
    calibration, not an independent held-out proof of the ≤0.25% safety target. A missing
    semantic measurement cannot fall back to lexical coverage at this threshold."""

    deep_research_stop_threshold_ar: float = Field(default=0.7, ge=0.0, le=1.0)
    """Arabic's development hybrid threshold, held separately from English's. Provider-matched
    calibration, independently adjudicated clause sufficiency and held-out stopping/efficiency
    validation remain required before claiming the requested safety guarantee (§32.47)."""

    deep_research_stop_semantic: bool = Field(default=True)
    """Whether to measure semantic coverage from embeddings. The thresholds always require a valid
    current semantic score. With measurement disabled or unavailable, research continues to its
    normal ceilings; semantic thresholds are never transferred to lexical coverage."""

    deep_research_stop_min_sources: int = Field(default=3, gt=0)
    """The fewest distinct sources an English run reads before it may be judged saturated
    (§12.3, `eulen.agent.stopcondition`): a signal computed from fewer is an artefact of how
    little was read, not of the question. Held at 3 so that agreement is never judged on a
    single pair of sources. The record carries the premature count at every value from 2 to 5 at
    the threshold it chose, so the knob's effect is visible rather than assumed."""

    deep_research_stop_min_sources_ar: int = Field(default=3, gt=0)
    """Arabic's minimum sources, held apart from English's for the reason the threshold is —
    the two term units are not comparable. Held at 3 for the same reason, with the same count
    for every value recorded for Arabic (`eval/launch/stop_calibration.json`)."""

    deep_research_stop_min_batches: int = Field(default=2, gt=0)
    """The fewest searched batches before a run may be judged saturated: saturation is a
    comparison of a later batch with the first, and one batch has nothing to be compared
    with."""

    deep_research_stop_weight_coverage: float = Field(default=0.4, ge=0.0, le=1.0)
    """The coverage term's weight in §12.3's stop-condition formula."""

    deep_research_stop_weight_consistency: float = Field(default=0.3, ge=0.0, le=1.0)
    """The consistency term's weight in §12.3's stop-condition formula."""

    deep_research_stop_weight_saturation: float = Field(default=0.3, ge=0.0, le=1.0)
    """The saturation term's weight in §12.3's stop-condition formula."""

    deep_research_plus_run_cap_per_5d: int = Field(default=1, ge=0)
    """Plus's "limited" Deep Research allowance, as a run count per rolling 5 days
    (§12.4). **[DECIDED — founder, 2026-09-27; closes §33.2 item 2]**

    One run per rolling 5 days. What a run costs is no longer a weight: it is metered
    step by step at the catalogued price of every call it makes, and charged once it has
    finished; room for its report's synthesis is kept under the 31-day ceiling from the start,
    so a run always delivers what it researched (`eulen.agent.deep_research`). A Plus student's
    windows therefore pay for the run exactly, and this count is what "limited" means beside them.
    Counted independently of the general pool's own admission check; a run must pass both.

    **A run that failed on Eulen's or the provider's side does not consume it** (founder,
    2026-10-13). The allowance is for the capability *drawn on successfully*; a run the
    student never received a report from because Eulen could not deliver one must not burn
    their single slot. Only runs that reached a terminal state that was not Eulen's fault —
    completed, or cancelled by the student — count against it
    (`eulen.agent.deep_research._plus_runs_in_window`)."""

    deep_research_pro_run_cap_per_5d: int = Field(default=2, ge=0)
    """Pro's "limited" Deep Research allowance: twice Plus's, as its windows are about twice as
    large (§12.4). Counted exactly as Plus's is, with the same rule for a run that failed."""

    deep_research_suggest_threshold: float = Field(default=0.7, ge=0.0, le=1.0)
    """The `deep_research_score` at or above which Eulen surfaces the auto-suggested door
    (§12.2, §12.3, `EULEN_UX_BLUEPRINT.md` §6.3).

    The second threshold on the router's same classification: a turn the classifier scores
    at or above this emits the `deep_research_suggested` event so the client can offer the
    choice rather than spending the tier-gated quota silently. Emitted only for a tier that
    can act on it, and the score is asked for only then (`knowledge.routing`), so the value
    and its absence agree. **Unvalidated default, like the stop threshold** (§12.3) — a
    calibration, not a law, and deliberately in configuration so it can move without a
    release."""

    council_panelist_count: int = Field(default=4, gt=0)
    """How many independent agents take Council's first stage (§13.2, §13.5).

    Council makes one take and one cross-review per panelist and one synthesis — nine calls
    at four panelists — and what a session is predicted to cost is sized from those calls
    (`eulen.agent.council`), so changing this changes the prediction with it rather than
    drifting from a weight."""

    agent_run_lease_seconds: int = Field(default=60, gt=0)
    """How long a Deep Research or Council executor's claim on a run lasts without being
    renewed.

    One executor works a run at a time, and every write it makes about the run is fenced by
    the token of this lease: an executor that stalled past it, and found the run taken over,
    can no longer change it. Renewed every `agent_run_heartbeat_seconds`, so a live executor
    keeps it and a dead one's run is taken over within about this long — the same horizon
    as the job's own ARQ claim (`eulen.worker.CLAIM_TTL`)."""

    agent_run_heartbeat_seconds: float = Field(default=15.0, gt=0.0)
    """How often a running executor renews its lease — four times inside one lease."""

    agent_run_redispatch_seconds: int = Field(default=120, gt=0)
    """How long a run may sit with no executor and no job in the queue before the recovery
    sweep (`eulen.agent.recovery`) dispatches it again."""

    scheduled_task_dormant_recheck_minutes: int = Field(default=30, gt=0)
    """How often a dormant **finite** task is re-checked for entitlement (§14.5).

    A finite or one-shot schedule a dormant owner reaches is frozen, not consumed: its
    occurrence is kept and its `next_run_at` unchanged, so a re-upgrade restores exactly
    what was left (`eulen.agent.tasks._freeze`). Because the occurrence is preserved rather
    than advanced, something has to wake the task again to notice a re-upgrade, and this is
    that interval — short enough that a restored task runs soon after the student returns,
    long enough that a dormant schedule is not a busy loop against the database. It is a
    re-check, not a delay: the occurrence the task fires is the one it was frozen at, and
    its instant is preserved exactly."""

    monitoring_max_consecutive_failures: int = Field(default=3, gt=0)
    """How many consecutive failures a recurring-monitoring task tolerates before it
    self-pauses and notifies (§14.3).

    Not founder-decided upstream — §14.3 requires the behaviour ("self-pauses after N
    consecutive failures") without naming N. Three tolerates one restyled page and one
    transient fetch failure without silencing a task that is still working, while
    stopping short of running indefinitely against a target that has genuinely gone."""

    agent_tasks_max_per_user: int = Field(default=50, gt=0)
    """How many standing tasks one account may hold at once (§14.1, §14.5).

    A bound on what one account can create, for the reason `study_group_max_owned` is one:
    nothing else stops an account scheduling tasks without end, each of which draws on the
    shared `scheduled` queue and, while its owner is dormant, still ticks."""

    agent_context_max_messages: int = Field(default=20, gt=0)
    """How many recent messages of a thread an agentic surface carries into its context
    (§12.2, §13.2).

    Deep Research and, where it is given one, Council read the thread's own active path ahead
    of the question so a follow-up keeps the conversation it is a follow-up to. It is read once,
    when the run or session is admitted, and kept with it, so what is predicted is what is sent.
    **They carry region C and nothing else** — no region B, no memory, no automatic
    personal-material passage beyond the shared-thread rule the search itself already enforces
    — because a report is written into the thread and read by whoever can read it
    (`eulen/agent/context.py`).
    The bound is a message count rather than a token budget: the history is the thread's own
    words, already public to its readers, and a fixed count keeps what a run costs predictable.
    """

    study_group_invite_ttl_hours: int = Field(default=168, gt=0)
    """How long a study-group invite token stays redeemable (§16.5, §32.55).

    Seven days: long enough that an invite sent before a weekend is still good on
    Monday, short enough that a forgotten invite does not stay a standing liability. A
    single-use, expiring signed token is the decided mechanism (§32.55); this is the
    expiry window, which no upstream document fixes a number for."""

    study_group_max_members: int = Field(default=50, gt=1)
    """The most seats one study group has — its members, the owner included, plus its
    invites still waiting to be redeemed (§16.5, §32.55).

    Fifty is the number of participants a shared turn's conversation block names
    (`MAX_LISTED_PARTICIPANTS`), so no participant of a group at its limit is ever left
    out of what the model is told. A study group is a handful of students; the bound exists
    because nothing else stops one account minting invites without end, and because every
    turn in a shared thread reads the whole roster."""

    study_group_max_owned: int = Field(default=10, gt=0)
    """How many live study groups one account may own at once (§16.5, §32.55).

    A student studies a term's courses, a handful at most, and can delete a group they no
    longer use. The bound is on what one account can create, not on what it can join."""

    # ------------------------------------------------ the turn queue, Steer, Stop (§7.9) ---

    turn_queue_max_pending_per_author: int = Field(default=5, gt=0)
    """How many messages one participant may have waiting in one thread's queue (§7.9).

    A queue is shared by everyone in a thread, so one participant filling it would make
    everyone else wait behind them. Five is more than anyone types ahead of an answer
    they have not read yet, and few enough that nobody can monopolise a group's thread."""

    turn_queue_max_pending_per_thread: int = Field(default=20, gt=0)
    """How many messages a thread's queue holds in all (§7.9) — a bound on how far behind
    a new message can start, whoever sent it."""

    follow_ups_enabled: bool = True
    """Whether a finished chat answer gets follow-up questions written beneath it (§7.11).

    On by default (founder decision, 2026-12-14). Every one is Eulen's own cost (§18.9 Group A),
    so this is the switch an operator turns off to stop that spend at once — while off no call
    is made and no question is written; answers already written keep theirs. Read when a turn
    ends, so a change applies from the next answer."""

    turn_heartbeat_seconds: float = Field(default=10.0, gt=0)
    """How often the worker running a turn says it is still alive (§7.9)."""

    attachment_ready_wait_seconds: float = Field(default=120.0, ge=0)
    """How long a turn waits for the files it carries to finish ingestion before it answers
    without the ones that have not (§7.7).

    A turn that carries a file still being read waits on it with a visible state and never
    silently answers without it; this is how long "waits" is. Two minutes: a typical upload
    finishes in seconds, a scanned chapter in a minute or two, and a student who attached a
    file and asked about it is not helped by an answer written without it. Past the bound the
    turn answers, and the model is told that file was still being read — an honest absence, not
    a hang. Zero disables the wait."""

    turn_stall_seconds: float = Field(default=45.0, gt=0)
    """How long a running turn may go unheard before the sweeper closes it as failed.

    Several heartbeats long, so a slow event loop is never mistaken for a dead worker; a
    turn closed this way is free (§20.5) and the thread's queue moves on."""

    turn_pickup_grace_seconds: float = Field(default=180.0, gt=0)
    """How long a started turn may wait for a worker to pick it up before it is closed as
    failed — the case of a dispatch the broker lost, which no heartbeat can report."""

    interactive_worker_max_jobs: int = Field(default=100, gt=0)
    """How many turns one interactive worker runs at once (§24.2, §32.105).

    The provider bound is §20.2's admission control in Redis, not this. What this bounds is
    one process's event loop: a turn holds a provider slot for nearly its whole life, and the
    capacity simulation measured an interactive worker at 85–95% of a core while carrying
    about 100 concurrent streams (`eval/launch/capacity_sim/REPORT.md` §4.2, §11.2). Past
    that, admitted calls wait on their own event loop with a lease held and nothing at the
    provider — the "leased but idle" failure §4.2 measured. At 100 a process stays inside the
    envelope that was measured, and a turn beyond it waits in the broker for whichever worker
    frees first. `INFERENCE_MAX_CONCURRENCY` ÷ this, plus one, is the replica count
    (`OPERATIONS.md`)."""

    interactive_worker_poll_delay_seconds: float = Field(default=0.05, gt=0)
    """How often an idle interactive worker looks for a started turn — the most a student
    waits between pressing send and the turn beginning, beyond admission."""

    # ---------------------------------------------------------- workspace (§16) — P11 ---

    zotero_client_id: str | None = None
    """Zotero's OAuth1-over-HTTPS application id, paired with `zotero_client_secret`
    (§16.1, §32.53).

    **Absent means the connection is unavailable, never that it fails** (§32.44) — a
    deployment with no Zotero application registered simply does not offer that vendor
    on `GET /v1/reference-managers`, exactly as an unconfigured web-search provider
    removes itself from the source hierarchy rather than erroring."""

    zotero_client_secret: str | None = None
    """Zotero's OAuth1 application secret, paired with `zotero_client_id` above."""

    zotero_redirect_uri: str | None = None
    """Where Zotero redirects after authorization — this backend's own callback route,
    registered with the Zotero application (§16.1)."""

    mendeley_client_id: str | None = None
    """Mendeley's OAuth2 application id, paired with `mendeley_client_secret` (§16.1,
    §32.53). Same absence discipline as the Zotero pair above."""

    mendeley_client_secret: str | None = None
    """Mendeley's OAuth2 application secret, paired with `mendeley_client_id` above."""

    mendeley_redirect_uri: str | None = None
    """Where Mendeley redirects after authorization — this backend's own callback
    route, registered with the Mendeley application (§16.1)."""

    oauth_token_encryption_keys: SecretStr | None = None
    """The keys a student's Zotero and Mendeley tokens are encrypted with at rest, as
    `id:base64key[,id:base64key...]` — AES-256-GCM, 32 random bytes each, URL-safe base64
    (`eulen/security/secretbox.py`). The **first** key seals; every key listed opens, so a new
    key is added at the front and the old one removed once `python -m
    eulen.workspace.reference_manager.rotate` reports nothing left under it.

    **Absent means the vendors are unavailable, never that tokens are stored in the clear**
    (§32.44): a connection is refused rather than written unencrypted. Production refuses to
    boot with a vendor application configured and no key (`config/production.py`), because a
    deployment that offers the connection and silently stores the grant in plain text is the
    failure this setting exists to prevent. A `SecretStr`, so the settings object never prints
    it."""

    reference_manager_import_max_entries: int = Field(default=2_000, gt=0)
    """Ceiling on entries imported in one sync job (§16.1).

    A bound on how much one asynchronous job writes in one run, not a Library size
    limit — a larger Zotero or Mendeley library, or a larger file, is written across
    several runs, each queued by the last to carry on where it stopped. Without a
    ceiling, one student's oversized library becomes an unbounded job on the shared
    `long_running` queue (§24.1)."""

    diagram_max_characters: int = Field(default=20_000, gt=0)
    """Bound on a diagram specification's length — Mermaid or chart, in a Writer document,
    a chat answer or a report — before it is even parsed (§16.4.1, §32.70).

    A diagram is output tokens from a model already serving the turn, and a
    specification this large is not a diagram a client can usefully render regardless of
    whether it is syntactically valid — the bound exists to fail obviously oversized
    input before spending a parse on it."""

    diagram_render_browser_url: str | None = None
    """Playwright-server endpoint of Eulen's diagram browser, which draws every diagram a client
    shows — its two pictures — and a Mermaid diagram for DOCX, PDF and PPTX export embedding
    (§16.4.1).

    In production, the private `diagram-browser` service (`deploy/diagram-browser/`):
    `ws://diagram-browser.railway.internal:3000/<DIAGRAM_BROWSER_TOKEN>`. The path is the
    service's shared secret — it refuses any other — so the value is a credential and is
    scrubbed from every log line (`eulen/observability/logging.py`). Set on `api`, which draws
    the pictures `POST /v1/diagrams/preview` answers with, and on `worker-long-running`, which
    renders exports.

    **Deliberately its own variable, and never `BROWSER_CDP_URL`'s browser.** §10.9's fetch
    ladder sends a hosted browser to *external* pages a turn chose; this one runs only a
    page Eulen itself constructs, from the private network. The two share no protocol, no
    policy and no trust boundary — and a browser on the private network must never be
    handed an arbitrary external page.

    Absent — a development machine, or the service down — means no diagram can be drawn for a
    client and Mermaid export-embedding is unavailable, never an error (§32.44): a client shows
    the diagram's specification as code, and an export carries it labelled. An export's chart
    needs no browser and is always embedded."""

    diagram_render_timeout_seconds: float = Field(default=10.0, gt=0.0)
    """Ceiling on each step of a diagram render, in seconds — connecting and loading
    Mermaid, then each diagram, and each of a client's two pictures. An export's diagram that
    has not been drawn by then ends the session, and it and every diagram after it embed as
    their source rather than leave a worker hanging; a client's picture is then not drawn, and
    the page it was drawn on is closed."""

    document_content_max_bytes: int = Field(default=2_000_000, gt=0)
    """Bound on one Writer document's serialised `content` (§16.2, §32.54).

    Two megabytes of structured JSON is a very long document — well beyond what a
    single sitting produces — and the bound exists for the reason `fetch_max_bytes` does:
    an unbounded write is an unbounded allocation and an unbounded row, whichever student
    or assistant edit happens to produce it."""

    # ------------------------------------------- workspace workload limits (§6.4) ---
    #
    # §6.4's global per-minute limiter is a general abuse control; it does not bound how much
    # *work* one account can queue, and these routes each cost orders of magnitude more than a
    # read — an export render is CPU-bound work on a shared worker, a reference sync reads a
    # whole external library, an upload opens an action and hands a file to the pipeline. Each
    # gets its own hourly window so one account cannot make the shared workers do an hour's
    # work in a minute. They are infrastructure controls, not metering: over one is a bare
    # `429` with no copy, because no honest student reaches it (§6.4, §18).

    export_rate_limit_per_hour: int = Field(default=60, gt=0)
    """Export renders one account may request per hour (§16.4)."""

    diagram_render_rate_limit_per_hour: int = Field(default=1_200, gt=0)
    """Diagrams one account may have drawn per hour (§16.4.1): a pair of pictures in the diagram
    browser, for `POST /v1/diagrams/preview`. Only a drawing counts — a diagram the same server
    process drew before is answered from its memory, and one being drawn is shared. Sized for the
    busiest honest use, Writer previewing a diagram while it is edited: one drawing every three
    seconds for a whole hour."""

    reference_import_rate_limit_per_hour: int = Field(default=30, gt=0)
    """Reference-manager syncs and file imports one account may start per hour (§16.1)."""

    library_upload_rate_limit_per_hour: int = Field(default=120, gt=0)
    """Library uploads one account may open per hour (§16.1)."""

    picture_upload_rate_limit_per_hour: int = Field(default=30, gt=0)
    """Profile pictures one account may upload per hour (§16.6). Each one is decoded and
    re-encoded in the API process, so it is CPU work a script could otherwise repeat as fast as
    the per-minute limit allows. Thirty is a student trying picture after picture for an hour."""

    institution_export_rate_limit_per_hour: int = Field(default=30, gt=0)
    """Student lists an institution's admin may download per hour (§19.6,
    `GET /v1/institution/usage/export`). Each file re-reads every holder's plan history and
    ledger, so it is a query a script could otherwise repeat as fast as the per-minute limit
    allows. Thirty is an admin downloading it again every two minutes for an hour."""

    # ---------------------------------------------- people: pictures and presence (§16.6) ---

    picture_max_bytes: int = Field(default=10_000_000, gt=0, le=16 * 1024 * 1024)
    """The largest profile picture upload accepted, in bytes (§16.6).

    Ten megabytes holds a full-resolution photograph from any current phone camera, which is
    what a student picks from their library. At most the transport's own body bound
    (`security.body_limit.MAX_BODY_BYTES`), because a larger number could never be reached: the
    transport would refuse first, with a plain `413` instead of the typed one."""

    provider_picture_hosts: tuple[str, ...] = (
        "googleusercontent.com",
        "fbcdn.net",
        "fbsbx.com",
        "twimg.com",
    )
    """The hosts a picture the identity provider names may be fetched from (§16.6), each
    admitting itself and its subdomains.

    The providers the auth server offers that supply a picture at all: Google's profile photos
    are served from `*.googleusercontent.com`, Facebook's from `*.fbcdn.net` and
    `*.fbsbx.com`, and X's from `pbs.twimg.com`. Apple and Microsoft supply none. A picture
    address is a URL a third party chose, so it is fetched only from these, over `https`, and
    through the SSRF guard every outbound fetch uses (§21.4)."""

    provider_picture_fetch_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    """How long one fetch of an identity provider's picture may take, every redirect included."""

    presence_away_after_seconds: int = Field(default=600, ge=60, le=3600)
    """How long a student may go without any activity in any of their sessions before their
    presence turns from online to away (§16.6). Ten minutes: long enough that reading a long
    answer without touching anything is not "away", short enough that a laptop left open over
    lunch does not keep saying "online"."""

    @model_validator(mode="after")
    def _workload_limits_can_bind(self) -> AppSettings:
        """Refuse a workload limit the global limiter would always answer first (§6.4).

        **A limit that cannot be reached is not a limit.** `rate_limit_per_user_per_minute`
        admits at most that many requests a minute, so an hourly workload limit above sixty
        times it could never fire: the generic limiter would refuse every request long before
        the workload's own window filled. An operator who set one would believe they had a bound
        they did not, and nothing else in the system would tell them.

        Checked here rather than left to a comment, because a number in a deployment's
        environment is exactly the kind of value nobody re-derives.
        """
        ceiling = self.rate_limit_per_user_per_minute * 60
        for name in (
            "export_rate_limit_per_hour",
            "diagram_render_rate_limit_per_hour",
            "reference_import_rate_limit_per_hour",
            "library_upload_rate_limit_per_hour",
            "picture_upload_rate_limit_per_hour",
            "institution_export_rate_limit_per_hour",
        ):
            limit = getattr(self, name)
            if limit > ceiling:
                raise ValueError(
                    f"{name} is {limit}, above the {ceiling} requests an hour the per-minute "
                    "limit already admits — the global limiter would refuse first"
                )
        return self

    @model_validator(mode="after")
    def _account_email_settings_are_well_formed(self) -> AppSettings:
        """Refuse a hook secret or a client origin that could only fail later (§32.115).

        A secret the identity provider would refuse to sign with, or that is not the base64
        it claims to be, is a hook that refuses every message — every sign-up confirmation
        and every password reset — from its first request. A client origin with a path, a
        query or credentials in it is a link that lands somewhere other than the client's
        `/verify`. Both are configuration mistakes, so both stop the boot, and neither error
        repeats the value: one of them is a secret.
        """
        if self.account_email_hook_secrets is not None:
            for entry in self.account_email_hook_secrets.split("|"):
                if not HOOK_SECRET_FORMAT.fullmatch(entry) or not _is_base64(
                    entry.removeprefix(HOOK_SECRET_PREFIX)
                ):
                    raise ValueError(
                        "ACCOUNT_EMAIL_HOOK_SECRETS must be `v1,whsec_<base64>` secrets "
                        "separated by `|`, exactly as the identity provider is given them"
                    )
        if self.client_origin is not None and not _is_origin(self.client_origin):
            raise ValueError(
                "CLIENT_ORIGIN must be an origin — `https://host` or `https://host:port`, with "
                "no path, query, fragment, credentials or trailing slash"
            )
        return self

    @model_validator(mode="after")
    def _unsubscribe_settings_are_well_formed(self) -> AppSettings:
        """Refuse an unsubscribe key too short to be a key, or an API origin that is not one
        (§32.117). Neither error repeats the value: one of them is a secret."""
        if self.notification_unsubscribe_secrets is not None:
            for entry in self.notification_unsubscribe_secrets.split("|"):
                if (
                    not _is_base64(entry)
                    or len(base64.b64decode(entry)) < UNSUBSCRIBE_SECRET_MINIMUM_BYTES
                ):
                    raise ValueError(
                        "NOTIFICATION_UNSUBSCRIBE_SECRETS must be standard base64 of at least "
                        f"{UNSUBSCRIBE_SECRET_MINIMUM_BYTES} bytes, two separated by `|` while "
                        "one replaces the other"
                    )
        if self.api_origin is not None and not _is_origin(self.api_origin):
            raise ValueError(
                "API_ORIGIN must be an origin — `https://host` or `https://host:port`, with "
                "no path, query, fragment, credentials or trailing slash"
            )
        return self

    @model_validator(mode="after")
    def _dodo_metadata_secrets_are_secrets(self) -> AppSettings:
        """Refuse a Dodo Payments signing secret too short to be one (§32.165).

        Every entry verifies a signature, so an empty one — a `|` left at either end by a
        rotation — is a key everybody holds: anyone could then sign any account onto a payment
        of their own. A space beside the `|` would become part of a key, and the secret a
        subscription was signed with would stop verifying. The error does not repeat the value.
        Checked whichever processor is in use, so a malformed secret is found when it is set
        and not at the switch.
        """
        if self.dodo_payments_metadata_secrets is not None:
            for entry in self.dodo_payments_metadata_secrets.split("|"):
                if len(entry) < DODO_METADATA_SECRET_MINIMUM_CHARACTERS or entry != entry.strip():
                    raise ValueError(
                        "DODO_PAYMENTS_METADATA_SECRETS must be random strings of at least "
                        f"{DODO_METADATA_SECRET_MINIMUM_CHARACTERS} characters, two separated "
                        "by `|` with no space around it while one replaces the other"
                    )
        return self

    @model_validator(mode="after")
    def _gateway_models_have_a_gateway(self) -> AppSettings:
        """Refuse a gateway-served model configured with no gateway to serve it (§9.1).

        The text embedder, transcription and the page embedder are reached only through the
        model gateway, so naming one without `model_gateway_base_url` is a half-configuration
        that would boot and then leave the stage silently absent. The reranker is not among
        them: with no gateway it runs in-process by design (`rerank.build`).
        """
        if self.model_gateway_base_url is not None:
            return self
        named = {
            name: getattr(self, name)
            for name in ("embedding_model", "transcription_model", "visual_embedding_model")
            if getattr(self, name) is not None
        }
        if named:
            raise ValueError(
                f"{', '.join(sorted(named))} is served by the model gateway, but "
                "model_gateway_base_url is not set"
            )
        return self

    @model_validator(mode="after")
    def _reasoning_levels_are_complete(self) -> AppSettings:
        """Refuse a reasoning-level configuration some call could not be sent under (§9.5).

        Every level a student may choose, and the internal one, needs an output bound,
        because every call carries `max_tokens` and is cleared at it (§18.5, §32.108). A
        default or internal level outside the set would send a value the served model was
        never declared to accept, and a deadline for an unlisted level is a number about a
        level nothing sends.
        """
        levels = self.inference_reasoning_levels
        if not levels:
            raise ValueError("inference_reasoning_levels lists no level")
        if len(set(levels)) != len(levels):
            raise ValueError(f"inference_reasoning_levels repeats a level: {levels}")
        for name in ("inference_default_reasoning_level", "inference_internal_reasoning_level"):
            if getattr(self, name) not in levels:
                raise ValueError(
                    f"{name} is {getattr(self, name)!r}, which is not in "
                    f"inference_reasoning_levels {levels}"
                )
        if missing := [level for level in levels if level not in self.inference_max_output_tokens]:
            raise ValueError(f"inference_max_output_tokens has no bound for {missing}")
        if invalid := {k: v for k, v in self.inference_max_output_tokens.items() if v <= 0}:
            raise ValueError(f"inference_max_output_tokens must be positive: {invalid}")
        deadlines = self.inference_stream_deadline_seconds_by_level
        if unknown := sorted(set(deadlines) - set(levels)):
            raise ValueError(
                f"inference_stream_deadline_seconds_by_level names unlisted levels {unknown}"
            )
        if invalid_deadlines := {k: v for k, v in deadlines.items() if v <= 0}:
            raise ValueError(
                f"inference_stream_deadline_seconds_by_level must be positive: {invalid_deadlines}"
            )
        return self

    # ------------------------------------------------------ analytics (§23) — P12 ---

    analytics_api_url: str | None = None
    """Tinybird ingestion endpoint -- Eulen's own append-only product analytics, cost
    ledger and retrieval telemetry sink (§4.5, §23.1)."""

    analytics_token: str | None = None
    """Tinybird ingestion token."""

    analytics_memory_events_datasource: str = "eulen_memory_events"
    """Tinybird datasource receiving §11.6's memory event log (§4.5).

    A default rather than a required variable, for the reason the cost-ledger datasource
    name is one: it is part of the schema Eulen owns rather than a per-deployment fact."""

    analytics_retrieval_datasource: str = "eulen_retrieval_events"
    """Tinybird datasource receiving §10.11's per-turn source states (§4.5)."""

    analytics_usage_rollup_datasource: str = "eulen_usage_rollups"
    """Tinybird datasource receiving §18.1's window rollups (§4.5, §17.1)."""

    track_a_webhook_url: str | None = None
    """Track A's receiver, `POST /webhooks/eulen/`. One-way and push-only: Eulen sends
    and consumes nothing back (§2.3, §23.2)."""

    track_a_shared_secret: str | None = None
    """HMAC-SHA256 key for `X-Aimware-Signature`, and the credential authenticating the
    §23.4 reconciliation endpoint. Required in production."""

    analytics_reconciliation_rate_limit_per_minute: int = Field(default=120, gt=0)
    """§23.4's "machine-only, rate-limited", made true: how many reconciliation reads one
    caller may make in a minute.

    Deliberately generous. §23.4 makes this endpoint Track A's nightly backstop, so the
    limit exists to bound a stuck client rather than to shape a legitimate pagination walk —
    a page is at most `MAX_PAGE` envelopes, and a month of a quiet product is a few dozen
    pages. A tighter number would refuse the backstop and prove nothing, because the reader
    is a machine holding the shared secret rather than an anonymous caller."""

    analytics_account_export_rate_limit_per_minute: int = Field(default=30, gt=0)
    """§25.4's export surface, limited on its own window.

    Tighter than the reconciliation read because the work is incomparable: a read returns
    stored envelopes, while a dispatch assembles and stores a complete account record. A
    separate counter means a stuck reconciliation loop cannot spend the export surface's
    allowance, which is what one shared bucket would allow."""

    # ----------------------------------------------------- transport (§21.7) — P12 ---

    cors_allowed_origins: tuple[str, ...] = ()
    """Client origins permitted by CORS. Explicitly configured, never left permissive
    (§21.7). Supplied as a JSON array, e.g. `["https://app.eulen.ai", "https://eulen.ai"]` — the
    web app, and the marketing site whose pricing page reads `GET /v1/plans` (`OPERATIONS.md` §1,
    "Browser origins")."""

    cors_allowed_origin_regex: str | None = None
    """A pattern for client origins that cannot be listed ahead of time: the hostnames the
    platform generates for a pull request's preview of the web app and of the marketing site
    (§21.7).

    **Unset everywhere except the staging environment.** Production lists its origins in
    `cors_allowed_origins` and sets no pattern; staging and production both run the
    `production` profile, so this is an environment's value, not a profile's rule, and
    `OPERATIONS.md` §1 records what each environment sets. Unset means unset: a blank value is
    refused like any other (§32.66).

    Matched against the whole `Origin` header (Starlette's `allow_origin_regex` uses
    `fullmatch`), alongside the exact list rather than instead of it. Written exact anyway:
    escaped dots, a fixed suffix, and a character class rather than `.*` where the hostname
    varies, so that no domain somebody else registers can satisfy it. A pattern that does
    not compile, or that matches an unrelated origin, stops the boot."""

    trusted_proxy_networks: tuple[IPvAnyNetwork, ...] = _DEFAULT_TRUSTED_PROXY_NETWORKS
    """Networks whose `X-Forwarded-For` entries this service believes (§21.7, §6.4).

    **This is the configuration that makes the header usable rather than spoofable.** The
    header is appended to, not replaced, by each hop, so a client can put anything it likes
    at its left end. An address is only worth reading from the right — walking back from
    the hop nearest this service and stopping at the first one that is not a proxy — and
    that walk needs to know which hops are proxies. Without it, the left-most entry is the
    client's own claim and reading it lets a single caller present as every address it
    likes, which defeats any per-address limit that reads it.

    **The default is the private space, and every entry in it is a decision.** The edge in
    front of a deployed Eulen runs on the platform's private network, so its peer address
    is never public; trusting those ranges is what lets the walk recognise the proxy and
    reach the client behind it. No public range is ever trusted by default — an edge
    reached at a public address must be named here explicitly, by an operator who knows
    its addresses, because a wrongly-trusted public range would let whoever owns it forge
    the client address of every request that reaches this service through it.

    Empty is a supported value and means "this service is reached directly": every
    request's own peer address is the client, and the header is ignored entirely.

    Supplied as a JSON array, e.g. `["10.0.0.0/8", "2001:db8::/32"]`."""

    @model_validator(mode="after")
    def _cors_origin_pattern_is_narrow(self) -> AppSettings:
        """Refuse an origin pattern that cannot compile or that admits an unrelated origin.

        A pattern that does not compile would otherwise fail when the middleware is built,
        after the settings were accepted; naming the variable here is the clearer failure.
        The unrelated origins are the shapes a mistaken pattern lets through — `.*`,
        `https://.*`, `https://[^/]+`, or one missing its fixed suffix — and the opaque
        `null` origin a sandboxed page sends. They do not prove a pattern exact, which only
        its own tests can; they refuse the permissive shape outright, as
        `_trusted_proxies_do_not_trust_every_address` refuses `0.0.0.0/0`.
        """
        if self.cors_allowed_origin_regex is None:
            return self
        try:
            pattern = re.compile(self.cors_allowed_origin_regex)
        except re.error as exc:
            raise ValueError(
                f"CORS_ALLOWED_ORIGIN_REGEX is not a valid regular expression: {exc}"
            ) from exc
        if admitted := [origin for origin in _UNRELATED_ORIGINS if pattern.fullmatch(origin)]:
            raise ValueError(
                f"CORS_ALLOWED_ORIGIN_REGEX admits {', '.join(admitted)}; it must match only "
                "the hostnames it was written for"
            )
        return self

    @model_validator(mode="after")
    def _trusted_proxies_do_not_trust_every_address(self) -> AppSettings:
        """Refuse a default-shaped configuration that trusts the whole internet (§21.7).

        `0.0.0.0/0` or `::/0` is the one value that would silently turn every peer into a
        proxy, making the client address whatever the request says it is — exactly the
        property `trusted_proxy_networks` exists to prevent. An operator who really wants
        that is asking to remove address attribution altogether, and an empty list says so
        honestly.
        """
        for network in self.trusted_proxy_networks:
            if network.prefixlen == 0:
                raise ValueError(
                    "trusted_proxy_networks trusts every address "
                    f"({network}); leave it empty to ignore the forwarding header instead"
                )
        return self
